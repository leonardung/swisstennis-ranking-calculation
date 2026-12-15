"""Web UI backend: today's calculated list, per-match points, a win/loss simulator and statistics.

Today's list is the monthly list at today's date in predict mode (see evaluate.build_period). It
is computed at startup and again after every nightly scrape.
"""

import hmac
import html
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import requests
from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import accounts, evaluate, highlights, ranking, stats, winprob
from .perf import PerfLog
from .tournaments import locate

# a nightly scrape refetches the players with a result dated in these last days
RECENT_DAYS = 45
# feedback messages accepted per visitor (IP) per hour
FEEDBACK_PER_HOUR = 5
# page loading times accepted per visitor (IP) per hour
PERF_PER_HOUR = 600
# "what do I need to move up": wins counted up to this many, against these percentiles of W
MOVE_UP_MAX_WINS = 15
MOVE_UP_PERCENTILES = (25, 50, 75)
# custom prediction: at most this many results of a kind, and in all
PREDICT_MAX_PER_ROW = 30
PREDICT_MAX_RESULTS = 60
# ... and at most this many played matches removed, and matches added against given players
PREDICT_MAX_REMOVE = 200
PREDICT_MAX_ADD = 30
# answers of simulate() and predict() kept per loaded data (each runs full calculations, ~0.2-0.4 s)
WHAT_IF_CACHE = 512
# the players who asked not to be shown, one personId per line ("#" starts a comment); kept on the
# server only, not in the repository (see read_hidden); checked for changes every this many seconds
HIDDEN_FILE = "hidden_players.txt"
HIDDEN_CHECK_SECONDS = 60
# with accounts, the API paths (and the paths below them) open to everyone; the rest of /api needs
# a signed-in user. /api/me checks the session itself, /api/meta has no player data (dates, scrape).
PUBLIC_API = ("/api/config", "/api/meta", "/api/auth", "/api/me", "/api/feedback", "/api/perf")
# tournaments: their tables (written by `scrape-tournaments`), refreshed every this many hours
TOURNAMENT_DIR = "tournaments"
TOURNAMENT_REFRESH_HOURS = 2
# tournament list: page size by default and at most
TOURNAMENT_LIMIT = 50
TOURNAMENT_MAX_LIMIT = 200
# "suggested" order: the weight of the field halves every SUGGESTED_HALF_KM from the player's club
SUGGESTED_HALF_KM = 50
# "My favourites" (an account's player and favourites): their results of the previous and the current week
# (official, then the draws' not yet official), at most FAVOURITES_MATCHES each, and their next FAVOURITES_NEXT
# matches in the draws
FAVOURITES_MATCHES = 5
FAVOURITES_NEXT = 2
# account emails (verify, reset) per visitor (IP) and per address per hour; password and link
# checks per visitor and per address per hour
LOGIN_MAILS_PER_HOUR = 5
LOGIN_MAILS_PER_ADDRESS_HOUR = 3
LOGIN_CHECKS_PER_HOUR = 30
LOGIN_CHECKS_PER_ADDRESS_HOUR = 10
TOURNAMENT_SORTS = ("date", "-date", "distance", "players", "fee", "-fee", "inRange", "suggested")
TOURNAMENT_WHEN = ("upcoming", "live", "past")
AGE_KINDS = ("actives", "juniors", "seniors")  # the order of the age options
SINGLES = (1, 2)  # match types: men's and women's singles
MATCH_TYPES = (1, 2, 3, 4, 5)  # men's, women's singles; men's, women's, mixed doubles
MYTENNIS_URL = "https://www.mytennis.ch/fr/tournois/{}"
# category index (0 = N1, strongest) of each category, and of each ranking type id (1 N1 ... 13 R9)
CATEGORY_INDEX = {c: i for i, c in enumerate(evaluate.CATEGORIES)}
TOURNAMENT_TABLES = {
    "tournaments": {
        "tournamentId": "int64", "name": "string", "city": "string", "canton": "string",
        "dateBegin": "datetime64[ns]", "dateEnd": "datetime64[ns]", "drawingTime": "datetime64[ns]",
        "statusId": "int64", "competitionCategoryId": "Int64", "clubId": "Int64", "surface": "string", "place": "string",
        "category": "string", "selection": "string", "entryFee": "string", "organiser": "string",
        "email": "string", "phone": "string", "homePage": "string", "news": "string", "balls": "string", "lat": "float64",
        "lon": "float64", "updated": "datetime64[ns]",
    },
    "events": {
        "eventId": "int64", "tournamentId": "int64", "matchTypeId": "int64", "ageCategoryId": "int64",
        "lowerRankingId": "Int64", "upperRankingId": "Int64", "dateFrom": "datetime64[ns]",
        "dateTo": "datetime64[ns]", "statusId": "Int64", "competition": "string", "applicants": "Int64",
        "registrationOpen": "boolean", "onlineRegistration": "boolean", "pdfUrl": "string",
    },
    "registrations": {"eventId": "int64", "licence": "string", "personId": "Int64", "firstname": "string", "lastname": "string"},
    "draws": {
        "eventId": "int64", "round": "int64", "slot": "int64", "a1": "Int64", "a2": "Int64", "b1": "Int64",
        "b2": "Int64", "aName": "string", "bName": "string", "winner": "Int64", "walkover": "boolean",
        "score": "string", "date": "datetime64[ns]",
    },
}


class Feedback(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    name: str | None = Field(None, max_length=100)
    email: str | None = Field(None, max_length=200)
    page: str | None = Field(None, max_length=300)
    # hidden field of the form: only bots fill it in
    website: str | None = None


Password = Annotated[str, Field(min_length=accounts.PASSWORD_MIN, max_length=200)]


class SignUp(BaseModel):
    email: str = Field(max_length=200)
    password: Password
    next: str | None = Field(None, max_length=300)  # the page to return to once verified
    lang: accounts.Lang = "fr"


class Login(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)
    lang: accounts.Lang = "fr"  # of the verification email sent again to an unverified account


class Forgot(BaseModel):
    email: str = Field(max_length=200)
    lang: accounts.Lang = "fr"


class LinkToken(BaseModel):
    token: str = Field(max_length=100)


class Reset(BaseModel):
    token: str = Field(max_length=100)
    password: Password


class NewPassword(BaseModel):
    password: Password


class MeUpdate(BaseModel):
    player: int | None  # "me"; None: none


class PerfSample(BaseModel):
    """A page view timed by the browser: from the navigation (initial: from the start of the
    page load) until its data is shown."""

    kind: Literal["initial", "navigation"]
    page: str = Field(pattern=r"^(home|tournaments?|clubs?|rankings|perf|login|reset|account|privacy|player/[a-z]{1,12})$")
    ms: float = Field(ge=0, le=120_000)


class RateLimit:
    """At most `per_hour` calls per visitor (IP) in any hour; more raise 429."""

    def __init__(self, per_hour: int):
        self.per_hour = per_hour
        self.lock = threading.Lock()
        self.times: dict[str, list[float]] = {}

    def hit(self, ip: str) -> None:
        now = time.time()
        with self.lock:
            recent = [t for t in self.times.get(ip, []) if now - t < 3600]
            if len(recent) >= self.per_hour:
                raise HTTPException(429, "too many requests, try again later")
            self.times[ip] = recent + [now]


@dataclass
class State:
    today: pd.Timestamp
    updated: datetime
    history: pd.DataFrame
    matches: pd.DataFrame
    match_rows: dict  # personId -> positions in `matches`
    period: evaluate.Period
    p: pd.DataFrame  # today's list, index = player number of the period
    rows: pd.DataFrame  # the period's match rows with opp_w and counted
    player_rows: dict  # player number -> positions in `rows`
    number: pd.Series  # personId -> player number
    people: pd.DataFrame  # index personId: name, licence, gender, birth (year), key (search text)
    official_date: pd.Timestamp
    official_class: pd.Series  # personId -> category on the official list in force
    # home page by age ("" or a key of highlights.AGES): leaderboards, upsets of the week,
    # biggest movers (JSON)
    highlights: dict[str, dict]
    # win probability of personId against opp in matches (personId, opp, date, type); None
    # without a trained model
    # (hypothetical: the mean of both models, see winprob.Model.chance)
    chance: Callable[[pd.DataFrame], np.ndarray | None]
    # the chance before each result (rows of `matches`) of its player; NaN for walkovers
    match_chance: Callable[[pd.Index], pd.Series]
    # the official list rows (personId, date, W, C, classification, rank) of these players
    lists_of: Callable[[Iterable[int]], pd.DataFrame]
    # the players' clubs (personId, clubId, club, city, lat, lon; see scrape.player_clubs), None
    # before the first scrape that fetches them
    clubs: pd.DataFrame | None = None
    # the clubs, index clubId (the club's number): name, city, players (with a current licence),
    # key (search text)
    club_list: pd.DataFrame | None = None
    # the players not shown (see read_hidden): not in `people` (no name, page or search hit),
    # their results not in `match_rows` (nor anyone's results against them), anonymous in draws
    hidden: frozenset[int] = frozenset()
    # the published lists (see evaluate.publications) up to today, the latest first
    list_dates: tuple[pd.Timestamp, ...] = ()


def read_hidden(data_dir: Path) -> frozenset[int]:
    """The personIds of HIDDEN_FILE (none without it). They stay in the calculation, as on the
    official lists: everyone else's values do not change. A line that is not a number fails the
    load (the old state stays) rather than leave a player shown."""
    path = data_dir / HIDDEN_FILE
    if not path.exists():
        return frozenset()
    ids = set()
    for n, line in enumerate(path.read_text().splitlines(), 1):
        text = line.split("#", 1)[0].strip()
        if not text:
            continue
        if not text.isdigit():
            raise ValueError(f"{HIDDEN_FILE} line {n}: not a personId: {text!r}")
        ids.add(int(text))
    return frozenset(ids)


def hide(people: pd.DataFrame, matches: pd.DataFrame, hidden: frozenset[int]) -> tuple[pd.DataFrame, dict, np.ndarray]:
    """What is shown of the players and their results: `people` less the hidden players; per
    personId the positions in `matches` of their results shown (none of a hidden player, none
    against one); which rows of `matches` are shown."""
    ids = list(hidden)
    shown = ~(matches["personId"].isin(ids) | matches["adversaryPersonId"].isin(ids)).to_numpy(bool)
    match_rows = {pid: pos[shown[pos]] for pid, pos in matches.groupby("personId").indices.items() if pid not in hidden}
    return people[~people.index.isin(ids)], match_rows, shown


def _fold(s: pd.Series) -> pd.Series:
    """Lower case without accents, for search."""
    return s.fillna("").map(lambda x: unicodedata.normalize("NFKD", x).encode("ascii", "ignore").decode().lower())


def _read_parquet(path: Path) -> pd.DataFrame:
    """A parquet table with each column in one piece: the text columns are Arrow arrays, read in
    dozens of chunks, and selecting a few rows of a chunked column costs a pass over all of it
    (~15 ms per column of `matches`, per request)."""
    return pq.read_table(path).combine_chunks().to_pandas()


def load_state(data_dir: Path) -> State:
    history = _read_parquet(data_dir / "history.parquet")
    matches = _read_parquet(data_dir / "matches.parquet")
    players = _read_parquet(data_dir / "players.parquet")
    clubs_path = data_dir / "clubs.parquet"
    clubs = _read_parquet(clubs_path) if clubs_path.exists() else None
    today = pd.Timestamp.now().normalize()

    period = evaluate.build_period(history, matches, players, today)
    p, rows = evaluate.evaluate_detailed(period, predict=True)

    last = history.sort_values("date").drop_duplicates("personId", keep="last").set_index("personId")
    seen = matches.dropna(subset=["adversaryPersonId"]).drop_duplicates("adversaryPersonId", keep="last")
    seen = seen.set_index(seen["adversaryPersonId"].astype(int))
    people = pd.DataFrame(index=pd.Index(p["personId"], name="personId"))
    for first, lastname, src in [
        ("adversaryFirstname", "adversaryLastname", seen),
        ("firstname", "lastname", last),
        ("firstname", "lastname", players.set_index("personId")),
    ]:
        name = (src[first].fillna("") + " " + src[lastname].fillna("")).str.strip()
        name = name.where(name != "")  # a later source only overrides with a real name
        people["name"] = name.reindex(people.index).combine_first(people.get("name", pd.Series(dtype=str)))
    people["licence"] = players.set_index("personId")["licenceNumber"].reindex(people.index)
    people["gender"] = p.set_index("personId")["gender"].to_numpy()
    people["birth"] = winprob.birth_year(people["licence"])
    # the licence's age category today (A, 18&U, 45+, ...)
    people["age"] = players.set_index("personId")["ageCategoryRedundant"].reindex(people.index)
    hidden = read_hidden(data_dir)
    people, match_rows, shown = hide(people[people["name"].fillna("") != ""], matches, hidden)
    people["key"] = _fold(people["name"]) + " " + people["licence"].fillna("").str.replace(".", "", regex=False)

    lists = [d for d in evaluate.publications(history) if d <= today]
    official_date = lists[-1]
    official = highlights.list_at(history, official_date)
    today_list = p[p["on_list"]].set_index("personId")[["class", "rank", "C"]]
    number = pd.Series(p.index, index=p["personId"])
    club_list = None
    if clubs is not None:
        club_list = clubs.groupby("clubId").agg(
            name=("club", "first"), city=("city", "first"), players=("personId", "nunique")
        )
        # the canton at the club (scraped since 2026-10; older data has none)
        club_list["canton"] = clubs.groupby("clubId")["canton"].first() if "canton" in clubs else None
        # name, city and the club's number
        club_list["key"] = (
            _fold(club_list["name"].astype(object).fillna("") + " " + club_list["city"].astype(object).fillna(""))
            + " " + club_list.index.astype(str)
        )
    player_rows = rows.groupby("player").indices
    model = _winprob_model(data_dir)
    born = winprob.people(players)
    # slim tables indexed by player, built once: scanning or selecting rows of the full tables
    # (millions of rows, string columns) took seconds per request
    slim_lists = history[["personId", "date", "W", "C", "classification", "rank"]]
    list_rows = slim_lists.groupby("personId").indices
    results = winprob.results(matches)
    result_rows = results.groupby("personId").indices

    def rows_of(table: pd.DataFrame, index: dict, ids: Iterable[int]) -> pd.DataFrame:
        return table.iloc[np.concatenate([index.get(i, np.array([], int)) for i in ids] + [np.array([], int)])]

    def lists_of(ids: Iterable[int]) -> pd.DataFrame:
        return rows_of(slim_lists, list_rows, ids)

    def chance(q: pd.DataFrame, played: bool = False) -> np.ndarray | None:
        if model is None:
            return None
        ids = pd.unique(pd.concat([q["personId"], q["opp"]]))
        return model.chance(q, rows_of(results, result_rows, ids), lists_of(ids), born, played)

    def match_chance(rows: pd.Index) -> pd.Series:
        q = results.loc[results.index.intersection(rows)]
        c = chance(q, played=True)
        return pd.Series(np.nan if c is None else c, index=q.index).reindex(rows)

    def match_gain(pid: int, row: int) -> float | None:
        """The C that the result in row `row` of `matches` brings to player `pid` today."""
        if pid not in number.index:
            return None
        x = rows.iloc[player_rows.get(number[pid], np.array([], int))]
        hit = np.flatnonzero(x["match"].to_numpy() == row)
        if not len(hit):
            return None
        _, dC = match_deltas(p.at[number[pid], "w0"], x["opp_w"].to_numpy(), x["win"].to_numpy())
        return dC[hit[0]]

    return State(
        today=today,
        updated=datetime.fromtimestamp((data_dir / "matches.parquet").stat().st_mtime),
        history=history,
        matches=matches,
        match_rows=match_rows,
        lists_of=lists_of,
        period=period,
        p=p,
        rows=rows,
        player_rows=player_rows,
        number=number,
        people=people,
        clubs=clubs,
        club_list=club_list,
        list_dates=tuple(reversed(lists)),
        official_date=official_date,
        official_class=official["classification"],
        hidden=hidden,
        highlights=highlights.build(
            history,
            matches,
            today_list,
            people,
            official_date,
            lists[-2] if len(lists) > 1 else None,
            highlights.placed_players(
                history,
                matches,
                players,
                official_date,
                data_dir / f"placed_{official_date.date()}.parquet",
                max((data_dir / f"{name}.parquet").stat().st_mtime for name in ("history", "matches", "players")),
            ),
            today,
            match_gain,
            match_chance,
            shown,
        ),
        chance=chance,
        match_chance=match_chance,
    )


def _winprob_model(data_dir: Path) -> winprob.Model | None:
    """The trained win probability model, None before the first training (or if it cannot load)."""
    try:
        return winprob.Model(data_dir) if all((data_dir / f).exists() for f in winprob.MODEL_FILES) else None
    except Exception as e:  # a broken file only costs the probabilities
        print(f"win probability model not loaded: {e!r}", file=sys.stderr)
        return None


def _num(v, digits: int = 3):
    # + 0.0: no -0.0 for tiny negatives
    return None if v is None or pd.isna(v) else round(float(v), digits) + 0.0


def _int(v):
    return None if v is None or pd.isna(v) else int(v)


def _str(v):
    return None if v is None or pd.isna(v) else str(v)


def values(r: pd.Series) -> dict:
    return {"W": _num(r["W"]), "C": _num(r["C"]), "rank": _int(r["rank"]), "class": _str(r["class"])}


def first_list(date: pd.Timestamp) -> pd.Timestamp:
    """The first official list that uses a result played on `date` (its window ends the day before)."""
    return evaluate.next_list(date.normalize() + pd.Timedelta(days=1))


def match_deltas(w0: float, opp_w: np.ndarray, win: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Change of W and C due to each match: the values with all matches minus the values without
    that one, opponents valued as in the last pass (so the discarded losses are chosen again)."""

    def values(keep: np.ndarray) -> tuple[float, float]:
        W, R = ranking.single_pass(np.array([w0]), np.zeros(keep.sum(), int), opp_w[keep], win[keep])
        return W[0], W[0] + R[0]

    all_rows = np.ones(len(opp_w), bool)
    W, C = values(all_rows)
    dW, dC = np.empty(len(opp_w)), np.empty(len(opp_w))
    for j in range(len(opp_w)):
        keep = all_rows.copy()
        keep[j] = False
        Wj, Cj = values(keep)
        dW[j], dC[j] = W - Wj, C - Cj
    return dW, dC


def c_progress(w0: float, opp_w: np.ndarray, win: np.ndarray, dates: np.ndarray) -> list[tuple]:
    """(date, C, gains) after each day with results, counting only the results up to that day
    (the discarded losses chosen again each time), opponents valued as in the last pass. gains:
    (row, C with minus C without that row, None for a discarded loss) for the rows of that day,
    the day's discarded losses kept: taking a result out could otherwise bring a discarded loss
    back and make a loss look like a gain."""

    def c(keep: np.ndarray, counted: np.ndarray | None = None) -> float:
        k = np.zeros(keep.sum(), int)
        W, R = ranking.single_pass(np.array([w0]), k, opp_w[keep], win[keep], None if counted is None else counted[keep])
        return W[0] + R[0]

    out = []
    for d in np.unique(dates):
        keep = dates <= d
        counted = np.ones(len(win), bool)
        counted[keep] = win[keep] | ranking.counted_losses(np.zeros(keep.sum(), int), opp_w[keep], win[keep], 1)
        C = c(keep)
        gains = []
        for j in np.flatnonzero(dates == d):
            without = keep.copy()
            without[j] = False
            gains.append((j, C - c(without, counted) if counted[j] else None))
        out.append((d, C, gains))
    return out


def c_with(w0: float, opp_w: np.ndarray, win: np.ndarray, extra_w, extra_win) -> float:
    """C of a player after one pass of the formula with his rows (opp_w, win) plus extra results
    against opponents of W extra_w, the opponents' values fixed (see App.move_up)."""
    extra_w, extra_win = np.atleast_1d(extra_w).astype(float), np.atleast_1d(extra_win).astype(bool)
    W, R = ranking.single_pass(
        np.array([w0]), np.zeros(len(win) + len(extra_win), int), np.r_[opp_w, extra_w], np.r_[win, extra_win]
    )
    return W[0] + R[0]


# --- tournaments -----------------------------------------------------------------------------


@dataclass
class Tournaments:
    """The tables of data/tournaments/ (empty when missing). Replaced as a whole on reload: a
    request reads App.tournaments once and keeps a consistent snapshot."""

    tournaments: pd.DataFrame  # index tournamentId; + key (search text), players (all events)
    # one row per event (junk match types dropped) with its tournament's columns, players
    # (registrations, else REST applicants), hasDraw, until (last day), strong/weak (category
    # indices of the bounds, open bounds N1/R9)
    events: pd.DataFrame
    registrations: pd.DataFrame
    draws: pd.DataFrame  # ordered by event, round (first round first), slot
    reg_rows: dict  # eventId -> positions in `registrations`
    draw_rows: dict  # eventId -> positions in `draws`
    cities: pd.DataFrame  # index city: lat, lon
    ages: dict  # age category id -> {"id", "kind", + "men"/"women" (seniors) or "max" (juniors)}
    geocode: Path  # the place cache (geocode.json, shared with the scraper)
    updated: datetime | None  # last refresh (the file's time)


def _club_hit(cid: int, r: pd.Series) -> dict:
    return {"id": int(cid), "name": _str(r["name"]), "city": _str(r["city"]), "canton": _str(r["canton"]), "players": int(r["players"])}


def load_tournaments(tdir: Path) -> Tournaments:
    tables = {}
    for name, cols in TOURNAMENT_TABLES.items():
        f = tdir / f"{name}.parquet"
        df = pd.read_parquet(f) if f.exists() else pd.DataFrame()
        for c, t in cols.items():
            if c not in df:
                df[c] = pd.Series(dtype=t)
        tables[name] = df.reset_index(drop=True)
    t = tables["tournaments"].drop_duplicates("tournamentId", keep="last").set_index("tournamentId")
    t["key"] = _fold(t["name"].astype(object).fillna("") + " " + t["city"].astype(object).fillna("") + " " + t["organiser"].astype(object).fillna(""))
    regs, draws = tables["registrations"], tables["draws"]
    draws = draws.sort_values(["eventId", "round", "slot"], ascending=[True, False, True], ignore_index=True)

    e = tables["events"]
    e = e[e["matchTypeId"] != 100].drop_duplicates("eventId", keep="last")
    e = e.join(t[["name", "city", "canton", "dateBegin", "dateEnd", "drawingTime", "statusId", "surface", "lat", "lon", "key"]], on="tournamentId", how="inner", rsuffix="_t")
    e = e.reset_index(drop=True)
    n = regs.groupby("eventId").size().reindex(e["eventId"]).to_numpy()
    e["players"] = pd.Series(n, dtype=float).fillna(e["applicants"].astype(float)).fillna(0).astype(int)
    e["hasDraw"] = e["eventId"].isin(draws["eventId"])
    e["until"] = e["dateTo"].fillna(e["dateEnd"])
    last = len(evaluate.CATEGORIES) - 1
    e["strong"] = (e["upperRankingId"].astype(float) - 1).clip(0, last).fillna(0).astype(int)
    e["weak"] = (e["lowerRankingId"].astype(float) - 1).clip(0, last).fillna(last).astype(int)
    t["players"] = e.groupby("tournamentId")["players"].sum().reindex(t.index).fillna(0).astype(int)
    t["fee"] = entry_fee(t["entryFee"])

    located = t.dropna(subset=["lat", "lon"])
    cities = located.groupby(located["city"].astype(object))[["lat", "lon"]].mean()
    ages = {}
    if (tdir / "ages.json").exists():
        for k, v in json.loads((tdir / "ages.json").read_text()).items():
            ages[int(k)] = {"id": int(k), **{x: v[x] for x in ("kind", "men", "women", "max") if x in v}}
    e["open"] = e["registrationOpen"].fillna(False).astype(bool)
    f = tdir / "tournaments.parquet"
    return Tournaments(
        tournaments=t,
        events=e,
        registrations=regs,
        draws=draws,
        reg_rows=regs.groupby("eventId").indices,
        draw_rows=draws.groupby("eventId").indices,
        cities=cities,
        ages=ages,
        geocode=tdir / "geocode.json",
        updated=datetime.fromtimestamp(f.stat().st_mtime) if f.exists() else None,
    )


def haversine(lat: np.ndarray, lon: np.ndarray, lat0: float, lon0: float) -> np.ndarray:
    """Great-circle distance in km from (lat0, lon0)."""
    lat, lon, lat0, lon0 = map(np.radians, (lat, lon, lat0, lon0))
    a = np.sin((lat - lat0) / 2) ** 2 + np.cos(lat) * np.cos(lat0) * np.sin((lon - lon0) / 2) ** 2
    return 6371.0 * 2 * np.arcsin(np.sqrt(a))


def _date(v: str, name: str) -> pd.Timestamp:
    try:
        return pd.Timestamp(datetime.strptime(v, "%Y-%m-%d"))
    except ValueError:
        raise HTTPException(400, f"{name} must be a date YYYY-MM-DD") from None


def _ids(v: str, name: str) -> list[int]:
    try:
        return [int(x) for x in v.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(400, f"{name} must be comma-separated ids") from None


def _category_range(weakest: str | None, strongest: str | None, name: str) -> tuple[int, int] | None:
    """(strong, weak) category indices of a range from its weakest (min) and strongest (max)
    category; a missing end is open (R9 or N1), swapped ends are accepted. None without both."""
    if not weakest and not strongest:
        return None
    try:
        a = CATEGORY_INDEX[weakest.upper()] if weakest else len(evaluate.CATEGORIES) - 1
        b = CATEGORY_INDEX[strongest.upper()] if strongest else 0
    except KeyError:
        raise HTTPException(400, f"{name}Min and {name}Max must be categories N1 to R9") from None
    return min(a, b), max(a, b)


def _category_of(ranking_id) -> str | None:
    """Label of a ranking type id (1 N1 ... 13 R9)."""
    return evaluate.CATEGORIES[int(ranking_id) - 1] if pd.notna(ranking_id) and 1 <= ranking_id <= len(evaluate.CATEGORIES) else None


def _day(v) -> str | None:
    return None if v is None or pd.isna(v) else pd.Timestamp(v).date().isoformat()


def _bool(v) -> bool | None:
    return None if v is None or pd.isna(v) else bool(v)


def _in_range(t: Tournaments, level: pd.Series, events: pd.Series, strong: int, weak: int) -> pd.Series:
    """Per event id of `events`, the registered players whose category index (level: personId ->
    index of today's class) is within [strong, weak]."""
    regs = t.registrations[t.registrations["eventId"].isin(events)]
    lv = regs["personId"].map(level)
    hit = regs[(lv >= strong) & (lv <= weak)]
    return hit.groupby("eventId").size().reindex(events).fillna(0).astype(int)


def _played_by(draws: pd.DataFrame, pid: int) -> np.ndarray:
    """Mask of the draw rows where `pid` played (on either side)."""
    return draws[["a1", "a2", "b1", "b2"]].eq(pid).fillna(False).any(axis=1).to_numpy(bool)


def _flipped(score: str) -> str:
    """A draw score ("6-4 3-6", side a's games first) from side b's view ("4-6 6-3")."""
    return " ".join("-".join(reversed(p.split("-"))) for p in score.split())


def draw_news(t: Tournaments, pid: int, start: pd.Timestamp, today: pd.Timestamp, official: set) -> tuple[list[dict], list[dict]]:
    """Player `pid`'s singles in the draws: his results from `start` that are not among his
    official ones (`official`: their (tournamentId, opponent) pairs), the latest first; and his
    matches still to play against a known (licensed) opponent in events not over (and not dated
    before today: the draw not updated yet), the earliest first (an unknown date last). Each: date (the event's last day, at most today, for a result
    without one; None for a match to play without one), tournamentId, tournament (name),
    round (None in pools), opponent (personId, None without licence), name (the draw's); a
    result also: win, score (his view), walkover."""
    d = t.draws[_played_by(t.draws, pid) & t.draws["a2"].isna().to_numpy(bool) & t.draws["b2"].isna().to_numpy(bool)]
    ev = t.events.drop_duplicates("eventId").set_index("eventId")
    results, upcoming = [], []
    for _, y in d[d["eventId"].isin(ev.index)].iterrows():
        e = ev.loc[y["eventId"]]
        side = "a" if _int(y["a1"]) == pid else "b"
        other = "b" if side == "a" else "a"
        tid, oid, winner, score = int(e["tournamentId"]), _int(y[f"{other}1"]), _int(y["winner"]), _str(y["score"])
        item = {
            "tournamentId": tid, "tournament": _str(t.tournaments.at[tid, "name"]) if tid in t.tournaments.index else None,
            "round": int(y["round"]) or None, "opponent": oid, "name": _str(y[f"{other}Name"]),
        }
        if winner is not None:
            date = y["date"] if pd.notna(y["date"]) else e["until"]
            if pd.notna(date) and min(date, today) >= start and (tid, oid) not in official:
                results.append({
                    **item, "date": min(date, today), "win": winner == (1 if side == "a" else 2),
                    "score": _flipped(score) if side == "b" and score else score, "walkover": bool(_bool(y["walkover"])),
                })
        elif score is None and oid is not None and pd.notna(e["until"]) and e["until"] >= today and not y["date"] < today:
            upcoming.append({**item, "date": y["date"] if pd.notna(y["date"]) else None})
    results.sort(key=lambda x: x["date"], reverse=True)
    upcoming.sort(key=lambda x: (x["date"] is None, x["date"] or today, -(x["round"] or 0)))
    return results, upcoming


def _official_pairs(m: pd.DataFrame) -> set:
    """The (tournamentId, opponent) pairs of result rows of numbered tournaments (their name
    starts with the tournament's id)."""
    tid = m["tournamentName"].astype("string").str.extract(r"^(\d+) ", expand=False)
    return {(int(a), int(b)) for a, b in zip(tid, m["adversaryPersonId"]) if pd.notna(a) and pd.notna(b)}


def _age_order(age: str) -> tuple[int, int]:
    """Licence age categories in order: juniors (10&U to 18&U), A, then seniors (35+ to 70+)."""
    n = int(re.sub(r"\D", "", age) or 0)
    return (0, n) if age.endswith("&U") else (1, 0) if age == "A" else (2, n)


def entry_fee(text: pd.Series) -> pd.Series:
    """The first amount of the entry fee texts (e.g. 70 of "CHF 70.- / members 60.-"); NaN without
    one or for 0 (a fee not given)."""
    fee = text.astype(object).fillna("").astype(str).str.extract(r"(\d+(?:[.,]\d+)?)", expand=False)
    fee = pd.to_numeric(fee.str.replace(",", ".", regex=False), errors="coerce")
    return fee.where(fee > 0)


def _tournament_summary(tid: int, r: pd.Series) -> dict:
    return {
        "id": int(tid),
        "name": _str(r["name"]),
        "city": _str(r["city"]),
        "canton": _str(r["canton"]),
        "dateBegin": _day(r["dateBegin"]),
        "dateEnd": _day(r["dateEnd"]),
        "status": _int(r["statusId"]),
        "surface": _str(r["surface"]),
    }


def _event_summary(t: Tournaments, e: pd.Series, in_range=None) -> dict:
    return {
        "id": int(e["eventId"]),
        "matchType": _int(e["matchTypeId"]),
        "age": _int(e["ageCategoryId"]),
        "ageInfo": t.ages.get(int(e["ageCategoryId"])),
        "lower": _category_of(e["lowerRankingId"]),
        "upper": _category_of(e["upperRankingId"]),
        "competition": _str(e["competition"]),
        "players": int(e["players"]),
        "inRange": _int(in_range),
        "registrationOpen": _bool(e["registrationOpen"]),
        "hasDraw": bool(e["hasDraw"]),
    }


class App:
    def __init__(self, data_dir: Path, scrape_time: str | None, tournament_hours: float | None = None):
        self.data_dir = data_dir
        self.scrape_time = scrape_time
        self.tournament_hours = tournament_hours
        self.state: State | None = None
        self.scrape = {"running": False, "last_run": None, "last_error": None, "next_run": None}
        self.tournament_scrape = {"running": False, "last_run": None, "last_error": None, "next_run": None}
        # the ranking scrape (and training) and the tournament scrape never run at the same time
        self.scrape_lock = threading.Lock()
        # one load at a time: each holds a second copy of the tables (the nightly one and the
        # one of a change of HIDDEN_FILE)
        self.reload_lock = threading.Lock()
        self.tournaments = load_tournaments(data_dir / TOURNAMENT_DIR)
        self.feedback_limit = RateLimit(FEEDBACK_PER_HOUR)
        self.feedback_lock = threading.Lock()
        self.perf_limit = RateLimit(PERF_PER_HOUR)
        self.perf = PerfLog(data_dir / "perf.sqlite")
        # user accounts: only with ACCOUNTS_URL (see accounts.py)
        self.accounts = accounts.Accounts(data_dir / "accounts.sqlite") if os.environ.get("ACCOUNTS_URL") else None
        self.login_mail_limit = RateLimit(LOGIN_MAILS_PER_HOUR)
        self.login_address_limit = RateLimit(LOGIN_MAILS_PER_ADDRESS_HOUR)
        self.login_check_limit = RateLimit(LOGIN_CHECKS_PER_HOUR)
        self.login_address_check_limit = RateLimit(LOGIN_CHECKS_PER_ADDRESS_HOUR)
        # see _what_if(): the state the answers belong to, the answers (least recently used first)
        self.what_if_lock = threading.Lock()
        self.what_if_state: State | None = None
        self.what_if: OrderedDict[tuple, dict] = OrderedDict()

    # --- lifecycle ---------------------------------------------------------------------------

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()
        threading.Thread(target=self._watch_hidden, daemon=True).start()

    def _hidden_mtime(self) -> float | None:
        path = self.data_dir / HIDDEN_FILE
        return path.stat().st_mtime if path.exists() else None

    def _watch_hidden(self) -> None:
        """Reload when HIDDEN_FILE changes (a player hidden or shown again), without waiting for
        the nightly update; the old state answers meanwhile."""
        seen = self._hidden_mtime()
        while True:
            time.sleep(HIDDEN_CHECK_SECONDS)
            now = self._hidden_mtime()
            if now != seen and self.state is not None:
                seen = now
                self._reload()

    def _run(self) -> None:
        if (self.data_dir / "history.parquet").exists():
            self._reload()
            # no model yet (first start): train it, then load it
            with self.scrape_lock:
                trained = self._train_if_stale()
            if trained:
                self._reload()
        else:
            self._scrape()
        # after the first ranking scrape: the tournament scrape needs players.parquet for the licences
        threading.Thread(target=self._run_tournaments, daemon=True).start()
        if not self.scrape_time:
            return
        while True:
            hour, minute = map(int, self.scrape_time.split(":"))
            now = datetime.now()
            run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if run <= now:
                run += timedelta(days=1)
            self.scrape["next_run"] = run.isoformat(timespec="seconds")
            time.sleep((run - now).total_seconds())
            self._scrape(recent_days=RECENT_DAYS)

    def _scrape(self, recent_days: int | None = None) -> None:
        with self.scrape_lock:
            self.scrape.update(running=True, last_error=None)
            args = ["scrape"] + ([] if recent_days is None else ["--recent-days", str(recent_days)])
            if self._command(args, "scrape.log"):
                self._train_if_stale()
            self.scrape.update(running=False, last_run=datetime.now().isoformat(timespec="seconds"))
        # also when the scrape failed: today's list moves with the date
        if (self.data_dir / "history.parquet").exists():
            self._reload()

    def _train_if_stale(self) -> bool:
        """Train the win probability model when a new official list is out or there is none (its
        own process: its memory is freed); True if it was trained."""
        return winprob.stale(self.data_dir) and self._command(["train-winprob"], "winprob.log")

    def _run_tournaments(self) -> None:
        """Scrape the tournaments on first start (no data yet), then every tournament_hours."""
        if not (self.data_dir / TOURNAMENT_DIR / "tournaments.parquet").exists():
            self._scrape_tournaments()
        if not self.tournament_hours:
            return
        while True:
            run = datetime.now() + timedelta(hours=self.tournament_hours)
            self.tournament_scrape["next_run"] = run.isoformat(timespec="seconds")
            time.sleep(self.tournament_hours * 3600)
            self._scrape_tournaments()

    def _scrape_tournaments(self) -> None:
        with self.scrape_lock:
            self.tournament_scrape.update(running=True, last_error=None)
            self._command(["scrape-tournaments"], "tournaments.log", self.tournament_scrape)
            self.tournament_scrape.update(running=False, last_run=datetime.now().isoformat(timespec="seconds"))
        self._reload_tournaments()

    def _command(self, args: list[str], log_name: str, status: dict | None = None) -> bool:
        """Run a CLI command on the data, output to data/log_name; False (and last_error of
        `status`, by default the ranking scrape's) on failure."""
        status = self.scrape if status is None else status
        cmd = [sys.executable, "-m", "swisstennis_ranking", "--data", str(self.data_dir), *args]
        log = self.data_dir / log_name
        try:
            with log.open("w") as out:
                done = subprocess.run(cmd, stdout=out, stderr=subprocess.STDOUT)
            if done.returncode:
                status["last_error"] = log.read_text(errors="replace")[-2000:]
            return done.returncode == 0
        except Exception as e:  # keep the scheduler alive
            status["last_error"] = repr(e)
            return False

    def _reload(self) -> None:
        with self.reload_lock:
            try:
                self.state = load_state(self.data_dir)
            except Exception as e:
                self.scrape["last_error"] = f"loading data failed: {e!r}"

    def _reload_tournaments(self) -> None:
        """Reload only the tournament tables (a new object: requests in flight keep the old one)."""
        try:
            self.tournaments = load_tournaments(self.data_dir / TOURNAMENT_DIR)
        except Exception as e:
            self.tournament_scrape["last_error"] = f"loading tournaments failed: {e!r}"

    def s(self) -> State:
        if self.state is None:
            raise HTTPException(503, "loading")
        return self.state

    # --- queries -----------------------------------------------------------------------------

    def feedback(self, f: Feedback, ip: str) -> None:
        """Append a visitor's message to data/feedback.jsonl (bots are dropped silently)."""
        if f.website:
            return
        self.feedback_limit.hit(ip)
        with self.feedback_lock:
            entry = {"time": datetime.now().isoformat(timespec="seconds"), **f.model_dump(exclude={"website"})}
            with open(self.data_dir / "feedback.jsonl", "a", encoding="utf-8") as out:
                out.write(json.dumps(entry, ensure_ascii=False) + "\n")
        key, sender, to = (os.environ.get(k) for k in ("RESEND_API_KEY", "MAIL_FROM", "FEEDBACK_MAIL_TO"))
        if key and sender and to:  # told by email, without making the visitor wait
            threading.Thread(target=self._mail_feedback, args=(key, sender, to, entry), daemon=True).start()

    def _mail_feedback(self, key: str, sender: str, to: str, entry: dict) -> None:
        """The feedback by email (Resend: RESEND_API_KEY, MAIL_FROM, to FEEDBACK_MAIL_TO; replies
        go to the visitor's address); a failure is only printed: the message is already in
        feedback.jsonl."""
        rows = "".join(
            f"<tr><th align='left'>{label}</th><td>{html.escape(str(entry[k]))}</td></tr>"
            for k, label in (("name", "Name"), ("email", "Email"), ("page", "Page"), ("time", "Time"))
            if entry.get(k)
        )
        body = f"<p style='white-space:pre-wrap'>{html.escape(entry['message'])}</p><table>{rows}</table>"
        first = " ".join(entry["message"].split())[:60]
        try:
            text = "\n".join([entry["message"], ""] + [f"{k}: {entry[k]}" for k in ("name", "email", "page", "time") if entry.get(k)])
            accounts.resend(key, sender, to, f"Tennis Radar feedback: {first}", body, text, entry.get("email"))
        except Exception as e:  # noqa: BLE001
            print(f"feedback email not sent: {e!r}", file=sys.stderr, flush=True)

    def meta(self) -> dict:
        s = self.s()
        return {
            "today": s.today.date().isoformat(),
            "official_date": s.official_date.date().isoformat(),
            "next_official": evaluate.next_list(s.today).date().isoformat(),
            "window_start": s.period.start.date().isoformat(),
            "data_updated": s.updated.isoformat(timespec="seconds"),
            "scrape": self.scrape,
            "tournaments": {
                "updated": None if self.tournaments.updated is None else self.tournaments.updated.isoformat(timespec="seconds"),
                "running": self.tournament_scrape["running"],
                "lastError": self.tournament_scrape["last_error"],
            },
        }

    def _player(self, s: State, pid: int) -> pd.Series:
        if pid not in s.number.index or pid not in s.people.index:
            raise HTTPException(404, f"unknown player {pid}")
        return s.p.loc[s.number[pid]]

    def search(self, q: str, limit: int, gender: str | None = None) -> list[dict]:
        s = self.s()
        words = _fold(pd.Series([q.replace(".", "")])).iloc[0].split()
        if not words:
            return []
        key = s.people["key"]
        hit = np.ones(len(key), bool) if gender is None else (s.people["gender"] == gender).to_numpy(copy=True)
        for w in words:
            hit &= key.str.contains(w, regex=False).to_numpy()
        found = s.people[hit]
        # words matching the start of a name part first, then players on today's list, strongest first
        starts = sum(found["key"].str.contains(r"(?:^| )" + re.escape(w)).astype(int) for w in words)
        today = s.p.loc[s.number[found.index]].set_index("personId")
        found = found.assign(starts=starts, on_list=today["on_list"], C=today["C"]).sort_values(
            ["starts", "on_list", "C"], ascending=False
        )[:limit]
        official = s.official_class
        return [
            {
                "id": int(pid),
                "name": r["name"],
                "licence": _str(r["licence"]),
                "gender": _str(r["gender"]),
                "class_official": _str(official.get(pid)),
                "class_today": _str(today.loc[pid, "class"]) if r["on_list"] else None,
            }
            for pid, r in found.iterrows()
        ]

    def player(self, pid: int) -> dict:
        s = self.s()
        r = self._player(s, pid)
        person = s.people.loc[pid]
        own = s.lists_of([pid]).assign(day=lambda h: h["date"].dt.normalize())
        on_list = own[own["day"] == s.official_date]
        off = None if on_list.empty else on_list.iloc[-1]
        hist = own.sort_values("date").drop_duplicates("day", keep="last")
        # the list in force, else the latest list the player was on
        last = off if off is not None else None if hist.empty else hist.iloc[-1]
        note = "classified" if r["classified"] else "assigned" if r["foreign"] and r["W5_prev"] >= evaluate.ASSIGNED_MIN_W5 else None
        clubs = pd.DataFrame(columns=["clubId", "club"]) if s.clubs is None else s.clubs[s.clubs["personId"].eq(pid).to_numpy(bool)]
        return {
            "id": pid,
            "name": person["name"],
            "licence": _str(person["licence"]),
            "gender": _str(person["gender"]),
            "clubs": [{"id": int(c["clubId"]), "name": _str(c["club"])} for _, c in clubs.drop_duplicates("clubId").iterrows()],
            "official": None
            if last is None
            else {
                "date": (s.official_date if off is not None else last["day"]).date().isoformat(),
                "current": off is not None,
                "class": _str(last["classification"]),
                "rank": _int(last["rank"]),
                "W": _num(last["W"]),
                "C": _num(last["C"]),
            },
            "today": None
            if not r["on_list"]
            else {
                "date": s.today.date().isoformat(),
                **values(r),
                "R": _num(r["R"]),
                "w0": _num(r["w0"]),
                "n_matches": int(r["n_matches"]),
                "note": note,
                "free": self._free_values(s, r) if note == "assigned" else None,
            },
            "history": [
                {
                    "date": h["day"].date().isoformat(),
                    "class": _str(h["classification"]),
                    "rank": _int(h["rank"]),
                    "W": _num(h["W"]),
                    "C": _num(h["C"]),
                }
                for _, h in hist.iterrows()
            ],
        }

    def _free_values(self, s: State, r: pd.Series) -> dict:
        """Values of a player with an assigned value (foreigner, Art. 9.2) as if computed from
        the matches, for information: one pass against the opponents' values of today's list;
        rank and category of that C among the ranked players of the same gender."""
        rows = s.rows.iloc[s.player_rows.get(r.name, np.array([], int))]
        W, R = ranking.single_pass(np.array([r["w0"]]), np.zeros(len(rows), int), rows["opp_w"].to_numpy(), rows["win"].to_numpy())
        C = W[0] + R[0]
        others = s.p[evaluate.ranked(s.p) & (s.p["gender"] == r["gender"]) & (s.p["personId"] != r["personId"])]
        others = others.sort_values("C", ascending=False)
        rank = int((others["C"] > C).sum()) + 1
        cls = others["class"].iloc[min(rank, len(others)) - 1] if len(others) else None
        return {"W": _num(W[0]), "R": _num(R[0]), "C": _num(C), "rank": rank, "class": _str(cls)}

    def _seasons(self, s: State, m: pd.DataFrame) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
        """Today's window, then the year windows before it back to the first of the matches `m`
        (each the window of an official list); the later ones first."""
        out = [(s.period.start, s.period.end)]
        first = m["date"].min()
        while not pd.isna(first) and out[-1][0] > first:
            start = out[-1][0]
            out.append((start - pd.DateOffset(years=1), start))
        return out

    def player_matches(self, pid: int, season: int = 0) -> dict:
        """The player's matches in a season: 0 is today's window, with what each match counts;
        1, 2... the year windows before it. Both players' category and rank at each match."""
        s = self.s()
        r = self._player(s, pid)
        i = s.number[pid]
        pos = s.match_rows.get(pid, np.array([], int))
        m = stats.describe(evaluate.dedupe(s.matches.iloc[pos]))
        seasons = self._seasons(s, m)
        if not 0 <= season < len(seasons):
            raise HTTPException(404, f"no season {season}")
        start, end = seasons[season]
        m = m[(m["date"] >= start) & (m["date"] < end)]
        # with_categories() renumbers the rows: keep the row of each result in `matches`
        m = self._with_categories(s, m.assign(row=m.index), pid).set_index("row")
        m = m.sort_values("date", ascending=False, kind="stable")

        current = season == 0
        rows = s.rows.iloc[s.player_rows.get(i, np.array([], int))]
        dW, dC = match_deltas(r["w0"], rows["opp_w"].to_numpy(), rows["win"].to_numpy())
        calc = rows.assign(dW=dW, dC=dC).set_index("match")
        next_official = evaluate.next_list(s.today)
        chance = s.match_chance(m.index)

        out = []
        for idx, x in m.iterrows():
            opponent, own = stats.at_the_time(x)
            opp_id = opponent["id"]
            opp = s.p.loc[s.number[opp_id]] if opp_id in s.number.index else None
            c = calc.loc[idx] if current and idx in calc.index else None
            if not current:
                reason = "past"
            elif c is not None:
                reason = None if c["counted"] else "discarded_loss"
            else:
                reason = "walkover" if x["how"] == "walkover" else "no_value"
            last = first_list(x["date"]) + pd.DateOffset(months=6)
            out.append(
                {
                    "id": int(idx),
                    "date": x["date"].date().isoformat(),
                    "tournament": stats.tournament_name(x["tournamentName"]),
                    "type": x["type"],
                    "opponent": {
                        **opponent,
                        "class_today": None if opp is None or not opp["on_list"] else _str(opp["class"]),
                        "class_official": _str(s.official_class.get(opp_id)),
                        "value": None if c is None else _num(c["opp_w"]),
                    },
                    "own": own,
                    "score": x["score"],
                    "result": x["result"],
                    "how": x["how"],
                    "chance": _num(chance[idx]),
                    "counted": reason is None,
                    "reason": reason,
                    "delta_W": None if reason else _num(c["dW"]),
                    "delta_C": None if reason else _num(c["dC"]),
                    "last_list": last.date().isoformat() if current else None,
                    "drops_after_next_official": bool(current and last <= next_official),
                }
            )
        return {
            "season": season,
            "seasons": [{"start": a.date().isoformat(), "end": b.date().isoformat()} for a, b in seasons],
            "window": {
                "start": start.date().isoformat(),
                "end": end.date().isoformat(),
                "next_official": next_official.date().isoformat(),
            },
            "matches": out,
            "progress": self._progress(s, r, rows, start) if current else None,
        }

    def _progress(self, s: State, r: pd.Series, rows: pd.DataFrame, start: pd.Timestamp) -> dict:
        """The player's C through today's window (from his start value), and the lowest C of each
        category (bar the last) among today's ranked players of his gender."""
        match = rows["match"].to_numpy()
        dates = s.matches.loc[match, "date"].dt.normalize().to_numpy()
        steps = c_progress(r["w0"], rows["opp_w"].to_numpy(), rows["win"].to_numpy(), dates)
        # the formula's values (a foreigner's fixed value aside), held until today
        points = [(start, r["w0"], []), *steps]
        points.append((s.today, points[-1][1], []))
        g = s.p[evaluate.ranked(s.p) & (s.p["gender"] == r["gender"])]
        lowest = g.groupby("class")["C"].min()
        # the rank a value gets on today's list: 1 + the other ranked players above it
        others = np.sort(g.loc[g.index != r.name, "C"].to_numpy())
        return {
            "points": [
                {
                    "date": pd.Timestamp(d).date().isoformat(),
                    "C": _num(c),
                    "rank": None if pd.isna(c) else int(len(others) - np.searchsorted(others, round(c, 3), side="right") + 1),
                    "matches": [{"id": int(match[j]), "delta_C": _num(dc)} for j, dc in gains],
                }
                for d, c, gains in points
            ],
            "thresholds": [
                {"class": c, "C": _num(lowest[c])} for c in evaluate.CATEGORIES[:-1] if c in lowest.index
            ],
        }

    def _what_if(self, key: tuple, compute: Callable[[State], dict]) -> dict:
        """compute(state), or its answer kept from the same question on the same loaded data (the
        last WHAT_IF_CACHE questions; a data reload starts afresh). Errors are not kept."""
        s = self.s()
        with self.what_if_lock:
            if self.what_if_state is not s:
                self.what_if_state, self.what_if = s, OrderedDict()
            if (hit := self.what_if.get(key)) is not None:
                self.what_if.move_to_end(key)
                return hit
        out = compute(s)
        with self.what_if_lock:
            if self.what_if_state is s:
                self.what_if[key] = out
                if len(self.what_if) > WHAT_IF_CACHE:
                    self.what_if.popitem(last=False)
        return out

    def simulate(self, pid: int, oid: int) -> dict:
        return self._what_if(("simulate", pid, oid), lambda s: self._simulate(s, pid, oid))

    def _simulate(self, s: State, pid: int, oid: int) -> dict:
        before_a, before_b = self._player(s, pid), self._player(s, oid)
        if pid == oid:
            raise HTTPException(400, "a player cannot play himself")
        a, b = s.number[pid], s.number[oid]
        out = {"player": {"before": values(before_a)}, "opponent": {"before": values(before_b)}}
        q = pd.DataFrame({"personId": [pid], "opp": [oid], "date": [s.today], "type": [winprob.TOURNAMENT]})
        c = s.chance(q)
        out["chance"] = None if c is None else _num(c[0])
        for outcome, win in (("win", True), ("loss", False)):
            extra = pd.DataFrame(
                {"player": [a, b], "opp": [b, a], "opp_fixed": [np.nan] * 2, "win": [win, not win], "match": [-1, -1]}
            )
            players = s.period.players.copy()
            players.loc[[a, b], "n_matches"] += 1
            period = replace(s.period, players=players, matches=pd.concat([s.period.matches, extra], ignore_index=True))
            p = evaluate.evaluate(period, predict=True)
            out["player"][outcome] = values(p.loc[a])
            out["opponent"][outcome] = values(p.loc[b])
        return out

    def _strengths(self, s: State, gender: str) -> dict[str, dict[int, float]]:
        """Per category, the W of a weak, a middle and a strong player (MOVE_UP_PERCENTILES of W
        among its ranked players of `gender`)."""
        g = s.p[evaluate.ranked(s.p) & (s.p["gender"] == gender)]
        out = {}
        for cls in evaluate.CATEGORIES:
            w = g.loc[g["class"] == cls, "W"]
            if not w.empty:
                out[cls] = {q: float(w.quantile(q / 100)) for q in MOVE_UP_PERCENTILES}
        return out

    def predict(self, pid: int, results: str = "", remove: str = "", add: str = "") -> dict:
        return self._what_if(("predict", pid, results, remove, add), lambda s: self._predict(s, pid, results, remove, add))

    def _predict(self, s: State, pid: int, results: str = "", remove: str = "", add: str = "") -> dict:
        """The player's values after a what-if, all in one full calculation (as simulate()):
        - `results`: hypothetical results, a comma-separated list of outcome:count:category:percentile
          (e.g. win:3:R2:75), each against an opponent of that category at that percentile of W
          (see _strengths);
        - `remove`: played matches of today's window left out, comma-separated ids (the row of the
          result in `matches`, the ids of player_matches()); the opponent's side goes too;
        - `add`: matches against given players of the same gender, outcome:personId (win:123),
          counted for both players."""
        r = self._player(s, pid)
        a = s.number[pid]
        m = s.period.matches
        wins, opp_w = [], []
        if results:
            strengths = self._strengths(s, r["gender"])
        for item in filter(None, results.split(",")):
            try:
                outcome, count, cls, q = item.split(":")
                count, q = int(count), int(q)
                value = strengths[cls][q]
            except (ValueError, KeyError):
                raise HTTPException(400, f"bad result {item!r}: outcome:count:category:percentile") from None
            if outcome not in ("win", "loss") or not 1 <= count <= PREDICT_MAX_PER_ROW:
                raise HTTPException(400, f"bad result {item!r}")
            wins += [outcome == "win"] * count
            opp_w += [value] * count

        own = m.index[m["player"].to_numpy() == a]
        by_match = pd.Series(own, index=m.loc[own, "match"].to_numpy())
        drop: set[int] = set()
        ids = list(filter(None, remove.split(",")))
        if len(ids) > PREDICT_MAX_REMOVE:
            raise HTTPException(400, f"at most {PREDICT_MAX_REMOVE} matches removed")
        for item in ids:
            try:
                row = int(by_match.loc[int(item)])
            except (ValueError, KeyError):
                raise HTTPException(400, f"not a match of the player's window: {item!r}") from None
            drop.add(row)
            if (b := m.at[row, "opp"]) >= 0:  # the same result on the opponent's side, same day
                date = s.matches.at[m.at[row, "match"], "date"]
                mirror = m.index[(m["player"] == b) & (m["opp"] == a) & (m["win"] != m.at[row, "win"])]
                mirror = [x for x in mirror if x not in drop and s.matches.at[m.at[x, "match"], "date"] == date]
                drop.update(mirror[:1])

        extra = [pd.DataFrame({"player": a, "opp": -1, "opp_fixed": opp_w, "win": wins, "match": -1}, index=range(len(wins)))]
        added = list(filter(None, add.split(",")))
        if len(added) > PREDICT_MAX_ADD:
            raise HTTPException(400, f"at most {PREDICT_MAX_ADD} matches added")
        for item in added:
            try:
                outcome, oid = item.split(":")
                oid = int(oid)
            except ValueError:
                raise HTTPException(400, f"bad match {item!r}: outcome:personId") from None
            if outcome not in ("win", "loss"):
                raise HTTPException(400, f"bad match {item!r}")
            if oid == pid or oid not in s.number.index or oid not in s.people.index:
                raise HTTPException(400, f"unknown opponent {oid}")
            b = s.number[oid]
            if s.p.at[b, "gender"] != r["gender"]:
                raise HTTPException(400, f"opponent {oid} is not of the player's gender")
            win = outcome == "win"
            extra.append(pd.DataFrame({"player": [a, b], "opp": [b, a], "opp_fixed": [np.nan] * 2, "win": [win, not win], "match": [-1, -1]}))
        if len(wins) + len(added) > PREDICT_MAX_RESULTS:
            raise HTTPException(400, f"at most {PREDICT_MAX_RESULTS} results")
        if not wins and not added and not drop:
            raise HTTPException(400, "nothing to predict: give results, remove or add")

        matches = pd.concat([m.drop(index=list(drop)), *(x for x in extra if len(x))], ignore_index=True)
        players = s.period.players.copy()
        players["n_matches"] = np.bincount(matches["player"], minlength=len(players))
        p = evaluate.evaluate(replace(s.period, players=players, matches=matches), predict=True)
        return {"before": values(r), "after": values(p.loc[a]), "removed": len(ids), "added": len(wins) + len(added)}

    def move_up(self, pid: int) -> dict | None:
        """What the player needs to reach the next category: the wins (up to MOVE_UP_MAX_WINS)
        against a weak, a middle and a strong opponent of each category (the 25th, 50th and 75th
        percentile of W among its ranked players of the player's gender). An estimate: one pass
        of the formula with today's opponent values, the others' values unchanged. None when the
        player has no category to reach."""
        s = self.s()
        r = self._player(s, pid)
        if not r["on_list"] or r["class"] not in evaluate.CATEGORIES[1:]:
            return None
        g = s.p[evaluate.ranked(s.p) & (s.p["gender"] == r["gender"])]
        target = evaluate.CATEGORIES[evaluate.CATEGORIES.index(r["class"]) - 1]
        need = g.loc[g["class"] == target, "C"].min()
        if pd.isna(need):
            return None
        opp_w, win = self._own_rows(s, r)
        extra = np.arange(MOVE_UP_MAX_WINS + 1)

        def gain(value: float) -> np.ndarray:
            """C gained with 0, 1, 2... more wins against an opponent of W `value`."""
            C = [c_with(r["w0"], opp_w, win, np.full(k, value), np.ones(k, bool)) for k in extra]
            return np.array(C) - C[0]

        levels = []
        for cls, values_ in self._strengths(s, r["gender"]).items():
            opponents = []
            for q, value in values_.items():
                enough = np.flatnonzero(r["C"] + gain(value) >= need)
                opponents.append({"percentile": q, "W": _num(value), "wins": int(enough[0]) if len(enough) else None})
            levels.append({"class": cls, "opponents": opponents})
        return {"class": _str(r["class"]), "target": target, "C": _num(r["C"]), "need": _num(need), "max_wins": MOVE_UP_MAX_WINS, "levels": levels}

    def _with_categories(self, s: State, m: pd.DataFrame, pid: int) -> pd.DataFrame:
        """stats.with_categories() from the lists of the player and his opponents only."""
        ids = [pid, *m["adversaryPersonId"].dropna().astype(int).unique().tolist()]
        return stats.with_categories(m, s.lists_of(ids), pid)

    def _own_rows(self, s: State, r: pd.Series) -> tuple[np.ndarray, np.ndarray]:
        """The opponents' W and the outcomes of the player's (row r of s.p) results today."""
        rows = s.rows.iloc[s.player_rows.get(r.name, np.array([], int))]
        return rows["opp_w"].to_numpy(), rows["win"].to_numpy()

    def _stats_matches(self, pid: int, range_: str) -> tuple[pd.DataFrame, list[int]]:
        """The player's matches in `range_` (window, all or a year), describe()d and
        with_categories()d, and the years with matches."""
        s = self.s()
        self._player(s, pid)
        m = s.matches.iloc[s.match_rows.get(pid, np.array([], int))]
        m = stats.describe(evaluate.dedupe(m))
        years = sorted(m["date"].dt.year.unique().tolist(), reverse=True)
        if range_ == "window":
            m = m[(m["date"] >= s.period.start) & (m["date"] < s.period.end)]
        elif range_ != "all":
            if not range_.isdigit():
                raise HTTPException(400, "range must be window, all or a year")
            m = m[m["date"].dt.year == int(range_)]
        return self._with_categories(s, m, pid), years

    def player_stats(self, pid: int, range_: str) -> dict:
        m, years = self._stats_matches(pid, range_)
        out = stats.player_stats(m)
        # each opponent's category on today's list
        today = self.s().p.loc[lambda p: p["on_list"]].set_index("personId")["class"]
        for o in out["opponents"]:
            o["class"] = _str(today.get(o["id"]))
        return {"range": range_, "years": years, **out}

    def stat_matches(self, pid: int, range_: str, key: str, value: str | None) -> list[dict]:
        m, _ = self._stats_matches(pid, range_)
        try:
            return stats.match_list(stats.matches_of(m, key, value))
        except KeyError:
            raise HTTPException(400, f"unknown statistic {key} {value or ''}".strip()) from None

    def board_matches(self, key: str, pid: int, period: str = "year") -> list[dict]:
        """The matches behind a player's row on a leaderboard of the last year or of all time."""
        s = self.s()
        # a leaderboard player may have no matches in today's period: known is enough
        if pid not in s.people.index:
            raise HTTPException(404, f"unknown player {pid}")
        if key not in ("streak", "longest_super_tiebreak", "biggest_upset") and key not in highlights.RATIOS:
            raise HTTPException(404, f"unknown leaderboard {key}")
        if period not in ("year", "all"):
            raise HTTPException(400, "period must be year or all")
        start = highlights.EVER if period == "all" else highlights.since(s.today)
        m = s.matches.iloc[s.match_rows.get(pid, np.array([], int))]
        if key == "biggest_upset":
            m = m.loc[highlights.upsets(m, s.history, start, s.today)["row"].head(1)]
        else:
            m = highlights.board_matches(m, s.today, key, start)
        m = stats.describe(m)
        return stats.match_list(self._with_categories(s, m, pid))

    def highlights(self, age: str = "") -> dict:
        h = self.s().highlights
        if age not in h:
            raise HTTPException(400, f"age must be one of {', '.join(highlights.AGES)}")
        return h[age]

    # --- rankings ------------------------------------------------------------------------------

    @staticmethod
    def _placed(d: pd.DataFrame, by: str | None = None) -> pd.DataFrame:
        """`d` (class, rank, C) in the order of a list: by category, then rank, then C; with each
        row's place (per `by` group)."""
        d = d.assign(level=d["class"].map(CATEGORY_INDEX))
        d = d.sort_values(([by] if by else []) + ["level", "rank", "C"], ascending=([True] if by else []) + [True, True, False],
                          na_position="last", kind="stable")
        return d.assign(place=(d.groupby(by).cumcount() if by else pd.Series(range(len(d)), index=d.index)) + 1)

    @staticmethod
    def _list(s: State, day: pd.Timestamp | None) -> pd.DataFrame:
        """The published list of `day` (None: today's calculated one), index personId: class,
        rank, C; the shown players with a category only."""
        if day is None:
            d = s.p.loc[s.p["on_list"].to_numpy(bool), ["personId", "class", "rank", "C"]]
        else:
            h = s.history
            d = h.loc[(h["date"] == day).to_numpy(bool), ["personId", "classification", "rank", "C"]].rename(columns={"classification": "class"})
        d = d.drop_duplicates("personId", keep="last").set_index("personId")
        return d[d.index.isin(s.people.index) & d["class"].isin(evaluate.CATEGORIES).to_numpy(bool)]

    def rankings(
        self, gender: str, list_: str = "today", birth: int | None = None, age: str | None = None,
        canton: str | None = None, club: int | None = None, offset: int = 0, limit: int = 50, cls: str | None = None,
    ) -> dict:
        """A list (today's calculated one or a published one) of one gender, filtered by birth
        year, licence age category, canton, club (today's: also on an older list) and category
        on that list, each player's place among those kept; and the choices of each filter."""
        s = self.s()
        if gender not in ("M", "F"):
            raise HTTPException(400, "gender must be M or F")
        if cls is not None and cls not in CATEGORY_INDEX:
            raise HTTPException(400, f"class must be one of {', '.join(evaluate.CATEGORIES)}")
        days = {d.date().isoformat(): d for d in s.list_dates}
        if list_ != "today" and list_ not in days:
            raise HTTPException(400, f"list must be today or one of {', '.join(days)}")
        clubs = s.clubs if s.clubs is not None else pd.DataFrame(columns=["personId", "clubId", "club", "canton"])

        def placed(day: pd.Timestamp | None) -> pd.DataFrame:
            d = self._list(s, day)
            people = s.people.reindex(d.index)
            keep = (people["gender"] == gender).to_numpy(bool).copy()
            if birth is not None:
                keep &= (people["birth"] == birth).to_numpy(bool)
            if age:
                keep &= (people["age"] == age).to_numpy(bool)
            if cls:
                keep &= (d["class"] == cls).to_numpy(bool)
            if canton:
                keep &= d.index.isin(clubs.loc[clubs["canton"].eq(canton).to_numpy(bool), "personId"])
            if club is not None:
                keep &= d.index.isin(clubs.loc[clubs["clubId"].eq(club).to_numpy(bool), "personId"])
            return self._placed(d[keep])

        # the list before: today's follows the latest published one
        order = list(s.list_dates)
        day = None if list_ == "today" else days[list_]
        before = (order[0] if order else None) if day is None else next(iter(order[order.index(day) + 1 :]), None)
        d = placed(day)
        prev = placed(before)["place"] if before is not None else pd.Series(dtype=int)
        page = d.iloc[offset : offset + limit]
        mine = clubs[clubs["personId"].isin(page.index).to_numpy(bool)].drop_duplicates("personId").set_index("personId")
        same = s.people[(s.people["gender"] == gender).to_numpy(bool)]
        ages = same["age"].dropna().unique().tolist()
        return {
            "list": list_,
            "lists": ["today", *days],
            "births": sorted(same["birth"].dropna().astype(int).unique().tolist(), reverse=True),
            "ages": sorted(ages, key=_age_order),
            "cantons": sorted(clubs["canton"].dropna().astype(str).unique().tolist()),
            "club": None if club is None or s.club_list is None or club not in s.club_list.index else {"id": club, "name": _str(s.club_list.at[club, "name"])},
            "before": None if before is None else before.date().isoformat(),
            "total": len(d),
            "players": [
                {
                    "place": int(r.place),
                    "id": int(pid),
                    "name": s.people.at[pid, "name"],
                    "class": _str(r["class"]),
                    "rank": _int(r["rank"]),
                    # the place among the same players on the list before (none: not on it)
                    "before": _int(prev.get(pid)),
                    "age": _str(s.people.at[pid, "age"]),
                    "birth": _int(s.people.at[pid, "birth"]),
                    "club": _str(mine.at[pid, "club"]) if pid in mine.index else None,
                }
                for pid, r in page.iterrows()
            ],
        }

    def player_cohort(self, pid: int) -> dict:
        """The player's birth year and place among the players born that year of the same gender
        on each published list and today's calculated one; none without a birth year."""
        s = self.s()
        if pid not in s.people.index:
            raise HTTPException(404, f"unknown player {pid}")
        birth, gender = s.people.at[pid, "birth"], s.people.at[pid, "gender"]
        if pd.isna(birth) or gender not in ("M", "F"):
            return {"birth": None, "gender": _str(gender), "ranks": []}
        people = s.people
        ids = people.index[((people["birth"] == birth) & (people["gender"] == gender)).to_numpy(bool)]
        h = s.lists_of(ids).rename(columns={"classification": "class"}).assign(day=lambda h: h["date"].dt.normalize())
        h = h[h["day"].isin(s.list_dates).to_numpy(bool) & h["class"].isin(evaluate.CATEGORIES).to_numpy(bool)]
        today = self._list(s, None)
        today = today[today.index.isin(ids)].rename_axis("personId").reset_index().assign(day=s.today.normalize())
        d = pd.concat([h.drop_duplicates(["personId", "day"], keep="last"), today], ignore_index=True)
        d = self._placed(d, "day").assign(of=lambda d: d.groupby("day")["personId"].transform("size"))
        return {
            "birth": int(birth),
            "gender": gender,
            "ranks": [
                {"date": r["day"].date().isoformat(), "place": int(r["place"]), "of": int(r["of"])}
                for _, r in d[d["personId"] == pid].sort_values("day").iterrows()
            ],
        }

    def clubs(self) -> list[dict]:
        """Every club, by name."""
        c = self.s().club_list
        if c is None:
            return []
        c = c.assign(order=_fold(c["name"].astype(object))).sort_values("order")
        return [_club_hit(cid, r) for cid, r in c.iterrows()]

    def club_search(self, q: str, limit: int) -> list[dict]:
        """Clubs by name, city or number: the club of that number first, then a name starting
        with a word, then the bigger ones."""
        c = self.s().club_list
        words = _fold(pd.Series([q])).iloc[0].split()
        if c is None or not words:
            return []
        hit = np.ones(len(c), bool)
        for w in words:
            hit &= c["key"].str.contains(w, regex=False).to_numpy()
        found = c[hit]
        starts = sum(found["key"].str.contains(r"(?:^| )" + re.escape(w)).astype(int) for w in words)
        number = found.index.astype(str).isin(words)
        found = found.assign(number=number, starts=starts).sort_values(["number", "starts", "players"], ascending=False)[:limit]
        return [_club_hit(cid, r) for cid, r in found.iterrows()]

    def club(self, cid: int) -> dict:
        """A club's players (a current licence there): official and today's values, the
        strongest first (today's C, else the official one); its tournaments, the latest first."""
        s = self.s()
        if s.club_list is None or cid not in s.club_list.index:
            raise HTTPException(404, f"unknown club {cid}")
        c = s.club_list.loc[cid]
        ids = s.people.index.intersection(s.clubs.loc[s.clubs["clubId"].eq(cid).to_numpy(bool), "personId"])
        people = s.people.loc[ids]
        today = s.p.loc[s.number[ids]].set_index("personId")
        off = self._officials(s, ids)
        order = today["C"].where(today["on_list"]).combine_first(off["C"]).reindex(ids)
        players = []
        for pid in order.sort_values(ascending=False, na_position="last").index:
            r = today.loc[pid]
            players.append({
                "id": int(pid),
                "name": people.at[pid, "name"],
                "gender": _str(people.at[pid, "gender"]),
                "age": _str(people.at[pid, "age"]),
                "official": _official(off, pid),
                "today": values(r) if r["on_list"] else None,
            })
        t = self.tournaments.tournaments
        own = t[t["clubId"].eq(cid).fillna(False).to_numpy(bool)].sort_values("dateBegin", ascending=False)
        return {
            "id": int(cid),
            "name": _str(c["name"]),
            "city": _str(c["city"]),
            "players": players,
            "tournaments": [{**_tournament_summary(tid, r), "players": int(r["players"])} for tid, r in own.iterrows()],
        }

    @staticmethod
    def _officials(s: State, ids: Iterable[int]) -> pd.DataFrame:
        """The players' rows of the official list, by personId (none for a player not on it)."""
        lists = s.lists_of(ids)
        return lists[lists["date"].dt.normalize() == s.official_date].drop_duplicates("personId", keep="last").set_index("personId")

    def h2h(self, pid: int, oid: int) -> list[dict]:
        s = self.s()
        self._player(s, pid)
        m = s.matches.iloc[s.match_rows.get(pid, np.array([], int))]
        m = stats.describe(evaluate.dedupe(m[m["adversaryPersonId"] == oid]))
        return stats.match_list(self._with_categories(s, m, pid))

    def career(self, pid: int) -> dict:
        """stats.career(), the opponents' standing today (the official list in force, else
        today's) and the player's best standing on a published list (category, then rank)."""
        s = self.s()
        m, _ = self._stats_matches(pid, "all")
        ids = m["adversaryPersonId"].dropna().astype(int).unique()
        off = self._officials(s, ids)[["classification", "rank"]].rename(columns={"classification": "class"})
        today = s.p.loc[s.p["on_list"].to_numpy(bool), ["personId", "class", "rank"]].set_index("personId")
        out = stats.career(m, off.combine_first(today.reindex(ids)))
        own = s.lists_of([pid]).assign(day=lambda h: h["date"].dt.normalize()).sort_values("date")
        best = stats.strongest(own.rename(columns={"date": "listed", "day": "date"}), "classification", "rank")
        out["best_class"] = None if best is None else {"class": _str(best["classification"]), "rank": _int(best["rank"]), "date": best["date"].date().isoformat()}
        return out

    # --- tournaments -------------------------------------------------------------------------

    def _levels(self) -> pd.DataFrame:
        """Today's class, its category index (level), C and W of the players on today's list
        (index personId); empty while the ranking data loads."""
        s = self.state
        if s is None:
            return pd.DataFrame({"class": [], "C": [], "W": [], "level": []}, index=pd.Index([], dtype="int64"))
        cached = getattr(self, "_levels_cache", None)
        if cached is not None and cached[0] is s:
            return cached[1]
        live = s.p.loc[s.p["on_list"], ["personId", "class", "C", "W"]].set_index("personId")
        live = live.assign(level=live["class"].map(CATEGORY_INDEX))
        self._levels_cache = (s, live)
        return live

    def _hidden(self) -> frozenset[int]:
        return frozenset() if self.state is None else self.state.hidden

    def _not_hidden(self, regs: pd.DataFrame) -> pd.DataFrame:
        """Registrations less the hidden players'."""
        return regs[~regs["personId"].isin(list(self._hidden())).to_numpy(bool)]

    def _person(self, pid: int | None, name: str | None, live: pd.DataFrame, masked: bool = False) -> dict:
        s = self.state
        if pid is not None and pid in self._hidden():  # a place in a draw: no name, no link
            return {"personId": None, "name": None, "class": None, "hidden": True}
        if masked:  # a junior: the class only
            return {"personId": None, "name": None, "class": None if pid is None else _str(live["class"].get(pid)), "masked": True}
        # the ranking's name when the player is on it: upstream names come in either order
        if pid is not None and s is not None and pid in s.people.index:
            name = s.people.at[pid, "name"]
        return {"personId": pid, "name": _str(name) or None, "class": None if pid is None else _str(live["class"].get(pid))}

    def _side(self, x: pd.Series, side: str, live: pd.DataFrame, masked: bool = False) -> list[dict]:
        """The player(s) of side a or b of a draw row; doubles names are "X / Y". `masked`: their
        classes only."""
        ids = [i for i in (_int(x[f"{side}1"]), _int(x[f"{side}2"])) if i is not None]
        name = _str(x[f"{side}Name"])
        if not ids:  # players without licence (from the draw)
            return [] if name is None else [self._person(None, n, live, masked) for n in name.split(" / ")]
        names = (name or "").split(" / ") if len(ids) == 2 else [name]
        if len(names) != len(ids):
            names = [None] * len(ids)
        return [self._person(i, n, live, masked) for i, n in zip(ids, names)]

    def _class_of(self, s: State, r: pd.Series) -> str | None:
        """Today's class of the player (row r of s.p), else his official one."""
        return r["class"] if r["on_list"] else s.official_class.get(r["personId"])

    def _tournament_item(self, t: Tournaments, e: pd.Series, in_range=None) -> dict:
        """A tournament (list summary without events) and one of its events."""
        tid = int(e["tournamentId"])
        tr = t.tournaments.loc[tid]
        return {
            "tournament": {**_tournament_summary(tid, tr), "distanceKm": None, "players": int(tr["players"]), "inRange": None},
            "event": _event_summary(t, e, in_range),
        }

    def _place(self, t: Tournaments, near: str) -> tuple[float, float]:
        """(lat, lon) of a place text: a tournament city (accents and case ignored), else any
        place Nominatim knows (a postal code, a village), cached in geocode.json."""
        near = " ".join(near.split())[:100]
        folded = _fold(pd.Series([near])).iloc[0]
        same = t.cities[_fold(pd.Series(t.cities.index.astype(str), index=t.cities.index)) == folded]
        if len(same):
            return tuple(same.iloc[0][["lat", "lon"]])
        hit = locate(near, t.geocode)
        if hit is False:
            raise HTTPException(503, "geocoding unavailable")
        if not hit:
            raise HTTPException(400, "unknown place")
        return hit[0], hit[1]

    def _options(self, t: Tournaments, e: pd.DataFrame) -> dict:
        """The filter values present among these events: age categories actives, juniors
        (oldest first), seniors (youngest first), then unknown ones."""

        def age_order(a: dict):
            kind = AGE_KINDS.index(a["kind"]) if a["kind"] in AGE_KINDS else len(AGE_KINDS)
            return kind, -a.get("max", 0), a.get("men", 0), a["id"]

        ages = [t.ages.get(i, {"id": i, "kind": "other"}) for i in {int(x) for x in e["ageCategoryId"]}]
        return {
            "matchTypes": sorted(int(x) for x in e["matchTypeId"].unique()),
            "ages": sorted(ages, key=age_order),
            "surfaces": sorted(e["surface"].dropna().astype(str).unique().tolist()),
            "cantons": sorted(e["canton"].dropna().astype(str).unique().tolist()),
            "cities": sorted(e.loc[e["lat"].notna(), "city"].dropna().astype(str).unique().tolist()),
        }

    def tournament_search(self, q: str, limit: int) -> list[dict]:
        """Tournaments whose name, city or organiser contain every word of q: words starting a
        name part first, then the coming ones (soonest first), then the past ones (latest first)."""
        t = self.tournaments.tournaments
        words = _fold(pd.Series([q])).iloc[0].split()
        if not words or t.empty:
            return []
        hit = np.ones(len(t), bool)
        for w in words:
            hit &= t["key"].str.contains(w, regex=False).to_numpy(bool)
        found = t[hit]
        starts = sum(found["key"].str.contains(r"(?:^| )" + re.escape(w)).astype(int) for w in words)
        today = pd.Timestamp.now().normalize()
        past = (found["dateEnd"].fillna(found["dateBegin"]) < today).to_numpy()
        # coming: soonest first; past: latest first
        order = np.where(past, -found["dateBegin"].astype("int64"), found["dateBegin"].astype("int64"))
        found = found.assign(starts=starts, past=past, order=order).sort_values(
            ["starts", "past", "order"], ascending=[False, True, True]
        )[:limit]
        return [_tournament_summary(tid, r) for tid, r in found.iterrows()]

    def tournament_list(
        self,
        from_: str | None = None,
        to: str | None = None,
        q: str | None = None,
        match_type: str | None = None,
        age: str | None = None,
        event: str | None = None,
        field_min: str | None = None,
        field_max: str | None = None,
        near: str | None = None,
        radius: float | None = None,
        canton: str | None = None,
        player: int | None = None,
        sort: str | None = None,
        limit: int = TOURNAMENT_LIMIT,
        offset: int = 0,
        when: str = "upcoming",
        surface: str | None = None,
        places: bool = False,
        suggest_for: int | None = None,
    ) -> dict:
        """Tournaments with at least one event matching all filters, with only those events (see
        the API contract). Filters are masks over the events table, no loop over its rows.
        sort "suggested": by the best of a tournament's events for player suggest_for (_suggestion);
        without near, the distances are from the closest of his clubs.
        when: upcoming (not over, at least one kept event takes registrations), live (not over,
        none does), past (over). The options are the values of the tournaments of `when` and the
        date window, whatever the other filters (all tournaments' when that window is empty).
        places: also every matching tournament with a place, in order, for the map."""
        t = self.tournaments
        e = t.events
        if when not in TOURNAMENT_WHEN:
            raise HTTPException(400, f"when must be one of {', '.join(TOURNAMENT_WHEN)}")
        sort = sort or ("-date" if when == "past" else "date")
        if sort not in TOURNAMENT_SORTS:
            raise HTTPException(400, f"sort must be one of {', '.join(TOURNAMENT_SORTS)}")
        limit, offset = min(max(limit, 1), TOURNAMENT_MAX_LIMIT), max(offset, 0)
        end = e["dateEnd"].fillna(e["dateBegin"])
        today = pd.Timestamp.now().normalize()
        window = np.array(end < today if when == "past" else end >= today, bool)  # a writable copy
        # tournaments held within the dates (a club championship running for months does not
        # match a week of it)
        if from_:
            window &= (e["dateBegin"] >= _date(from_, "from")).to_numpy(bool)
        if to:
            window &= (end <= _date(to, "to")).to_numpy(bool)
        keep = window.copy()
        for w in _fold(pd.Series([q or ""])).iloc[0].split():
            keep &= e["key"].str.contains(w, regex=False).to_numpy(bool)
        if match_type:
            keep &= e["matchTypeId"].isin(_ids(match_type, "matchType")).to_numpy(bool)
        if age:
            keep &= e["ageCategoryId"].isin(_ids(age, "age")).to_numpy(bool)
        if canton:
            keep &= e["canton"].isin([c.strip().upper() for c in canton.split(",")]).fillna(False).to_numpy(bool)
        if surface:
            keep &= e["surface"].isin([x.strip() for x in surface.split(",")]).fillna(False).to_numpy(bool)
        if event:
            # events a player of this category can enter
            if event.upper() not in CATEGORY_INDEX:
                raise HTTPException(400, "event must be a category N1 to R9")
            i = CATEGORY_INDEX[event.upper()]
            keep &= ((e["strong"] <= i) & (e["weak"] >= i)).to_numpy(bool)
        if player is not None:
            if player in self._hidden():
                raise HTTPException(404, f"unknown player {player}")
            regs = t.registrations
            ids = set(regs.loc[regs["personId"].eq(player).fillna(False).to_numpy(bool), "eventId"])
            ids |= set(t.draws.loc[_played_by(t.draws, player), "eventId"])
            keep &= e["eventId"].isin(ids).to_numpy(bool)
        if when != "past":  # a tournament is upcoming or live by its kept events
            opened = e["tournamentId"].isin(e.loc[keep & e["open"].to_numpy(bool), "tournamentId"]).to_numpy(bool)
            keep &= opened if when == "upcoming" else ~opened
            opened = e["tournamentId"].isin(e.loc[window & e["open"].to_numpy(bool), "tournamentId"]).to_numpy(bool)
            window &= opened if when == "upcoming" else ~opened
        dist = np.full(len(e), np.nan)
        if near:
            dist = haversine(e["lat"].to_numpy(float), e["lon"].to_numpy(float), *self._place(t, near))
        elif sort == "suggested" and suggest_for is not None:
            dist = self._club_distance(self.s(), suggest_for, e).to_numpy(float)
        if radius is not None and near:  # without near, radius means nothing
            keep &= dist <= radius
        if sort == "distance" and not near:
            raise HTTPException(400, "sort by distance needs near")
        field = _category_range(field_min, field_max, "field")
        if sort == "inRange" and field is None:
            raise HTTPException(400, "sort by inRange needs fieldMin or fieldMax")
        if sort == "suggested" and suggest_for is None:
            raise HTTPException(400, "sort by suggested needs suggestFor")

        k = e[keep].assign(distance=dist[keep])
        k["inRange"] = _in_range(t, self._levels()["level"], k["eventId"], *field).to_numpy() if field else 0
        k["score"] = self._suggestion(t, k, suggest_for) if sort == "suggested" else 0.0
        g = k.groupby("tournamentId").agg(
            dateBegin=("dateBegin", "first"), distance=("distance", "first"), players=("players", "sum"),
            inRange=("inRange", "sum"), score=("score", "max"),
        ).join(t.tournaments["fee"])
        by, ascending = {
            "date": (["dateBegin"], [True]),
            "-date": (["dateBegin"], [False]),
            "distance": (["distance", "dateBegin"], [True, True]),
            "players": (["players", "dateBegin"], [False, True]),
            "fee": (["fee", "dateBegin"], [True, True]),
            "-fee": (["fee", "dateBegin"], [False, True]),
            "inRange": (["inRange", "dateBegin"], [False, True]),
            "suggested": (["score", "dateBegin"], [False, True]),
        }[sort]
        g = g.reset_index().sort_values(by + ["tournamentId"], ascending=ascending + [True], na_position="last")
        events_of = k.groupby("tournamentId").indices
        out = []
        for _, x in g.iloc[offset : offset + limit].iterrows():
            tid = int(x["tournamentId"])
            ev = k.iloc[events_of[tid]].sort_values(["matchTypeId", "ageCategoryId", "strong", "eventId"])
            out.append({
                **_tournament_summary(tid, t.tournaments.loc[tid]),
                "distanceKm": _num(x["distance"], 1),
                "players": int(x["players"]),
                "fee": _num(x["fee"], 2),
                "entryFee": _str(t.tournaments.at[tid, "entryFee"]),
                "inRange": int(x["inRange"]) if field else None,
                "events": [_event_summary(t, y, y["inRange"] if field else None) for _, y in ev.iterrows()],
            })
        located = t.tournaments.loc[g["tournamentId"]].dropna(subset=["lat", "lon"]) if places else None
        return {
            "total": len(g),
            "tournaments": out,
            **({} if located is None else {"places": [
                {**_tournament_summary(tid, x), "lat": round(float(x["lat"]), 5), "lon": round(float(x["lon"]), 5)}
                for tid, x in located.iterrows()
            ]}),
            # an empty window (no tournament in these dates) keeps every filter to choose from
            "options": self._options(t, e[window] if window.any() else e),
            "updated": None if t.updated is None else t.updated.isoformat(timespec="seconds"),
        }

    def tournament(self, tid: int, full: bool = False) -> dict:
        """A tournament and its events. The juniors' events show their players' classes only (no
        name, no link, as on Swiss Tennis), unless the user has `full` access."""
        t = self.tournaments
        if tid not in t.tournaments.index:
            raise HTTPException(404, f"unknown tournament {tid}")
        r = t.tournaments.loc[tid]
        live = self._levels()
        ev = t.events[t.events["tournamentId"] == tid].sort_values(["matchTypeId", "ageCategoryId", "strong", "eventId"])

        def masked(e: pd.Series) -> bool:
            return not full and (t.ages.get(int(e["ageCategoryId"])) or {}).get("kind") == "juniors"

        return {
            **_tournament_summary(tid, r),
            "drawingTime": _day(r["drawingTime"]),
            **{k: _str(r[k]) for k in ("surface", "place", "category", "selection", "entryFee", "organiser", "email", "phone", "homePage")},
            "news": _str(r["news"]),  # the organiser's text, HTML already cleaned by the scraper
            "balls": _str(r["balls"]),
            "mytennisUrl": MYTENNIS_URL.format(tid),
            "events": [
                {
                    **_event_summary(t, e),
                    "dateFrom": _day(e["dateFrom"]),
                    "dateTo": _day(e["dateTo"]),
                    # only once the draw is out: before it the PDF only says "no player", and a
                    # passed drawing date does not mean it is published
                    "pdfUrl": _str(e["pdfUrl"]) if e["hasDraw"] else None,
                    "applicants": _int(e["applicants"]),
                    "players": self._registered(t, int(e["eventId"]), live, masked(e)),
                    "draw": self._draw(t, int(e["eventId"]), live, masked(e)),
                    "masked": masked(e),
                }
                for _, e in ev.iterrows()
            ],
        }

    def _registered(self, t: Tournaments, eid: int, live: pd.DataFrame, masked: bool = False) -> list[dict]:
        """The players registered in an event, strongest first (today's C, then the official
        class; unknown players last). `masked`: their classes only."""
        s = self.state
        out = []
        for _, x in self._not_hidden(t.registrations.iloc[t.reg_rows.get(eid, np.array([], int))]).iterrows():
            pid = _int(x["personId"])
            name = " ".join(filter(None, (_str(x["firstname"]), _str(x["lastname"]))))
            out.append({
                **self._person(pid, name, live),
                "licence": _str(x["licence"]),
                "officialClass": None if s is None or pid is None else _str(s.official_class.get(pid)),
                "C": None if pid is None else _num(live["C"].get(pid)),
            })
        out.sort(key=lambda p: (p["C"] is None, -(p["C"] or 0), CATEGORY_INDEX.get(p["officialClass"], 99), p["name"] or ""))
        if masked:
            return [{**p, "personId": None, "name": None, "masked": True, "licence": None, "C": None} for p in out]
        return out

    def _draw(self, t: Tournaments, eid: int, live: pd.DataFrame, masked: bool = False) -> dict | None:
        """The results of an event by round, first round first; None without results. `masked`:
        the players' classes only."""
        d = t.draws.iloc[t.draw_rows.get(eid, np.array([], int))]
        if d.empty:
            return None
        rounds = []
        for rnd, m in d.groupby("round", sort=False):  # draws are ordered first round first
            matches = [
                {
                    "slot": int(x["slot"]),
                    "a": self._side(x, "a", live, masked),
                    "b": self._side(x, "b", live, masked),
                    "winner": _int(x["winner"]),
                    "score": _str(x["score"]),
                    "walkover": bool(_bool(x["walkover"])),
                    "date": _day(x["date"]),
                }
                for _, x in m.iterrows()
            ]
            rounds.append({"round": int(rnd), "matches": matches})
        return {"rounds": rounds}

    def player_tournaments(self, pid: int) -> dict:
        """The player's upcoming registrations and past results (see the API contract).
        Past: from the draws, "reached" is the round (1 = final) of
        his last match (whether he won it is in his last result), None outside a bracket (round 0:
        pools, round robin)."""
        s = self.s()
        r = self._player(s, pid)
        t = self.tournaments
        e = t.events
        live = self._levels()
        level = CATEGORY_INDEX.get(self._class_of(s, r))

        def around(ids: pd.Series) -> np.ndarray | list:
            """Registered players within one category of the player's class, per event."""
            return [None] * len(ids) if level is None else _in_range(t, live["level"], ids, max(level - 1, 0), level + 1).to_numpy()

        regs = t.registrations
        mine = regs.loc[regs["personId"].eq(pid).fillna(False).to_numpy(bool), "eventId"]
        upcoming = (e["until"] >= s.today).to_numpy(bool)
        registered = e[upcoming & e["eventId"].isin(mine).to_numpy(bool)].sort_values(["dateBegin", "eventId"])
        registered = registered.assign(inRange=around(registered["eventId"]))

        d = t.draws[_played_by(t.draws, pid)]
        at = pd.Series(np.arange(len(e)), index=e["eventId"])
        past = []
        for eid, m in d.groupby("eventId"):  # rows ordered first round first
            if eid not in at.index:
                continue
            x = e.iloc[at[eid]]
            results, reached = [], None
            for _, y in m.iterrows():
                side = "a" if pid in (_int(y["a1"]), _int(y["a2"])) else "b"
                winner, score = _int(y["winner"]), _str(y["score"])
                if winner is None and score is None:  # still to play (placed by the draw)
                    continue
                reached = int(y["round"])
                other = "b" if side == "a" else "a"
                if {_int(y[f"{other}1"]), _int(y[f"{other}2"])} & self._hidden():  # not shown, as on the Matches tab
                    continue
                if side == "b" and score:  # from the player's view
                    score = _flipped(score)
                results.append({
                    "round": int(y["round"]),
                    "opponent": self._side(y, other, live),
                    "win": None if winner is None else winner == (1 if side == "a" else 2),
                    "score": score,
                    "walkover": bool(_bool(y["walkover"])),
                })
            if reached is not None:
                past.append((x["until"], {**self._tournament_item(t, x), "reached": reached or None, "results": results}))
        past.sort(key=lambda p: (pd.isna(p[0]), -(p[0].value if pd.notna(p[0]) else 0)))
        return {
            "registered": [self._tournament_item(t, x, x["inRange"]) for _, x in registered.iterrows()],
            "past": [p for _, p in past],
        }

    @staticmethod
    def _clubs(s: State, pid: int) -> pd.DataFrame:
        """The player's clubs with a place."""
        if s.clubs is None:
            return pd.DataFrame(columns=["club", "city", "lat", "lon"])
        c = s.clubs[s.clubs["personId"].eq(pid).to_numpy(bool)]
        return c.dropna(subset=["lat", "lon"])

    def _club_distance(self, s: State, pid: int, e: pd.DataFrame) -> pd.Series:
        """Per event, the distance in km from its tournament to the closest of the player's
        clubs; NaN without a place (the event's or the clubs')."""
        c = self._clubs(s, pid)
        if c.empty or e.empty:
            return pd.Series(np.nan, index=e.index)
        lat, lon = e["lat"].to_numpy(float), e["lon"].to_numpy(float)
        d = np.min([haversine(lat, lon, a, b) for a, b in zip(c["lat"], c["lon"])], axis=0)
        return pd.Series(d, index=e.index)

    def outlook(self, pid: int, eid: int) -> dict:
        """The player's prospects in a singles event. Per registered opponent: today's W, the
        chance to beat him (the win probability model; null without one) and the change of the
        player's C by a win (gainWin) or a loss (lossLoss) against him: one pass of the formula
        with the player's results plus that one, the others' values fixed (as move_up).

        Expected gain, a heuristic: a knockout draw of R = ceil(log2(n)) rounds for the n
        players (the player and the registered ones), its 2^R - n byes to the strongest by W.
        The opponent of draw round j (1 = the first) is the typical survivor of the rounds
        before: the registered player at the 1 - 0.5^j quantile of W (the median of the field,
        then of its stronger half, of its strongest quarter...). The chance to beat him is the
        model's, else a logistic in the W difference, 1 / (1 + e^(W_opp - W)). Per round the
        player plays (from his first, after a bye or not): the chance to reach it and the change
        of his C when he goes out there (the wins before plus that loss); then the title: its
        chance and the change of C by winning every round. Expected gain: the sum of the
        changes weighted by the chance of each outcome."""
        s = self.s()
        r = self._player(s, pid)
        t = self.tournaments
        hit = np.flatnonzero(t.events["eventId"].to_numpy() == eid)
        if not len(hit):
            raise HTTPException(404, f"unknown event {eid}")
        e = t.events.iloc[hit[0]]
        if e["matchTypeId"] not in SINGLES:
            raise HTTPException(400, "the outlook is for singles only")
        live = self._levels()
        regs = self._not_hidden(t.registrations.iloc[t.reg_rows.get(eid, np.array([], int))])
        regs = regs[regs["personId"].ne(pid).fillna(True).to_numpy(bool)]
        ids = [_int(i) for i in regs["personId"]]
        W = np.array([np.nan if i is None else live["W"].get(i, np.nan) for i in ids], float)
        known = [i for i in ids if i is not None and i in s.number.index]
        c = None
        if known:
            q = pd.DataFrame({"personId": pid, "opp": known, "date": s.today, "type": winprob.TOURNAMENT})
            c = s.chance(q)
        chance = {} if c is None else dict(zip(known, c))
        own_w, own_win = self._own_rows(s, r)
        C0 = c_with(r["w0"], own_w, own_win, [], [])

        opponents = []
        for (_, x), i, w in zip(regs.iterrows(), ids, W):
            name = " ".join(filter(None, (_str(x["firstname"]), _str(x["lastname"]))))
            known_w = not np.isnan(w)
            opponents.append({
                **self._person(i, name, live),
                "W": _num(w),
                "chance": _num(chance.get(i)),
                "gainWin": _num(c_with(r["w0"], own_w, own_win, w, True) - C0) if known_w else None,
                "lossLoss": _num(c_with(r["w0"], own_w, own_win, w, False) - C0) if known_w else None,
            })
        opponents.sort(key=lambda o: (o["W"] is None, -(o["W"] or 0)))

        level = CATEGORY_INDEX.get(self._class_of(s, r))
        levels = pd.Series([live["level"].get(i) if i is not None else None for i in ids], dtype=float)
        field = {
            "count": len(ids),
            "medianW": _num(np.nanmedian(W)) if (~np.isnan(W)).any() else None,
            "topW": _num(np.nanmax(W)) if (~np.isnan(W)).any() else None,
            "inRange": None if level is None else int(((levels >= level - 1) & (levels <= level + 1)).sum()),
        }

        ranked = sorted((w, i) for i, w in zip(ids, W) if not np.isnan(w))
        expected = None
        if ranked:
            n = len(ids) + 1
            R = max(1, int(np.ceil(np.log2(n))))
            # a bye for the 2^R - n strongest: the player's seed is his place by W in the field
            seed = int((W > r["W"]).sum())
            first = 2 if seed < 2**R - n and R > 1 else 1
            rounds, reach, gain, wins_w = [], 1.0, 0.0, []
            for j in range(first, R + 1):
                w, i = ranked[min(int(round((1 - 0.5**j) * (len(ranked) - 1))), len(ranked) - 1)]
                p = chance.get(i, 1 / (1 + np.exp(w - r["W"])))
                if pd.isna(p):
                    rounds = None
                    break
                # out in this round: the wins before and this loss
                out = c_with(r["w0"], own_w, own_win, wins_w + [w], np.r_[np.ones(len(wins_w), bool), False]) - C0
                rounds.append({"round": R - j + 1, "reach": _num(reach), "ifOut": _num(out)})
                gain += reach * (1 - p) * out
                reach *= p
                wins_w.append(w)
            if rounds is not None:
                title = c_with(r["w0"], own_w, own_win, wins_w, np.ones(len(wins_w), bool)) - C0
                gain += reach * title
                expected = {"gain": _num(gain), "rounds": rounds, "title": _num(reach), "ifTitle": _num(title)}
        return {"field": field, "opponents": opponents, "expected": expected}

    # --- accounts ----------------------------------------------------------------------------

    def me(self, pid: int | None) -> dict | None:
        """An account's player ("me"), what the filters start from: gender, licence age
        category, class (today's, else official), its highlights group and junior age, the
        official class, the Tournaments page's filters of the events open to him and his clubs
        with a place ("Près de")."""
        if pid is None:
            return None
        s = self.s()
        if pid not in s.number.index or pid not in s.people.index:
            return None  # gone from the data: as if none was picked
        person = s.people.loc[pid]
        cls = self._class_of(s, self._player(s, pid))
        age = _str(person["age"])
        return {
            "id": int(pid),
            "name": person["name"],
            "gender": _str(person["gender"]),
            "age": age,
            "birth": _int(person.get("birth")),
            "class": _str(cls),
            "group": highlights.group_of(cls) if cls in CATEGORY_INDEX else None,
            "juniorAge": next((k for k, v in highlights.AGES.items() if v == age), None),
            "officialClass": _str(s.official_class.get(pid)),
            "openTo": self.open_filters(pid),
            "clubs": [{"name": _str(c["club"]), "city": _str(c["city"])} for _, c in self._clubs(s, pid).iterrows() if _str(c["city"])],
            # every club of the player's licences: the Clubs page lists them first
            "clubIds": [] if s.clubs is None else sorted({int(c) for c in s.clubs.loc[s.clubs["personId"].eq(pid).to_numpy(bool), "clubId"]}),
        }

    def my_players(self, ids: list[int], me: int | None) -> dict:
        """The account's player ("me") first, then the favourites in the order they were added:
        official values → today's; their results since the Monday of the previous week, the
        latest first, at most FAVOURITES_MATCHES each: the official ones and those of the draws
        not (yet) among them ("draw": true); their next matches in the draws against a known
        opponent, at most FAVOURITES_NEXT. Opponents: category (and rank) on the official list in force, and today's."""
        s = self.s()
        t = self.tournaments
        start = s.today.normalize() - pd.Timedelta(days=s.today.weekday() + 7)
        ids = [pid for pid in ([me] if me is not None else []) + [i for i in ids if i != me] if pid in s.number.index and pid in s.people.index]
        off = self._officials(s, ids)
        hidden = self._hidden()

        def now(o: dict) -> dict:  # the opponent's category official -> today, as on the Matches tab
            opp = s.p.loc[s.number[o["id"]]] if o["id"] in s.number.index else None
            return {**o, "class_official": _str(s.official_class.get(o["id"])), "class_today": None if opp is None or not opp["on_list"] else _str(opp["class"])}

        players = []
        for pid in ids:
            r = self._player(s, pid)
            mine = s.matches.iloc[s.match_rows.get(pid, np.array([], int))]
            m = mine[mine["date"] >= start]
            official = stats.match_list(self._with_categories(s, stats.describe(m), pid)) if len(m) else []
            results, upcoming = draw_news(t, pid, start, s.today, _official_pairs(mine))
            results = [x for x in results if x["opponent"] not in hidden]
            upcoming = [x for x in upcoming if x["opponent"] not in hidden]
            opp = self._officials(s, {x["opponent"] for x in results + upcoming if x["opponent"] is not None})

            def person(x: dict) -> dict:
                o = _official(opp, x["opponent"]) if x["opponent"] is not None else None
                name = s.people.at[x["opponent"], "name"] if x["opponent"] in s.people.index else x["name"]
                return {"id": x["opponent"], "name": name, "class": o and o["class"], "rank": o and o["rank"]}

            own = _official(off, pid)
            drawn = [{
                "date": x["date"].date().isoformat(), "tournament": x["tournament"], "opponent": person(x),
                "own": {"class": own and own["class"], "rank": own and own["rank"]}, "score": x["score"] or "",
                "result": "win" if x["win"] else "loss", "how": "walkover" if x["walkover"] else "normal", "draw": True,
            } for x in results]
            matches = sorted(official + drawn, key=lambda x: x["date"], reverse=True)  # stable: official first on a day
            players.append({
                "id": int(pid),
                "name": s.people.at[pid, "name"],
                "me": pid == me,
                "official": _official(off, pid),
                "today": values(r) if r["on_list"] else None,
                "matches": [{**x, "opponent": now(x["opponent"])} for x in matches[:FAVOURITES_MATCHES]],
                "nMatches": len(matches),
                "next": [{
                    "date": None if x["date"] is None else x["date"].date().isoformat(),
                    "tournament": {"id": x["tournamentId"], "name": x["tournament"]}, "round": x["round"], "opponent": now(person(x)),
                } for x in upcoming[:FAVOURITES_NEXT]],
            })
        return {"since": start.date().isoformat(), "players": players}

    def open_filters(self, pid: int) -> dict:
        """The Tournaments page's filters ("Ouverts à moi") of the events player `pid` may enter,
        as the API's parameters: matchType, those of his gender (mixed doubles for both); age, the
        categories of his licence's (actives for all, juniors up to their age group, seniors from
        theirs); event, his class (official, else today's). None for what is unknown."""
        s = self.s()
        r = self._player(s, pid)
        gender = _str(s.people.at[pid, "gender"])
        barred = {"M": (2, 4), "F": (1, 3)}.get(gender)
        age = _str(s.people.at[pid, "age"]) or ""
        junior, senior = re.fullmatch(r"(\d+)&U", age), re.fullmatch(r"(\d+)\+", age)
        ages = []
        for i, a in sorted(self.tournaments.ages.items()):
            if a["kind"] == "juniors":
                ok = junior is not None and int(junior[1]) <= a.get("max", 0)
            elif a["kind"] == "seniors":
                ok = senior is not None and a.get("men" if gender == "M" else "women", 999) <= int(senior[1])
            else:
                ok = True
            if ok:
                ages.append(i)
        cls = _str(s.official_class.get(pid)) or _str(self._class_of(s, r))
        return {
            "matchType": None if barred is None else ",".join(str(i) for i in MATCH_TYPES if i not in barred),
            "age": ",".join(map(str, ages)) or None,
            "event": cls if cls in CATEGORY_INDEX else None,
        }

    def _suggestion(self, t: Tournaments, e: pd.DataFrame, pid: int) -> np.ndarray:
        """Per event of `e`, how well it suits player `pid` (the "suggested" order): the singles of
        his gender with his class (official, else today's) within the bounds, not entered yet, by
        the registered players within one category of his class (n) and the distance d to the
        closest of his clubs: (n + 1) * 0.5^(d / SUGGESTED_HALF_KM), 0 without a place; n + 1
        alone when his clubs are unknown. Any other event: 0."""
        s = self.s()
        r = self._player(s, pid)
        level = CATEGORY_INDEX.get(_str(s.official_class.get(pid)) or self._class_of(s, r))
        gender_type = {"M": 1, "F": 2}.get(r["gender"])
        score = np.zeros(len(e))
        if level is None or gender_type is None:
            return score
        regs = t.registrations
        mine = regs.loc[regs["personId"].eq(pid).fillna(False).to_numpy(bool), "eventId"]
        ok = (
            ~e["eventId"].isin(mine).to_numpy(bool)
            & (e["matchTypeId"] == gender_type).to_numpy(bool)
            & ((e["strong"] <= level) & (e["weak"] >= level)).to_numpy(bool)
        )
        x = e[ok]
        n = np.asarray(_in_range(t, self._levels()["level"], x["eventId"], max(level - 1, 0), level + 1), float)
        d = self._club_distance(s, pid, x).to_numpy(float)
        score[ok] = n + 1 if np.isnan(d).all() else np.nan_to_num((n + 1) * 0.5 ** (d / SUGGESTED_HALF_KM))
        return score


def _official(off: pd.DataFrame, pid: int) -> dict | None:
    """A player's class, rank and C on the official list (App._officials), None when not on it."""
    if pid not in off.index:
        return None
    o = off.loc[pid]
    return {"class": _str(o["classification"]), "rank": _int(o["rank"]), "C": _num(o["C"])}


class SinglePageApp(StaticFiles):
    """The UI's files; any other path outside /api gets index.html (the UI routes itself)."""

    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as e:
            if e.status_code != 404 or path == "api" or path.startswith("api/"):
                raise
            return await super().get_response("index.html", scope)


def _ip(request: Request) -> str:
    # behind the Cloudflare tunnel every request comes from cloudflared
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")


def create_app(
    data_dir: Path, static_dir: Path | None, scrape_time: str | None, tournament_hours: float | None = None
) -> FastAPI:
    """tournament_hours: refresh interval of the tournaments (0 = never), by default
    TOURNAMENT_REFRESH_HOURS from the environment (2)."""
    if tournament_hours is None:
        tournament_hours = float(os.environ.get("TOURNAMENT_REFRESH_HOURS") or TOURNAMENT_REFRESH_HOURS)
    app = App(data_dir, scrape_time, tournament_hours)

    @asynccontextmanager
    async def lifespan(_):
        app.start()
        yield
        app.perf.flush()

    api = FastAPI(title="Tennis Radar", lifespan=lifespan)
    api.state.app = app  # for tests

    @api.get("/api/config")
    def config(request: Request):
        # the old address (MOVED_FROM, served by this app too): a banner links to MOVED_TO, and its
        # visits are counted as their own Umami website (MOVED_FROM_UMAMI_WEBSITE_ID)
        moved = bool(os.environ.get("MOVED_FROM")) and request.url.hostname == os.environ["MOVED_FROM"]
        # Umami tracker, loaded by the UI when both are set
        url = os.environ.get("UMAMI_SCRIPT_URL")
        website = os.environ.get("MOVED_FROM_UMAMI_WEBSITE_ID" if moved else "UMAMI_WEBSITE_ID")
        return {
            "analytics": {"script": url, "website_id": website} if url and website else None,
            "moved_to": (os.environ.get("MOVED_TO") or None) if moved else None,
            # user accounts on this address, and whether Google sign-in is set up
            "accounts": {"google": bool(os.environ.get("GOOGLE_CLIENT_ID"))} if accounts_on(request) else None,
            # the data is for signed-in users only (see require_login), on every address
            "login_required": app.accounts is not None,
        }

    # --- accounts (see accounts.py) ----------------------------------------------------------

    base_url = (os.environ.get("ACCOUNTS_URL") or "").rstrip("/")
    secure = base_url.startswith("https:")
    # local testing (ACCOUNTS_URL on this machine, e.g. http://localhost:8765): no email is sent,
    # a sign-up signs in at once (the address counts as verified; an existing account gets the
    # password), the other links go to the log
    local = accounts.hostname(base_url) in ("localhost", "127.0.0.1")
    # they give other addresses full access, and have it (see accounts.py)
    admins = frozenset(e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip())

    def accounts_on(request: Request) -> bool:
        return app.accounts is not None and request.url.hostname == accounts.hostname(base_url)

    def store(request: Request) -> accounts.Accounts:
        if not accounts_on(request):
            raise HTTPException(404, "Not Found")
        return app.accounts

    def same_site(request: Request) -> None:
        """Changes only from the site's own pages (CSRF): browsers send Origin with every POST,
        PUT and DELETE."""
        if request.headers.get("origin") != base_url:
            raise HTTPException(403, "cross-site request")

    def signed_in(request: Request) -> int:
        uid = store(request).user_of_session(request.cookies.get(accounts.COOKIE))
        if uid is None:
            raise HTTPException(401, "not signed in")
        return uid

    def viewer(request: Request) -> str | None:
        """The signed-in user's email (None: signed out, or no accounts at this address)."""
        if not accounts_on(request):
            return None
        uid = app.accounts.user_of_session(request.cookies.get(accounts.COOKIE))
        return None if uid is None else app.accounts.email_of(uid)

    def full_access(email: str | None) -> bool:
        return email is not None and (email in admins or app.accounts.has_full_access(email))

    def admin(request: Request) -> accounts.Accounts:
        """The store, for an admin only (401 signed out, 403 not an admin)."""
        if app.accounts.email_of(signed_in(request)) not in admins:
            raise HTTPException(403, "admins only")
        return app.accounts

    def set_session(response: Response, token: str) -> None:
        response.set_cookie(
            accounts.COOKIE, token, max_age=accounts.SESSION_DAYS * 86400, httponly=True, secure=secure, samesite="lax"
        )

    def known_player(pid: int) -> None:
        if pid not in app.s().people.index:
            raise HTTPException(404, f"unknown player {pid}")

    def address(request: Request, email: str) -> str:
        """The email, checked and lower case; counts against the email limits."""
        email = email.strip().lower()
        if not accounts.EMAIL.fullmatch(email):
            raise HTTPException(400, "invalid email")
        app.login_mail_limit.hit(_ip(request))
        app.login_address_limit.hit(email)
        return email

    def send(kind: str, to: str, path: str, token: str, lang: str) -> None:
        """Email a link (verify, reset, exists: see accounts.MAILS) to base_url + path?token=. Not
        sent: the link is dropped (it does not count as mailed, see Accounts.mailed_recently), 502
        "email quota" when Resend sends no more for now (the page then suggests Google)."""
        try:
            accounts.send_mail(
                None if local else os.environ.get("RESEND_API_KEY"), os.environ.get("MAIL_FROM", "Tennis Radar <login@tennis-radar.ch>"),
                to, kind, f"{base_url}{path}?token={token}", lang,
            )
        except Exception as e:  # noqa: BLE001
            print(f"{kind} email not sent: {e!r}", file=sys.stderr, flush=True)
            app.accounts.drop_link(token)
            raise HTTPException(502, "email quota" if isinstance(e, accounts.MailQuota) else "email not sent") from None

    def signed_in_response(st: accounts.Accounts, uid: int, body: dict) -> Response:
        response = Response(json.dumps(body), media_type="application/json")
        set_session(response, st.new_session(uid))
        return response

    @api.post("/api/auth/signup", status_code=204)
    def sign_up(body: SignUp, request: Request):
        """Create an account: an email verifies the address, the password works from then on.
        The answer is the same whether the address has an account already (that one gets an
        email to reset its password instead). Local testing: signed in at once ({"next"}), an
        existing account with this password."""
        st = store(request)
        same_site(request)
        email = address(request, body.email)
        known = st.user_by_email(email)
        if known is not None and st.mailed_recently(known, body.password):
            return Response(status_code=204)  # the earlier email's link still works
        uid, token = st.sign_up(email, body.password, body.next or "/")
        if local:  # the address's account (new, or existing: it gets this password)
            uid, next_ = st.use_link(token, "verify") if token else st.use_link(st.reset_link(uid), "reset", body.password)
            return signed_in_response(st, uid, {"next": next_ if token else body.next or "/"})
        if token:
            send("verify", email, "/login", token, body.lang)
        else:
            send("exists", email, "/reset", st.reset_link(uid), body.lang)
        return Response(status_code=204)

    @api.post("/api/auth/login")
    def log_in(body: Login, request: Request):
        """Sign in with the password. 401: wrong email or password; 403: the email is not
        verified yet (its verification email is sent again)."""
        st = store(request)
        same_site(request)
        email = body.email.strip().lower()
        app.login_check_limit.hit(_ip(request))
        app.login_address_check_limit.hit(email)
        found = st.check_login(email, body.password)
        if found is None:
            raise HTTPException(401, "wrong email or password")
        uid, verified = found
        if not verified:
            if not st.mailed_recently(uid, body.password):
                app.login_mail_limit.hit(_ip(request))
                _, token = st.sign_up(email, body.password, "/")
                send("verify", email, "/login", token, body.lang)
            raise HTTPException(403, "email not verified")
        return signed_in_response(st, uid, {"next": None})

    @api.post("/api/auth/forgot", status_code=204)
    def forgot(body: Forgot, request: Request):
        """Email a link to choose a new password (nothing for an address without an account:
        the answer is the same)."""
        st = store(request)
        same_site(request)
        email = address(request, body.email)
        uid = st.user_by_email(email)
        if uid is not None and not st.mailed_recently(uid):
            send("reset", email, "/reset", st.reset_link(uid), body.lang)
        return Response(status_code=204)

    @api.post("/api/auth/verify")
    def verify(body: LinkToken, request: Request):
        """Verify the email with the link's token and sign in (posted by the /login page: mail
        scanners that open links do not use it up)."""
        st = store(request)
        same_site(request)
        app.login_check_limit.hit(_ip(request))
        used = st.use_link(body.token, "verify")
        if used is None:
            raise HTTPException(400, "link expired or already used")
        return signed_in_response(st, used[0], {"next": used[1]})

    @api.post("/api/auth/reset")
    def reset(body: Reset, request: Request):
        """A new password with the emailed link's token; every other session ends."""
        st = store(request)
        same_site(request)
        app.login_check_limit.hit(_ip(request))
        used = st.use_link(body.token, "reset", body.password)
        if used is None:
            raise HTTPException(400, "link expired or already used")
        return signed_in_response(st, used[0], {"next": used[1]})

    @api.put("/api/me/password", status_code=204)
    def change_password(body: NewPassword, request: Request):
        uid = signed_in(request)
        same_site(request)
        app.accounts.set_password(uid, body.password)
        return Response(status_code=204)

    @api.get("/api/auth/google")
    def login_google(request: Request, next: str | None = None):
        store(request)
        client_id = os.environ.get("GOOGLE_CLIENT_ID")
        if not client_id:
            raise HTTPException(404, "Not Found")
        state = secrets.token_urlsafe(24)
        response = RedirectResponse(accounts.google_auth_url(client_id, base_url, state), status_code=303)
        response.set_cookie(
            accounts.STATE_COOKIE, f"{state}|{accounts.safe_next(next)}", max_age=600, httponly=True, secure=secure, samesite="lax"
        )
        return response

    @api.get("/api/auth/google/callback")
    def login_google_callback(request: Request, code: str | None = None, state: str | None = None):
        st = store(request)
        expected, _, next_ = (request.cookies.get(accounts.STATE_COOKIE) or "").partition("|")
        try:
            if not code or not state or not expected or not hmac.compare_digest(state, expected):
                raise ValueError("missing or wrong state")
            sub, email = accounts.google_identity(
                os.environ.get("GOOGLE_CLIENT_ID", ""), os.environ.get("GOOGLE_CLIENT_SECRET", ""), base_url, code
            )
        except (ValueError, KeyError, requests.RequestException) as e:
            print(f"Google sign-in failed: {e!r}", file=sys.stderr, flush=True)
            response = RedirectResponse("/login?error=google", status_code=303)
        else:
            response = RedirectResponse(accounts.safe_next(next_), status_code=303)
            set_session(response, st.new_session(st.google_user(sub, email)))
        response.delete_cookie(accounts.STATE_COOKIE)
        return response

    @api.post("/api/auth/logout", status_code=204)
    def logout(request: Request):
        st = store(request)
        same_site(request)
        st.end_session(request.cookies.get(accounts.COOKIE))
        response = Response(status_code=204)
        response.delete_cookie(accounts.COOKIE)
        return response

    @api.get("/api/me")
    def me(request: Request, response: Response):
        """The signed-in user (None when signed out): email, player ("me"), favourite ids."""
        st = store(request)
        token = request.cookies.get(accounts.COOKIE)
        uid = st.user_of_session(token)
        if uid is None:
            return {"user": None}
        st.visit(uid)
        if st.renew(token):
            set_session(response, token)
        p = st.profile(uid)
        return {"user": {
            "email": p["email"], "me": app.me(p["player"]), "favourites": p["favourites"],
            "hasPassword": p["password"], "google": p["google"],
            "admin": p["email"] in admins, "fullAccess": full_access(p["email"]),
        }}

    @api.get("/api/admin/full-access")
    def full_access_list(request: Request):
        """The addresses with full access (the admins excepted: they have it anyway)."""
        return {"emails": admin(request).full_access_list()}

    @api.put("/api/admin/full-access/{email}", status_code=204)
    def grant_full_access(email: str, request: Request):
        st = admin(request)
        same_site(request)
        email = email.strip().lower()
        if not accounts.EMAIL.fullmatch(email):
            raise HTTPException(400, "invalid email")
        st.grant_full_access(email)
        return Response(status_code=204)

    @api.delete("/api/admin/full-access/{email}", status_code=204)
    def revoke_full_access(email: str, request: Request):
        st = admin(request)
        same_site(request)
        st.revoke_full_access(email.strip().lower())
        return Response(status_code=204)

    @api.put("/api/me")
    def set_me(body: MeUpdate, request: Request):
        uid = signed_in(request)
        same_site(request)
        if body.player is not None and app.me(body.player) is None:
            raise HTTPException(404, f"unknown player {body.player}")
        app.accounts.set_player(uid, body.player)
        return {"me": app.me(body.player)}

    @api.delete("/api/me", status_code=204)
    def delete_me(request: Request):
        """Delete the account and everything kept with it."""
        uid = signed_in(request)
        same_site(request)
        app.accounts.delete(uid)
        response = Response(status_code=204)
        response.delete_cookie(accounts.COOKIE)
        return response

    @api.put("/api/me/favourites/{pid}", status_code=204)
    def add_favourite(pid: int, request: Request):
        uid = signed_in(request)
        same_site(request)
        known_player(pid)
        if not app.accounts.add_favourite(uid, pid):
            raise HTTPException(409, f"at most {accounts.MAX_FAVOURITES} favourites")
        return Response(status_code=204)

    @api.delete("/api/me/favourites/{pid}", status_code=204)
    def remove_favourite(pid: int, request: Request):
        uid = signed_in(request)
        same_site(request)
        app.accounts.remove_favourite(uid, pid)
        return Response(status_code=204)

    @api.get("/api/me/players")
    def my_players(request: Request):
        """The favourites' card ("me" first): official → today, this and last week's results, next matches."""
        p = app.accounts.profile(signed_in(request))
        return app.my_players(p["favourites"], p["player"])

    @api.middleware("http")
    async def require_login(request: Request, call_next):
        """With accounts (ACCOUNTS_URL), the data (every /api path but PUBLIC_API) is for signed-in
        users only (data protection); on another address (the old one) there is no session, so none."""
        path = request.url.path
        if app.accounts is not None and path.startswith("/api/") and not any(path == p or path.startswith(p + "/") for p in PUBLIC_API):
            token = request.cookies.get(accounts.COOKIE)
            if not accounts_on(request) or await run_in_threadpool(app.accounts.user_of_session, token) is None:
                return JSONResponse({"detail": "not signed in"}, status_code=401)
        return await call_next(request)

    @api.middleware("http")
    async def time_api(request: Request, call_next):
        """The response time of each API request, by route (/api/players/{pid}/matches)."""
        start = time.perf_counter()
        response = await call_next(request)
        route = request.scope.get("route")
        path = getattr(route, "path", "")
        if request.method == "GET" and path.startswith("/api/") and path != "/api/perf" and response.status_code < 400:
            app.perf.add("api", path, (time.perf_counter() - start) * 1000)
        return response

    @api.post("/api/feedback", status_code=204)
    def feedback(f: Feedback, request: Request):
        app.feedback(f, _ip(request))
        return Response(status_code=204)

    @api.post("/api/perf", status_code=204)
    def perf_sample(sample: PerfSample, request: Request):
        app.perf_limit.hit(_ip(request))
        app.perf.add(sample.kind, sample.page, sample.ms)
        return Response(status_code=204)

    @api.get("/api/perf")
    def perf_summary(days: float = Query(7, gt=0, le=90), authorization: str | None = Header(None)):
        # the report needs PERF_TOKEN (Authorization: Bearer <token>); without one it is off
        token = os.environ.get("PERF_TOKEN")
        if not token:
            raise HTTPException(404, "Not Found")
        if not hmac.compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "wrong token")
        return {"days": days, "rows": app.perf.summary(days)}

    @api.get("/api/meta")
    def meta():
        return app.meta()

    @api.get("/api/players/search")
    def search(q: str, limit: int = Query(20, ge=1, le=100), gender: str | None = Query(None, pattern="^[MF]$")):
        return app.search(q, limit, gender)

    @api.get("/api/players/{pid}")
    def player(pid: int):
        return app.player(pid)

    @api.get("/api/players/{pid}/matches")
    def matches(pid: int, season: int = 0):
        return app.player_matches(pid, season)

    @api.get("/api/players/{pid}/stats")
    def player_stats(pid: int, range: str = "window"):
        return app.player_stats(pid, range)

    @api.get("/api/players/{pid}/predict")
    def predict(pid: int, results: str = "", remove: str = "", add: str = ""):
        return app.predict(pid, results, remove, add)

    @api.get("/api/players/{pid}/move-up")
    def move_up(pid: int):
        return app.move_up(pid)

    @api.get("/api/players/{pid}/career")
    def career(pid: int):
        return app.career(pid)

    @api.get("/api/players/{pid}/h2h/{oid}")
    def h2h(pid: int, oid: int):
        return app.h2h(pid, oid)

    @api.get("/api/players/{pid}/stats/matches")
    def stat_matches(pid: int, key: str, range: str = "window", value: str | None = None):
        return app.stat_matches(pid, range, key, value)

    @api.get("/api/highlights/{key}/{pid}")
    def board_matches(key: str, pid: int, period: str = "year"):
        return app.board_matches(key, pid, period)

    @api.get("/api/highlights")
    def highlights(age: str = ""):
        return app.highlights(age)

    @api.get("/api/rankings")
    def rankings(
        gender: str, list: str = "today", birth: int | None = None, age: str | None = None, canton: str | None = None,
        club: int | None = None, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
        cls: str | None = Query(None, alias="class"),
    ):
        return app.rankings(gender, list, birth, age, canton, club, offset, limit, cls)

    @api.get("/api/players/{pid}/cohort")
    def player_cohort(pid: int):
        return app.player_cohort(pid)

    @api.get("/api/clubs")
    def clubs():
        return app.clubs()

    @api.get("/api/clubs/search")
    def club_search(q: str, limit: int = Query(20, ge=1, le=100)):
        return app.club_search(q, limit)

    @api.get("/api/clubs/{cid}")
    def club(cid: int):
        return app.club(cid)

    @api.get("/api/simulate")
    def simulate(player: int, opponent: int):
        return app.simulate(player, opponent)

    @api.get("/api/tournaments")
    def tournaments(
        from_: str | None = Query(None, alias="from"),
        to: str | None = None,
        q: str | None = None,
        matchType: str | None = None,
        age: str | None = None,
        event: str | None = None,
        fieldMin: str | None = None,
        fieldMax: str | None = None,
        near: str | None = None,
        radius: float | None = Query(None, ge=0),
        canton: str | None = None,
        player: int | None = None,
        sort: str | None = None,
        limit: int = TOURNAMENT_LIMIT,
        offset: int = 0,
        when: str = "upcoming",
        surface: str | None = None,
        places: bool = False,
        suggestFor: int | None = None,
    ):
        return app.tournament_list(
            from_, to, q, matchType, age, event, fieldMin, fieldMax, near, radius, canton, player, sort, limit,
            offset, when, surface, places, suggestFor,
        )

    @api.get("/api/tournaments/search")
    def tournament_search(q: str, limit: int = Query(20, ge=1, le=100)):
        return app.tournament_search(q, limit)

    @api.get("/api/tournaments/{tid}")
    def tournament(tid: int, request: Request):
        return app.tournament(tid, full_access(viewer(request)))

    @api.get("/api/players/{pid}/tournaments")
    def player_tournaments(pid: int):
        return app.player_tournaments(pid)

    @api.get("/api/players/{pid}/tournaments/events/{eid}/outlook")
    def outlook(pid: int, eid: int):
        return app.outlook(pid, eid)

    if static_dir is not None and static_dir.is_dir():
        api.mount("/", SinglePageApp(directory=static_dir, html=True), name="ui")
    return api
