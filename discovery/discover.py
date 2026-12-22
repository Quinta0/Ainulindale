#!/usr/bin/env python3
"""
Ainulindale discovery orchestrator.

Runs inside the Explo container (python 3.12, stdlib only) and drives the Explo
binary instead of Explo's built-in cron. One idempotent "tick" does this:

  1. Preflight   make sure slskd is actually logged in to Soulseek, otherwise
                 Explo would silently fall back to YouTube for the whole week.
  2. ListenBrainz  import Weekly Exploration, but only if ListenBrainz has
                 published a playlist we have not imported yet.
  3. Mixes       build our own daily / weekly / monthly discovery playlists from
                 ListenBrainz data (similar artists, popularity) and hand them to
                 Explo as "custom" playlists. Lookups are cached in SQLite.
  4. Prune       keep the newest N playlists per source, remove older ones
                 and their files; starred / playlisted tracks are rescued.

Because every step checks state first, the tick can run as often as you like
and after any restart without ever producing duplicates.

Usage:  discover.py run | status | prune [--dry-run] | preview [daily|weekly|monthly|fresh|deepcuts|bridges|echoes]
                    | radio <navidrome song id> [... up to 5] | fill <playlist name>
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import fcntl
import functools
import hashlib
import itertools
import json
import math
import os
import random
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

# --------------------------------------------------------------------------
# Configuration (all from environment, see .env.example)
# --------------------------------------------------------------------------


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_bool(name: str, default: bool) -> bool:
    v = env(name)
    return default if v == "" else v.lower() in ("1", "true", "yes", "on")


def env_int(name: str, default: int) -> int:
    try:
        return int(env(name, str(default)))
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(env(name, str(default)))
    except ValueError:
        return default


CONFIG_DIR = env("WEB_DATA_PATH", "/opt/explo/config")  # Explo reads its playlist cache from here
DATA_DIR = env("DOWNLOAD_DIR", "/data")
SLSKD_DIR = env("SLSKD_DIR", "/slskd")
EXPLO_BIN = env("EXPLO_BIN", "/opt/explo/explo")
EXPLO_ENV = env("WEB_ENV_PATH", "/opt/explo/.env")
STATE_FILE = os.path.join(CONFIG_DIR, "ainulindale-state.json")
LOCK_FILE = os.path.join(CONFIG_DIR, "ainulindale.lock")
KEEPERS_DIR = os.path.join(DATA_DIR, "Keepers")

LB_USER = env("LISTENBRAINZ_USER")
LB_TOKEN = env("LISTENBRAINZ_USER_TOKEN")
LB_ENABLED = env_bool("LISTENBRAINZ_ENABLED", True)
LB_MAX_ATTEMPTS = env_int("LISTENBRAINZ_MAX_ATTEMPTS", 3)

DB_FILE = os.path.join(CONFIG_DIR, "ainulindale.db")  # ListenBrainz/MusicBrainz cache + pick history
DISCOVERY_MIXES = env("DISCOVERY_MIXES", "weekly")  # e.g. daily,weekly:40,monthly
AVOID_TAGS = {t.strip().lower() for t in env("DISCOVERY_AVOID_TAGS").split(",") if t.strip()}
PREFER_TAGS = {t.strip().lower() for t in env("DISCOVERY_PREFER_TAGS").split(",") if t.strip()}
ARTIST_COOLDOWN_DAYS = env_int("DISCOVERY_ARTIST_COOLDOWN_DAYS", 90)  # a recommended artist rests this long

POPULARITY_PENALTY = max(0.0, env_float("DISCOVERY_POPULARITY_PENALTY", 0.3))  # see similar_artists; 0 = off

NAVIDROME_URL = env("SYSTEM_URL").rstrip("/")
NAVIDROME_USER = env("SYSTEM_USERNAME")
NAVIDROME_PASS = env("SYSTEM_PASSWORD")

SLSKD_URL = env("SLSKD_URL").rstrip("/")
SLSKD_API_KEY = env("SLSKD_API_KEY")
USES_SLSKD = "slskd" in env("DOWNLOAD_SERVICES", "slskd,youtube").split(",")
REQUIRE_SLSKD = env_bool("REQUIRE_SLSKD", True)
SLSKD_WAIT_MIN = env_int("SLSKD_WAIT_MINUTES", 10)

KEEP_WEEKS = max(1, env_int("KEEP_WEEKS", 2))
PRUNE_FILES = env_bool("PRUNE_FILES", True)
KEEP_FAVOURITES = env_bool("KEEP_FAVOURITES", True)
PRUNE_LEGACY_JAMS = env_bool("PRUNE_LEGACY_JAMS", False)
EXPLO_TIMEOUT_MIN = env_int("EXPLO_TIMEOUT_MINUTES", 480)

USER_AGENT = "Ainulindale/2.4 ( https://github.com/Quinta0/Ainulindale )"  # the format LB and MB ask for
AUDIO_EXT = {".flac", ".wav", ".mp3", ".m4a", ".ogg", ".opus", ".aac", ".wma", ".aiff", ".ape"}


def log(msg: str) -> None:
    print(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} [ainulindale] {msg}", flush=True)


# --------------------------------------------------------------------------
# Small HTTP helper
# --------------------------------------------------------------------------


class HttpError(Exception):
    pass


def http_json(url, *, method="GET", headers=None, params=None, timeout=20, retries=2, allow_empty=False, body=None):
    if params:
        url = f"{url}{'&' if '?' in url else '?'}{urllib.parse.urlencode(params)}"
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if body is not None:
        hdrs["Content-Type"] = "application/json"
    hdrs.update(headers or {})
    last = None
    for attempt in range(retries + 1):
        try:
            data = json.dumps(body).encode() if body is not None else b"" if method in ("PUT", "POST") else None
            req = urllib.request.Request(url, method=method, headers=hdrs, data=data)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            if not raw.strip():
                if allow_empty:
                    return None
                raise HttpError("empty response")
            return json.loads(raw)
        except urllib.error.HTTPError as e:
            last = HttpError(f"HTTP {e.code} from {urllib.parse.urlsplit(url).netloc}")
            if e.code in (400, 401, 403, 404):
                break
            if e.code == 429 and attempt < retries:  # LB sends X-RateLimit-Reset-In, others Retry-After
                wait = e.headers.get("Retry-After") or e.headers.get("X-RateLimit-Reset-In") or ""
                time.sleep(min(int(wait), 60) if wait.isdigit() else 0)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            last = HttpError(f"{type(e).__name__}: {e}")
        if attempt < retries:
            time.sleep(3 * (attempt + 1))
    raise last


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    state.setdefault("listenbrainz", {})
    state.setdefault("mixes", {})
    state.pop("lastfm", None)  # pre-2.1 state
    return state


def save_state(state: dict) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def iso_week(d: dt.date | None = None) -> tuple[int, int]:
    y, w, _ = (d or dt.date.today()).isocalendar()
    return y, w


def week_key(d: dt.date | None = None) -> str:
    y, w = iso_week(d)
    return f"{y}-W{w:02d}"


# --------------------------------------------------------------------------
# slskd
# --------------------------------------------------------------------------


class Slskd:
    def __init__(self, url: str, key: str):
        self.url, self.key = url, key

    def server_state(self) -> dict:
        return http_json(f"{self.url}/api/v0/server", headers={"X-API-Key": self.key}, timeout=10, retries=0)

    def wait_until_logged_in(self, minutes: int) -> bool:
        """True once slskd reports Connected+LoggedIn. Only watches: forcing reconnects resets slskd's own
        backoff and gets this IP ignored by the Soulseek server (see slskd/healthcheck.sh)."""
        deadline = time.monotonic() + minutes * 60
        while True:
            try:
                st = self.server_state()
                if st.get("isConnected") and st.get("isLoggedIn"):
                    return True
            except HttpError as e:
                log(f"slskd not reachable at {self.url}: {e}")
            if time.monotonic() >= deadline:
                return False
            time.sleep(20)


def slskd_ready() -> bool:
    if not USES_SLSKD:
        return True
    if not (SLSKD_URL and SLSKD_API_KEY):
        log("SLSKD_URL / SLSKD_API_KEY not set, skipping slskd preflight")
        return True
    if Slskd(SLSKD_URL, SLSKD_API_KEY).wait_until_logged_in(SLSKD_WAIT_MIN):
        return True
    if REQUIRE_SLSKD:
        log(f"slskd did not log in to Soulseek within {SLSKD_WAIT_MIN} min. Skipping this run so the week "
            "is not filled with YouTube rips; the next tick will retry.")
        return False
    log("slskd is not logged in, continuing anyway because REQUIRE_SLSKD=false")
    return True


# --------------------------------------------------------------------------
# ListenBrainz
# --------------------------------------------------------------------------

JSPF_PLAYLIST = "https://musicbrainz.org/doc/jspf#playlist"


def lb_latest_playlist(user: str, patch: str = "weekly-exploration") -> dict | None:
    """Newest 'created for you' playlist of the given type: {'mbid', 'date', 'title'} or None."""
    headers = {"Authorization": f"Token {LB_TOKEN}"} if LB_TOKEN else {}
    best = None
    offset = 0
    while True:
        page = http_json(
            f"https://api.listenbrainz.org/1/user/{urllib.parse.quote(user)}/playlists/createdfor",
            params={"count": 50, "offset": offset}, headers=headers, timeout=30)
        items = page.get("playlists", [])
        for item in items:
            pl = item.get("playlist", {})
            meta = pl.get("extension", {}).get(JSPF_PLAYLIST, {}).get("additional_metadata", {})
            if meta.get("algorithm_metadata", {}).get("source_patch") != patch:
                continue
            date = pl.get("date", "")
            if best is None or date > best["date"]:
                best = {"mbid": pl.get("identifier", "").rstrip("/").rsplit("/", 1)[-1],
                        "date": date, "title": pl.get("title", "")}
        offset += len(items)
        if not items or offset >= page.get("playlist_count", 0):
            return best


def lb_is_fresh(state: dict) -> bool:
    """Has a ListenBrainz playlist published in the last 7 days been imported?"""
    date = state["listenbrainz"].get("imported_date", "")
    try:
        published = dt.datetime.fromisoformat(date.replace("Z", "+00:00"))
    except ValueError:
        return False
    return dt.datetime.now(dt.timezone.utc) - published < dt.timedelta(days=7)


# --------------------------------------------------------------------------
# Discovery mixes: our own recommendations, built from ListenBrainz data
# --------------------------------------------------------------------------
#
# seeds (artists you play) -> similar artists, hop after hop -> minus artists you
# already know -> one track each (+ whole albums on the slower mixes).
# The slower the mix, the further it walks from your seeds and the less obvious
# the tracks it takes: daily stays close, monthly wanders.

LB_API = "https://api.listenbrainz.org/1"
LB_SIMILAR = "https://labs.api.listenbrainz.org/similar-artists/json"
LB_SIMILAR_ALGO = "session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30"
MB_API = "https://musicbrainz.org/ws/2"
LB_SIMILAR_REC = "https://labs.api.listenbrainz.org/similar-recordings/json"
LB_SIMILAR_REC_ALGO = "session_based_days_7500_session_300_contribution_5_threshold_15_limit_50_skip_30"


class Mix:
    def __init__(self, name, period, tracks, seed_range, seeds, hops, rank, albums, sharp=1.0):
        self.name, self.period, self.tracks = name, period, tracks
        self.seed_range, self.seeds = seed_range, seeds  # LB stats range, how many seed artists to draw
        self.hops = hops      # (min, max) distance from your seeds a pick may come from
        self.rank = rank      # slice of an artist's most played tracks to pick from: (0, 3) = the hits
        self.albums = albums  # whole albums added on top of the single tracks
        self.sharp = sharp    # picks are drawn by score^sharp: 2 keeps to the best matches, 1 wanders

    def slot(self, d: dt.date | None = None) -> tuple[int, int, str]:
        d = d or dt.date.today()
        if self.period == "day":
            return d.year, d.timetuple().tm_yday, "Day"
        if self.period == "month":
            return d.year, d.month, "Month"
        return (*iso_week(d), "Week")

    def ids(self, d: dt.date | None = None) -> tuple[str, str]:
        y, n, unit = self.slot(d)
        # digits only after the prefix: Explo title-cases the id to build the download folder name
        return f"custom-{self.name}-{y}-{n}", f"Discovery-{self.name.title()}-{y}-{unit}{n}"


PRESETS = {
    "daily": Mix("daily", "day", 15, "week", 8, (1, 1), (0, 3), 0, 2.0),
    "weekly": Mix("weekly", "week", 30, "month", 12, (1, 2), (0, 10), 1, 1.5),
    "monthly": Mix("monthly", "month", 40, "half_yearly", 15, (2, 3), (3, 25), 2),
    # not discovery walks, built by build_fresh / build_deepcuts / build_bridges below
    "fresh": Mix("fresh", "week", 40, "all_time", 0, (0, 0), (0, 0), 0),           # new releases, whole
    "deepcuts": Mix("deepcuts", "month", 25, "all_time", 35, (0, 0), (0, 30), 0),  # unheard, by artists you play
    "bridges": Mix("bridges", "week", 20, "all_time", 40, (1, 1), (0, 10), 0),     # between two far apart tastes
    "echoes": Mix("echoes", "week", 25, "week", 20, (0, 0), (0, 0), 0),            # songs like your songs
}


def configured_mixes() -> list[Mix]:
    out = []
    for item in DISCOVERY_MIXES.lower().split(","):
        name, _, n = item.strip().partition(":")
        if name in ("", "off", "none"):
            continue
        if name not in PRESETS:
            log(f"DISCOVERY_MIXES: unknown mix '{name}' ({', '.join(PRESETS)})")
            continue
        p = PRESETS[name]
        out.append(Mix(p.name, p.period, int(n) if n.isdigit() else p.tracks, p.seed_range, p.seeds,
                       p.hops, p.rank, p.albums, p.sharp))
    return out


def title_key(title: str) -> str:
    """'Closer (Remastered 2011)' and 'closer' are the same song."""
    return re.sub(r"[^\w]+", "", re.sub(r"\s*[(\[].*?[)\]]", "", title.lower()))


def track_key(artist: str, title: str) -> str:
    return re.sub(r"[^\w]+", "", f"{artist}|{title}".lower(), flags=re.UNICODE)


def name_key(name: str) -> str:
    """'The Sigur Rós' and 'sigur ros' are the same artist."""
    s = "".join(c for c in unicodedata.normalize("NFKD", name.lower()) if not unicodedata.combining(c))
    return re.sub(r"[^\w]+", "", re.sub(r"^the\s+", "", s))


def tag_hit(tags: set[str], wanted: set[str]) -> bool:
    """'metal' matches 'black metal' and 'post-metal', not 'metalcore'."""
    return any(re.search(rf"\b{re.escape(w)}\b", t) for w in wanted for t in tags)


_db = None


def db():
    global _db
    if _db is None:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        # the web UI reads it from its request threads; sqlite3 serialises access to a shared connection
        _db = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
        _db.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = NORMAL;
            CREATE TABLE IF NOT EXISTS cache (url TEXT PRIMARY KEY, at REAL, body TEXT);
            CREATE TABLE IF NOT EXISTS picks (kind TEXT, id TEXT, at REAL, PRIMARY KEY (kind, id));
            CREATE TABLE IF NOT EXISTS trials (artist TEXT, mix TEXT, root TEXT, at REAL, tracks INTEGER);
            CREATE TABLE IF NOT EXISTS why (playlist TEXT, title TEXT, why TEXT, at REAL, PRIMARY KEY (playlist, title));
        """)
        try:  # n = how many times it was picked; pre-2.2 databases lack it
            _db.execute("ALTER TABLE picks ADD COLUMN n INTEGER NOT NULL DEFAULT 1")
        except sqlite3.OperationalError:
            pass
        _db.execute("DELETE FROM cache WHERE at < ?", (time.time() - 365 * 86400,))
        _db.execute("DELETE FROM why WHERE at < ?", (time.time() - 400 * 86400,))
        _db.commit()
    return _db


_last_call: dict[str, float] = {}


def pace(url: str) -> None:
    """LB and MB both ask for at most one call per second, per host: wait only what is left of it."""
    host = urllib.parse.urlsplit(url).netloc
    wait = _last_call.get(host, 0) + 1 - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_call[host] = time.monotonic()


def cached(url: str, ttl_days: float, body=None, **params):
    """GET (POST with a body) with a SQLite cache. A stale copy beats nothing when the service is down."""
    key = f"{url}?{urllib.parse.urlencode(sorted(params.items()))}"
    if body is not None:
        key += "#" + hashlib.md5(json.dumps(body, sort_keys=True).encode()).hexdigest()
    row = db().execute("SELECT at, body FROM cache WHERE url = ?", (key,)).fetchone()
    if row and row[1] == "null":  # ListenBrainz now and then answers nothing for something it knows
        ttl_days = min(ttl_days, 1)
    if row and time.time() - row[0] < ttl_days * 86400:
        return json.loads(row[1])
    headers = {"Authorization": f"Token {LB_TOKEN}"} if LB_TOKEN and "listenbrainz.org" in url else {}
    pace(url)
    try:
        data = http_json(url, params=params, headers=headers, timeout=30, allow_empty=True, body=body,
                         method="GET" if body is None else "POST")
    except HttpError:
        if row:
            return json.loads(row[1])
        raise
    db().execute("INSERT OR REPLACE INTO cache VALUES (?, ?, ?)", (key, time.time(), json.dumps(data)))
    db().commit()
    return data


def weighted_sample(weights: dict, k: int, rng: random.Random) -> list:
    """k distinct keys, likelier the heavier they are (Efraimidis-Spirakis: one key u^(1/w) each, take the top k)."""
    return sorted(weights, key=lambda key: rng.random() ** (1 / max(weights[key], 1e-9)), reverse=True)[:k]


def lb_top_artists(rng_name: str, count: int = 100, offset: int = 0) -> list[dict]:
    data = cached(f"{LB_API}/stats/user/{urllib.parse.quote(LB_USER)}/artists", 1,
                  range=rng_name, count=count, offset=offset)
    return (data or {}).get("payload", {}).get("artists", [])


def popularity(mbids: list[str]) -> dict[str, int]:
    """Listens per artist on all of ListenBrainz. Empty when it does not answer: then nothing is corrected."""
    if not (POPULARITY_PENALTY and mbids):
        return {}
    try:
        rows = cached(f"{LB_API}/popularity/artist", 30, body={"artist_mbids": sorted(mbids)}) or []
    except HttpError as e:
        log(f"discovery: no artist popularity ({e}); famous artists are not held back this time")
        return {}
    return {r["artist_mbid"]: r["total_listen_count"] for r in rows if r.get("total_listen_count")}


def similar_artists(mbid: str, limit: int = 40) -> list[tuple[str, str, float]]:
    """(mbid, name, similarity 0..1) for one artist, best first (ListenBrainz gives up to 100).
    The raw score counts shared sessions, so whoever everybody plays is "similar" to everyone (jazz, metal and
    afrobeat all lead to Radiohead). Divided by listens^POPULARITY_PENALTY, what is particular to this artist wins."""
    rows = [(a["artist_mbid"], a.get("name", ""), float(a.get("score") or 0))
            for a in cached(LB_SIMILAR, 30, artist_mbids=mbid, algorithm=LB_SIMILAR_ALGO) or []
            if a.get("artist_mbid") and a["artist_mbid"] != mbid]
    if pop := popularity([m for m, *_ in rows]):
        usual = sorted(pop.values())[len(pop) // 2]  # for the few without a count
        # the floor keeps a handful of listens from looking like a perfect match
        rows = [(m, n, s / max(pop.get(m, usual), 100_000) ** POPULARITY_PENALTY) for m, n, s in rows]
        rows.sort(key=lambda r: r[2], reverse=True)
    top = max((s for *_, s in rows), default=0) or 1
    return [(m, n, s / top) for m, n, s in rows[:limit]]


# ponytail: title/length heuristic; an "Intro" that is a real song, or a sub-minute grindcore track, is lost
JUNK_TAG = re.compile(r"[(\[]\s*[^)\]]*\b(live|remix|demo|karaoke|instrumental|commentary)\b|"
                      r"\s[-–]\s.*\b(live|remix|demo|karaoke|instrumental)\b", re.I)
JUNK_TITLE = re.compile(r"^(intro|outro|interlude|skit|prelude)\b", re.I)


def is_junk(r: dict) -> bool:
    """Popularity and session lists are full of skits, intros, live takes and remixes: not a song to discover by."""
    title = r.get("recording_name", "")
    return bool(JUNK_TAG.search(title) or JUNK_TITLE.match(title.strip())
                or 0 < (r.get("length") or 0) < 60_000)


def similar_recordings(mbid: str) -> list[dict]:
    """Songs played in the same listening sessions as this one, best first (up to 100). Empty for songs with
    few listens, and for a recording MBID that is not the one ListenBrainz files the song under."""
    return [r for r in cached(LB_SIMILAR_REC, 30, recording_mbids=mbid, algorithm=LB_SIMILAR_REC_ALGO) or []
            if r.get("recording_mbid") and r["recording_mbid"] != mbid and not is_junk(r)]


def recording_artists(mbids: list[str]) -> dict[str, list[str]]:
    """Recording MBID -> its artists' MBIDs (similar-recordings leaves them out), 50 per ListenBrainz call."""
    out: dict[str, list[str]] = {}
    for i in range(0, len(mbids), 50):
        data = cached(f"{LB_API}/metadata/recording/", 365, recording_mbids=",".join(sorted(mbids[i:i + 50])),
                      inc="artist") or {}
        out.update({m: [a["artist_mbid"] for a in (v.get("artist") or {}).get("artists", []) if a.get("artist_mbid")]
                    for m, v in data.items()})
    return out


def top_recordings(mbid: str) -> list[dict]:
    return [r for r in cached(f"{LB_API}/popularity/top-recordings-for-artist/{mbid}", 30) or [] if not is_junk(r)]


def top_album(mbid: str) -> dict | None:
    groups = cached(f"{LB_API}/popularity/top-release-groups-for-artist/{mbid}", 30) or []
    for g in groups:
        rg = g.get("release_group", {})
        if rg.get("type") == "Album" and rg.get("caa_release_mbid"):
            return g
    return None


def album_tracks(release_mbid: str) -> list[dict]:
    rel = cached(f"{MB_API}/release/{release_mbid}", 365, inc="recordings", fmt="json") or {}
    return [t for m in rel.get("media", []) for t in m.get("tracks", [])]


def mb_artist_id(name: str) -> str:
    """MusicBrainz's id for an artist name, for files tagged without one: only a certain match (score 100,
    and the exact name when several reach it), never a guess."""
    if not name:
        return ""
    q = '"' + re.sub(r'(["\\])', r"\\\1", name) + '"'  # name, sort name and aliases
    hits = [a for a in (cached(f"{MB_API}/artist", 90, query=q, fmt="json", limit=5) or {}).get("artists", [])
            if a.get("score") == 100]
    exact = [a for a in hits if name_key(a.get("name", "")) == name_key(name)]
    return (exact or hits)[0]["id"] if len(exact) == 1 or len(hits) == 1 else ""


def artist_tags(mbid: str) -> set[str]:
    a = cached(f"{MB_API}/artist/{mbid}", 90, inc="tags+genres", fmt="json") or {}
    return {t["name"].lower() for t in a.get("tags", []) + a.get("genres", []) if t.get("name")}


def all_time_artists() -> list[dict]:
    """Up to 5000 artists you have played, with listen counts (cached for a day)."""
    out: list[dict] = []
    for page in range(5):
        artists = lb_top_artists("all_time", 1000, page * 1000)
        out += artists
        if len(artists) < 1000:
            break
    return out


def avoided(mbid: str) -> bool:
    """Has one of your avoid tags, or could not be checked: a pick left out beats one you asked never to get."""
    if not AVOID_TAGS:
        return False
    try:
        return tag_hit(artist_tags(mbid), AVOID_TAGS)
    except HttpError as e:
        log(f"discovery: leaving out artist {mbid}, their tags could not be checked: {e}")
        return True


@functools.cache  # once per run: every mix in a tick asks, and it costs up to 5 LB pages + a Navidrome scan
def known_artists() -> tuple[set[str], set[str]]:
    """MBIDs and lower-cased names of everyone you have played or own."""
    mbids, names = set(), set()
    for a in all_time_artists():
        names.add(name_key(a.get("artist_name", "")))
        mbids.update(filter(None, [a.get("artist_mbid")] + (a.get("artist_mbids") or [])))
    nd = navidrome()
    if nd:
        try:
            for a in nd.artists():
                names.add(name_key(a.get("name", "")))
                if a.get("musicBrainzId"):
                    mbids.add(a["musicBrainzId"])
        except HttpError as e:
            log(f"discovery: could not read the Navidrome library ({e}); only ListenBrainz history is excluded")
    names.discard("")
    return mbids, names


@functools.cache
def taste() -> tuple[dict[str, float], dict[str, float], dict[str, str]]:
    """(liked, disliked, names): artist MBIDs with a strength 0..1, from your stars and 1-5 ratings in Navidrome.
    A star counts as 5; an artist's rated songs are averaged and 3 is neutral, so 5 -> liked 1.0,
    4 -> liked 0.5, 2 -> disliked 0.5, 1 -> disliked 1.0. A star is deliberate and counts in full, but one bad song
    does not condemn an artist: dislikes are scaled by n / (n + 2) for n rated songs."""
    nd = navidrome()
    if not nd:
        return {}, {}, {}
    try:
        ratings: dict[str, list[int]] = {}
        for song in nd.all_songs():
            r = 5 if song.get("starred") else int(song.get("userRating") or 0)
            if r and song.get("artistId"):
                ratings.setdefault(song["artistId"], []).append(r)
        library = [a for a in nd.artists() if a.get("musicBrainzId")]
    except HttpError as e:
        log(f"discovery: could not read your stars and ratings ({e}); seeding from ListenBrainz only")
        return {}, {}, {}
    mbids = {a["id"]: a["musicBrainzId"] for a in library}
    liked, disliked = {}, {}
    for aid, rs in ratings.items():
        avg = sum(rs) / len(rs)
        if aid in mbids and avg != 3:
            if avg > 3:
                liked[mbids[aid]] = (avg - 3) / 2
            else:
                disliked[mbids[aid]] = (3 - avg) / 2 * len(rs) / (len(rs) + 2)
    return liked, disliked, {a["musicBrainzId"]: a.get("name", "") for a in library}


def stars(strength: float) -> str:
    """Liked strength back to the rating it came from: 1.0 -> '★5'."""
    return f"★{round(3 + 2 * strength)}"


def steer_away(pool: dict[str, dict], disliked: dict[str, float]) -> None:
    """Artists similar to ones you rated low sink: a 1-star artist's closest neighbour keeps 20% of its score.
    ponytail: one similar-artists call per disliked artist (cached), so only the 20 strongest dislikes count."""
    for d, strength in sorted(disliked.items(), key=lambda kv: kv[1], reverse=True)[:20]:
        pool.pop(d, None)
        try:
            sims = similar_artists(d)
        except HttpError:
            continue
        for m, _, s in sims:
            if m in pool:
                pool[m] = dict(pool[m], score=pool[m]["score"] * (1 - 0.8 * strength * s))


def unique_titles(tracks: list[dict]) -> list[dict]:
    """A deluxe edition lists songs twice and adds '(acoustic)' takes: keep the first of each song."""
    seen: set[str] = set()
    out = []
    for t in tracks:
        k = title_key(t["title"])
        if k not in seen:
            seen.add(k)
            out.append(t)
    return out


def recently_picked(kind: str, days: float | None = None) -> set[str]:
    since = 0 if days is None else time.time() - days * 86400
    return {r[0] for r in db().execute("SELECT id FROM picks WHERE kind = ? AND at >= ?", (kind, since))}


def struck_out() -> set[str]:
    """Artists recommended twice that you never played or kept: they get no third chance.
    (One you played is in your ListenBrainz history and excluded as known anyway.)"""
    return {r[0] for r in db().execute("SELECT id FROM picks WHERE kind = 'artist' AND n >= 2")}


def remember_picks(tracks: list[dict], missing: list[dict] = ()) -> None:
    """Every pick rests; an artist's strike (n) counts once per mix, however many tracks of an album they had,
    and not at all when none of their tracks arrived: you cannot skip what you never got."""
    now = time.time()
    lost = {id(t) for t in missing}
    rows: dict[tuple[str, str], int] = {}
    for t in tracks:
        for key in (("artist", t["_artist_mbid"]), ("recording", t["mbTrackId"])):
            if key[1]:
                rows[key] = max(rows.get(key, 0), int(id(t) not in lost))
    db().executemany("INSERT INTO picks (kind, id, at, n) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT (kind, id) DO UPDATE SET at = excluded.at, n = n + excluded.n",
                     [(*key, now, n) for key, n in rows.items()])
    db().commit()


TRIAL_DAYS = 14  # how long you get to come back to an artist before the pick is judged


def remember_trials(mix: str, tracks: list[dict]) -> None:
    """Who was picked, by which mix, from which of your artists (or songs): one row per seed."""
    now = time.time()
    n = collections.Counter(t["_artist_mbid"] for t in tracks)
    roots = {(t["_artist_mbid"], r) for t in tracks if t["_artist_mbid"] for r in t.get("_roots", [])}
    db().executemany("INSERT INTO trials VALUES (?, ?, ?, ?, ?)", [(a, mix, r, now, n[a]) for a, r in roots])
    db().commit()


def outcomes() -> tuple[dict[str, list[int]], dict[str, list[int]]]:
    """({mix: [landed, judged]}, {seed: [landed, judged]}) for picks older than TRIAL_DAYS. Landed: you played the
    artist more often than the tracks we gave you (so you came back), or rate them above 3."""
    rows = db().execute("SELECT artist, mix, root, at, tracks FROM trials").fetchall()
    if not rows:
        return {}, {}
    try:
        plays = {m: a.get("listen_count") or 0 for a in all_time_artists()
                 for m in {a.get("artist_mbid"), *(a.get("artist_mbids") or [])} if m}
    except HttpError as e:
        log(f"discovery: cannot tell which picks landed ({e})")
        return {}, {}
    if not plays:  # no statistics is not the same as no plays
        return {}, {}
    liked = taste()[0]
    given: collections.Counter = collections.Counter()
    for artist, _, _, n in {(a, mix, at, n) for a, mix, _, at, n in rows}:
        given[artist] += n
    mixes, seeds = {}, {}
    judged = [r for r in rows if r[3] < time.time() - TRIAL_DAYS * 86400]
    for table, keys in ((mixes, {(mix, a, at) for a, mix, _, at, _ in judged}),
                        (seeds, {(root, a, at) for a, _, root, at, _ in judged})):
        for key, artist, _ in keys:
            score = table.setdefault(key, [0, 0])
            score[0] += plays.get(artist, 0) > given[artist] or artist in liked
            score[1] += 1
    return mixes, seeds


def seed_pull() -> dict[str, float]:
    """How much harder (up to 2x) or softer (down to half) a seed pulls, by how often its picks landed next to your
    average. Four average picks are added to each, so one lucky or unlucky pick hardly moves it."""
    _, seeds = outcomes()
    if not seeds:
        return {}
    base = (sum(h for h, _ in seeds.values()) + 1) / (sum(n for _, n in seeds.values()) + 2)
    return {m: min(2.0, max(0.5, (h + 4 * base) / (n + 4) / base)) for m, (h, n) in seeds.items()}


def remember_why(playlist: str, tracks: list[dict]) -> None:
    """How each track was found, for the web UI's playlist view (matched by title: tags differ from LB's)."""
    now = time.time()
    db().executemany("INSERT OR REPLACE INTO why VALUES (?, ?, ?, ?)",
                     [(playlist, title_key(t["title"]), t["_why"], now) for t in tracks if t.get("_why")])
    db().commit()


def whys(playlist: str) -> dict[str, str]:
    return dict(db().execute("SELECT title, why FROM why WHERE playlist = ?", (playlist,)))


def playlist_comment(mix: Mix, tracks: list[dict]) -> str:
    """One line for the Navidrome playlist, which phone clients show: where this mix came from."""
    if mix.name == "fresh":
        return "New releases by artists you play. Made by Ainulindale."
    if mix.name == "deepcuts":
        return "Hits you have not heard, by artists you love. Made by Ainulindale."
    if mix.name == "bridges":
        ends = collections.Counter(" and ".join(sorted((w.split(" ← ")[0], w.split(" → ")[-1])))
                                   for w in (t.get("_why", "") for t in tracks) if " ← " in w)
        top = [e for e, _ in ends.most_common(3)]
        more = f", and {len(ends) - len(top)} more" if len(ends) > len(top) else ""
        return f"Made by Ainulindale: artists between {'; '.join(top)}{more}. Star the bridges you like."
    if mix.name == "echoes":
        like = collections.Counter(t["_why"].removeprefix("plays like ") for t in tracks if t.get("_why"))
        top = [s for s, _ in like.most_common(3)]
        more = f", and {len(like) - len(top)} more of yours" if len(like) > len(top) else ""
        return f"Made by Ainulindale: songs that play like {'; '.join(top)}{more}. Star the ones you like."
    seeds = collections.Counter(t["_why"].split(" → ")[0] for t in tracks if t.get("_why"))
    top = [s for s, _ in seeds.most_common(4)]
    more = f" and {len(seeds) - len(top)} more" if len(seeds) > len(top) else ""
    return f"Made by Ainulindale from {', '.join(top)}{more}. Star or rate tracks to steer the next one."


def walk(seeds: dict[str, float], fanout: int, rng: random.Random):
    """Breadth-first through similar artists, one hop at a time:
    yields (hop, {mbid: {'name', 'hop', 'score', 'root', 'path'}}), path being the MBIDs from a seed to it."""
    visited = set(seeds)
    top = max(seeds.values(), default=1) or 1
    frontier = {m: w / top for m, w in seeds.items()}
    # the route each artist was mostly reached by: its first MBID is the seed, so no single seed owns a mix,
    # and the whole of it is the "why" shown next to a track
    path = {m: [m] for m in seeds}
    hop = 0
    while True:
        hop += 1
        nxt: dict[str, float] = {}
        best: dict[str, float] = {}
        parent: dict[str, str] = {}
        names: dict[str, str] = {}
        for m in weighted_sample(frontier, fanout, rng):
            try:
                sims = similar_artists(m)
            except HttpError as e:
                log(f"discovery: similar artists for {m} failed: {e}")
                continue
            for sm, name, s in sims:
                if sm in visited or s <= 0:  # a 0 score adds nothing and has no route to it
                    continue
                c = frontier[m] * s
                # summed, then normalised below: an artist similar to several of yours beats one
                # equally close to just one (noisy-or would saturate: each artist's best match is 1.0)
                nxt[sm] = nxt.get(sm, 0.0) + c
                names[sm] = name
                if c > best.get(sm, 0.0):
                    best[sm], parent[sm] = c, m
        if not nxt:
            return
        top = max(nxt.values())
        frontier = {m: w / top for m, w in nxt.items()}
        visited |= set(nxt)
        path.update({m: path[parent[m]] + [m] for m in nxt})
        yield hop, {m: {"name": names[m], "hop": hop, "score": w, "root": path[m][0], "path": path[m]}
                    for m, w in frontier.items()}


def build_mix(mix: Mix, rng: random.Random | None = None) -> list[dict]:
    rng = rng or random.Random()
    top = lb_top_artists(mix.seed_range) or lb_top_artists("all_time")
    # sqrt: an artist you play 25x more pulls 5x harder, not 25x, so one favourite cannot own the mix
    seeds = {a["artist_mbid"]: math.sqrt(a.get("listen_count") or 1) for a in top if a.get("artist_mbid")}
    if not seeds:
        log("discovery: ListenBrainz has no artist statistics for you yet")
        return []
    liked, disliked, liked_names = taste()
    label = {a["artist_mbid"]: a.get("artist_name", "") for a in top if a.get("artist_mbid")}
    label.update({m: f"{liked_names.get(m) or label.get(m, '?')} {stars(w)}" for m, w in liked.items()})
    heaviest = max(seeds.values())
    for m, strength in liked.items():  # a 5-star (or starred) artist pulls as hard as your most played one
        seeds[m] = max(seeds.get(m, 0.0), heaviest * strength)
    for m, strength in disliked.items():
        if m in seeds:
            seeds[m] *= 1 - strength
    for m, pull in seed_pull().items():
        if m in seeds:
            seeds[m] *= pull
    seeds = {m: seeds[m] for m in weighted_sample(seeds, mix.seeds, rng)}
    log(f"discovery {mix.name}: walking {mix.hops[1]} hop(s) out from {len(seeds)} seed artists")

    known_mbids, known_names = known_artists()
    resting = recently_picked("artist", ARTIST_COOLDOWN_DAYS) | struck_out()
    lo, hi = mix.hops
    # the near neighbourhood runs dry under the cooldown (a daily mix spends ~1350 artists in 90 days),
    # so a mix that would come out under half size walks up to two hops further
    pool: dict[str, dict] = {}
    for hop, layer in walk(seeds, max(mix.seeds, 10), rng):
        label.update({m: c["name"] for m, c in layer.items() if m not in label})
        if hop >= lo:
            pool.update({m: c for m, c in layer.items() if m not in known_mbids and m not in resting
                         and name_key(c["name"]) not in known_names})
        if hop < hi:
            continue
        if len(pool) >= (mix.tracks + mix.albums) // 2 or hop >= hi + 2:
            break
        log(f"discovery {mix.name}: only {len(pool)} new artists within {hop} hop(s), walking further")
    steer_away(pool, disliked)
    if AVOID_TAGS or PREFER_TAGS:  # tags cost one MusicBrainz call per artist, so only the likeliest 80
        checked = {}
        for m in sorted(pool, key=lambda m: pool[m]["score"], reverse=True)[:80]:
            if avoided(m):
                continue
            try:
                liked_tag = bool(PREFER_TAGS) and tag_hit(artist_tags(m), PREFER_TAGS)
            except HttpError:
                liked_tag = False
            checked[m] = dict(pool[m], score=pool[m]["score"] * (3 if liked_tag else 1))
        pool = checked
    log(f"discovery {mix.name}: {len(pool)} new artists in reach")

    played = recently_picked("recording")
    tracks: list[dict] = []
    keys: set[str] = set()
    albums = 0
    singles = 0
    # no seed supplies more than about twice its fair share, so one favourite cannot flood a mix with its
    # own neighbourhood; when that leaves the mix short, a second pass fills it from whoever is left
    cap = max(2, math.ceil(2 * (mix.tracks + mix.albums) / len(seeds)))
    per_root: dict[str, int] = {}
    order = weighted_sample({m: c["score"] ** mix.sharp for m, c in pool.items()}, len(pool), rng)
    why = {m: " → ".join(label.get(x) or "?" for x in pool[m]["path"]) for m in order}
    tried: set[str] = set()
    for i, m in enumerate(order + order):
        if singles >= mix.tracks and albums >= mix.albums:
            break
        lineage = pool[m]["root"]
        if m in tried or (i < len(order) and per_root.get(lineage, 0) >= cap):
            continue
        tried.add(m)
        try:
            if albums < mix.albums and (g := top_album(m)):
                artist = g.get("artist", {}).get("name") or pool[m]["name"]
                album = g["release_group"].get("name", "")
                got = unique_titles([{"title": t.get("title", ""), "artist": artist, "mainArtist": artist,
                                      "release": album, "mbTrackId": t.get("recording", {}).get("id", ""),
                                      "_artist_mbid": m, "_why": why[m], "_roots": [lineage],
                                      "_length": t.get("length")}
                                     for t in album_tracks(g["release_group"]["caa_release_mbid"])])
                fresh = not any(t["mbTrackId"] in played or track_key(artist, t["title"]) in keys for t in got)
                if 3 <= len(got) <= 25 and fresh:  # an album, not a single or a box set, and not one you had
                    log(f"discovery {mix.name}: album {artist} - {album}")
                    keys.update(track_key(artist, t["title"]) for t in got)
                    tracks += got
                    albums += 1
                    per_root[lineage] = per_root.get(lineage, 0) + 1
                    continue
            if singles >= mix.tracks:
                continue
            recs = [r for r in top_recordings(m) if r.get("recording_mbid") not in played]
            window = recs[mix.rank[0]:mix.rank[1]] or recs[:mix.rank[1]]
            rng.shuffle(window)
            for r in window:
                artist, title = r.get("artist_name", ""), r.get("recording_name", "")
                k = track_key(artist, title)
                if artist and title and k not in keys:
                    keys.add(k)
                    tracks.append({"title": title, "artist": artist, "mainArtist": artist,
                                   "release": r.get("release_name", ""), "mbTrackId": r["recording_mbid"],
                                   "_artist_mbid": m, "_why": why[m], "_roots": [lineage],
                                   "_length": r.get("length")})
                    singles += 1
                    per_root[lineage] = per_root.get(lineage, 0) + 1
                    break
        except HttpError as e:
            log(f"discovery: skipping artist {m}: {e}")
    if singles < mix.tracks:
        log(f"discovery {mix.name}: {singles} of {mix.tracks} tracks; the other {len(tried) - singles - albums} "
            f"artists tried had nothing new in their top tracks")
    return tracks


def build_fresh(mix: Mix, rng: random.Random | None = None) -> list[dict]:
    """Releases from the last two weeks by artists you play, whole, the artists you play most first.
    Two weeks so a release ListenBrainz learns about late is still caught; one you had is skipped."""
    data = cached(f"{LB_API}/user/{urllib.parse.quote(LB_USER)}/fresh_releases", 1,
                  days=14, past="true", future="false")
    releases = (data or {}).get("payload", {}).get("releases", []) if isinstance(data, dict) else data or []
    played = recently_picked("recording")
    nd = navidrome()
    tracks: list[dict] = []
    for r in sorted(releases, key=lambda r: (r.get("confidence") or 0, r.get("release_date", "")), reverse=True):
        if len(tracks) >= mix.tracks:
            break
        if not r.get("release_mbid") or r.get("release_group_secondary_type") == "Compilation":
            continue
        artist = r.get("artist_credit_name", "")
        try:
            got = unique_titles([{"title": t.get("title", ""), "artist": artist, "mainArtist": artist,
                                  "release": r.get("release_name", ""),
                                  "mbTrackId": t.get("recording", {}).get("id", ""),
                                  "_artist_mbid": "",  # an artist you know: no cooldown, no strikes
                                  "_length": t.get("length"),
                                  "_why": f"new from {artist}, whom you play"}
                                 for t in album_tracks(r["release_mbid"])])
        except HttpError as e:
            log(f"discovery fresh: skipping {artist} - {r.get('release_name')}: {e}")
            continue
        if not got or len(got) > 25 or any(t["mbTrackId"] in played for t in got):
            continue
        if nd:  # already in your library, bought or grabbed by hand
            try:
                if any(title_key(s.get("album", "")) == title_key(r.get("release_name", ""))
                       and name_key(s.get("artist", "")) == name_key(artist) for s in nd.songs_by(artist)):
                    continue
            except HttpError:
                pass  # worst case it downloads twice
        log(f"discovery fresh: {artist} - {r.get('release_name')} ({r.get('release_date')})")
        tracks += got
    return tracks


def build_deepcuts(mix: Mix, rng: random.Random | None = None) -> list[dict]:
    """One popular track you have never played (nor own) per artist you love."""
    rng = rng or random.Random()
    top = lb_top_artists(mix.seed_range)
    seeds = {a["artist_mbid"]: math.sqrt(a.get("listen_count") or 1) for a in top if a.get("artist_mbid")}
    if not seeds:
        log("discovery: ListenBrainz has no artist statistics for you yet")
        return []
    liked, disliked, _ = taste()
    heaviest = max(seeds.values())
    seeds.update({m: max(seeds.get(m, 0.0), heaviest * w) for m, w in liked.items()})
    seeds = {m: w * (1 - disliked.get(m, 0.0)) for m, w in seeds.items()}
    # ponytail: ListenBrainz only computes your top 1000 recordings; Navidrome covers what you own
    stats = cached(f"{LB_API}/stats/user/{urllib.parse.quote(LB_USER)}/recordings", 1,
                   range="all_time", count=1000)
    heard = {(name_key(r.get("artist_name", "")), title_key(r.get("track_name", "")))
             for r in (stats or {}).get("payload", {}).get("recordings", [])}
    played = recently_picked("recording")
    nd = navidrome()
    tracks: list[dict] = []
    given: set[str] = set()
    for m in weighted_sample(seeds, mix.seeds, rng):
        if len(tracks) >= mix.tracks:
            break
        try:
            recs = top_recordings(m)[mix.rank[0]:mix.rank[1]]
            if not recs:
                continue
            artist = recs[0].get("artist_name", "")
            if name_key(artist) in given:  # two seed MBIDs can share one credit ("A & B")
                continue
            own = set()
            if nd:
                try:
                    own = {title_key(t.get("title", "")) for t in nd.songs_by(artist)
                           if name_key(t.get("artist", "")) == name_key(artist)}
                except HttpError as e:
                    log(f"discovery deepcuts: Navidrome search for {artist} failed ({e}), skipping them")
                    continue  # better no track than one you already own
            fresh = [r for r in recs if r.get("recording_mbid") not in played
                     and title_key(r.get("recording_name", "")) not in own
                     and (name_key(artist), title_key(r.get("recording_name", ""))) not in heard]
            if fresh:
                r = rng.choice(fresh)
                given.add(name_key(artist))
                tracks.append({"title": r.get("recording_name", ""), "artist": artist, "mainArtist": artist,
                               "release": r.get("release_name", ""), "mbTrackId": r["recording_mbid"],
                               "_length": r.get("length"),
                               "_artist_mbid": "", "_why": f"a {artist} hit you have not heard"
                               + (f", and you rated them {stars(liked[m])}" if m in liked else "")})
        except HttpError as e:
            log(f"discovery: skipping artist {m}: {e}")
    return tracks


def build_bridges(mix: Mix, rng: random.Random | None = None) -> list[dict]:
    """Artists that sit between two parts of your taste that never meet: similar to two of your artists
    whose own neighbourhoods barely overlap (your anime soundtracks and your post-punk, say)."""
    rng = rng or random.Random()
    top = lb_top_artists(mix.seed_range)
    liked, disliked, liked_names = taste()
    label = {a["artist_mbid"]: a.get("artist_name", "") for a in top if a.get("artist_mbid")}
    label.update({m: f"{liked_names.get(m) or label.get(m, '?')} {stars(w)}" for m, w in liked.items()})
    seeds = [m for m in dict.fromkeys([*list(label)[:mix.seeds], *liked]) if m not in disliked]
    near: dict[str, dict[str, float]] = {}
    names: dict[str, str] = {}
    for m in seeds:  # the full 100 neighbours: two far apart scenes share only a few
        try:
            sims = similar_artists(m, 100)
        except HttpError as e:
            log(f"discovery bridges: similar artists for {m} failed: {e}")
            continue
        near[m] = {sm: s for sm, _, s in sims}
        names.update({sm: n for sm, n, _ in sims})
    if len(near) < 2:
        log("discovery bridges: needs at least two artists with ListenBrainz data")
        return []

    known_mbids, known_names = known_artists()
    off_limits = known_mbids | recently_picked("artist", ARTIST_COOLDOWN_DAYS) | struck_out() | set(near)
    best: dict[str, tuple[float, str, str]] = {}  # bridge -> (score, one side, other side)
    for a, b in itertools.combinations(near, 2):
        na, nb = near[a], near[b]
        if b in na or a in nb:
            continue  # neighbours already: nothing to bridge
        shared = na.keys() & nb.keys()
        if not shared:  # also when ListenBrainz knows no neighbours for either of them
            continue
        gap = 1 - len(shared) / len(na.keys() | nb.keys())
        if gap < 0.8:  # ponytail: 0.8 = fewer than ~1 in 9 neighbours shared, i.e. one scene
            continue
        for x in shared:
            score = na[x] * nb[x] * gap
            if score > best.get(x, (0.0,))[0] and x not in off_limits and name_key(names[x]) not in known_names:
                best[x] = (score, a, b)
    log(f"discovery bridges: {len(best)} artists between {len(near)} of yours")

    played = recently_picked("recording")
    tracks: list[dict] = []
    pairs: set[frozenset] = set()
    order = weighted_sample({x: v[0] for x, v in best.items()}, len(best), rng)
    for i, x in enumerate(order + order):  # one bridge per pair of your artists first, then fill up
        if len(tracks) >= mix.tracks:
            break
        _, a, b = best[x]
        if (i < len(order) and frozenset((a, b)) in pairs) or any(t["_artist_mbid"] == x for t in tracks):
            continue
        try:
            recs = [r for r in top_recordings(x) if r.get("recording_mbid") not in played][mix.rank[0]:mix.rank[1]]
        except HttpError as e:
            log(f"discovery bridges: skipping artist {x}: {e}")
            continue
        recs = [r for r in recs if r.get("artist_name") and r.get("recording_name")]
        if recs and not avoided(x):
            r = rng.choice(recs)
            pairs.add(frozenset((a, b)))
            tracks.append({"title": r["recording_name"], "artist": r["artist_name"], "mainArtist": r["artist_name"],
                           "release": r.get("release_name", ""), "mbTrackId": r["recording_mbid"], "_artist_mbid": x,
                           "_roots": [a, b], "_length": r.get("length"),
                           "_why": f"{label.get(a) or '?'} ← {names[x]} → {label.get(b) or '?'}"})
    return tracks


RADIO_TRACKS = env_int("RADIO_TRACKS", 30)


def build_radio(songs: list[dict], n: int = RADIO_TRACKS, rng: random.Random | None = None) -> list[dict]:
    """A playlist around up to 5 Navidrome songs: the songs, then songs ListenBrainz hears in the same sessions
    as them, at most 2 per artist. Whatever that leaves short is filled the artist way: one more by each of
    their artists, then a track each by those artists' closest neighbours.
    Owned tracks stay in (Explo finds them); only the rest downloads."""
    rng = rng or random.Random()
    nd = navidrome()
    tracks: list[dict] = []
    keys: set[tuple[str, str]] = set()
    seeds: dict[str, float] = {}
    label: dict[str, str] = {}

    def add(artist, title, release, mbid, why, length=None):
        k = (name_key(artist), title_key(title))
        if artist and title and k not in keys:
            keys.add(k)
            tracks.append({"title": title, "artist": artist, "mainArtist": artist, "release": release,
                           "mbTrackId": mbid, "_artist_mbid": "", "_why": why, "_length": length})
            return True
        return False

    for s in songs:
        add(s.get("artist", ""), s.get("title", ""), s.get("album", ""), s.get("musicBrainzId", ""), "your pick")
        try:
            m = nd.call("getArtist", id=s["artistId"]).get("artist", {}).get("musicBrainzId") if nd else None
        except (HttpError, KeyError):
            m = None
        try:
            m = m or mb_artist_id(s.get("artist", ""))
        except HttpError as e:
            log(f"radio: MusicBrainz search for {s.get('artist')} failed: {e}")
        if m:
            seeds[m], label[m] = 1.0, s.get("artist", "")
        else:
            log(f"radio: no MusicBrainz id for {s.get('artist')} in Navidrome or by name; tag your files to walk from them")

    rows = []  # per song, its similar songs drawn by score, so a remake is not the same list
    for s in songs:
        if not s.get("musicBrainzId"):
            log(f"radio: {s.get('title')} has no MusicBrainz recording id; filling from its artist instead")
            continue
        try:
            recs = similar_recordings(s["musicBrainzId"])
        except HttpError as e:
            log(f"radio: similar songs for {s.get('title')} failed: {e}")
            continue
        if not recs:
            log(f"radio: ListenBrainz knows no songs like {s.get('title')} (few listens, or the file is tagged "
                "with another release's recording id); filling from its artist instead")
        order = weighted_sample({i: r.get("score") or 1 for i, r in enumerate(recs)}, len(recs), rng)
        rows.append([(recs[i], f"plays like {s.get('title')}") for i in order])
    per_artist: collections.Counter = collections.Counter()
    for r, why in (x for turn in itertools.zip_longest(*rows) for x in turn if x):  # the songs take turns
        if len(tracks) >= n:
            break
        artist = r.get("artist_credit_name", "")
        if per_artist[name_key(artist)] < 2 and add(artist, r.get("recording_name", ""), r.get("release_name", ""),
                                                    r["recording_mbid"], why):
            per_artist[name_key(artist)] += 1
    if not seeds or len(tracks) >= n:
        return tracks

    _, layer = next(walk(seeds, len(seeds), rng), (1, {}))
    pool = dict(sorted(layer.items(), key=lambda kv: kv[1]["score"], reverse=True)[:3 * n])  # the closest only
    steer_away(pool, taste()[1])
    label.update({m: c["name"] for m, c in pool.items()})
    order = weighted_sample({m: c["score"] for m, c in pool.items()}, len(pool), rng)
    for m in [*seeds, *order]:
        if len(tracks) >= n:
            break
        try:
            recs = top_recordings(m)[:10]
        except HttpError as e:
            log(f"radio: skipping artist {m}: {e}")
            continue
        rng.shuffle(recs)
        why = f"more from {label[m]}" if m in seeds else " → ".join(label.get(x) or "?" for x in pool[m]["path"])
        for r in recs:  # one track per artist
            if add(r.get("artist_name", ""), r.get("recording_name", ""), r.get("release_name", ""),
                   r.get("recording_mbid", ""), why, r.get("length")):
                break
    return tracks


def radio_name(songs: list[dict]) -> str:
    return f"Radio: {songs[0].get('title', '?')}" + (f" + {len(songs) - 1}" if len(songs) > 1 else "")


def make_radio(ids: list[str]) -> int:
    """`radio <song id>...`: build the playlist, hand it to Explo, which downloads what Navidrome lacks."""
    if not ids:
        print("usage: radio <navidrome song id> [... up to 5]")
        return 2
    nd = navidrome()
    if not nd:
        log("radio: needs NAVIDROME_URL and NAVIDROME_USERNAME")
        return 2
    songs = [nd.call("getSong", id=i).get("song", {}) for i in ids[:5]]
    name = radio_name(songs)
    tracks = build_radio(songs)
    log(f"radio: {name}, {len(tracks)} tracks")
    for t in tracks:
        print(f"  {t['artist']} - {t['title']}    ({t['_why']})", flush=True)
    if not slskd_ready():
        return 75
    pid = f"custom-radio-{int(time.time())}"  # digits only: Explo title-cases it into the folder name
    register_custom_playlist(pid, name, tracks)
    try:
        rc = run_explo(f"--playlist={pid}")  # replaces an earlier radio of the same name
        if rc == 0:
            rescue(name, tracks, pid.title(), f"--playlist={pid}")
    finally:
        unregister_custom_playlist(pid)
    if rc != 0:
        log(f"radio: Explo exited with code {rc}")
        return rc
    db().execute("DELETE FROM why WHERE playlist = ?", (name,))
    remember_why(name, tracks)
    try:
        for p in nd.playlists():
            if p["name"] == name:
                nd.call("updatePlaylist", playlistId=p["id"], comment=f"Made by Ainulindale around "
                        f"{', '.join(s.get('title', '?') for s in songs)}.")
    except HttpError as e:
        log(f"radio: could not set the playlist comment ({e})")
    log(f"radio: {name} is in Navidrome")
    return 0


def build_echoes(mix: Mix, rng: random.Random | None = None) -> list[dict]:
    """Songs by artists new to you that ListenBrainz hears in the same sessions as songs you play (last week,
    else last month) or rated 4-5. A song similar to several of yours ranks above one close to just one."""
    rng = rng or random.Random()
    seeds: dict[str, tuple[float, str]] = {}  # recording MBID -> (pull, how the why names it)
    for rng_name in dict.fromkeys((mix.seed_range, "month")):
        stats = cached(f"{LB_API}/stats/user/{urllib.parse.quote(LB_USER)}/recordings", 1, range=rng_name, count=100)
        for r in (stats or {}).get("payload", {}).get("recordings", []):
            if r.get("recording_mbid"):
                seeds[r["recording_mbid"]] = (math.sqrt(r.get("listen_count") or 1),
                                              f"{r.get('track_name')} ({r.get('artist_name')})")
        if seeds:
            break
    heaviest = max((w for w, _ in seeds.values()), default=1.0)
    nd = navidrome()
    if nd:  # ponytail: a second library scan after taste()'s; Navidrome is local
        try:
            for s in nd.all_songs():
                r = 5 if s.get("starred") else int(s.get("userRating") or 0)
                if r >= 4 and s.get("musicBrainzId"):  # tag ids: ListenBrainz may file the song under another
                    seeds[s["musicBrainzId"]] = (heaviest * (r - 3) / 2, f"{s.get('title')} ({s.get('artist')}) ★{r}")
        except HttpError as e:
            log(f"discovery echoes: could not read your stars and ratings ({e})")
    if not seeds:
        log("discovery echoes: ListenBrainz has no song statistics for you yet")
        return []
    pull = seed_pull()
    picked = weighted_sample({m: w * pull.get(m, 1.0) for m, (w, _) in seeds.items()}, mix.seeds, rng)

    _, known_names = known_artists()
    played = recently_picked("recording")
    cands: dict[str, dict] = {}
    for m in picked:
        try:
            sims = similar_recordings(m)[:50]
        except HttpError as e:
            log(f"discovery echoes: similar songs for {seeds[m][1]} failed: {e}")
            continue
        top = max((r.get("score") or 0 for r in sims), default=0) or 1
        for r in sims:
            if r["recording_mbid"] in played or name_key(r.get("artist_credit_name", "")) in known_names:
                continue
            c = cands.setdefault(r["recording_mbid"], {"rec": r, "score": 0.0, "best": 0.0, "root": m})
            pull = seeds[m][0] / heaviest * (r.get("score") or 0) / top
            c["score"] += pull  # summed, like the artist walk: consensus wins
            if pull > c["best"]:
                c["best"], c["root"] = pull, m
    # names catch most artists you know; the MBIDs (and cooldown, strikes, dislikes) need one more lookup
    likeliest = sorted(cands, key=lambda m: cands[m]["score"], reverse=True)[:6 * mix.tracks]
    artists = recording_artists(likeliest)
    known_mbids, _ = known_artists()
    off = known_mbids | recently_picked("artist", ARTIST_COOLDOWN_DAYS) | struck_out() | set(taste()[1])
    pool = {m: cands[m] for m in likeliest if artists.get(m) and not off & set(artists[m])}
    log(f"discovery echoes: {len(pool)} songs by new artists, from {len(picked)} of yours")

    tracks: list[dict] = []
    given: set[str] = set()
    shunned = functools.cache(lambda m: any(avoided(a) for a in artists[m]))  # two passes, one lookup
    cap = max(2, math.ceil(2 * mix.tracks / len(picked)))  # no one song of yours owns the mix
    per_root: collections.Counter = collections.Counter()
    order = weighted_sample({m: c["score"] for m, c in pool.items()}, len(pool), rng)
    for i, m in enumerate(order + order):
        if len(tracks) >= mix.tracks:
            break
        c, artist = pool[m], artists[m][0]
        if artist in given or (i < len(order) and per_root[c["root"]] >= cap):
            continue  # one song per new artist, as in every mix
        if shunned(m):
            continue
        r = c["rec"]
        given.add(artist)
        per_root[c["root"]] += 1
        tracks.append({"title": r.get("recording_name", ""), "artist": r.get("artist_credit_name", ""),
                       "mainArtist": r.get("artist_credit_name", ""), "release": r.get("release_name", ""),
                       "mbTrackId": m, "_artist_mbid": artist, "_roots": [c["root"]], "_why": f"plays like {seeds[c['root']][1]}"})
    return tracks


BUILDERS = {"fresh": build_fresh, "deepcuts": build_deepcuts, "bridges": build_bridges,
            "echoes": build_echoes}  # the rest walk


def build(mix: Mix, rng: random.Random | None = None) -> list[dict]:
    return BUILDERS.get(mix.name, build_mix)(mix, rng)


# --------------------------------------------------------------------------
# Explo bridge
# --------------------------------------------------------------------------


def lb_playlist_name(d: dt.date | None = None) -> str:
    y, w = iso_week(d)
    return f"Weekly-Exploration-{y}-Week{w}"  # exactly how Explo names it with --replace-playlist=false


def register_custom_playlist(pid: str, name: str, tracks: list[dict]) -> None:
    """Write the two files `explo --playlist=custom-*` reads (Explo v1.2 cache format)."""
    cache_dir = os.path.join(CONFIG_DIR, "cache")
    os.makedirs(cache_dir, exist_ok=True)
    with open(os.path.join(cache_dir, f"{pid}.json"), "w", encoding="utf-8") as f:
        json.dump({"tracks": tracks}, f, ensure_ascii=False)
    meta_path = os.path.join(CONFIG_DIR, "custom-playlists.json")
    try:
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
        if not isinstance(meta, list):
            meta = []
    except (OSError, ValueError):
        meta = []
    meta = [m for m in meta if m.get("id") != pid]
    meta.append({"id": pid, "name": name, "source": "ainulindale", "refresh_days": 0,
                 "last_fetched": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, ensure_ascii=False)


def unregister_custom_playlist(pid: str) -> None:
    try:
        os.remove(os.path.join(CONFIG_DIR, "cache", f"{pid}.json"))
    except OSError:
        pass
    meta_path = os.path.join(CONFIG_DIR, "custom-playlists.json")
    try:
        with open(meta_path, encoding="utf-8") as f:
            meta = [m for m in json.load(f) if m.get("id") != pid]
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2, ensure_ascii=False)
    except (OSError, ValueError):
        pass


def run_explo(*flags: str) -> int:
    cmd = [EXPLO_BIN, "--config", EXPLO_ENV, *flags]
    log("running: " + " ".join(cmd))
    try:
        return subprocess.run(cmd, cwd=os.path.dirname(EXPLO_BIN) or ".", timeout=EXPLO_TIMEOUT_MIN * 60).returncode
    except subprocess.TimeoutExpired:
        log(f"Explo exceeded {EXPLO_TIMEOUT_MIN} min and was stopped")
        return 124
    except OSError as e:
        log(f"could not start Explo: {e}")
        return 127


# --------------------------------------------------------------------------
# Rescue: Explo drops a track when its one peer refuses; try every other peer, then the other formats
# --------------------------------------------------------------------------

EXTENSIONS = [e.strip().lower() for e in env("EXTENSIONS", "flac,wav,mp3").split(",") if e.strip()]
LOSSLESS = {"flac", "wav", "aiff", "ape"}
MIN_BITRATE = env_int("MIN_BITRATE", 320)
FILTER_WORDS = [w.strip().lower() for w in env("FILTER_LIST", "live,remix,instrumental,extended,clean,acapella")
                .split(",") if w.strip()]
LOSSLESS_CLIFF_DB = env_int("LOSSLESS_CLIFF_DB", 30)  # see fake_lossless; 0 turns the check off
RESCUE_MIN = env_int("RESCUE_MINUTES", 45)  # 0 turns the rescue off
STALL_S = 600  # a peer that sends nothing for this long is dropped for the next one
GAVE_UP = re.compile(r"Rejected|Errored|TimedOut|Cancelled")


def sk(path: str, method: str = "GET", body=None, timeout: int = 15):
    """slskd API call with a JSON body (http_json only sends empty bodies)."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f"{SLSKD_URL}/api/v0/{path}", method=method, data=data, headers={
        "X-API-Key": SLSKD_API_KEY, "Content-Type": "application/json", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw.strip() else None


OFF_LENGTH_S = 10  # a remaster or a longer fade-out; past three times this it is another version


def candidates(track: dict, responses: list[dict]) -> list[dict]:
    """Every peer's best file of this track that passes Explo's filters: each format in EXTENSIONS order
    from every peer before the next format, then a free slot, a short queue, speed. A file of another length
    waits behind all of those, or is out when it is far off: an edit, an extended mix, another song."""
    alnum = lambda s: re.sub(r"\W+", "", (s or "").lower())  # noqa: E731
    title, artist, album = title_key(track["title"]), alnum(track["artist"]), alnum(track.get("release"))
    best: dict[str, dict] = {}
    for r in responses:
        for f in r.get("files", []):
            ext, name = f["filename"].rsplit(".", 1)[-1].lower(), f["filename"].lower()
            if ext not in EXTENSIONS or not title or title not in alnum(name) \
                    or not ((artist and artist in alnum(name)) or (album and album in alnum(name))):
                continue
            if ext not in LOSSLESS and 0 < (f.get("bitRate") or 0) < MIN_BITRATE:
                continue
            if any(re.search(rf"\b{re.escape(w)}\b", name) and w not in track["title"].lower() for w in FILTER_WORDS):
                continue
            # either side may not know its length: then it says nothing
            off = abs(f["length"] - track["_length"] / 1000) if f.get("length") and track.get("_length") else 0
            if off > 3 * OFF_LENGTH_S:
                continue
            c = {"user": r["username"], "filename": f["filename"], "size": f.get("size", 0),
                 "rank": (off > OFF_LENGTH_S, EXTENSIONS.index(ext), -(f.get("bitRate") or 0) if ext not in LOSSLESS else 0,
                          not r.get("hasFreeUploadSlot"), r.get("queueLength", 0), -r.get("uploadSpeed", 0))}
            if c["user"] not in best or c["rank"] < best[c["user"]]["rank"]:
                best[c["user"]] = c  # one file per peer: a peer that refuses one refuses them all
    return sorted(best.values(), key=lambda c: c["rank"])


def missing_tracks(name: str, tracks: list[dict]) -> list[dict]:
    nd = navidrome()
    have = {title_key(e.get("title", "")) for p in nd.playlists() if p["name"] == name
            for e in nd.playlist_entries(p["id"])}
    return [t for t in tracks if title_key(t["title"]) not in have]


def rescue(name: str, tracks: list[dict], folder: str, *explo: str) -> int:
    """After Explo: fetch what is missing from the playlist into its folder, then let Explo build it again."""
    if not (RESCUE_MIN and USES_SLSKD and SLSKD_URL and SLSKD_API_KEY and navidrome()):
        return 0
    try:
        got = fetch_missing(missing_tracks(name, tracks), os.path.join(DATA_DIR, folder))
    except Exception as e:  # noqa: BLE001 - the playlist Explo made stands; this only adds to it
        log(f"rescue: stopped ({type(e).__name__}: {e})")
        return 0
    if got:
        log(f"rescue: {got} more tracks for {name}, rebuilding the playlist")
        if "--replace-playlist=false" in explo:
            delete_playlist_named(name)
        run_explo(*explo, "--download-mode=skip")
    return got


MIX_NAME = re.compile(r"^Discovery-(\w+)-(\d{4})-[A-Za-z]+(\d{1,3})$")


def fillable(name: str) -> bool:
    """A mix whose track list Explo still keeps (until it is pruned), or the ListenBrainz week now running.
    Radios forget theirs once made: make the radio again instead."""
    m = MIX_NAME.match(name)
    if m:
        return os.path.exists(os.path.join(CONFIG_DIR, "cache", f"custom-{m[1].lower()}-{m[2]}-{int(m[3])}.json"))
    return name == lb_playlist_name() and bool(load_state()["listenbrainz"].get("imported_mbid"))


def fill(name: str) -> int:
    """`fill <playlist name>`: the rescue, for a playlist made earlier."""
    if not fillable(name):
        log(f"fill: {name} cannot be filled (pruned, a radio, or an older ListenBrainz week)")
        return 2
    if not slskd_ready():
        return 75
    m = MIX_NAME.match(name)
    if not m:
        mbid = load_state()["listenbrainz"]["imported_mbid"]
        pl = http_json(f"https://api.listenbrainz.org/1/playlist/{mbid}", timeout=30)["playlist"]
        tracks = [{"title": t.get("title", ""), "artist": t.get("creator", ""), "release": t.get("album", ""),
                   "_length": t.get("duration")}
                  for t in pl.get("track", [])]
        rescue(name, tracks, name, "--playlist=weekly-exploration", "--replace-playlist=false")
        return 0
    pid = f"custom-{m[1].lower()}-{m[2]}-{int(m[3])}"
    with open(os.path.join(CONFIG_DIR, "cache", f"{pid}.json"), encoding="utf-8") as f:
        tracks = json.load(f)["tracks"]
    if rescue(name, tracks, pid.title(), f"--playlist={pid}") and m[1].lower() in PRESETS:
        for p in navidrome().playlists():  # the rebuilt playlist lost its comment
            if p["name"] == name:
                navidrome().call("updatePlaylist", playlistId=p["id"], comment=playlist_comment(PRESETS[m[1].lower()], tracks))
    log(f"fill: {name} done")
    return 0


def sk_words(s: str) -> str:
    """Soulseek splits paths into words at anything but a letter or digit: "Pepper's" is found as "Pepper s"."""
    return re.sub(r"[^\w]+|_", " ", s or "").strip()


def wildcard(words: str) -> str:
    return " ".join(f"*{w[1:]}" if len(w) > 2 and not w.startswith("*") else w for w in words.split())


def queries(t: dict) -> list[str]:
    """Plain first; then the title without its version, the artist wildcarded (the server drops some artist
    names from searches: "*eezer" gets past it), the album instead of the artist."""
    artist, title = sk_words(t["artist"]), sk_words(re.sub(r"[(\[].*?[)\]]", "", t["title"]))
    short = sk_words(re.sub(r"\s+[-–—]\s+.*$", "", re.sub(r"[(\[].*?[)\]]", "", t["title"])))
    wild = wildcard(artist)
    album = sk_words(t.get("release") or "")
    return list(dict.fromkeys(q for q in (f"{artist} {title}", f"{artist} {short}", f"{wild} {title}",
                                           album and f"{album} {title}") if q and q.split()))


def search(text: str) -> list[dict]:
    sid = str(uuid.uuid4())
    sk("searches", "POST", {"id": sid, "searchText": text})
    for _ in range(30):
        time.sleep(4)
        if sk(f"searches/{sid}").get("isComplete"):
            break
    responses = sk(f"searches/{sid}/responses") or []
    try:
        sk(f"searches/{sid}", "DELETE")
    except OSError:
        pass
    return responses


def corrupt(path: str) -> str:
    """A Soulseek file has no checksum: a copy damaged at the sharer arrives whole. The decoder checks every
    frame's CRC; anything on stderr is the reason. No ffmpeg or no file is no verdict."""
    try:
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-err_detect", "crccheck", "-i", path,
                            "-map", "0:a", "-f", "null", "-"], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return r.stderr.strip().splitlines()[0][:200] if r.stderr.strip() else ""


def rms_db(path: str, *filters: str) -> float | None:
    af = ",".join([*filters, "astats=measure_perchannel=none:measure_overall=RMS_level"])
    try:
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "info", "-t", "120", "-i", path, "-map", "0:a",
                            "-af", af, "-f", "null", "-"], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.findall(r"RMS level dB:\s*(-?[\d.]+|-inf)", r.stderr)
    return float(m[-1]) if m else None


def fake_lossless(path: str) -> bool:
    """A lossless file made from an MP3 keeps the MP3's lowpass (16-20 kHz, by bitrate): the band above
    20.5 kHz falls off a cliff next to the band above 16 kHz, where a real recording slopes down gently."""
    # ponytail: band levels, not a spectrogram; a real master brickwalled at 20 kHz is thrown away too.
    # LOSSLESS_CLIFF_DB raises the bar or (0) turns it off
    if not LOSSLESS_CLIFF_DB:
        return False
    band = lambda hz: rms_db(path, *[f"highpass=f={hz}:poles=2"] * 4)  # noqa: E731
    low = band(16000)
    if low is None or low < -70:  # nothing up there to begin with (quiet, dark, mono speech): no verdict
        return False
    high = band(20500)
    return high is not None and low - high > LOSSLESS_CLIFF_DB


def slskd_path(c: dict) -> str:  # slskd saves into <its folder>/<the peer's folder name>/<file>
    return os.path.join(SLSKD_DIR, *c["filename"].replace("\\", "/").split("/")[-2:])


def fetch_missing(missing: list[dict], dest: str) -> int:
    lines: dict[str, list[dict]] = {}
    done: list[dict] = []
    queue: dict[tuple[str, str], dict] = {}
    active: dict[str, list] = {}  # track -> [file, when it last moved, bytes so far]

    def start(key: str) -> None:
        while lines[key]:
            c = lines[key].pop(0)
            try:
                sk(f"transfers/downloads/{urllib.parse.quote(c['user'], safe='')}", "POST",
                   [{"filename": c["filename"], "size": int(c["size"])}], timeout=60)
            except OSError:
                continue  # offline: next
            active[key] = [c, time.time(), 0]
            return
        log(f"rescue: no peer or format left for {key}")

    def poll() -> None:
        nonlocal queue
        if not active:
            return
        now = time.time()
        queue = {(u["username"], f["filename"]): f for u in sk("transfers/downloads") or []
                 for dr in u.get("directories", []) for f in dr.get("files", [])}
        for key, a in list(active.items()):
            c, since, sent = a
            f = queue.get((c["user"], c["filename"]))
            state = (f or {}).get("state", "")
            if "Succeeded" in state:
                del active[key]
                lossless = c["filename"].rsplit(".", 1)[-1].lower() in LOSSLESS
                if not (bad := corrupt(slskd_path(c))) and lossless and fake_lossless(slskd_path(c)):
                    bad = "lossless made from a lossy file"
                if bad:
                    log(f"rescue: {c['user']}'s copy of {key} is damaged ({bad}), trying the next peer")
                    with contextlib.suppress(OSError):
                        os.remove(slskd_path(c))
                    start(key)
                else:
                    done.append(c)
            elif f and (f.get("bytesTransferred") or 0) > sent:
                a[1:] = [now, f["bytesTransferred"]]
            elif GAVE_UP.search(state) or now - since > (STALL_S if f else 60):
                if f and not GAVE_UP.search(state):
                    cancel(c["user"], f["id"])
                log(f"rescue: {c['user']} did not send {key}, trying the next peer")
                del active[key]
                start(key)

    for t in missing:  # each download starts as soon as it is found: the searches alone can take half an hour
        for q in queries(t):  # the next query only when this one found no one
            if line := candidates(t, search(q)):
                key = f"{t['artist']} - {t['title']}"
                lines[key] = line
                start(key)
                break
        poll()
    log(f"rescue: {len(missing)} tracks missing, {len(lines)} found on Soulseek")
    deadline = time.time() + RESCUE_MIN * 60
    while active and time.time() < deadline:
        time.sleep(20)
        poll()
    for c, *_ in active.values():  # out of time
        f = queue.get((c["user"], c["filename"]))
        if f:
            cancel(c["user"], f["id"])

    os.makedirs(dest, exist_ok=True)
    moved = 0
    for c in done:
        src = slskd_path(c)
        try:
            shutil.move(src, os.path.join(dest, os.path.basename(src)))
            moved += 1
            if not os.listdir(os.path.dirname(src)):
                os.rmdir(os.path.dirname(src))
        except OSError as e:
            log(f"rescue: could not move {src}: {e}")
    return moved


def cancel(user: str, fid: str) -> None:
    for q in ("", "?remove=true"):
        try:
            sk(f"transfers/downloads/{urllib.parse.quote(user, safe='')}/{fid}{q}", "DELETE")
        except OSError:
            pass


# --------------------------------------------------------------------------
# Navidrome (Subsonic API)
# --------------------------------------------------------------------------


class Navidrome:
    def __init__(self, url: str, user: str, password: str):
        self.url, self.user, self.password = url, user, password

    def signed(self, endpoint: str, **params) -> str:
        salt = secrets.token_hex(8)
        params.update({"u": self.user, "s": salt, "t": hashlib.md5((self.password + salt).encode()).hexdigest(),
                       "v": "1.16.1", "c": "ainulindale", "f": "json"})
        return f"{self.url}/rest/{endpoint}?{urllib.parse.urlencode(params)}"

    def call(self, endpoint: str, **params) -> dict:
        resp = http_json(self.signed(endpoint, **params), timeout=30).get("subsonic-response", {})
        if resp.get("status") != "ok":
            raise HttpError(f"Navidrome {endpoint}: {resp.get('error', {}).get('message', 'failed')}")
        return resp

    def playlists(self) -> list[dict]:
        return self.call("getPlaylists").get("playlists", {}).get("playlist", []) or []

    def playlist_entries(self, pid: str) -> list[dict]:
        return self.call("getPlaylist", id=pid).get("playlist", {}).get("entry", []) or []

    def artists(self) -> list[dict]:
        idx = self.call("getArtists").get("artists", {}).get("index", []) or []
        return [a for i in idx for a in i.get("artist", []) or []]

    def songs_by(self, artist: str) -> list[dict]:
        """Songs matching an artist name (a search, so the caller checks the artist field)."""
        return self.call("search3", query=artist, songCount=500, artistCount=0, albumCount=0
                         ).get("searchResult3", {}).get("song", []) or []

    def all_songs(self) -> list[dict]:
        """The whole library (an empty search3 query lists every song), with userRating and starred."""
        out, offset = [], 0
        while True:
            page = self.call("search3", query="", songCount=500, songOffset=offset, artistCount=0, albumCount=0
                             ).get("searchResult3", {}).get("song", []) or []
            out += page
            if len(page) < 500:
                return out
            offset += 500

    def starred(self) -> list[dict]:
        return self.call("getStarred2").get("starred2", {}).get("song", []) or []

    def delete_playlist(self, pid: str) -> None:
        self.call("deletePlaylist", id=pid)

    def scan(self) -> None:
        self.call("startScan")


def navidrome() -> Navidrome | None:
    if NAVIDROME_URL and NAVIDROME_USER:
        return Navidrome(NAVIDROME_URL, NAVIDROME_USER, NAVIDROME_PASS)
    return None


# --------------------------------------------------------------------------
# Retention
# --------------------------------------------------------------------------

# (label, playlist-name regex, download-folder regex, how many to keep)
def families() -> list[tuple[str, re.Pattern, re.Pattern, int]]:
    fams = [
        ("ListenBrainz weekly exploration",
         re.compile(r"^Weekly-Exploration-(\d{4})-Week(\d{1,2})$"),
         re.compile(r"^Weekly-Exploration-(\d{4})-Week(\d{1,2})$"), KEEP_WEEKS),
        # pre-2.1 Last.fm playlists: no new ones are made, so they all go (starred tracks are rescued)
        ("old Last.fm recommendations",
         re.compile(r"^Lastfm-Recommended-(\d{4})-Week(\d{1,2})$"),
         re.compile(r"^custom-lastfm-(\d{4})-(\d{1,2})$", re.I), 0),
    ]
    for m in PRESETS.values():  # every preset, enabled or not, so a mix you switch off still ages out
        unit = {"day": "Day", "week": "Week", "month": "Month"}[m.period]
        fams.append((f"{m.name} discovery mix",
                     re.compile(rf"^Discovery-{m.name.title()}-(\d{{4}})-{unit}(\d{{1,3}})$"),
                     re.compile(rf"^custom-{m.name}-(\d{{4}})-(\d{{1,3}})$", re.I), KEEP_WEEKS))
    if PRUNE_LEGACY_JAMS:
        jams = re.compile(r"^(?:Weekly|Daily)-Jams(?:-(\d{4})-(?:Week|Day)(\d{1,3}))?$")
        fams.append(("legacy jams", jams, jams, 0))
    return fams


def split_keep(names: list[str], rx: re.Pattern, keep: int) -> tuple[list[str], list[str]]:
    def order(n: str):
        g = rx.match(n).groups()
        return int(g[0] or 0), int(g[1] or 0)
    # a set: the same name can exist twice in Navidrome (duplicates left by older setups)
    # and must only ever use up one of the "keep" slots
    ranked = sorted({n for n in names if rx.match(n)}, key=order, reverse=True)
    return ranked[:keep], ranked[keep:]


def rescue_or_delete(folder: str, protected: set[tuple[int, str]], dry: bool) -> tuple[int, int]:
    """Delete an expired download folder; files you starred or playlisted move to Keepers/ instead."""
    rescued = removed = 0
    for root, _dirs, files in os.walk(folder):
        for fn in files:
            path = os.path.join(root, fn)
            ext = os.path.splitext(fn)[1].lower()
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            if ext in AUDIO_EXT and (size, ext.lstrip(".")) in protected:
                rescued += 1
                if not dry:
                    os.makedirs(KEEPERS_DIR, exist_ok=True)
                    dest = os.path.join(KEEPERS_DIR, fn)
                    if os.path.exists(dest):
                        stem, e = os.path.splitext(fn)
                        dest = os.path.join(KEEPERS_DIR, f"{stem}.{int(time.time())}{e}")
                    shutil.move(path, dest)
            else:
                removed += 1
    if not dry:
        shutil.rmtree(folder, ignore_errors=True)
        if os.path.isdir(folder):
            log(f"  could not fully remove {folder} (permissions? files from an older root-run setup?)")
    return rescued, removed


def sweep_empty_slskd_dirs(dry: bool) -> None:
    """Explo moves finished files out of slskd's folder; drop empty shells older than a day."""
    if not os.path.isdir(SLSKD_DIR) or os.path.isdir(os.path.join(SLSKD_DIR, "explo")):
        return  # an explo/ folder in here means slskd downloads into the library root: hands off
    cutoff = time.time() - 86400
    for name in os.listdir(SLSKD_DIR):
        path = os.path.join(SLSKD_DIR, name)
        if name == "incomplete" or not os.path.isdir(path):
            continue
        try:
            if not os.listdir(path) and os.path.getmtime(path) < cutoff:
                log(f"  removing empty slskd folder {name}")
                if not dry:
                    os.rmdir(path)
        except OSError:
            pass


def prune(dry: bool = False) -> None:
    tag = "[dry-run] " if dry else ""
    nd = navidrome()
    doomed_playlists: list[dict] = []
    all_playlists: list[dict] = []
    if nd:
        try:
            all_playlists = nd.playlists()
        except HttpError as e:
            log(f"prune: Navidrome unreachable ({e}); nothing pruned this time")
            return
    try:
        folders = [d for d in os.listdir(DATA_DIR) if os.path.isdir(os.path.join(DATA_DIR, d))]
    except OSError:
        folders = []

    doomed_folders: list[str] = []
    for label, pl_rx, dir_rx, keep in families():
        kept, old = split_keep([p["name"] for p in all_playlists], pl_rx, keep)
        old_set = set(old)
        doomed_playlists += [p for p in all_playlists if p["name"] in old_set]
        for name in kept:  # duplicates of a week that stays: keep the fullest copy only
            twins = sorted((p for p in all_playlists if p["name"] == name),
                           key=lambda p: int(p.get("songCount") or 0), reverse=True)
            if len(twins) > 1:
                log(f"{tag}prune {label}: {len(twins) - 1} duplicate(s) of {name}")
                doomed_playlists += twins[1:]
        _, old_dirs = split_keep(folders, dir_rx, keep)
        doomed_folders += old_dirs
        if old or old_dirs:
            log(f"{tag}prune {label}: {len(old)} playlist(s), {len(old_dirs)} folder(s) beyond the newest {keep}")

    if not doomed_playlists and not doomed_folders:
        sweep_empty_slskd_dirs(dry)
        return

    # Anything starred, rated 4-5, or sitting in a playlist that survives, must not be deleted.
    # Navidrome hides real paths by default, so files are matched by exact byte size + extension.
    protected: set[tuple[int, str]] = set()
    if nd and PRUNE_FILES and KEEP_FAVOURITES and doomed_folders:
        try:
            doomed_ids = {p["id"] for p in doomed_playlists}
            songs = nd.starred()
            with ThreadPoolExecutor(8) as pool:  # one call per playlist; Navidrome is local
                for p, entries in zip(all_playlists, pool.map(nd.playlist_entries, [p["id"] for p in all_playlists])):
                    # all of a surviving playlist; of an expiring one, what you rated 4 or 5
                    songs += [e for e in entries if p["id"] not in doomed_ids or int(e.get("userRating") or 0) >= 4]
            protected = {(int(s["size"]), str(s.get("suffix", "")).lower()) for s in songs if s.get("size")}
        except HttpError as e:
            log(f"prune: could not read favourites ({e}); keeping files this time to be safe")
            doomed_folders = []

    for p in doomed_playlists:
        log(f"{tag}  delete playlist {p['name']}")
        if not dry:
            try:
                nd.delete_playlist(p["id"])
            except HttpError as e:
                log(f"  failed: {e}")
            m = re.match(r"^(?:Discovery-(\w+)|Lastfm-Recommended)-(\d{4})-[A-Za-z]+(\d{1,3})$", p["name"])
            if m:  # forget the matching entry in Explo's custom playlist registry
                unregister_custom_playlist(f"custom-{(m.group(1) or 'lastfm').lower()}-{m.group(2)}-{int(m.group(3))}")

    if PRUNE_FILES:
        for d in doomed_folders:
            rescued, removed = rescue_or_delete(os.path.join(DATA_DIR, d), protected, dry)
            log(f"{tag}  delete folder {d}: {removed} file(s) removed, {rescued} kept in Keepers/")
        if doomed_folders and nd and not dry:
            try:
                nd.scan()
            except HttpError:
                pass  # needs an admin user; Navidrome's own scheduled scan will catch up

    sweep_empty_slskd_dirs(dry)


# --------------------------------------------------------------------------
# The tick
# --------------------------------------------------------------------------


def delete_playlist_named(name: str) -> None:
    nd = navidrome()
    if not nd:
        return
    try:
        for p in nd.playlists():
            if p["name"] == name:
                log(f"removing earlier partial playlist {name}")
                nd.delete_playlist(p["id"])
    except HttpError as e:
        log(f"could not check for an existing '{name}' playlist: {e}")


def step_listenbrainz(state: dict) -> str:
    """Returns: imported | current | waiting | down | failed | disabled"""
    if not (LB_ENABLED and LB_USER):
        return "disabled"
    lb = state["listenbrainz"]
    try:
        latest = lb_latest_playlist(LB_USER)
    except HttpError as e:
        log(f"ListenBrainz is not answering: {e}")
        return "down"
    if not latest or not latest["mbid"]:
        log("ListenBrainz has no Weekly Exploration playlist for this user yet")
        return "waiting"
    if latest["mbid"] == lb.get("imported_mbid"):
        log(f"ListenBrainz: newest playlist ({latest['date'][:10]}) is already imported")
        return "current" if lb_is_fresh(state) else "waiting"
    if lb.get("attempt_mbid") == latest["mbid"] and lb.get("attempts", 0) >= LB_MAX_ATTEMPTS:
        log(f"ListenBrainz: giving up on playlist {latest['mbid']} after {LB_MAX_ATTEMPTS} failed attempts")
        return "failed"

    log(f"ListenBrainz: new playlist '{latest['title']}' ({latest['date'][:10]})")
    if not slskd_ready():
        return "failed"
    lb["attempts"] = lb.get("attempts", 0) + 1 if lb.get("attempt_mbid") == latest["mbid"] else 1
    lb["attempt_mbid"] = latest["mbid"]
    save_state(state)

    delete_playlist_named(lb_playlist_name())
    rc = run_explo("--playlist=weekly-exploration", "--replace-playlist=false")
    if rc != 0:
        log(f"Explo exited with code {rc} on the ListenBrainz import (attempt {lb['attempts']}/{LB_MAX_ATTEMPTS})")
        return "failed"
    lb.update({"imported_mbid": latest["mbid"], "imported_date": latest["date"],
               "imported_at": dt.datetime.now().isoformat(timespec="seconds"), "attempts": 0})
    save_state(state)
    return "imported"


def step_mix(state: dict, mix: Mix) -> str:
    """Returns: imported | current | failed | disabled"""
    if not (LB_USER and LB_TOKEN):
        log(f"discovery {mix.name}: needs LISTENBRAINZ_USER and LISTENBRAINZ_USER_TOKEN")
        return "disabled"
    st = state["mixes"].setdefault(mix.name, {})
    pid, name = mix.ids()
    if st.get("playlist") == name:
        return "current"
    try:
        tracks = build(mix)
    except HttpError as e:
        log(f"discovery {mix.name}: ListenBrainz is not answering: {e}")
        return "failed"
    if mix.name == "fresh" and not tracks:  # a quiet fortnight is not a failure; look again next tick
        log("discovery fresh: nothing new from your artists yet")
        return "current"
    if len(tracks) < (1 if mix.name == "fresh" else min(5, mix.tracks)):
        log(f"discovery {mix.name}: only {len(tracks)} usable tracks; will retry on the next tick")
        return "failed"
    if not slskd_ready():
        return "failed"
    register_custom_playlist(pid, name, tracks)
    rc = run_explo(f"--playlist={pid}")  # replace-playlist defaults to true: a re-run overwrites, never duplicates
    if rc != 0:
        log(f"Explo exited with code {rc} on {name}")
        return "failed"
    rescue(name, tracks, pid.title(), f"--playlist={pid}")
    nd = navidrome()
    missing: list[dict] = []
    if nd:
        try:
            missing = missing_tracks(name, tracks)
        except HttpError as e:
            log(f"discovery {mix.name}: could not check which tracks arrived ({e}); counting them all")
    remember_picks(tracks, missing)
    remember_trials(mix.name, [t for t in tracks if t not in missing])
    remember_why(name, tracks)
    if nd:
        try:
            for p in nd.playlists():
                if p["name"] == name:
                    nd.call("updatePlaylist", playlistId=p["id"], comment=playlist_comment(mix, tracks))
        except HttpError as e:
            log(f"discovery {mix.name}: could not set the playlist comment ({e})")
    st.update({"playlist": name, "tracks": len(tracks), "imported_at": dt.datetime.now().isoformat(timespec="seconds")})
    save_state(state)
    return "imported"


def tick() -> int:
    state = load_state()
    lb_status = step_listenbrainz(state)
    mixes = {m.name: step_mix(state, m) for m in configured_mixes()}
    try:
        prune()
    except Exception as e:  # pruning must never take the run down with it
        log(f"prune failed: {type(e).__name__}: {e}")
    state = load_state()
    state["last_tick"] = {"at": dt.datetime.now().isoformat(timespec="seconds"),
                          "listenbrainz": lb_status, "mixes": mixes}
    state["outcomes"] = outcomes()[0]
    save_state(state)
    log("done: " + " ".join(f"{k}={v}" for k, v in {"listenbrainz": lb_status, **mixes}.items()))
    return 75 if "failed" in (lb_status, *mixes.values()) else 0


def status() -> int:
    print(json.dumps(load_state(), indent=2))
    n, = db().execute("SELECT COUNT(*) FROM cache").fetchone()
    picks = dict(db().execute("SELECT kind, COUNT(*) FROM picks GROUP BY kind").fetchall())
    print(f"cache: {n} lookups, history: {picks.get('artist', 0)} artists / {picks.get('recording', 0)} tracks")
    if USES_SLSKD and SLSKD_URL and SLSKD_API_KEY:
        try:
            print("slskd:", Slskd(SLSKD_URL, SLSKD_API_KEY).server_state().get("state"))
        except HttpError as e:
            print("slskd: unreachable -", e)
    if LB_USER:
        try:
            print("listenbrainz newest:", lb_latest_playlist(LB_USER))
        except HttpError as e:
            print("listenbrainz: down -", e)
    return 0


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "status":
        return status()
    if cmd == "preview":  # what a mix would pick right now; nothing is downloaded or remembered
        mix = PRESETS.get(sys.argv[2] if len(sys.argv) > 2 else "weekly")
        if not (mix and LB_USER and LB_TOKEN):
            print(f"usage: preview [{'|'.join(PRESETS)}], with LISTENBRAINZ_USER and LISTENBRAINZ_USER_TOKEN set")
            return 2
        last = None
        for t in build(mix):
            print(f"{t['artist']} - {t['title']}" + (f"  [{t['release']}]" if t["release"] else ""))
            if t.get("_why") and t["_why"] != last:  # once per album, not on every track of it
                print(f"    why: {t['_why']}")
            last = t.get("_why")
        return 0
    if cmd not in ("run", "prune", "radio", "fill"):
        print(__doc__)
        return 2

    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:  # one Explo at a time: a radio waits for no tick, it says so
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("another run is still in progress, " + ("try again when it is done" if cmd in ("radio", "fill") else "skipping"))
            return 75 if cmd in ("radio", "fill") else 0
        if cmd == "prune":
            prune(dry="--dry-run" in sys.argv)
            return 0
        if cmd == "radio":
            return make_radio(sys.argv[2:])
        if cmd == "fill":
            return fill(" ".join(sys.argv[2:]))
        return tick()


if __name__ == "__main__":
    sys.exit(main())
