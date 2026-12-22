"""Offline self-check for the discovery mixes: python3 discovery/test_discover.py"""
import datetime as dt
import os
import random
import re
import sys
import tempfile
import threading

os.environ.update(WEB_DATA_PATH=tempfile.mkdtemp(), LISTENBRAINZ_USER="me", LISTENBRAINZ_USER_TOKEN="t")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import discover as d  # noqa: E402

# seeds A, B; K is already known. hop 1: C D E, hop 2: F G H
GRAPH = {"A": ["C", "D", "K"], "B": ["D", "E"], "C": ["F"], "D": ["G"], "E": ["H"], "K": ["A"]}
ALBUM_OF = {"F"}
# song radio: s1 is heard next to three nX songs, one nY song and itself; s2 next to one nZ song
# echoes: you played e-a twice and e-b once last week. e1 (new artist E1) is like both; e2 (E2) only like e-a;
# e3's artist name is known (nK); e4 is by K under another name, caught by MBID; e5 has no artist on ListenBrainz
ECHO_STATS = [{"recording_mbid": "e-a", "track_name": "Ea", "artist_name": "nA", "listen_count": 4},
              {"recording_mbid": "e-b", "track_name": "Eb", "artist_name": "nB", "listen_count": 1}]
ARTIST_OF = {"e1": "E1", "e2": "E2", "e3": "K", "e4": "K", "e2b": "E2"}
SIMILAR_SONGS = {"s1": [{"recording_mbid": m, "recording_name": t, "artist_credit_name": a, "score": 9}
                        for m, t, a in [("s1", "A-song0", "nA"), ("x1", "x1", "nX"), ("x2", "x2", "nX"),
                                        ("x3", "x3", "nX"), ("y1", "y1", "nY")]],
                 "e-a": [{"recording_mbid": m, "recording_name": m, "artist_credit_name": a, "score": 9}
                         for m, a in [("e1", "ne1"), ("e2", "ne2"), ("e2b", "ne2"), ("e3", "nK"), ("e4", "kay"),
                                      ("e5", "ne5")]],
                 "e-b": [{"recording_mbid": "e1", "recording_name": "e1", "artist_credit_name": "ne1", "score": 9}],
                 "s2": [{"recording_mbid": "z1", "recording_name": "z1", "artist_credit_name": "nZ", "score": 9}]}


HEARD = [("nA", f"A-song{i}") for i in range(30) if i not in (1, 2)] + [("nB", f"B-song{i}") for i in range(30) if i != 5]
RELEASES = [  # fresh_releases: W outranks X, C is a compilation, Y was already given, Z is in the library
    {"artist_credit_name": "nX", "release_mbid": "rel-X", "release_name": "X-lp", "confidence": 1},
    {"artist_credit_name": "nW", "release_mbid": "rel-W", "release_name": "W-lp", "confidence": 9},
    {"artist_credit_name": "nC", "release_mbid": "rel-C", "release_name": "C-best", "confidence": 9,
     "release_group_secondary_type": "Compilation"},
    {"artist_credit_name": "nY", "release_mbid": "rel-Y", "release_name": "Y-lp", "confidence": 5},
    {"artist_credit_name": "nZ", "release_mbid": "rel-Z", "release_name": "Z-lp", "confidence": 5},
]


class FakeNavidrome:
    def artists(self):
        return []

    def songs_by(self, artist):
        return {"nA": [{"artist": "nA", "title": "A-song1 (Live)", "album": "A-live"}],
                "nZ": [{"artist": "The nZ", "title": "z", "album": "Z LP"}]}.get(artist, [])


POPULAR: list = []


def fake_cached(url, ttl, **p):
    if url.endswith("/popularity/artist"):
        return POPULAR
    if url.endswith("/fresh_releases"):
        return {"payload": {"releases": RELEASES}}
    if url.endswith("/recordings") and p["range"] == "week":
        return {"payload": {"recordings": ECHO_STATS}}
    if url.endswith("/metadata/recording/"):
        return {m: {"artist": {"artists": [{"artist_mbid": ARTIST_OF[m]}]}} for m in p["recording_mbids"].split(",")
                if m in ARTIST_OF}
    if url.endswith("/recordings"):
        return {"payload": {"recordings": [{"artist_name": a, "track_name": t} for a, t in HEARD]}}
    if "/stats/user/" in url:
        names = ["A", "B"] if p["range"] != "all_time" else ["A", "B", "K"]
        return {"payload": {"artists": [{"artist_mbid": n, "artist_name": f"n{n}", "listen_count": 10}
                                        for n in names] if p.get("offset", 0) == 0 else []}}
    if url == f"{d.MB_API}/artist":  # name search: "Untagged" has one sure match, "Twin" two, others none
        hits = {'"Untagged"': [("A", "Untagged alias", 100), ("Q", "Untagged", 90)],
                '"Twin"': [("A", "Twin X", 100), ("B", "Twin Y", 100)]}.get(p["query"], [])
        return {"artists": [{"id": i, "name": n, "score": sc} for i, n, sc in hits]}
    if url == d.LB_SIMILAR_REC:
        return SIMILAR_SONGS.get(p["recording_mbids"], [])
    if url == d.LB_SIMILAR:
        return [{"artist_mbid": m, "name": f"n{m}", "score": 100 - i} for i, m in enumerate(GRAPH.get(p["artist_mbids"], []))]
    m = url.rstrip("/").rsplit("/", 1)[-1]
    if "top-recordings" in url:
        return [{"artist_name": f"n{m}", "recording_name": f"{m}-song{i}", "recording_mbid": f"{m}-r{i}",
                 "release_name": ""} for i in range(30)]
    if "top-release-groups" in url:
        return [{"artist": {"name": f"n{m}"}, "release_group": {"type": "Album", "name": f"{m}-lp",
                                                                "caa_release_mbid": f"rel-{m}"}}] if m in ALBUM_OF else []
    if "/release/" in url:
        return {"media": [{"tracks": [{"title": f"{m}-t{i}", "recording": {"id": f"{m}-t{i}"}} for i in range(5)]}]}
    raise AssertionError(url)


real_cached, d.cached = d.cached, fake_cached
d.navidrome = lambda: None
d.log = lambda *_: None


def artists(tracks):
    return {t["_artist_mbid"] for t in tracks}


def sized(name, n):  # the toy graph only has 3 artists per hop; a small mix does not need to widen
    p = d.PRESETS[name]
    return d.Mix(p.name, p.period, n, p.seed_range, p.seeds, p.hops, p.rank, p.albums, p.sharp)


class Taste:  # starred X (never played on ListenBrainz), rated Y 4 and 4, Z 1, V a neutral 3
    def all_songs(self):
        return [{"artistId": "nd-x", "starred": "2026-12-01"}, {"artistId": "nd-y", "userRating": 4},
                {"artistId": "nd-y", "userRating": 4}, {"artistId": "nd-z", "userRating": 1},
                {"artistId": "nd-v", "userRating": 3}, {"artistId": "nd-x"}]

    def artists(self):
        return [{"id": f"nd-{m.lower()}", "name": f"n{m}", "musicBrainzId": m} for m in "XYZV"]


GRAPH.update(X=["Q"], Z=["C"])
d.navidrome = Taste
assert d.taste()[:2] == ({"X": 1.0, "Y": 0.5}, {"Z": 1 / 3}), d.taste()  # one bad song is a third of a verdict
starred = d.build_mix(sized("daily", 4), random.Random(1))
assert "Q" in artists(starred)  # stars steer the walk...
assert {t["_why"] for t in starred if t["_artist_mbid"] == "Q"} == {"nX ★5 → nQ"}  # ...and say so
d.navidrome = lambda: None
d.taste.cache_clear()
d.known_artists.cache_clear()

pool = {"C": {"score": 1.0}, "D": {"score": 1.0}, "Z": {"score": 1.0}}
d.steer_away(pool, {"Z": 1.0})  # C is Z's closest match, D is not similar to Z at all
assert "Z" not in pool and abs(pool["C"]["score"] - 0.2) < 1e-9 and pool["D"]["score"] == 1.0, pool

st_jude = [{"title": t} for t in ["Cavorting", "Acrylic", "Cavorting", "No You Didn't", "No You Didn’t",
                                   "Acrylic (acoustic)", "Kimberley"]]
assert [t["title"] for t in d.unique_titles(st_jude)] == ["Cavorting", "Acrylic", "No You Didn't", "Kimberley"]

# consensus: D is similar to both seeds, so it outranks C, which only A knows
layer = next(d.walk({"A": 1, "B": 1}, 2, random.Random(1)))[1]
assert layer["D"]["score"] > layer["C"]["score"], layer
# a 0 similarity is skipped, not left without a route (KeyError) or divided by (ZeroDivisionError)
real_sim = d.similar_artists
d.similar_artists = lambda m: [("Z0", "zero", 0.0)] if m == "A" else real_sim(m)
assert "Z0" not in next(d.walk({"A": 1}, 1, random.Random(1)), (0, {}))[1]
d.similar_artists = real_sim
# the web UI reads the database from its request threads
_got = []
d.whys("x"); _t = threading.Thread(target=lambda: _got.append(d.whys("x"))); _t.start(); _t.join()
assert _got == [{}], "SQLite refused a second thread"

# diversity: a seed with a huge neighbourhood still supplies at most its share (cap 4 of 6 here)
GRAPH.update(S=[f"s{i}" for i in range(20)], T=["t0", "t1", "t2"], U=["u0", "u1", "u2"])
real_top = d.lb_top_artists
d.lb_top_artists = lambda *_: [{"artist_mbid": m, "listen_count": 100} for m in "STU"]
for seed in range(20):
    wide = d.build_mix(d.Mix("t", "day", 6, "week", 3, (1, 1), (0, 3), 0), random.Random(seed))
    assert len(wide) == 6 and sum(a.startswith("s") for a in artists(wide)) <= 4, artists(wide)
# ...but when only that seed has new neighbours, the second pass still fills the mix
GRAPH.update(T=[], U=[])
assert len(d.build_mix(d.Mix("t", "day", 6, "week", 3, (1, 1), (0, 3), 0), random.Random(1))) == 6
d.lb_top_artists = real_top
d.known_artists.cache_clear()

daily = d.build_mix(sized("daily", 3), random.Random(1))
assert artists(daily) == {"C", "D", "E"}, artists(daily)  # close: hop 1 only, never known K or seeds
assert len({d.track_key(t["artist"], t["title"]) for t in daily}) == len(daily)
assert all(int(t["title"].split("song")[1]) < 3 for t in daily)  # daily takes the hits

monthly = d.build_mix(d.PRESETS["monthly"], random.Random(1))
assert artists(monthly) == {"F", "G", "H"}, artists(monthly)  # deep: hops 2-3
assert sum(t["release"] == "F-lp" for t in monthly) == 5  # F came as a whole album
assert all(int(t["title"].split("song")[1]) >= 3 for t in monthly if "song" in t["title"])  # and skips the hits

# why: every pick carries the route the walk took to it, seed first
assert {t["_why"] for t in daily} <= {"nA → nC", "nA → nD", "nB → nD", "nB → nE"}, {t["_why"] for t in daily}
assert {t["_why"] for t in monthly if t["release"] == "F-lp"} == {"nA → nC → nF"}
assert d.playlist_comment(d.PRESETS["monthly"], monthly).startswith("Made by Ainulindale from n")
d.remember_why("Discovery-Monthly-2026-Month12", monthly)
f_track = next(t["title"] for t in monthly if t["release"] == "F-lp")
assert d.whys("Discovery-Monthly-2026-Month12")[d.title_key(f_track)] == "nA → nC → nF"

d.remember_picks(daily)
rested = d.build_mix(sized("daily", 3), random.Random(2))
assert artists(rested) == {"F", "G", "H"}, artists(rested)  # C D E rest, so the mix walks one hop further

d.ARTIST_COOLDOWN_DAYS = 0  # cooldown over: C D E get a second chance...
assert artists(d.build_mix(sized("daily", 3), random.Random(3))) == {"C", "D", "E"}
d.remember_picks(daily)  # ...and after a second unplayed recommendation, never a third
assert artists(d.build_mix(sized("daily", 3), random.Random(4))) == {"F", "G", "H"}

d.navidrome = FakeNavidrome
d.remember_picks([{"_artist_mbid": "", "mbTrackId": "rel-Y-t0"}])
fresh = d.build(d.PRESETS["fresh"])
assert list(dict.fromkeys(t["release"] for t in fresh)) == ["W-lp", "X-lp"], fresh
assert all(t["_artist_mbid"] == "" for t in fresh)  # artists you know never enter the cooldown

deep = {t["artist"]: t["title"] for t in d.build(d.PRESETS["deepcuts"], random.Random(1))}
assert deep["nA"] == "A-song2" and deep["nB"] == "B-song5", deep  # unheard, and not the live one you own
assert set(deep) == {"nA", "nB", "nK"}, deep

rng = random.Random(0)  # weighted_sample: distinct keys, heavier ones first more often
assert sorted(d.weighted_sample({"a": 1, "b": 2, "c": 3}, 5, rng)) == ["a", "b", "c"]
share = sum(d.weighted_sample({"a": 9, "b": 1}, 1, rng) == ["a"] for _ in range(4000)) / 4000
assert 0.87 < share < 0.93, share

assert d.title_key("Closer (Remastered 2011)") == d.title_key("closer")
assert d.tag_hit({"black metal"}, {"metal"}) and d.tag_hit({"post-metal"}, {"metal"})
assert not d.tag_hit({"metalcore"}, {"metal"})
assert d.name_key("The Sigur Rós") == d.name_key("sigur ros")

# prune: of an expiring playlist, what you rated 4-5 moves to Keepers/, the rest is deleted
d.DATA_DIR = tempfile.mkdtemp()
d.KEEPERS_DIR = os.path.join(d.DATA_DIR, "Keepers")
old_week = os.path.join(d.DATA_DIR, "Weekly-Exploration-2020-Week1")
os.makedirs(old_week)
for w in (2, 3):  # the two newer weeks that stay
    os.makedirs(os.path.join(d.DATA_DIR, f"Weekly-Exploration-2020-Week{w}"))
for name, size in (("loved.mp3", 10), ("meh.mp3", 20)):
    with open(os.path.join(old_week, name), "wb") as f:
        f.write(b"x" * size)


class Library:
    deleted: list = []

    def playlists(self):
        return [{"id": f"p{w}", "name": f"Weekly-Exploration-2020-Week{w}"} for w in (1, 2, 3)]

    def playlist_entries(self, pid):
        return [{"size": 10, "suffix": "mp3", "userRating": 5}, {"size": 20, "suffix": "mp3", "userRating": 2}] \
            if pid == "p1" else []

    def starred(self):
        return []

    def delete_playlist(self, pid):
        self.deleted.append(pid)

    def scan(self):
        pass


d.navidrome = Library
d.prune()
assert Library.deleted == ["p1"] and not os.path.exists(old_week), Library.deleted
assert os.listdir(d.KEEPERS_DIR) == ["loved.mp3"]
d.navidrome = lambda: None

# bridges: J (anime) and P (post-punk) share nothing but Br, so Br is the bridge. M is a bridge too but
# you know it already; O is shared by P and Q, two seeds from one scene (they share most neighbours)
GRAPH.update(J=[f"j{i}" for i in range(9)] + ["Br", "M"], P=[f"p{i}" for i in range(9)] + ["Br", "M", "O"],
             Q=[f"p{i}" for i in range(9)] + ["O"])
real_top, real_known = d.lb_top_artists, d.known_artists
d.lb_top_artists = lambda *_: [{"artist_mbid": m, "artist_name": f"n{m}", "listen_count": 9} for m in "JPQNL"]  # N, L: no neighbours on ListenBrainz at all
d.known_artists = lambda: ({"M"}, set())
bridges = d.build(d.PRESETS["bridges"], random.Random(1))
assert artists(bridges) == {"Br"}, bridges
assert bridges[0]["_why"] == "nJ ← nBr → nP", bridges[0]["_why"]
assert d.playlist_comment(d.PRESETS["bridges"], bridges).startswith("Made by Ainulindale: artists between nJ and nP")
d.lb_top_artists, d.known_artists = real_top, real_known

# radio: your songs first, one more by their artist, then its neighbours, known ones included (K): owned
# tracks are what Explo finds instead of downloading. A song whose artist has no MBID is kept, not walked from.
class Radio:
    def call(self, endpoint, **p):
        assert endpoint == "getArtist", endpoint
        return {"artist": {"musicBrainzId": {"nd-a": "A"}.get(p["id"])}}

    def all_songs(self):
        return []

    def artists(self):
        return []


d.navidrome = Radio
d.taste.cache_clear()
picked = [{"title": "A-song0", "artist": "nA", "album": "A-lp", "artistId": "nd-a"},
          {"title": "Mine", "artist": "nobody", "artistId": "nd-none"}]
radio = d.build_radio(picked, 6, random.Random(1))
assert [t["_why"] for t in radio[:3]] == ["your pick", "your pick", "more from nA"], radio
assert radio[2]["artist"] == "nA" and radio[2]["title"] != "A-song0"
assert {t["artist"] for t in radio[3:]} == {"nC", "nD", "nK"} and len(radio) == 6, radio
assert {t["_why"] for t in radio[3:]} == {"nA → nC", "nA → nD", "nA → nK"}
assert d.radio_name(picked) == "Radio: A-song0 + 1"
# files without MBID tags: MusicBrainz finds the artist by name, only when it is sure
assert d.mb_artist_id("Untagged") == "A" and d.mb_artist_id("Twin") == "" and d.mb_artist_id("") == ""
radio = d.build_radio([{"title": "U-song", "artist": "Untagged", "artistId": "nd-none"}], 3, random.Random(1))
assert [t["_why"] for t in radio[:2]] == ["your pick", "more from Untagged"] and len(radio) == 3, radio
assert radio[1]["artist"] == "nA" and radio[2]["_why"].startswith("Untagged → "), radio

# with recording ids: similar songs first, taking turns between your songs, at most 2 per artist (one of
# x1-x3 is left out); the one slot left is filled the artist way
picked = [{"title": "A-song0", "artist": "nA", "artistId": "nd-a", "musicBrainzId": "s1"},
          {"title": "Other", "artist": "nobody", "artistId": "nd-none", "musicBrainzId": "s2"}]
radio = d.build_radio(picked, 7, random.Random(1))
assert sorted(t["artist"] for t in radio[2:6]) == ["nX", "nX", "nY", "nZ"], radio
assert radio[2]["_why"] in ("plays like A-song0", "plays like Other") and radio[3]["_why"] != radio[2]["_why"]
assert radio[6]["_why"] == "more from nA" and len(radio) == 7, radio
d.navidrome = lambda: None
d.taste.cache_clear()

# echoes: songs by artists new to you, one per artist, saying which of your songs they play like
echoes = d.build(sized("echoes", 5), random.Random(1))
assert sorted(t["mbTrackId"] for t in echoes) in (["e1", "e2"], ["e1", "e2b"]), echoes
assert {t["_artist_mbid"] for t in echoes} == {"E1", "E2"}
assert next(t["_why"] for t in echoes if t["mbTrackId"] == "e1") in ("plays like Ea (nA)", "plays like Eb (nB)")
assert d.playlist_comment(d.PRESETS["echoes"], echoes).startswith("Made by Ainulindale: songs that play like ")
cands = [d.build(sized("echoes", 1), random.Random(i))[0]["mbTrackId"] for i in range(200)]
assert cands.count("e1") > cands.count("e2"), cands  # e1 is like two of yours, e2 like one

for mix in d.PRESETS.values():  # names Explo produces are the names retention recognises
    pid, name = mix.ids(dt.date(2026, 11, 27))
    fam = next(f for f in d.families() if f[0].startswith(mix.name))
    assert fam[1].match(name) and fam[2].match(pid.title()), (name, pid)
    m = re.match(r"^(?:Discovery-(\w+)|Lastfm-Recommended)-(\d{4})-[A-Za-z]+(\d{1,3})$", name)
    assert f"custom-{m.group(1).lower()}-{m.group(2)}-{int(m.group(3))}" == pid
assert d.PRESETS["daily"].ids(dt.date(2026, 11, 27))[1] == "Discovery-Daily-2026-Day331"
junk = ["Intro", "Skit #2", "Closer (Live at Wembley)", "Closer - Live", "Closer (Burial Remix)", "Closer [Demo]"]
keep = ["Closer", "Closer (Original Mix)", "Closer (Remastered 2011)", "Introspection", "Alive", "Live Forever"]
assert all(d.is_junk({"recording_name": n}) for n in junk), [n for n in junk if not d.is_junk({"recording_name": n})]
assert not any(d.is_junk({"recording_name": n}) for n in keep), [n for n in keep if d.is_junk({"recording_name": n})]
assert d.is_junk({"recording_name": "x", "length": 40_000}) and not d.is_junk({"recording_name": "x", "length": 200_000})

# rescue: every peer's flac before any mp3; low bitrates, other songs and live takes never; one file per peer
track = {"title": "Howl (Remastered)", "artist": "Covet", "release": "Effloresce"}
peer = lambda u, *fs, free=True: {"username": u, "hasFreeUploadSlot": free, "queueLength": 0, "uploadSpeed": 1,  # noqa: E731
                                  "files": [{"filename": f"M\\{u}\\{n}", "size": 9, "bitRate": b} for n, b in fs]}
responses = [peer("mp3", ("Covet - Howl.mp3", 320)), peer("slow", ("Covet - Howl.flac", None), free=False),
             peer("low", ("Covet - Howl.mp3", 128)), peer("live", ("Covet - Howl (Live).flac", None)),
             peer("other", ("Covet - Falkor.flac", None)), peer("noartist", ("Howl.flac", None)),
             peer("both", ("Covet - Howl.mp3", 320), ("Effloresce\\06 Howl.flac", None))]
assert [c["user"] for c in d.candidates(track, responses)] == ["both", "slow", "mp3"]
assert d.candidates(track, responses)[0]["filename"].endswith(".flac")

# both refuses, slow is offline, mp3 sends it: the file ends up in the playlist's folder
import urllib.parse  # noqa: E402
sl, out = tempfile.mkdtemp(), os.path.join(tempfile.mkdtemp(), "Custom-Radio-1")
os.makedirs(os.path.join(sl, "mp3"))
posted = []
STATES = {"both": "Completed, Rejected", "mp3": "Completed, Succeeded"}


def fake_sk(path, method="GET", body=None, timeout=15):
    if path == "transfers/downloads":
        if posted[-1][0] == "mp3":
            open(os.path.join(sl, "mp3", "Covet - Howl.mp3"), "w").close()
        return [{"username": u, "directories": [{"files": [{"id": "1", "filename": f, "state": STATES[u]}]}]}
                for u, f in posted]
    if path.startswith("transfers/downloads/") and method == "POST":
        user = urllib.parse.unquote(path.rsplit("/", 1)[1])
        if user == "slow":
            raise OSError("offline")
        posted.append((user, body[0]["filename"]))
        return None
    if path.endswith("/responses"):
        return [peer("mp3", ("Covet - Howl.mp3", 320)), peer("both", ("Covet - Howl.flac", None)),
                peer("slow", ("Covet - Howl.flac", None))]
    return {"isComplete": True}


d.sk, d.SLSKD_DIR, d.time.sleep = fake_sk, sl, lambda s: None
real_corrupt, d.corrupt = d.corrupt, lambda p: ""
assert d.fetch_missing([track], out) == 1
assert [u for u, _ in posted] == ["both", "mp3"], posted
assert os.listdir(out) == ["Covet - Howl.mp3"] and not os.path.exists(os.path.join(sl, "mp3"))

# a damaged copy is dropped for the next peer
posted.clear(); out2 = tempfile.mkdtemp()
for u in ("both", "mp3"):
    os.makedirs(os.path.join(sl, u), exist_ok=True)
open(os.path.join(sl, "both", "Covet - Howl.flac"), "w").close()
d.corrupt = lambda p: "bad frame" if p.endswith(".flac") else ""
STATES["both"], keep = "Completed, Succeeded", STATES["both"]
assert d.fetch_missing([track], out2) == 1 and os.listdir(out2) == ["Covet - Howl.mp3"]
assert not os.path.exists(os.path.join(sl, "both", "Covet - Howl.flac"))
STATES["both"], d.corrupt = keep, real_corrupt

# one file that cannot be moved does not leave the next one behind
three = [{"title": f"Song{i}", "artist": "Covet", "release": ""} for i in range(3)]
sl2, out3 = tempfile.mkdtemp(), tempfile.mkdtemp()
for i in (1, 2):  # Song0 is gone from disk
    os.makedirs(os.path.join(sl2, f"u{i}")); open(os.path.join(sl2, f"u{i}", f"Covet - Song{i}.flac"), "w").close()
real = d.sk, d.search, d.candidates, d.SLSKD_DIR, d.corrupt, d.fake_lossless
d.search, d.SLSKD_DIR, d.corrupt, d.fake_lossless = lambda q: [], sl2, lambda p: "", lambda p: False
d.candidates = lambda t, r: [{"user": f"u{t['title'][-1]}", "filename": f"u{t['title'][-1]}\\Covet - {t['title']}.flac", "size": 1}]
d.sk = lambda path, *a, **k: [{"username": f"u{i}", "directories": [{"files": [
    {"id": "1", "filename": f"u{i}\\Covet - Song{i}.flac", "state": "Completed, Succeeded"}]}]} for i in range(3)]
assert d.fetch_missing(three, out3) == 2 and len(os.listdir(out3)) == 2, os.listdir(out3)
d.sk, d.search, d.candidates, d.SLSKD_DIR, d.corrupt, d.fake_lossless = real

# strikes: once per mix, however many tracks; none when nothing by the artist arrived, which still rests them
album = [{"_artist_mbid": "Alb", "mbTrackId": f"alb{i}"} for i in range(5)]
gone = [{"_artist_mbid": "Gone", "mbTrackId": "gone"}]
d.remember_picks(album + gone, album[1:] + gone)
d.remember_picks(gone, gone)
assert not {"Alb", "Gone"} & d.struck_out() and {"Alb", "Gone"} <= d.recently_picked("artist", 1)
d.remember_picks(album)
assert "Alb" in d.struck_out()

# popularity: C has the higher raw score but everyone plays it; D is what is particular to A. No data, no change
assert [m for m, *_ in d.similar_artists("A")][:2] == ["C", "D"]
POPULAR[:] = [{"artist_mbid": "C", "total_listen_count": 90_000_000}, {"artist_mbid": "D", "total_listen_count": 200_000},
              {"artist_mbid": "K", "total_listen_count": None}]
assert d.similar_artists("A")[0][::2] == ("D", 1.0), d.similar_artists("A")
POPULAR.clear()

# outcomes: two weeks on, Hit was played more than the 1 track given, Miss was not, New is too recent to judge
real = d.all_time_artists
d.all_time_artists = lambda: [{"artist_mbid": "Hit", "listen_count": 5}, {"artist_mbid": "Miss", "listen_count": 1}]
pick = lambda a, *roots: {"_artist_mbid": a, "_roots": list(roots)}  # noqa: E731
d.remember_trials("weekly", [pick("Hit", "good"), pick("Miss", "bad")])
d.remember_trials("bridges", [pick("Hit", "good", "good2")])
d.db().execute("UPDATE trials SET at = at - 20 * 86400")
d.remember_trials("weekly", [pick("New", "bad")])
mixes, by_seed = d.outcomes()
assert mixes == {"weekly": [1, 2], "bridges": [1, 1]}, mixes
assert by_seed == {"good": [2, 2], "good2": [1, 1], "bad": [0, 1]}, by_seed
pull = d.seed_pull()
assert 0.5 <= pull["bad"] < 1 < pull["good"] <= 2, pull
d.all_time_artists = lambda: []  # no statistics: nobody is judged
assert d.outcomes() == ({}, {}) and d.seed_pull() == {}
d.all_time_artists = real
d.db().execute("DELETE FROM trials")

# length: the right one first even as mp3, a little off last, another version never, unknown is fine
sized_file = lambda u, ext, s: {"username": u, "files": [{"filename": f"{u}\\Covet - Howl.{ext}", "length": s, "bitRate": 320}]}  # noqa: E731
got = d.candidates({**track, "_length": 200_000}, [sized_file("near", "flac", 220), sized_file("exact", "mp3", 201),
                                                   sized_file("extended", "flac", 400), sized_file("unknown", "flac", None)])
assert [c["user"] for c in got] == ["unknown", "exact", "near"], got

# cached: an empty answer is asked again after a day, a real one is kept; a POST is cached by its body
calls = []
real_http, d.http_json = d.http_json, lambda url, **k: calls.append(k["method"]) or (None if "empty" in url else [k["body"]])
real_pace, d.pace = d.pace, lambda url: None
for url in ("http://x/empty", "http://x/full"):
    real_cached(url, 30); d.db().execute("UPDATE cache SET at = at - 2 * 86400"); real_cached(url, 30)
assert len(calls) == 3, calls
assert real_cached("http://x/p", 30, body=[1]) == [[1]] and real_cached("http://x/p", 30, body=[2]) == [[2]]
assert real_cached("http://x/p", 30, body=[1]) == [[1]] and calls[3:] == ["POST", "POST"]
d.http_json, d.pace = real_http, real_pace

# avoid tags: bridges and echoes obey them too, and an artist whose tags cannot be read is left out
real = d.AVOID_TAGS, d.artist_tags, d.lb_top_artists, d.known_artists


def tags_of(m):
    if m == "E2":
        raise d.HttpError("HTTP 503")
    return {"black metal"} if m in ("E1", "Br", "C") else set()


d.AVOID_TAGS, d.artist_tags = {"metal"}, tags_of
assert d.build(sized("echoes", 5), random.Random(1)) == []
d.lb_top_artists = lambda *_: [{"artist_mbid": m, "artist_name": f"n{m}", "listen_count": 9} for m in "JP"]
d.known_artists = lambda: ({"M"}, set())
assert "Br" not in artists(d.build(d.PRESETS["bridges"], random.Random(1)))
d.AVOID_TAGS, d.artist_tags, d.lb_top_artists, d.known_artists = real

# queries: Soulseek's word split, version stripped, artist wildcarded, album last
assert d.queries({"artist": "Sgt. Pepper's", "title": "Song - 2009 Remaster (Live)", "release": "Rev"}) == [
    "Sgt Pepper s Song 2009 Remaster", "Sgt Pepper s Song", "*gt *epper s Song 2009 Remaster", "Rev Song 2009 Remaster"]

# corrupt: a clean FLAC passes, one with garbage in the middle is caught (only where ffmpeg is installed)
if d.shutil.which("ffmpeg"):
    f = os.path.join(tempfile.mkdtemp(), "t.flac")
    d.subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=5", f], check=True)
    assert d.corrupt(f) == ""
    raw = bytearray(open(f, "rb").read()); raw[len(raw) // 2:len(raw) // 2 + 2000] = os.urandom(2000)
    open(f, "wb").write(raw)
    assert d.corrupt(f), "damaged FLAC passed"
    # fake lossless: noise kept whole passes, the same noise through a 320 kbps MP3 is caught
    tmp = tempfile.mkdtemp()
    real, mp3, fake = (os.path.join(tmp, n) for n in ("real.flac", "x.mp3", "fake.flac"))
    for cmd in (["-f", "lavfi", "-i", "anoisesrc=d=10:c=pink:a=0.3", "-ar", "44100", real],
                ["-i", real, "-b:a", "320k", mp3], ["-i", mp3, fake]):
        d.subprocess.run(["ffmpeg", "-v", "error", *cmd], check=True)
    assert not d.fake_lossless(real) and d.fake_lossless(fake)

# fill: a mix while Explo keeps its track list; never a radio or an older ListenBrainz week
os.makedirs(os.path.join(d.CONFIG_DIR, "cache"), exist_ok=True)
open(os.path.join(d.CONFIG_DIR, "cache", "custom-weekly-2026-50.json"), "w").write('{"tracks": []}')
assert d.fillable("Discovery-Weekly-2026-Week50") and not d.fillable("Discovery-Weekly-2026-Week49")
assert not d.fillable("Radio: Howl") and not d.fillable("Weekly-Exploration-2020-Week1")
print("ok")
