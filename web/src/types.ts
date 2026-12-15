export type Gender = "M" | "F";
export type Result = "win" | "loss";
export type How = "normal" | "walkover" | "retired";
export type MatchType = "interclub" | "tournament" | "abroad" | "club" | "other";
export type Reason = "walkover" | "discarded_loss" | "no_value" | "past";

export interface ScrapeInfo {
  running: boolean;
  last_run: string | null;
  last_error: string | null;
  next_run: string | null;
}

export interface Meta {
  today: string;
  official_date: string;
  next_official: string;
  window_start: string;
  data_updated: string | null;
  scrape?: ScrapeInfo | null;
  tournaments?: { updated: string | null; running: boolean; lastError: string | null } | null;
}

export interface PlayerSummary {
  id: number;
  name: string;
  licence: string | null;
  gender: Gender;
  class_official: string | null;
  class_today: string | null;
}

export interface OfficialRanking {
  date: string;
  class: string | null;
  rank: number | null;
  W: number | null;
  C: number | null;
}

export interface OfficialRanking {
  /** false: not on the list in force, these are the latest list the player was on */
  current?: boolean;
}

export interface FreeValues {
  W: number | null;
  R: number | null;
  C: number | null;
  rank: number | null;
  class: string | null;
}

export interface TodayRanking extends OfficialRanking {
  R: number | null;
  w0: number | null;
  n_matches: number | null;
  note: null | "assigned" | "classified";
  /** assigned value (foreigner): the values the matches would give, for information */
  free: FreeValues | null;
}

export interface HistoryPoint {
  date: string;
  class: string | null;
  rank: number | null;
  W: number | null;
  C: number | null;
}

export interface PlayerDetail {
  id: number;
  name: string;
  licence: string | null;
  gender: Gender;
  /** the clubs of the player's current licence (older servers: missing) */
  clubs?: ClubRef[];
  official: OfficialRanking | null;
  today: TodayRanking | null;
  history: HistoryPoint[];
}

export interface ClubRef {
  id: number;
  name: string | null;
}

/** a club found by name or city (GET /api/clubs/search) */
export interface ClubHit extends ClubRef {
  city: string | null;
  /** of its own tournaments, else of the nearest tournament venue (only in the list of every club) */
  canton?: string | null;
  /** players with a current licence there */
  players: number;
}

export interface ClubPlayer {
  id: number;
  name: string;
  gender: Gender | null;
  /** the licence's age category (A, 18&U, 45+, ...) */
  age: string | null;
  official: { class: string | null; rank: number | null; C: number | null } | null;
  today: { class: string | null; rank: number | null; C: number | null; W: number | null } | null;
}

export interface ClubDetail {
  id: number;
  name: string | null;
  city: string | null;
  /** the strongest first (today's C, else the official one) */
  players: ClubPlayer[];
  /** the tournaments the club organises, the latest first */
  tournaments: (Omit<TournamentSummary, "distanceKm" | "inRange">)[];
}

/** Category and rank on the list in force at a match. */
export interface Standing {
  class: string | null;
  rank: number | null;
}

export interface OpponentRef {
  id: number | null;
  name: string;
  /** category on the list in force at the match */
  class: string | null;
  rank?: number | null;
  /** category on the official list in force, and today's (matches only) */
  class_official?: string | null;
  class_today?: string | null;
  value?: number | null;
}

export interface Match {
  id: number;
  date: string;
  tournament: string | null;
  type: MatchType | string;
  opponent: OpponentRef;
  /** the player at the match */
  own: Standing;
  score: string;
  result: Result;
  how: How;
  /** the chance of winning before the match (none for walkovers or without a model) */
  chance: number | null;
  counted: boolean;
  reason: Reason | null;
  delta_W: number | null;
  delta_C: number | null;
  last_list: string | null;
  drops_after_next_official: boolean;
}

export interface Season {
  start: string;
  end: string;
}

/** C after a day with results, the rank it gets on today's list, and the C each result of that day brings (null: a discarded loss) */
export interface ProgressPoint {
  date: string;
  C: number | null;
  rank: number | null;
  matches: { id: number; delta_C: number | null }[];
}

export interface MatchesResponse {
  /** 0: today's window (what each match counts); 1, 2...: the year windows before it */
  season: number;
  seasons: Season[];
  window: { start: string; end: string; next_official: string };
  matches: Match[];
  /** today's window only: C after each day with results, and the lowest C of each category */
  progress: { points: ProgressPoint[]; thresholds: { class: string; C: number | null }[] } | null;
}

export interface SimState {
  W: number | null;
  C: number | null;
  rank: number | null;
  class: string | null;
}

export interface SimSide {
  before: SimState;
  win: SimState;
  loss: SimState;
}

export interface PredictResponse {
  before: SimState;
  after: SimState;
  /** played matches left out, results added (made up and against players) */
  removed: number;
  added: number;
}

export interface SimulateResponse {
  player: SimSide;
  opponent: SimSide;
  /** the player's chance of beating the opponent (none without a model) */
  chance: number | null;
}

export interface WL {
  won: number;
  lost: number;
}

export interface NotableMatch {
  date: string;
  tournament: string | null;
  opponent: OpponentRef;
  opponent_value: number | null;
  score: string;
}

export interface Stats {
  range: string;
  years: number[];
  matches: {
    played: number;
    won: number;
    lost: number;
    walkovers_won: number;
    walkovers_lost: number;
    retired_won: number;
    retired_lost: number;
  };
  sets: WL;
  games: WL;
  two_sets: WL;
  three_sets: WL;
  after_first_set: {
    won_first: { played: number; won: number };
    lost_first: { played: number; won: number };
  };
  deciding_set: WL;
  match_tiebreak: WL;
  tiebreaks: WL;
  sets_7_5: WL;
  bagels: { given: number; received: number };
  breadsticks: { given: number; received: number };
  streak: {
    current: number;
    current_type: Result | null;
    longest_win: number;
    longest_loss: number;
  };
  by_relation: (WL & { relation: "higher" | "same" | "lower" | "unknown" })[];
  by_class: (WL & { class: string | null })[];
  by_type: (WL & { type: string })[];
  by_year: (WL & { year: number })[];
  by_month: (WL & { month: string })[];
  best_wins: NotableMatch[];
  worst_losses: NotableMatch[];
  /** class: on today's list */
  opponents: (WL & { id: number | null; name: string; last_date: string; class: string | null })[];
}

/** A match in a popup list (the matches behind a statistic or a leaderboard row). */
export interface ListedMatch {
  date: string;
  tournament: string | null;
  opponent: OpponentRef;
  own: Standing;
  score: string;
  result: Result;
  how: How;
  /** from a tournament draw, not yet among the official results (the home page's favourites) */
  draw?: boolean;
}

export interface CareerWin {
  date: string;
  tournament: string | null;
  opponent: OpponentRef;
  own: Standing;
  score: string;
  result: "win" | "loss";
  opponent_value?: number | null;
  /** best wins by today's ranking: the opponent's standing at the match (`opponent` has today's) */
  opponent_then?: Standing;
}

export interface Career {
  matches: number;
  won: number;
  lost: number;
  first_year: number | null;
  last_year: number | null;
  /** years with matches */
  seasons: number;
  /** the wins against the strongest opponents (W then), the strongest first */
  best_wins: CareerWin[];
  /** the first win against each category (N1 to R8) */
  first_wins: CareerWin[];
  /** tournaments, and interclub leagues and other unnumbered competitions per year */
  competitions: number;
  /** the best standing on a published list (category, then rank) */
  best_class: { class: string | null; rank: number | null; date: string } | null;
  /** the strongest opponent played (no walkover), by the category at the match */
  strongest_then: CareerWin | null;
  /** the wins against the opponents best ranked today (each once), the strongest first */
  best_wins_now: CareerWin[];
}

export interface MoveUp {
  class: string;
  target: string;
  C: number;
  /** the lowest C in the target category */
  need: number;
  max_wins: number;
  levels: {
    class: string;
    /** wins needed against a player at that percentile of W (null: more than max_wins) */
    opponents: { percentile: number; W: number; wins: number | null }[];
  }[];
}

export interface PersonRef {
  id: number;
  name: string;
}

export type BoardKey = "tiebreaks" | "longest_super_tiebreak" | "biggest_upset" | "three_sets" | "bagels" | "streak";

export interface BoardRow {
  player: PersonRef & { class: string | null };
  value: number;
  won?: number;
  lost?: number;
  start?: string;
  end?: string;
  ongoing?: boolean;
  score?: string; // longest match tiebreak: the player's points first; biggest upset: the match's
  date?: string;
  opponent?: PersonRef & { class: string }; // biggest upset: the beaten player, category then
}

export interface Upset {
  gender: string;
  group: HlGroup;
  date: string;
  winner: PersonRef & { class: string; W: number | null };
  loser: PersonRef & { class: string; W: number | null };
  levels: number;
  score: string;
  C: number | null; // what the win brings the winner today
  chance: number | null; // the winner's chance before the match
}

export type HlGroup = "N1-R3" | "R4-R9";
/** the junior filter of the highlights ("" = everyone) */
export type HlAge = "" | "U18" | "U16" | "U14" | "U12" | "U10";

export interface ListPoint {
  class: string;
  rank: number | null;
  C: number | null;
}

export interface Mover {
  gender: string;
  group: HlGroup;
  player: PersonRef;
  from: ListPoint;
  to: ListPoint;
  levels: number;
  gain: number | null;
  won: number;
  lost: number;
}

export interface MoverList {
  from: string;
  to: string;
  players: Mover[];
}

export interface Leaderboards {
  since: string;
  min_played: Partial<Record<BoardKey, number>>;
  players: Record<string, Record<HlGroup, Record<BoardKey, BoardRow[]>>>;
}

export interface Highlights {
  /** the last 12 months, and all time (all) */
  leaderboards: Leaderboards & { all?: Leaderboards };
  upsets: { from: string; to: string; matches: Upset[] };
  movers: { today: MoverList; season?: MoverList };
}

// ---------- Tournaments ----------

export interface TournamentEvent {
  id: number;
  matchType: number;
  age: number;
  lower: string | null;
  upper: string | null;
  competition: string | null;
  players: number;
  inRange: number | null;
  registrationOpen: boolean | null;
  hasDraw: boolean;
  /** Parsed age category (null/absent when unknown or on an older server). */
  ageInfo?: AgeInfo | null;
}

/** An age category: actives, juniors up to `max` ("U16"), or seniors with the men's and women's limits. */
export interface AgeInfo {
  id: number;
  kind: "actives" | "juniors" | "seniors" | string;
  men?: number | null;
  women?: number | null;
  max?: number | null;
}

export type TournamentWhen = "upcoming" | "live" | "past";

export interface TournamentSummary {
  id: number;
  name: string;
  city: string | null;
  canton: string | null;
  dateBegin: string;
  dateEnd: string;
  status: number;
  distanceKm: number | null;
  players: number;
  inRange: number | null;
  surface?: string | null;
  /** the entry fee's first amount (CHF; null: not given) and its text */
  fee?: number | null;
  entryFee?: string | null;
}

/** a tournament found by name (GET /api/tournaments/search) */
export type TournamentHit = Pick<TournamentSummary, "id" | "name" | "city" | "canton" | "dateBegin" | "dateEnd">;

export interface TournamentListItem extends TournamentSummary {
  events: TournamentEvent[];
}

export interface TournamentOptions {
  matchTypes: number[];
  /** AgeInfo items; plain ids on an older server. */
  ages: (AgeInfo | number)[];
  surfaces?: string[];
  cantons: string[];
  cities: string[];
}

/** a tournament on the map */
export interface TournamentPlace extends Omit<TournamentSummary, "distanceKm" | "players" | "inRange"> {
  lat: number;
  lon: number;
}

export interface TournamentList {
  total: number;
  tournaments: TournamentListItem[];
  /** every matching tournament with a place, asked with places=true */
  places?: TournamentPlace[];
  options: TournamentOptions;
  updated: string | null;
}

export interface DrawPlayer {
  personId: number | null;
  name: string | null;
  class: string | null;
  /** a player who asked not to be shown: no name, no link */
  hidden?: boolean;
  /** a junior in a juniors' event: the class only */
  masked?: boolean;
}

export interface DrawMatch {
  slot: number;
  a: DrawPlayer[];
  b: DrawPlayer[];
  winner: 1 | 2 | null;
  score: string | null;
  walkover: boolean;
  date: string | null;
}

export interface DrawRound {
  round: number;
  matches: DrawMatch[];
}

export interface RegisteredPlayer {
  personId: number | null;
  licence: string | null;
  /** null when masked */
  name: string | null;
  class: string | null;
  officialClass: string | null;
  C: number | null;
  /** a junior in a juniors' event: the classes only (no name, licence, link or C) */
  masked?: boolean;
}

export interface TournamentEventDetail {
  id: number;
  matchType: number;
  age: number;
  lower: string | null;
  upper: string | null;
  competition: string | null;
  dateFrom: string | null;
  dateTo: string | null;
  registrationOpen: boolean | null;
  pdfUrl: string | null;
  ageInfo?: AgeInfo | null;
  applicants: number | null;
  players: RegisteredPlayer[];
  draw: { rounds: DrawRound[] } | null;
  /** a juniors' event seen without full access: the players' classes only */
  masked?: boolean;
}

export interface TournamentDetail {
  id: number;
  name: string;
  city: string | null;
  canton: string | null;
  dateBegin: string;
  dateEnd: string;
  drawingTime: string | null;
  status: number;
  surface: string | null;
  place: string | null;
  category: string | null;
  selection: string | null;
  entryFee: string | null;
  organiser: string | null;
  email: string | null;
  phone: string | null;
  homePage: string | null;
  /** the organiser's text: HTML reduced to text, emphasis, lists and links by the server */
  news: string | null;
  /** the official balls, e.g. "Head Tour" */
  balls: string | null;
  mytennisUrl: string | null;
  events: TournamentEventDetail[];
}

export interface PlayerTournamentEntry {
  tournament: TournamentSummary;
  event: TournamentEvent;
}

export interface PastResult {
  round: number;
  opponent: DrawPlayer[];
  win: boolean | null; // null: winner unknown
  score: string | null;
  walkover: boolean;
}

export interface PlayerTournaments {
  registered: PlayerTournamentEntry[];
  past: (PlayerTournamentEntry & { reached: number | null; results: PastResult[] })[];
}

export interface OutlookOpponent {
  personId: number | null;
  name: string;
  class: string | null;
  W: number | null;
  chance: number | null;
  gainWin: number | null;
  lossLoss: number | null;
}

export interface Outlook {
  field: { count: number; medianW: number | null; topW: number | null; inRange: number | null };
  opponents: OutlookOpponent[];
  // null when no opponent has a value
  /** rounds the player plays (round: 1 = final), the chance to reach each and his change of C if he goes out there; title: its chance and change of C */
  expected: {
    gain: number | null;
    rounds: { round: number; reach: number; ifOut: number | null }[];
    title: number;
    ifTitle: number | null;
  } | null;
}

/** An account's player ("me"): what the filters start from. */
export interface MePlayer {
  id: number;
  name: string;
  gender: string | null;
  /** the licence's age category (A, 18&U, 45+, ...) */
  age: string | null;
  /** the birth year (from the licence number) */
  birth: number | null;
  /** today's class, else the official one */
  class: string | null;
  group: HlGroup | null;
  juniorAge: HlAge | null;
  officialClass: string | null;
  /** the Tournaments page's filters of the events open to this player ("Ouverts à moi") */
  openTo: { matchType: string | null; age: string | null; event: string | null };
  /** his clubs with a place: "Près de" offers them */
  clubs: { name: string | null; city: string }[];
  /** every club of his licences: the Clubs page lists them first */
  clubIds: number[];
}

export interface User {
  email: string;
  me: MePlayer | null;
  favourites: number[];
  hasPassword: boolean;
  /** signs in with Google too */
  google: boolean;
  /** gives full access to other addresses (ADMIN_EMAILS) */
  admin?: boolean;
  /** sees the juniors' names in juniors' events */
  fullAccess?: boolean;
}

/** an address given full access by an admin */
export interface FullAccessEntry {
  email: string;
  /** seconds since 1970 */
  added: number;
  /** an account with this address exists (verified) */
  account: boolean;
}

/** A player on the "My favourites" card: "me" first, then the favourites. */
export interface MyPlayer {
  id: number;
  name: string;
  me: boolean;
  official: { class: string | null; rank: number | null; C: number | null } | null;
  today: { W: number | null; C: number | null; rank: number | null; class: string | null } | null;
  /** results since `since`, the latest first (at most 5; nMatches in all): the official ones,
   * then those of the draws not yet among them */
  matches: ListedMatch[];
  nMatches: number;
  /** matches still to play in the draws against a known opponent, the earliest first (at most 2) */
  next: NextMatch[];
}

export interface NextMatch {
  /** null when the draw has no date */
  date: string | null;
  tournament: { id: number; name: string | null };
  /** 1 = final; null in pools */
  round: number | null;
  opponent: OpponentRef;
}

export interface MyPlayers {
  /** the Monday of the previous week */
  since: string;
  players: MyPlayer[];
}

// ---------- Rankings ----------

/** GET /api/rankings: a list of one gender, filtered, each player's place among those kept */
export interface Rankings {
  /** "today" (calculated) or a published list's date */
  list: string;
  /** the lists to choose from: "today", then the published ones, the latest first */
  lists: string[];
  births: number[];
  ages: string[];
  cantons: string[];
  club: { id: number; name: string | null } | null;
  /** the list the progression compares with (none: the oldest) */
  before: string | null;
  total: number;
  players: {
    place: number;
    id: number;
    name: string;
    class: string | null;
    rank: number | null;
    /** the place among the same filter on the list before (none: not on it) */
    before: number | null;
    age: string | null;
    birth: number | null;
    club: string | null;
  }[];
}

/** GET /api/players/{id}/cohort: the place among the players born the same year (same gender) on
 * each published list and today's */
export interface PlayerCohort {
  birth: number | null;
  gender: string | null;
  ranks: { date: string; place: number; of: number }[];
}
