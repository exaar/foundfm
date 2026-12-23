"""FoundFM: harvest everything MusicBrainz knows about our artists, albums (releases) and tracks (recordings).

HARD RULE: at most ONE request per second to musicbrainz.org (we keep >= 1.1 s between request starts, one
worker thread, all requests go through `_get`). Work is resumable and runs most-played first.
Raw API answers are stored (zlib-compressed JSON) in data/mb.db, so nothing the API returns is thrown away.
"""
import collections
import json
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python -I app/mb.py ...` from the project folder
import activity  # noqa: E402
import config  # noqa: E402
import db as dbmod  # noqa: E402

MB_DB = dbmod.DATA / "mb.db"
BASE = "https://musicbrainz.org/ws/2"
MIN_INTERVAL = 1.1   # seconds between request starts (limit is 1/s)
CONTACT = config.CFG["contact"]   # MusicBrainz requires a contact in the User-Agent, so no contact = no lookups
UA = f"FoundFM/0.1 ( {CONTACT} )"

PATH = {"artist": "artist", "album": "release", "track": "recording"}
# everything useful the lookup endpoint can add (sub-queries are capped at 25 items by MusicBrainz)
INC = {
    "artist": "aliases tags genres ratings url-rels",
    "album": "recordings artist-credits labels release-groups genres tags url-rels",
    # release-groups: every release of the recording carries its type (Album / Single / Compilation / Live ...)
    "track": "artist-credits releases release-groups isrcs tags genres ratings url-rels work-rels artist-rels",
}

STATE = {"running": False, "current": None, "last_error": None, "requests": 0, "started": None,
         "backoff_until": 0, "processed": 0, "max_per_sec": 0, "total_jobs": 0}
_last_start = [0.0]
_recent = collections.deque(maxlen=12)
# "Refresh data" requests from the UI: looked up again (cache ignored) before the next harvest job, oldest first.
# Same thread, same _get, so the 1 request per second rule holds.
_prio = collections.deque()
_bulk = collections.deque()   # bulk refreshes (request(..., bulk=True)): after the manual ones, before the harvest
_prio_cv = threading.Condition()
# One-off lookups of a MusicBrainz page the user pasted (Replace from MusicBrainz): served before everything else.
_adhoc = collections.deque()
ADHOC = collections.OrderedDict()   # "type:mbid" -> {status: pending | ok | none | error, data, error, ts}
ADHOC_KEEP = 600                    # seconds an answer stays usable
AFTER_REFRESH = []   # callbacks(kind, local_id) run after a refresh is stored (the server re-fetches the image)


def init_db():
    dbmod.DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(MB_DB)
    c.executescript("""
        CREATE TABLE IF NOT EXISTS track_len (track_id INTEGER PRIMARY KEY, length_ms INTEGER,
            status TEXT NOT NULL, mbid TEXT, checked_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS mb_raw (kind TEXT NOT NULL, local_id INTEGER NOT NULL, mbid TEXT,
            status TEXT NOT NULL, data BLOB, checked_at INTEGER NOT NULL, PRIMARY KEY (kind, local_id));
        CREATE TABLE IF NOT EXISTS mb_genre (kind TEXT NOT NULL, local_id INTEGER NOT NULL, name TEXT NOT NULL,
            votes INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS ix_genre_ent ON mb_genre(kind, local_id);
        CREATE INDEX IF NOT EXISTS ix_genre_name ON mb_genre(name);
    """)
    c.commit()
    c.close()


# ---------------------------------------------------------------- the one and only HTTP door
def _get(path, params):
    """One rate-limited GET. -> parsed JSON, or None for 404. Retries 429/503 with back-off, raises on the rest."""
    url = f"{BASE}/{path}?" + urllib.parse.urlencode({**params, "fmt": "json"})
    while True:
        wait = STATE["backoff_until"] - time.time()
        if wait > 0:
            time.sleep(min(wait, 10))
            continue
        gap = _last_start[0] + MIN_INTERVAL - time.monotonic()
        if gap > 0:
            time.sleep(gap)
        _last_start[0] = now = time.monotonic()
        STATE["requests"] += 1
        _recent.append(now)
        # evidence for the 1 req/s rule: the most requests we ever started inside any 1-second window
        STATE["max_per_sec"] = max(STATE["max_per_sec"], sum(1 for t in _recent if now - t < 1.0))
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (429, 503):
                delay = max(int(e.headers.get("Retry-After") or 0), 60 if e.code == 429 else 5)
                STATE["busy"] = STATE.get("busy", 0) + 1
                STATE["backoff_until"] = time.time() + delay
                STATE["last_error"] = f"HTTP {e.code} (server busy), waiting {delay}s"
                continue
            raise


# ---------------------------------------------------------------- lookup logic
def _lucene(s):
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", s)


def _norm(s):
    return re.sub(r"[^\w]+", "", (s or "").casefold())


# a release tag such as " - Remastered 2011" / "(Deluxe Edition)" (same rule as the clean-up queues)
_RTAG = re.compile(r"\s*(?:-\s+|[\(\[])[^\(\)\[\]]*?\b(?:remaster(?:ed)?|deluxe|expanded|anniversary|reissue|"
                   r"(?:special|collector'?s|legacy|bonus) edition|bonus tracks?(?: version)?)\b[^\(\)\[\]]*[\)\]]?\s*$", re.I)


_FEAT = re.compile(r"\s*[\(\[]?\s*(feat\.?|ft\.?|featuring|п\.\s?у\.|при уч\.?|при участии)(?!\w).*$", re.I)
_GUESTS = re.compile(r"(?:feat\.?|ft\.?|featuring|п\.\s?у\.|при уч\.?|при участии)\s+([^\)\]]+)", re.I)


def guests(title):
    """Normalised guest names from a "(feat. …)" part."""
    m = _GUESTS.search(title or "")
    return {_norm(g) for g in re.split(r"\s*(?:,|&|\band\b|\bи\b|\bx\b)\s*", m.group(1)) if _norm(g)} if m else set()


def album_key(s):
    """Album titles compared across sources: no release tag, letters and digits only, case-folded, ё = е."""
    prev = None
    s = _FEAT.sub("", s or "") or (s or "")
    while prev != s:
        prev, s = s, _RTAG.sub("", s)
        s = re.sub(r"\s+-\s+(?:single|ep)\s*$", "", s, flags=re.I)   # iTunes-style "Rise - Single"
        s = re.sub(r"\s+[\(\[]?ep[\)\]]?\s*$", "", s, flags=re.I)       # "Hue EP" = "Hue", "Boomerang (EP)"
    return _norm(s.replace("ё", "е").replace("Ё", "Е"))


def _studio(rel):
    """A release of an ordinary album / EP / single (not a compilation, live, soundtrack, remix ... release)."""
    rg = rel.get("release-group") or {}
    return rg.get("primary-type") in ("Album", "EP", "Single") and not rg.get("secondary-types")


def title_key(s):
    """Track titles compared with MusicBrainz: no "feat. …" (MusicBrainz keeps guests in the artist credit), no
    release tag, letters and digits only, ё = е."""
    s = _FEAT.sub("", s or "")
    prev = None
    while prev != s:
        prev, s = s, _RTAG.sub("", s)
    return _norm(s.replace("ё", "е").replace("Ё", "Е")) or _norm(s)


def _words(s):
    """Free-text Lucene terms (no quotes)."""
    return " ".join(_lucene(w) for w in re.findall(r"\w+", s or "")) or _lucene(s or "")


def pick_recording(items, name, album=None, min_score=90):
    """Recording search hits -> the best MBID or None. Among hits with the same title_key (and score >= min_score),
    prefer one released on the album the user actually scrobbled; then one on an ordinary studio release; then one
    with a length."""
    want = album_key(album) if album else None
    key, feat = title_key(name), guests(name)
    best, best_rank = None, None
    for i, it in enumerate(items or []):
        if it.get("score", 0) < min_score or title_key(it.get("title")) != key:
            continue
        rels = it.get("releases") or []
        credit = {_norm(c.get("name")) for c in it.get("artist-credit") or []} | \
                 {_norm((c.get("artist") or {}).get("name")) for c in it.get("artist-credit") or []}
        rank = (not (want and any(album_key(r.get("title")) == want for r in rels)),
                bool(feat) and not feat <= credit,
                not any(_studio(r) for r in rels), not it.get("length"), i)
        if best_rank is None or rank < best_rank:
            best, best_rank = it["id"], rank
    return best


def on_album(recording, album):
    """Is the scrobbled album one of this recording's releases?"""
    want = album_key(album)
    return any(album_key(r.get("title")) == want for r in recording.get("releases") or [])


def _artist_names(it):
    """Every name a MusicBrainz artist answers to: name, sort name, aliases (old names, other scripts)."""
    return {_norm(it.get("name")), _norm(it.get("sort-name"))} | {_norm(a.get("name")) for a in it.get("aliases") or []}


def artist_mbid(artist):
    """MusicBrainz id we already resolved for a local artist name (None if not looked up or not found)."""
    if not artist or not MB_DB.exists():
        return None
    main = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    r = main.execute("SELECT id FROM artists WHERE name = ?", (artist,)).fetchone()
    main.close()
    if not r:
        return None
    c = sqlite3.connect(f"file:{MB_DB.as_posix()}?mode=ro", uri=True)
    m = c.execute("SELECT mbid FROM mb_raw WHERE kind = 'artist' AND local_id = ? AND status = 'ok'", (r[0],)).fetchone()
    c.close()
    return m and m[0]


def album_mbid(album, artist):
    """(release MBID, release data) we already have for the local album of that name and artist."""
    if not album or not MB_DB.exists():
        return None, None
    main = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    r = main.execute("SELECT al.id FROM albums al JOIN artists ar ON ar.id = al.artist_id WHERE al.name = ? "
                     "AND ar.name = ?", (album, artist)).fetchone()
    main.close()
    return _blob("album", r[0]) if r else (None, None)


def _top_tracks(artist, n):
    main = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    rows = main.execute("SELECT t.name FROM scrobbles s JOIN tracks t ON t.id = s.track_id JOIN artists ar "
                        "ON ar.id = s.artist_id WHERE ar.name = ? GROUP BY t.id ORDER BY COUNT(*) DESC LIMIT ?",
                        (artist, n)).fetchall()
    main.close()
    return [r[0] for r in rows]


def library_titles(artist_id):
    """album_key -> name of every track and album the library has of an artist."""
    c = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    try:
        return {album_key(n): n for t in ("tracks", "albums")
                for n, in c.execute(f"SELECT name FROM {t} WHERE artist_id = ?", (artist_id,))}
    finally:
        c.close()


def from_tracklist(release, name):
    """Recording MBID of the track called `name` on a release we already fetched, or None."""
    key = title_key(name)
    for medium in (release or {}).get("media") or []:
        for t in medium.get("tracks") or []:
            rec = t.get("recording") or {}
            if rec.get("id") and key in (title_key(t.get("title")), title_key(rec.get("title"))):
                return rec["id"]
    return None


def _search(kind, name, artist, album=None):
    """-> best matching MBID or None (see docs/architecture.md, MusicBrainz worker)."""
    if kind == "artist":
        base = _FEAT.sub("", name).strip() or name
        d = _get("artist", {"query": _lucene(base), "limit": 10})
        cands = (d or {}).get("artists", [])
        want = {_norm(base), _norm(name)}
        hits = [it for it in cands if want & _artist_names(it)]
        if not hits:
            # not a name or alias: a name the artist is credited as on recordings
            for it in [x for x in cands if x.get("score", 0) >= 90][:2]:
                r = _get("recording", {"query": f'artist:"{_lucene(base)}" AND arid:{it["id"]}', "limit": 5})
                if any(want & {_norm(c.get("name"))} for x in (r or {}).get("recordings", [])
                       for c in x.get("artist-credit") or []):
                    hits.append(it)
        hits.sort(key=lambda it: _norm(it.get("name")) not in (_norm(base), _norm(name)))
        if len(hits) > 1:
            for top in _top_tracks(name, 2):
                for it in hits[:4]:
                    r = _get("recording", {"query": f"recording:({_words(_FEAT.sub('', top) or top)}) AND arid:{it['id']}",
                                           "limit": 10})
                    if any(title_key(x.get("title")) == title_key(top) for x in (r or {}).get("recordings", [])):
                        return it["id"]
        return hits[0]["id"] if hits else None
    arid = artist_mbid(artist)
    if kind == "album":
        if arid:
            d = _get("release", {"query": f"release:({_words(name)}) AND arid:{arid}", "limit": 25})
            hits = (d or {}).get("releases", [])
            for test in (lambda t: _norm(t) == _norm(name), lambda t: album_key(t) == album_key(name)):
                same = [it for it in hits if test(it.get("title"))]
                if same:
                    return min(same, key=_release_rank)["id"]
        d = _get("release", {"query": f'release:"{_lucene(name)}" AND (artist:"{_lucene(artist)}" OR '
                                      f'artistname:"{_lucene(artist)}")', "limit": 10})
        same = [it for it in (d or {}).get("releases", [])
                if it.get("score", 0) >= 90 and _norm(it.get("title")) == _norm(name)]
        return min(same, key=_release_rank)["id"] if same else None
    if album:
        found = from_tracklist(album_mbid(album, artist)[1], name)
        if found:
            return found
    if arid:
        d = _get("recording", {"query": f"recording:({_words(_FEAT.sub('', name) or name)}) AND arid:{arid}", "limit": 25})
        found = pick_recording((d or {}).get("recordings", []), name, album, min_score=0)
        if found:
            return found
    d = _get("recording", {"query": f'recording:"{_lucene(name)}" AND artist:"{_lucene(artist)}"', "limit": 25})
    return pick_recording((d or {}).get("recordings", []), name, album)


def _release_rank(rel):
    """Releases of one album title, best first: official, an ordinary album / EP / single, the most tracks, earliest."""
    count = rel.get("track-count") or sum(len(m.get("tracks") or []) or m.get("track-count", 0)
                                          for m in rel.get("media") or [])
    return rel.get("status") != "Official", not _studio(rel), -count, rel.get("date") or "9999"


def _keys(release):
    """title_keys of every track on a release (track and recording titles)."""
    out = set()
    for m in release.get("media") or []:
        for t in m.get("tracks") or []:
            out |= {title_key(t.get("title")), title_key((t.get("recording") or {}).get("title"))}
    return out - {""}


def _scrobbled(album, artist):
    main = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    try:
        rows = main.execute("SELECT DISTINCT t.name FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
                            "JOIN albums al ON al.id = s.album_id JOIN artists ar ON ar.id = al.artist_id "
                            "WHERE al.name = ? AND ar.name = ?", (album, artist)).fetchall()
    finally:
        main.close()
    return {title_key(r[0]) for r in rows} - {""}


def _pinned(mbid):
    """Was this MBID chosen by hand (Replace from MusicBrainz)? Then it is used as it is."""
    p = dbmod.DATA / "edits.db"
    if not mbid or not p.exists():
        return False
    c = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    try:
        return bool(c.execute("SELECT 1 FROM ops WHERE undone = 0 AND type LIKE 'relink_%' AND payload LIKE ?",
                              (f'%"{mbid}"%',)).fetchone())
    except sqlite3.OperationalError:
        return False
    finally:
        c.close()


def fuller(used, d, album, artist):
    """A release that lacks tracks scrobbled from this album gives way to the release of the same release group that
    has the most of them (then by _release_rank): Last.fm often tags an early edition (a single, a short first
    version), and a search may hit one too. -> (mbid, data), the same ones when nothing better exists.
    Costs two requests, and only for albums missing scrobbled tracks."""
    ours = _scrobbled(album, artist)
    have = _keys(d)
    if not ours or ours <= have or _pinned(used):
        return used, d
    rg = (d.get("release-group") or {}).get("id")
    if not rg:
        return used, d
    rels = (_get("release", {"release-group": rg, "inc": "recordings", "limit": 100}) or {}).get("releases", [])
    best = min(rels, key=lambda r: (-len(ours & _keys(r)), _release_rank(r)), default=None)
    if not best or best["id"] == used or len(ours & _keys(best)) <= len(ours & have):
        return used, d
    full = _get(f"release/{best['id']}", {"inc": INC["album"]})
    return (best["id"], full) if full else (used, d)


def fetch(kind, name, artist, mbid, album=None):
    """-> (mbid_used, data or None). Direct lookup by the Last.fm MBID first, else search then lookup.
    `album`: for a track, the album it was scrobbled with most (picks the matching recording).
    An album's release is then checked against the tracks scrobbled from it (`fuller`)."""
    used, d = _fetch(kind, name, artist, mbid, album)
    if kind == "album" and d:
        used, d = fuller(used, d, name, artist)
    return used, d


def _fetch(kind, name, artist, mbid, album=None):
    inc = {"inc": INC[kind]}
    if mbid:
        d = _get(f"{PATH[kind]}/{mbid}", inc)
        if d is not None:
            if kind != "track" or not album or on_album(d, album) or _pinned(mbid):
                return mbid, d
            # Last.fm's recording MBID is not on the scrobbled album: a search may find the right version
            found = _search(kind, name, artist, album)
            if found and found != mbid:
                d2 = _get(f"{PATH[kind]}/{found}", inc)
                if d2 is not None and on_album(d2, album):
                    return found, d2
            return mbid, d
    found = _search(kind, name, artist, album)
    if found:
        d = _get(f"{PATH[kind]}/{found}", inc)
        if d is not None:
            return found, d
    return None, None


# ---------------------------------------------------------------- storing + derived tables
def _genres(d):
    out = {}
    for g in d.get("genres", []) or []:
        out[g["name"]] = max(out.get(g["name"], 0), g.get("count", 0))
    for g in ((d.get("release-group") or {}).get("genres", []) or []):
        out[g["name"]] = max(out.get(g["name"], 0), g.get("count", 0))
    return out


def _upsert_len(out, tid, length, mbid):
    cur = out.execute("SELECT status FROM track_len WHERE track_id = ?", (tid,)).fetchone()
    if length:
        out.execute("INSERT OR REPLACE INTO track_len VALUES (?,?,?,?,?)", (tid, length, "ok", mbid, int(time.time())))
    elif cur is None:
        out.execute("INSERT INTO track_len VALUES (?,?,?,?,?)", (tid, None, "none", mbid, int(time.time())))


def store(out, kind, lid, mbid, data):
    now = int(time.time())
    blob = zlib.compress(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6) if data else None
    out.execute("INSERT OR REPLACE INTO mb_raw VALUES (?,?,?,?,?,?)",
                (kind, lid, mbid, "ok" if data else "none", blob, now))
    out.execute("DELETE FROM mb_genre WHERE kind = ? AND local_id = ?", (kind, lid))
    if not data:
        if kind == "track":
            _upsert_len(out, lid, None, None)
        out.commit()
        return
    for name, votes in _genres(data).items():
        out.execute("INSERT INTO mb_genre VALUES (?,?,?,?)", (kind, lid, name, votes))
    if kind == "track":
        _upsert_len(out, lid, data.get("length"), mbid)
    elif kind == "album":
        # one release lookup carries the whole tracklist with lengths: fill the lengths of our tracks from it
        main = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
        ours = main.execute("SELECT DISTINCT t.id, t.name, t.mbid FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
                            "WHERE s.album_id = ?", (lid,)).fetchall()
        main.close()
        by_name = {_norm(n): i for i, n, m in ours}
        by_mbid = {m: i for i, n, m in ours if m}
        for medium in data.get("media", []) or []:
            for t in medium.get("tracks", []) or []:
                rec = t.get("recording") or {}
                tid = by_mbid.get(rec.get("id")) or by_name.get(_norm(t.get("title")))
                length = t.get("length") or rec.get("length")
                if tid and length:
                    _upsert_len(out, tid, length, rec.get("id"))
    out.commit()


def _jobs():
    main = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    jobs = []
    for i, n, m, c in main.execute("SELECT a.id, a.name, a.mbid, COUNT(*) FROM scrobbles s JOIN artists a "
                                   "ON a.id = s.artist_id GROUP BY a.id"):
        jobs.append((c, 0, "artist", i, n, "", m, None))
    for i, n, ar, m, c in main.execute("SELECT al.id, al.name, ar.name, al.mbid, COUNT(*) FROM scrobbles s "
                                       "JOIN albums al ON al.id = s.album_id JOIN artists ar ON ar.id = al.artist_id "
                                       "GROUP BY al.id"):
        jobs.append((c, 1, "album", i, n, ar, m, None))
    albums = main_albums(main)
    for i, n, ar, m, c in main.execute("SELECT t.id, t.name, ar.name, t.mbid, COUNT(*) FROM scrobbles s "
                                       "JOIN tracks t ON t.id = s.track_id JOIN artists ar ON ar.id = t.artist_id "
                                       "GROUP BY t.id"):
        jobs.append((c, 2, "track", i, n, ar, m, albums.get(i)))
    main.close()
    jobs.sort(key=lambda j: (-j[0], j[1], j[3]))
    return jobs


def main_albums(main):
    """track id -> the album name it was scrobbled with most (None when it never had one)."""
    best = {}
    for tid, name, n in main.execute("SELECT s.track_id, al.name, COUNT(*) FROM scrobbles s JOIN albums al "
                                     "ON al.id = s.album_id GROUP BY s.track_id, s.album_id"):
        if tid not in best or n > best[tid][1]:
            best[tid] = (name, n)
    return {t: v[0] for t, v in best.items()}


def _job_for(kind, lid):
    """-> (name, artist, mbid, album) for one entity, or None when it is gone from the library."""
    main = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    try:
        if kind == "artist":
            r = main.execute("SELECT name, '', mbid FROM artists WHERE id = ?", (lid,)).fetchone()
            return r and (*r, None)
        if kind == "album":
            r = main.execute("SELECT al.name, ar.name, al.mbid FROM albums al JOIN artists ar ON ar.id = al.artist_id "
                             "WHERE al.id = ?", (lid,)).fetchone()
            return r and (*r, None)
        r = main.execute("SELECT t.name, ar.name, t.mbid FROM tracks t JOIN artists ar ON ar.id = t.artist_id "
                         "WHERE t.id = ?", (lid,)).fetchone()
        if not r:
            return None
        al = main.execute("SELECT al.name FROM scrobbles s JOIN albums al ON al.id = s.album_id WHERE s.track_id = ? "
                          "GROUP BY s.album_id ORDER BY COUNT(*) DESC LIMIT 1", (lid,)).fetchone()
        return (*r, al and al[0])
    finally:
        main.close()


def _lookup(out, kind, lid, name, artist, mbid, album):
    STATE["current"] = f"{kind}: {artist + ' - ' if artist else ''}{name}"
    activity.begin("musicbrainz", kind, lid, name, artist)
    used, data = fetch(kind, name, artist, mbid or None, album)
    if data is None and out.execute("SELECT 1 FROM mb_raw WHERE kind = ? AND local_id = ? AND status = 'ok'",
                                    (kind, lid)).fetchone():
        # a refresh / recheck that finds nothing keeps the earlier answer, only the check date moves
        out.execute("UPDATE mb_raw SET checked_at = ? WHERE kind = ? AND local_id = ?", (int(time.time()), kind, lid))
        out.commit()
    else:
        store(out, kind, lid, used, data)
    STATE["processed"] += 1
    activity.end("musicbrainz", data is not None)


_MBID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_URL = re.compile(rf"musicbrainz\.org/(artist|release-group|release|recording)/({_MBID})", re.I)
# the full answer, so that Replace can store it without asking again (`adopt`)
LOOKUP_INC = {"artist": INC["artist"], "release": INC["album"], "release-group": "artist-credits releases", "recording": INC["track"]}


def first_release(group):
    """The release a release-group page stands for: the earliest official one. -> MBID or None."""
    rels = [r for r in group.get("releases") or [] if r.get("status") == "Official"] or group.get("releases") or []
    return min(rels, key=lambda r: r.get("date") or "9999")["id"] if rels else None


def adopt(kind, lid, data):
    """Store the answer to a pasted link as the data of the entry it was chosen for."""
    out = sqlite3.connect(MB_DB, timeout=10)
    try:
        store(out, kind, lid, data["id"], data)
    finally:
        out.close()


def drop(kind, lid):
    """Forget an entry's answer (the link it came from was undone)."""
    out = sqlite3.connect(MB_DB, timeout=10)
    try:
        for t in ("mb_raw", "mb_genre"):
            out.execute(f"DELETE FROM {t} WHERE kind = ? AND local_id = ?", (kind, lid))
        out.commit()
    finally:
        out.close()


def parse_url(text):
    """A MusicBrainz page link (or a bare MBID) -> (type, mbid); type is None for a bare MBID."""
    s = (text or "").strip()
    m = _URL.search(s)
    if m:
        return m.group(1).lower(), m.group(2).lower()
    if re.fullmatch(_MBID, s, re.I):
        return None, s.lower()
    raise ValueError("That is not a MusicBrainz link (artist, release, release-group or recording page)")


def lookup(mtype, mbid):
    """Queue a one-off lookup ahead of everything else (same thread, same _get: 1 req/s holds). -> its key in ADHOC."""
    key = f"{mtype}:{mbid}"
    with _prio_cv:
        hit = ADHOC.get(key)
        if hit and (hit["status"] == "pending" or (hit["status"] == "ok" and time.time() - hit["ts"] < ADHOC_KEEP)):
            return key
        ADHOC[key] = {"status": "pending", "ts": time.time()}
        while len(ADHOC) > 40:
            ADHOC.popitem(last=False)
        _adhoc.append((mtype, mbid))
        _prio_cv.notify()
    return key


def adhoc(key):
    """-> the lookup's state (a copy), or None when it was never asked for or has expired."""
    with _prio_cv:
        hit = ADHOC.get(key)
        if hit and hit["status"] != "pending" and time.time() - hit["ts"] > ADHOC_KEEP:
            return None
        return dict(hit) if hit else None


def _serve_adhoc():
    while True:
        with _prio_cv:
            if not _adhoc:
                return
            mtype, mbid = _adhoc.popleft()
        try:
            d = _get(f"{mtype}/{mbid}", {"inc": LOOKUP_INC[mtype]})
            res = {"status": "ok", "data": d} if d else {"status": "none"}
            if d and mtype == "release-group" and first_release(d):
                res["release"] = _get(f"release/{first_release(d)}", {"inc": LOOKUP_INC["release"]})
        except Exception as e:
            res = {"status": "error", "error": f"{type(e).__name__}: {e}"}
        with _prio_cv:
            ADHOC[f"{mtype}:{mbid}"] = {**res, "ts": time.time()}


def request(kind, lid, bulk=False):
    """Queue one entity for a fresh lookup, ahead of the harvest. Manual requests go before bulk ones.
    -> its place in the queue (1 = next)."""
    with _prio_cv:
        key = (kind, lid)
        if key not in _prio and not (bulk and key in _bulk):
            if bulk:
                _bulk.append(key)
            else:
                _prio.append(key)
                if key in _bulk:
                    _bulk.remove(key)
        _prio_cv.notify()
        q = list(_prio) + list(_bulk)
        return q.index(key) + 1


def queued(kind, lid):
    """-> place in the refresh queue (1 = next), 0 = being looked up right now, None = not queued."""
    if STATE.get("refreshing") == (kind, lid):
        return 0
    q = list(_prio) + list(_bulk)
    return q.index((kind, lid)) + 1 if (kind, lid) in q else None


def _drain(out, done):
    while True:
        _serve_adhoc()
        with _prio_cv:
            src = _prio if _prio else _bulk if _bulk else None
            if src is None:
                return
            kind, lid = src[0]
            STATE["refreshing"] = (kind, lid)
        try:
            job = _job_for(kind, lid)
            if job:
                _lookup(out, kind, lid, *job)
                done.add((kind, lid))
                for cb in AFTER_REFRESH:
                    try:
                        cb(kind, lid)
                    except Exception:
                        pass
        except Exception as e:  # stays as it was; the user can press Refresh again
            STATE["last_error"] = f"{type(e).__name__}: {e}"
            time.sleep(5)
        finally:
            with _prio_cv:
                if src and src[0] == (kind, lid):
                    src.popleft()
                STATE["refreshing"] = None


def worker():
    init_db()
    out = sqlite3.connect(MB_DB, timeout=10)
    done = set(out.execute("SELECT kind, local_id FROM mb_raw"))
    jobs = _jobs()
    STATE.update(running=True, started=time.time(), total_jobs=len(jobs))
    for _c, _o, kind, lid, name, artist, mbid, album in jobs:
        _drain(out, done)
        if (kind, lid) in done:
            continue
        try:
            _lookup(out, kind, lid, name, artist, mbid, album)
        except Exception as e:  # not cached; picked up again on the next start
            STATE["last_error"] = f"{type(e).__name__}: {e}"
            time.sleep(5)
    STATE.update(running=False, current=None)
    activity.idle("musicbrainz")
    while True:  # harvest finished: keep serving refresh requests
        with _prio_cv:
            while not _prio and not _bulk and not _adhoc:
                _prio_cv.wait()
        _drain(out, done)
        STATE["current"] = None
        activity.idle("musicbrainz")


def start():
    STATE["enabled_worker"] = True
    threading.Thread(target=worker, daemon=True, name="musicbrainz").start()


def entry(kind, lid):
    """-> {status: ok | none | missing, mbid, checked_at} for the source indicators."""
    if not MB_DB.exists():
        return {"status": "missing"}
    c = sqlite3.connect(f"file:{MB_DB.as_posix()}?mode=ro", uri=True)
    r = c.execute("SELECT status, mbid, checked_at FROM mb_raw WHERE kind = ? AND local_id = ?", (kind, lid)).fetchone()
    c.close()
    return {"status": r[0], "mbid": r[1], "checked_at": r[2]} if r else {"status": "missing"}


# ---------------------------------------------------------------- read side
def status():
    init_db()
    main = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    tot = {"artist": main.execute("SELECT COUNT(DISTINCT artist_id) FROM scrobbles").fetchone()[0],
           "album": main.execute("SELECT COUNT(DISTINCT album_id) FROM scrobbles WHERE album_id IS NOT NULL").fetchone()[0],
           "track": main.execute("SELECT COUNT(DISTINCT track_id) FROM scrobbles").fetchone()[0]}
    main.close()
    c = sqlite3.connect(MB_DB)
    rows = c.execute("SELECT kind, status, COUNT(*) FROM mb_raw GROUP BY kind, status").fetchall()
    ln = c.execute("SELECT COALESCE(SUM(status='ok'),0), COUNT(*) FROM track_len").fetchone()
    c.close()
    kinds = {k: {"total": tot[k], "found": 0, "not_found": 0} for k in tot}
    for k, s, n in rows:
        kinds[k]["found" if s == "ok" else "not_found"] += n
    done = sum(v["found"] + v["not_found"] for v in kinds.values())
    total = sum(tot.values())
    return {"kinds": kinds, "done": done, "total": total, "running": STATE["running"], "current": STATE["current"],
            "last_error": STATE["last_error"], "requests": STATE["requests"], "busy_responses": STATE.get("busy", 0), "max_requests_in_1s": STATE["max_per_sec"],
            "tracks_with_length": ln[0], "enabled": bool(CONTACT), "queued": len(_prio) + len(_bulk),
            "waiting": STATE["backoff_until"] > time.time(),
            "eta_hours": _eta(total - done),
            "min_interval_s": MIN_INTERVAL}


def _eta(remaining):
    """Measured: jobs finished per second since start (includes 503 back-offs), not a theoretical rate."""
    if not STATE["running"] or STATE["processed"] < 10 or not STATE["started"]:
        return None
    rate = STATE["processed"] / max(time.time() - STATE["started"], 1)
    return round(remaining / rate / 3600, 1)


def _blob(kind, lid):
    c = sqlite3.connect(f"file:{MB_DB.as_posix()}?mode=ro", uri=True)
    r = c.execute("SELECT mbid, data FROM mb_raw WHERE kind = ? AND local_id = ? AND status = 'ok'", (kind, lid)).fetchone()
    c.close()
    if not r or not r[1]:
        return None, None
    return r[0], json.loads(zlib.decompress(r[1]))


def _links(d):
    out = []
    for rel in d.get("relations", []) or []:
        u = (rel.get("url") or {}).get("resource")
        if u and not rel.get("ended"):
            out.append({"type": rel.get("type"), "url": u})
    return out


def _top(items, n):
    return [x["name"] for x in sorted(items or [], key=lambda x: -x.get("count", 0))[:n]]


def info(kind, lid):
    """Compact, display-ready subset of what MusicBrainz returned (the full answer stays in mb.db)."""
    mbid, d = _blob(kind, lid)
    if not d:
        return None
    base = {"mbid": mbid, "url": f"https://musicbrainz.org/{PATH[kind]}/{mbid}",
            "genres": _top(d.get("genres"), 8), "tags": _top(d.get("tags"), 10), "links": _links(d),
            "rating": (d.get("rating") or {}).get("value")}
    if kind == "artist":
        ls = d.get("life-span") or {}
        base.update(type=d.get("type"), gender=d.get("gender"), country=d.get("country"),
                    area=(d.get("area") or {}).get("name"), begin_area=(d.get("begin-area") or {}).get("name"),
                    begin=ls.get("begin"), end=ls.get("end"), ended=ls.get("ended"),
                    disambiguation=d.get("disambiguation"),
                    aliases=[a["name"] for a in (d.get("aliases") or [])[:8]])
    elif kind == "album":
        rg = d.get("release-group") or {}
        media = d.get("media") or []
        base.update(date=d.get("date"), country=d.get("country"), status=d.get("status"), barcode=d.get("barcode"),
                    packaging=d.get("packaging"), disambiguation=d.get("disambiguation"),
                    labels=[{"name": (li.get("label") or {}).get("name"), "catno": li.get("catalog-number")}
                            for li in d.get("label-info", []) or [] if li.get("label")],
                    type=rg.get("primary-type"), secondary=rg.get("secondary-types"),
                    first_release=rg.get("first-release-date"),
                    genres=sorted(set(base["genres"]) | set(_top(rg.get("genres"), 8))),
                    track_count=sum(m.get("track-count", 0) for m in media),
                    formats=[m.get("format") for m in media if m.get("format")],
                    tracklist=[{"n": t.get("position"), "title": t.get("title"), "length": t.get("length")}
                               for m in media for t in (m.get("tracks") or [])])
    else:
        rels = d.get("relations") or []
        base.update(length_ms=d.get("length"), isrcs=d.get("isrcs") or [], first_release=d.get("first-release-date"),
                    disambiguation=d.get("disambiguation"),
                    releases=[{"title": r.get("title"), "date": r.get("date"), "country": r.get("country")}
                              for r in (d.get("releases") or [])[:8]],
                    release_count=len(d.get("releases") or []),
                    works=[(r.get("work") or {}).get("title") for r in rels if r.get("work")][:3],
                    credits=[{"role": r.get("type"), "name": (r.get("artist") or {}).get("name")}
                             for r in rels if r.get("artist")][:12])
    return base


# ---------------------------------------------------------------- re-check tracks matched before pick_recording
def _server_running():
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{config.CFG['port']}/api/summary", timeout=2)
        return True
    except Exception:
        return False


def mismatched(limit):
    """Tracks whose stored recording is not on the album they were scrobbled with most, most-played first."""
    main = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    albums = main_albums(main)
    meta = {i: (n, ar, m, c) for i, n, ar, m, c in main.execute(
        "SELECT t.id, t.name, ar.name, t.mbid, COUNT(*) FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
        "JOIN artists ar ON ar.id = t.artist_id GROUP BY t.id")}
    main.close()
    c = sqlite3.connect(f"file:{MB_DB.as_posix()}?mode=ro", uri=True)
    out = []
    for lid, blob in c.execute("SELECT local_id, data FROM mb_raw WHERE kind = 'track' AND status = 'ok'"):
        al = albums.get(lid)
        if al and lid in meta:
            d = json.loads(zlib.decompress(blob))
            if not on_album(d, al):
                n, ar, m, cnt = meta[lid]
                out.append((cnt, lid, n, ar, m, al, [r.get("title") for r in d.get("releases") or []][:3]))
    c.close()
    out.sort(key=lambda x: -x[0])
    return out[:limit]


def recheck(limit):
    """Look the `limit` most-played mismatched tracks up again with pick_recording. Run with the server STOPPED:
    it is a MusicBrainz caller of its own and must never run next to the harvester."""
    if _server_running():
        raise SystemExit("FoundFM is running: stop it first (a second MusicBrainz caller would break the 1 req/s rule)")
    if not CONTACT:
        raise SystemExit("set `contact` in data/config.json first")
    init_db()
    out = sqlite3.connect(MB_DB, timeout=10)
    report = []
    for cnt, lid, name, artist, mbid, album, before in mismatched(limit):
        t0 = time.time()
        used, data = fetch("track", name, artist, mbid or None, album)
        if data:
            store(out, "track", lid, used, data)
        ok = bool(data) and on_album(data, album)
        report.append({"track": f"{artist} - {name}", "scrobbles": cnt, "album": album, "before": before,
                       "now_on_album": ok, "now": [r.get("title") for r in (data or {}).get("releases") or []][:3]})
        print(f"{'FIXED' if ok else 'same '} {artist} - {name} [{album}] {time.time() - t0:.0f}s, "
              f"requests {STATE['requests']}, busy {STATE.get('busy', 0)}, max/s {STATE['max_per_sec']}", flush=True)
    out.close()
    return report


if __name__ == "__main__":
    import sys
    if len(sys.argv) == 3 and sys.argv[1] == "recheck":
        rep = recheck(int(sys.argv[2]))
        print(json.dumps({"checked": len(rep), "fixed": sum(r["now_on_album"] for r in rep)}))
    elif len(sys.argv) == 3 and sys.argv[1] == "mismatched":
        for row in mismatched(int(sys.argv[2])):
            print(row)
    else:
        print("python app/mb.py mismatched N   list the N most-played tracks matched to a recording off their album\n"
              "python app/mb.py recheck N      look them up again (server must be stopped)")
        sys.exit(2)
