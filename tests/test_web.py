import json

import numpy as np
import pandas as pd
import pytest

from swisstennis_ranking import evaluate, ranking, stats, web


def test_first_and_last_list_of_a_result():
    # a result of 31 March counts on the 1 April list; one of 1 April only from 1 October
    assert web.first_list(pd.Timestamp("2026-03-31 18:00")) == pd.Timestamp("2026-04-01")
    assert web.first_list(pd.Timestamp("2026-04-01 10:00")) == pd.Timestamp("2026-10-01")


def test_match_deltas_are_values_with_minus_without():
    opp_w, win = np.array([8.0, 7.0, 9.0]), np.array([True, False, True])
    dW, dC = web.match_deltas(7.5, opp_w, win)
    W, R = ranking.single_pass(np.array([7.5]), np.zeros(2, int), opp_w[[1, 2]], win[[1, 2]])
    W_all, R_all = ranking.single_pass(np.array([7.5]), np.zeros(3, int), opp_w, win)
    assert dW[0] == pytest.approx(W_all[0] - W[0])
    assert dC[0] == pytest.approx(W_all[0] + R_all[0] - W[0] - R[0])
    assert dW[0] > 0 and dW[1] < 0



def test_c_progress_counts_the_results_up_to_each_day():
    opp_w, win = np.array([8.0, 7.0, 9.0]), np.array([True, False, True])
    d = np.array(["2026-03-01", "2026-01-01", "2026-03-01"], dtype="datetime64[D]")
    steps = web.c_progress(7.5, opp_w, win, d)
    assert [str(x) for x, _, _ in steps] == ["2026-01-01", "2026-03-01"]
    assert [j for j, _ in steps[1][2]] == [0, 2]  # the rows of that day, each with its gain
    without = ranking.single_pass(np.array([7.5]), np.zeros(2, int), opp_w[[1, 2]], win[[1, 2]])
    assert steps[1][2][0][1] == pytest.approx(steps[1][1] - without[0][0] - without[1][0])
    W, R = ranking.single_pass(np.array([7.5]), np.zeros(1, int), opp_w[[1]], win[[1]])
    W_all, R_all = ranking.single_pass(np.array([7.5]), np.zeros(3, int), opp_w, win)
    assert steps[0][1] == pytest.approx(W[0] + R[0])
    assert steps[1][1] == pytest.approx(W_all[0] + R_all[0])


def test_c_progress_keeps_the_discarded_losses_of_the_day():
    # the 6th result discards the weakest loss: taking out the other loss must not bring it back
    opp_w = np.array([5.0, 9.0, 6.0, 6.0, 6.0, 6.0])
    win = np.array([False, False, True, True, True, True])
    d = np.array(["2026-01-01"] * 6, dtype="datetime64[D]")
    (_, C, gains), = web.c_progress(7.0, opp_w, win, d)
    g = dict(gains)
    assert g[0] is None  # discarded
    assert g[1] < 0 and all(g[j] > 0 for j in range(2, 6))

def _results(scores, codes):
    rows = []
    for (s1, s2, s3), code in zip(scores, codes):
        r = {"personId": 1, "date": pd.Timestamp("2026-05-01"), "tournamentName": "T", "adversaryPersonId": 2,
             "adversaryFirstname": "A", "adversaryLastname": "B", "playerWinnerCode": code, "source": 410,
             "adversaryValue": 5.0, "encounterId": np.nan}
        for i, s in enumerate((s1, s2, s3), 1):
            r[f"playerSet{i}WonGames"], r[f"adversarySet{i}WonGames"] = s
        rows.append(r)
    m = pd.DataFrame(rows)
    return m.assign(adversaryPersonId=m["adversaryPersonId"].astype("Int64"))


def test_player_stats_sets_tiebreaks_and_walkovers():
    m = _results(
        [((7, 6), (3, 6), (10, 8)), ((6, 0), (6, 7), (4, 6)), ((-1, -1), (-1, -1), (-1, -1)), ((6, 4), (7, 5), (-1, -1))],
        ["S", "N", "1", "S"],
    )
    history = pd.DataFrame({"personId": [1, 2], "date": pd.to_datetime(["2026-04-01"] * 2),
                            "classification": ["R3", "R2"], "rank": [300, 150], "W": [6.5, 7.5]})
    d = stats.player_stats(stats.with_categories(stats.describe(m), history, 1))
    assert d["matches"] == {"played": 3, "won": 2, "lost": 1, "walkovers_won": 1, "walkovers_lost": 0,
                            "retired_won": 0, "retired_lost": 0}
    assert d["match_tiebreak"] == {"won": 1, "lost": 0} and d["deciding_set"] == {"won": 0, "lost": 1}
    assert d["tiebreaks"] == {"won": 1, "lost": 1} and d["sets_7_5"] == {"won": 1, "lost": 0}
    assert d["games"] == {"won": 7 + 3 + 6 + 6 + 4 + 6 + 7, "lost": 6 + 6 + 0 + 7 + 6 + 4 + 5}  # no match tiebreak
    assert d["after_first_set"]["lost_first"] == {"played": 0, "won": 0}
    assert d["by_relation"] == [{"relation": "higher", "won": 2, "lost": 1}]
    assert [(o["won"], o["lost"]) for o in d["opponents"]] == [(2, 1)]
    assert d["streak"]["longest_win"] == 1 and d["streak"]["current_type"] == "win"


def test_player_stats_without_tournament_name_is_valid_json():
    # foreign results often come without a tournament name
    m = _results([((6, 4), (6, 4), (-1, -1))], ["S"]).assign(tournamentName=np.nan)
    history = pd.DataFrame({"personId": [1, 2], "date": pd.to_datetime(["2026-04-01"] * 2),
                            "classification": ["R3", "R2"], "rank": [300, 150], "W": [6.5, 7.5]})
    d = stats.player_stats(stats.with_categories(stats.describe(m), history, 1))
    json.dumps(d, allow_nan=False)


def test_analytics_config_needs_script_and_website(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    client = TestClient(web.create_app(tmp_path, None, None))  # no lifespan: no data loaded
    monkeypatch.setenv("UMAMI_SCRIPT_URL", "https://stats.example.com/radar.js")
    assert client.get("/api/config").json() == {"analytics": None, "moved_to": None, "accounts": None, "login_required": False}
    monkeypatch.setenv("UMAMI_WEBSITE_ID", "abc")
    assert client.get("/api/config").json() == {
        "analytics": {"script": "https://stats.example.com/radar.js", "website_id": "abc"},
        "moved_to": None, "accounts": None, "login_required": False,
    }


def test_old_address_gets_moved_banner_and_its_own_website(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    client = TestClient(web.create_app(tmp_path, None, None))
    monkeypatch.setenv("UMAMI_SCRIPT_URL", "https://stats.example.com/radar.js")
    monkeypatch.setenv("UMAMI_WEBSITE_ID", "new-site")
    monkeypatch.setenv("MOVED_TO", "https://new.example.com")
    monkeypatch.setenv("MOVED_FROM", "old.example.com")
    monkeypatch.setenv("MOVED_FROM_UMAMI_WEBSITE_ID", "old-site")
    new = client.get("/api/config", headers={"Host": "new.example.com"}).json()
    assert new == {"analytics": {"script": "https://stats.example.com/radar.js", "website_id": "new-site"}, "moved_to": None, "accounts": None, "login_required": False}
    old = client.get("/api/config", headers={"Host": "old.example.com"}).json()
    assert old == {
        "analytics": {"script": "https://stats.example.com/radar.js", "website_id": "old-site"},
        "moved_to": "https://new.example.com", "accounts": None, "login_required": False,
    }


def test_ui_paths_get_index_but_api_paths_404(tmp_path):
    from fastapi.testclient import TestClient

    (tmp_path / "index.html").write_text("<html>ui</html>")
    (tmp_path / "app.js").write_text("js")
    client = TestClient(web.create_app(tmp_path, tmp_path, None))
    assert client.get("/player/134639/stats").text == "<html>ui</html>"
    assert client.get("/app.js").text == "js"
    assert client.get("/api/nothing").status_code == 404


def test_feedback_is_emailed(tmp_path, monkeypatch):
    import threading

    from fastapi.testclient import TestClient

    sent = []
    done = threading.Event()

    def fake_send(key, sender, to, subject, body, text, reply_to=None):
        sent.append((key, sender, to, subject, body, reply_to))
        done.set()

    monkeypatch.setattr(web.accounts, "resend", fake_send)
    client = TestClient(web.create_app(tmp_path, None, None))
    msg = {"message": "Super <b>site</b>\nmerci", "name": "Leo", "email": "leo@example.ch", "page": "/clubs"}
    assert client.post("/api/feedback", json=msg).status_code == 204
    assert not sent  # not configured: stored only
    monkeypatch.setenv("RESEND_API_KEY", "key")
    monkeypatch.setenv("MAIL_FROM", "Tennis Radar <noreply@example.ch>")
    monkeypatch.setenv("FEEDBACK_MAIL_TO", "me@example.ch")
    assert client.post("/api/feedback", json=msg).status_code == 204
    assert done.wait(5)
    key, sender, to, subject, body, reply_to = sent[0]
    assert (key, sender, to, reply_to) == ("key", "Tennis Radar <noreply@example.ch>", "me@example.ch", "leo@example.ch")
    assert subject == "Tennis Radar feedback: Super <b>site</b> merci"
    assert "Super &lt;b&gt;site&lt;/b&gt;" in body and "<b>site" not in body and "/clubs" in body  # the visitor's text escaped


def test_feedback_is_stored_rate_limited_and_drops_bots(tmp_path):
    import json

    from fastapi.testclient import TestClient

    client = TestClient(web.create_app(tmp_path, None, None))
    msg = {"message": "Great app", "name": "Leo", "page": "/player/1"}
    assert client.post("/api/feedback", json={**msg, "website": "spam.example"}).status_code == 204
    assert not (tmp_path / "feedback.jsonl").exists()
    for _ in range(web.FEEDBACK_PER_HOUR):
        assert client.post("/api/feedback", json=msg).status_code == 204
    assert client.post("/api/feedback", json=msg).status_code == 429
    assert client.post("/api/feedback", json={"message": ""}).status_code == 422
    lines = (tmp_path / "feedback.jsonl").read_text().splitlines()
    assert len(lines) == web.FEEDBACK_PER_HOUR
    assert json.loads(lines[0]) | {"time": None} == {**msg, "email": None, "time": None}



def test_perf_samples_and_api_times_are_summarised_behind_a_token(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    client = TestClient(web.create_app(tmp_path, None, None))
    for ms in (100, 200, 300, 400):
        assert client.post("/api/perf", json={"kind": "navigation", "page": "player/matches", "ms": ms}).status_code == 204
    assert client.post("/api/perf", json={"kind": "navigation", "page": "<script>", "ms": 1}).status_code == 422
    assert client.post("/api/perf", json={"kind": "other", "page": "home", "ms": 1}).status_code == 422
    client.get("/api/config")  # timed by the server
    assert client.get("/api/perf").status_code == 404  # no token set: no report
    monkeypatch.setenv("PERF_TOKEN", "secret")
    assert client.get("/api/perf").status_code == 401
    assert client.get("/api/perf", headers={"Authorization": "Bearer nope"}).status_code == 401
    rows = client.get("/api/perf", headers={"Authorization": "Bearer secret"}).json()["rows"]
    by = {(r["kind"], r["page"]): r for r in rows}
    assert by[("navigation", "player/matches")] | {"p95": 0, "p99": 0} == {
        "kind": "navigation", "page": "player/matches", "n": 4, "avg": 250, "p50": 250, "p95": 0, "p99": 0
    }
    assert by[("api", "/api/config")]["n"] == 1

def test_matches_of_a_statistic():
    m = _results(
        [((7, 6), (3, 6), (10, 8)), ((6, 0), (6, 7), (4, 6)), ((-1, -1), (-1, -1), (-1, -1)), ((6, 4), (7, 5), (-1, -1))],
        ["S", "N", "1", "S"],
    ).assign(date=pd.to_datetime(["2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04"]))
    history = pd.DataFrame({"personId": [1, 2], "date": pd.to_datetime(["2026-04-01"] * 2),
                            "classification": ["R3", "R2"], "rank": [300, 150], "W": [6.5, 7.5]})
    m = stats.with_categories(stats.describe(m), history, 1)
    dates = lambda key, value=None: [r["date"] for r in stats.match_list(stats.matches_of(m, key, value))]  # noqa: E731
    assert dates("tiebreaks") == ["2026-05-02", "2026-05-01"]
    assert dates("bagels") == ["2026-05-02"] and dates("walkovers") == ["2026-05-03"]
    assert dates("streak", "win") == ["2026-05-04"] and dates("streak", "loss") == ["2026-05-02"]
    assert dates("by_relation", "higher") == dates("matches") == ["2026-05-04", "2026-05-02", "2026-05-01"]  # no walkover
    with pytest.raises(KeyError):
        stats.matches_of(m, "nothing")


def test_career_and_ranks_at_the_time():
    m = _results(
        [((6, 4), (6, 4), (-1, -1)), ((6, 0), (6, 7), (4, 6)), ((6, 1), (6, 1), (-1, -1)), ((-1, -1), (-1, -1), (-1, -1))],
        ["S", "N", "S", "1"],
    ).assign(date=pd.to_datetime(["2025-05-01", "2025-06-01", "2026-05-01", "2026-06-01"]))
    history = pd.DataFrame({"personId": [1, 2, 1, 2], "date": pd.to_datetime(["2025-04-01"] * 2 + ["2026-04-01"] * 2),
                            "classification": ["R5", "R4", "R3", "R2"], "rank": [900, 700, 300, 150],
                            "W": [4.5, 5.5, 6.5, 7.5]})
    m = m.assign(adversaryPersonId=pd.array([3, 2, 2, 2], "Int64"), tournamentName=["1 Cup", "1 Cup", "IC 2L", "IC 2L"])
    history = pd.concat([history, pd.DataFrame({"personId": [3], "date": pd.to_datetime(["2025-04-01"]),
                                                "classification": ["R6"], "rank": [1200], "W": [3.5]})])
    m = stats.with_categories(stats.describe(m), history, 1)
    c = stats.career(m, pd.DataFrame({"class": ["R1", "R7"], "rank": [80, 2000]}, index=[3, 2]))
    # a numbered tournament once, an interclub league per year
    assert c["competitions"] == 2
    # the strongest opponent then (R2, the walkover against it left out); the wins by the
    # opponents' standing today (R1 now, then R7: the loss and the walkover left out, each once)
    assert (c["strongest_then"]["date"], c["strongest_then"]["opponent"]["class"]) == ("2026-05-01", "R2")
    assert [(w["date"], w["opponent"]) for w in c["best_wins_now"]] == [
        ("2025-05-01", {"id": 3, "name": "A B", "class": "R1", "rank": 80}),
        ("2026-05-01", {"id": 2, "name": c["best_wins_now"][1]["opponent"]["name"], "class": "R7", "rank": 2000}),
    ]
    assert {w["result"] for w in c["best_wins_now"]} == {"win"}
    # both standings then: the opponent's (R6 #1200, R2 #150) and the player's (R5 #900, R3 #300)
    assert [(w["opponent_then"], w["own"]) for w in c["best_wins_now"]] == [
        ({"class": "R6", "rank": 1200}, {"class": "R5", "rank": 900}),
        ({"class": "R2", "rank": 150}, {"class": "R3", "rank": 300}),
    ]
    assert (c["matches"], c["won"], c["lost"], c["first_year"], c["last_year"], c["seasons"]) == (3, 2, 1, 2025, 2026, 2)
    # the walkover does not count as a win
    assert [(w["date"], w["opponent"]["rank"]) for w in c["best_wins"]] == [("2026-05-01", 150), ("2025-05-01", 1200)]
    assert [(w["opponent"]["class"], w["date"]) for w in c["first_wins"]] == [("R2", "2026-05-01"), ("R6", "2025-05-01")]
    first = stats.match_list(m)[-1]
    assert first["own"] == {"class": "R5", "rank": 900} and first["opponent"]["rank"] == 1200


def _league_app(tmp_path):
    """An App on a small league: men 1-4 with results against each other (both sides stored),
    woman 5; today's list is the monthly list of 2025-06-01."""
    ids = [1, 2, 3, 4, 5]
    history = pd.DataFrame({
        "personId": ids, "date": pd.to_datetime(["2025-04-01"] * 5), "firstname": list("abcde"),
        "lastname": list("vwxyz"), "classification": ["R3", "R4", "R5", "R6", "R4"], "rank": [1, 2, 3, 4, 1],
        "W": [6.0, 5.0, 4.0, 3.0, 5.0], "C": [6.0, 5.0, 4.0, 3.0, 5.0], "games": [0] * 5,
    })
    games = [(1, 2, "2025-01-10"), (2, 3, "2025-02-10"), (3, 1, "2025-03-10"), (1, 4, "2025-05-01")]
    rows = []
    for winner, loser, day in games:
        for pid, opp, code in ((winner, loser, "S"), (loser, winner, "N")):
            rows.append({"personId": pid, "date": pd.Timestamp(day), "adversaryPersonId": opp, "playerWinnerCode": code,
                         "matchNotConsidered": False, "encounterId": np.nan, "adversaryValue": 0.0})
    matches = pd.DataFrame(rows).assign(adversaryPersonId=lambda m: m["adversaryPersonId"].astype("Int64"))
    players = pd.DataFrame({"personId": ids, "gender": ["M"] * 4 + ["F"]})
    today = pd.Timestamp("2025-06-01")
    period = evaluate.build_period(history, matches, players, today)
    p, calc = evaluate.evaluate_detailed(period, predict=True)
    people = pd.DataFrame({"name": list("ABCDE"), "gender": players["gender"].to_numpy()}, index=pd.Index(ids, name="personId"))
    app = web.App(tmp_path, None)
    app.state = web.State(
        today=today, updated=None, history=history, matches=matches, match_rows=None, period=period, p=p, rows=calc,
        player_rows=calc.groupby("player").indices, number=pd.Series(p.index, index=p["personId"]), people=people,
        official_date=today, official_class=pd.Series(dtype=object), highlights={}, chance=lambda q: None,
        match_chance=None, lists_of=None,
    )
    return app, matches


def test_predict_removes_played_matches_and_adds_matches_against_players(tmp_path):
    from fastapi import HTTPException

    app, matches = _league_app(tmp_path)
    before = app.predict(1, add="win:4")["before"]
    # 1 lost to 3: without that loss (and 3's win) player 1's C goes up
    loss = matches.index[(matches["personId"] == 1) & (matches["adversaryPersonId"] == 3)][0]
    out = app.predict(1, remove=str(loss))
    assert out["removed"] == 1 and out["after"]["C"] > before["C"]
    # a win against a given player: the same full calculation as the simulator
    out = app.predict(1, add="win:2")
    assert out["after"] == app.simulate(1, 2)["player"]["win"] and out["after"]["C"] > before["C"]
    both = app.predict(1, remove=str(loss), add="win:2,loss:4")
    assert both["removed"] == 1 and both["added"] == 2
    for kw in ({"add": "win:5"}, {"add": "win:99"}, {"add": "win:1"}, {"add": "draw:2"}, {"remove": str(loss - 1)},  # the opponent's side
               {"remove": "x"}, {}, {"add": ",".join(["win:2"] * (web.PREDICT_MAX_ADD + 1))}):
        with pytest.raises(HTTPException) as e:
            app.predict(1, **kw)
        assert e.value.status_code == 400, kw


def test_what_if_answers_are_kept_until_the_data_reloads(tmp_path):
    from dataclasses import replace

    from fastapi import HTTPException

    app, _ = _league_app(tmp_path)
    first = app.simulate(1, 2)
    assert app.simulate(1, 2) is first and app.predict(1, add="win:2") is app.predict(1, add="win:2")
    with pytest.raises(HTTPException):  # errors are not kept
        app.simulate(1, 1)
    assert ("simulate", 1, 1) not in app.what_if
    app.state = replace(app.state)  # a reload: a new state object
    again = app.simulate(1, 2)
    assert again is not first and again == first and len(app.what_if) == 1


def test_tournament_name_drops_the_number():
    assert stats.tournament_name("157652 47. Wohlensee-Cup") == "47. Wohlensee-Cup"
    assert stats.tournament_name("IC 2L") == "IC 2L"
    assert stats.tournament_name(None) is None


def test_club_search_and_club_players(tmp_path):
    import dataclasses

    from fastapi import HTTPException

    app, _ = _league_app(tmp_path)
    s = app.state
    clubs = pd.DataFrame({"personId": [1, 2, 5, 3, 3], "clubId": [10, 10, 10, 20, 10],
                          "club": ["TC Sion", "TC Sion", "TC Sion", "TC Sierre", "TC Sion"], "city": ["Sion", "Sion", "Sion", "Sierre", "Sion"],
                          "canton": "VS", "lat": 46.2, "lon": 7.4})
    club_list = clubs.groupby("clubId").agg(name=("club", "first"), city=("city", "first"), canton=("canton", "first"), players=("personId", "nunique"))
    club_list["key"] = web._fold(club_list["name"] + " " + club_list["city"]) + " " + club_list.index.astype(str)
    lists = s.history[["personId", "date", "W", "C", "classification", "rank"]]
    app.state = dataclasses.replace(s, clubs=clubs, club_list=club_list, official_date=pd.Timestamp("2025-04-01"),
                                    people=s.people.assign(age=["A", "18&U", "45+", "A", "A"], licence=None),
                                    lists_of=lambda ids: lists[lists["personId"].isin(list(ids))])
    assert [c["id"] for c in app.club_search("si", 10)] == [10, 20]  # "Sion" and "Sierre": the bigger first
    assert [c["id"] for c in app.club_search("sierre", 10)] == [20] and app.club_search(" ", 10) == []
    assert [c["id"] for c in app.club_search("20", 10)] == [20] and [c["id"] for c in app.club_search("1", 10)] == [10]  # the number
    assert [(c["name"], c["canton"]) for c in app.clubs()] == [("TC Sierre", "VS"), ("TC Sion", "VS")]
    c = app.club(10)
    assert (c["name"], c["city"]) == ("TC Sion", "Sion")
    # the strongest first by today's C; each player once
    by_c = sorted(c["players"], key=lambda x: -x["today"]["C"])
    assert [x["id"] for x in c["players"]] == [x["id"] for x in by_c] and sorted(x["id"] for x in c["players"]) == [1, 2, 3, 5]
    one = next(x for x in c["players"] if x["id"] == 2)
    assert one["official"] == {"class": "R4", "rank": 2, "C": 5.0} and one["age"] == "18&U" and one["gender"] == "M"
    assert app.player(1)["clubs"] == [{"id": 10, "name": "TC Sion"}]
    assert app.me(3)["clubIds"] == [10, 20]  # the Clubs page lists them first
    assert c["tournaments"] == []  # no tournament data
    app.tournaments.tournaments = pd.DataFrame({
        "name": ["Old", "New", "Other"], "city": "Sion", "canton": "VS", "dateBegin": pd.to_datetime(["2025-01-01", "2025-07-01", "2025-08-01"]),
        "dateEnd": pd.to_datetime(["2025-01-02", "2025-07-02", "2025-08-02"]), "statusId": 2, "surface": None, "players": [8, 16, 4],
        "clubId": pd.array([10, 10, 20], dtype="Int64"),
    }, index=pd.Index([1, 2, 3], name="tournamentId"))
    assert [(x["id"], x["players"]) for x in app.club(10)["tournaments"]] == [(2, 16), (1, 8)]  # the latest first
    with pytest.raises(HTTPException) as e:
        app.club(99)
    assert e.value.status_code == 404


def test_highlights_by_age(tmp_path):
    from fastapi import HTTPException

    app, _ = _league_app(tmp_path)
    app.state.highlights = {"": {"all": 1}, "U14": {"u14": 1}}
    assert app.highlights() == {"all": 1} and app.highlights("U14") == {"u14": 1}
    with pytest.raises(HTTPException) as e:
        app.highlights("U99")
    assert e.value.status_code == 400


def test_read_hidden(tmp_path):
    assert web.read_hidden(tmp_path) == frozenset()  # no file: nobody
    (tmp_path / web.HIDDEN_FILE).write_text("# asked to be hidden\n123\n\n456  # since 2026-11-15\n")
    assert web.read_hidden(tmp_path) == {123, 456}
    (tmp_path / web.HIDDEN_FILE).write_text("123\nAnn Vaud\n")
    with pytest.raises(ValueError, match="line 2"):  # a typo must not leave a player shown
        web.read_hidden(tmp_path)


def test_hidden_players_are_not_shown(tmp_path):
    """A player of hidden_players.txt: no page, search hit or name, and his results gone from
    his opponents' matches too; everyone's values unchanged (he stays in the calculation)."""
    import dataclasses

    from fastapi import HTTPException

    app, matches = _league_app(tmp_path)
    won = matches["playerWinnerCode"].eq("S").to_numpy()
    sets = {f"{side}Set{i}WonGames": np.where(won == (side == "player"), 6, 3) if i < 3 else -1
            for side in ("player", "adversary") for i in (1, 2, 3)}
    matches = matches.assign(tournamentName="T", adversaryFirstname="X", adversaryLastname="Y", source=410, **sets)
    lists = app.state.history[["personId", "date", "W", "C", "classification", "rank"]]
    people = app.state.people.assign(key=web._fold(app.state.people["name"]), licence=None)

    def load(hidden):
        people_shown, match_rows, _ = web.hide(people, matches, hidden)
        app.state = dataclasses.replace(app.state, matches=matches, people=people_shown, match_rows=match_rows, hidden=hidden,
                                        lists_of=lambda ids: lists[lists["personId"].isin(list(ids))])

    load(frozenset())
    before = {pid: app.player(pid)["today"] for pid in (1, 2, 4)}
    assert [x["id"] for x in app.search("c", 10)] == [3] and len(app.h2h(1, 3)) == 1

    (tmp_path / web.HIDDEN_FILE).write_text("3\n")
    load(web.read_hidden(tmp_path))
    assert {pid: app.player(pid)["today"] for pid in (1, 2, 4)} == before
    assert app.search("c", 10) == []
    for call in (lambda: app.player(3), lambda: app.player_matches(3), lambda: app.simulate(1, 3), lambda: app.h2h(3, 1)):
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 404
    with pytest.raises(HTTPException):
        app.predict(1, add="win:3")
    # his results are gone from his opponents' matches (1 lost to him, 2 beat him), the others stay
    assert app.h2h(1, 3) == [] and app.h2h(2, 3) == [] and len(app.h2h(1, 2)) == 1
    assert 3 not in app.state.match_rows and sorted(matches.loc[app.state.match_rows[1], "adversaryPersonId"]) == [2, 4]
    assert [p["id"] for p in app.my_players([3, 2], None)["players"]] == [2]


def test_rankings_and_places_among_players_born_the_same_year(tmp_path):
    from dataclasses import replace

    from fastapi import HTTPException

    app, _ = _league_app(tmp_path)
    s = app.state
    people = s.people.assign(birth=[2010, 2010, 2010, 2011, 2010], age=["16&U", "16&U", "16&U", "A", "16&U"])  # 5: a woman
    days = pd.to_datetime(["2024-10-01", "2025-04-01"])
    h = pd.DataFrame({
        "personId": [1, 2, 3, 1, 2, 4, 3], "date": days[[0, 0, 0, 1, 1, 1, 1]],
        "classification": ["R6", "R5", "R4", "R3", "R5", "R1", None], "rank": [900, 800, 500, 300, 800, 50, None],
        "C": [3.0, 4.0, 5.0, 7.0, 4.0, 9.0, None], "W": 0.0,
    })
    clubs = pd.DataFrame({"personId": [1, 2, 3], "clubId": [10, 20, 20], "club": ["TC A", "TC B", "TC B"], "canton": ["VS", "GE", "GE"]})
    app.state = replace(s, people=people, history=h, list_dates=tuple(days[::-1]), clubs=clubs,
                        club_list=pd.DataFrame({"name": ["TC A", "TC B"]}, index=[10, 20]),
                        lists_of=lambda ids: h[h["personId"].isin(list(ids))])
    r = app.rankings("M", "2025-04-01")
    # 3 has no category on that list; the women are on another list
    assert r["lists"] == ["today", "2025-04-01", "2024-10-01"] and r["births"] == [2011, 2010] and r["ages"] == ["16&U", "A"]
    assert [(p["place"], p["id"], p["class"], p["before"]) for p in r["players"]] == [(1, 4, "R1", None), (2, 1, "R3", 3), (3, 2, "R5", 2)]
    assert r["before"] == "2024-10-01" and app.rankings("M", "2024-10-01")["before"] is None
    assert [p["id"] for p in app.rankings("M", "2024-10-01", birth=2010)["players"]] == [3, 2, 1]
    assert [p["id"] for p in app.rankings("M", "2024-10-01", canton="GE", offset=1)["players"]] == [2]
    r = app.rankings("M", "2024-10-01", club=10, age="16&U")
    assert (r["total"], r["club"], r["players"][0]["club"]) == (1, {"id": 10, "name": "TC A"}, "TC A")
    assert [p["id"] for p in app.rankings("M", "2024-10-01", cls="R5")["players"]] == [2]
    assert [p["id"] for p in app.rankings("M", "2024-10-01", cls="R1")["players"]] == []
    assert app.rankings("M")["list"] == "today" and app.rankings("M")["total"] == 4  # today's calculated list
    for kw in ({"gender": "X"}, {"gender": "M", "list_": "2020-01-01"}, {"gender": "M", "cls": "R10"}):
        with pytest.raises(HTTPException):
            app.rankings(**kw)
    # the player's place among the men born in 2010 on each list, and today
    mine = app.player_cohort(2)
    assert mine["birth"] == 2010 and [(r["date"], r["place"], r["of"]) for r in mine["ranks"]][:2] == [("2024-10-01", 2, 3), ("2025-04-01", 2, 2)]
    assert mine["ranks"][-1]["date"] == s.today.date().isoformat()
    assert [(r["place"], r["of"]) for r in app.player_cohort(5)["ranks"]] == [(1, 1)]  # today only
