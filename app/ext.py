"""FoundFM: a second opinion on albums from Deezer and iTunes, for tracks scrobbled without an album.

One background thread walks those tracks (most scrobbles first) and asks both services for "artist + track". A hit
counts only when artist and title match after normalisation. Answers are cached per track id in data/ext.db, so
every track is asked once. The clean-up queue (admin.py) turns them into album suggestions; an album that two
sources agree on is a strong suggestion, a single source is shown but never applied in bulk.

No keys. Rate: Deezer >= 1 s between requests, iTunes >= 3.5 s (Apple asks for about 20 per minute); a 403/429
backs off. FOUNDFM_NO_EXT=1 switches it off (test instances).
"""
import collections
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import activity  # noqa: E402
import db as dbmod  # noqa: E402
import mb  # noqa: E402

EXT_DB = dbmod.DATA / "ext.db"
UA = "FoundFM/0.3 (local personal scrobbler)"
GAP = {"deezer": 1.0, "itunes": 3.5}
STATE = {"running": False, "checked": 0, "total": 0, "current": None, "last_error": None}
_last = {"deezer": 0.0, "itunes": 0.0}
_backoff = {"deezer": 0.0, "itunes": 0.0}
_FEAT = re.compile(r"\s*[\(\[]?\s*(feat\.?|ft\.?|featuring|п\.\s?у\.|при уч\.?|при участии)(?!\w).*$", re.I)


def off():
    return bool(os.environ.get("FOUNDFM_NO_EXT"))


def init_db():
    dbmod.DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(EXT_DB)
    c.execute("""CREATE TABLE IF NOT EXISTS hits (track_id INTEGER NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL,
                 album TEXT, title TEXT, artist TEXT, data TEXT, checked_at INTEGER NOT NULL,
                 PRIMARY KEY (track_id, source))""")
    c.commit()
    c.close()


def tkey(s):
    """Track titles compared across sources: no "feat. …", no release tag, letters and digits only."""
    return mb.album_key(_FEAT.sub("", s or ""))


def akey(s):
    return mb._norm((s or "").replace("ё", "е").replace("Ё", "Е"))


# ---------------------------------------------------------------- the two lookups
def _get(source, url):
    while True:
        wait = max(_backoff[source] - time.time(), _last[source] + GAP[source] - time.time())
        if wait > 0:
            time.sleep(min(wait, 10))
            continue
        _last[source] = time.time()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 503):
                _backoff[source] = time.time() + 120
                STATE["last_error"] = f"{source}: HTTP {e.code}, waiting 2 min"
                continue
            raise


def deezer(artist, track):
    # plain words: the advanced `artist:"…" track:"…"` syntax answered 0 hits for everything (checked 2026-12-19)
    q = f'{artist} {_FEAT.sub("", track)}'
    d = _get("deezer", "https://api.deezer.com/search?" + urllib.parse.urlencode({"q": q, "limit": 10}))
    for it in (d or {}).get("data", []):
        if akey((it.get("artist") or {}).get("name")) == akey(artist) and tkey(it.get("title")) == tkey(track):
            al = it.get("album") or {}
            return {"album": al.get("title"), "title": it.get("title"), "artist": it["artist"]["name"],
                    "data": {"isrc": it.get("isrc"), "album_id": al.get("id"), "duration": it.get("duration")}}
    return None


def itunes(artist, track):
    term = f"{artist} {_FEAT.sub('', track)}"
    params = {"term": term, "entity": "song", "media": "music", "limit": 25}
    if re.search(r"[\u0400-\u04FF]", artist):
        params["country"] = "ru"
    d = _get("itunes", "https://itunes.apple.com/search?" + urllib.parse.urlencode(params))
    hits = [it for it in (d or {}).get("results", [])
            if akey(it.get("artistName")) == akey(artist) and tkey(it.get("trackName")) == tkey(track)
            and akey(it.get("collectionArtistName")) != "variousartists"]
    if not hits:
        return None
    # the earliest release is the original album, not a later "best of" carrying the same song
    it = min(hits, key=lambda h: h.get("releaseDate") or "9999")
    return {"album": it.get("collectionName"), "title": it.get("trackName"), "artist": it.get("artistName"),
            "data": {"collection_id": it.get("collectionId"), "release": it.get("releaseDate"),
                     "genre": it.get("primaryGenreName"), "length": it.get("trackTimeMillis")}}


LOOKUPS = {"deezer": deezer, "itunes": itunes}


# ---------------------------------------------------------------- worker
def _jobs():
    """Tracks with scrobbles that never had an album, most scrobbles first."""
    c = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    rows = c.execute("SELECT t.id, t.name, ar.name, COUNT(*) n FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
                     "JOIN artists ar ON ar.id = t.artist_id GROUP BY t.id "
                     "HAVING SUM(s.album_id IS NULL) > 0 AND SUM(s.album_id IS NOT NULL) = 0 ORDER BY n DESC").fetchall()
    c.close()
    return rows


_prio = collections.deque()      # "Refresh data" track ids, asked again before the next regular job
_prio_cv = threading.Condition()


def _ask(c, tid, name, artist, sources, done):
    for source in sources:
        STATE["current"] = f"{source}: {artist} - {name}"
        activity.begin("ext", "track", tid, name, artist, source)
        try:
            h = LOOKUPS[source](artist, name)
        except Exception as e:  # not cached: asked again on the next start
            STATE["last_error"] = f"{source}: {type(e).__name__}: {e}"
            time.sleep(5)
            continue
        c.execute("INSERT OR REPLACE INTO hits VALUES (?,?,?,?,?,?,?,?)",
                  (tid, source, "ok" if h else "none", h and h["album"], h and h["title"], h and h["artist"],
                   h and json.dumps(h["data"]), int(time.time())))
        c.commit()
        done.add((tid, source))
        activity.end("ext", h)


def request(tid):
    """Queue a track for a fresh Deezer + iTunes lookup (any track, album or not). -> place in the queue."""
    with _prio_cv:
        if tid not in _prio:
            _prio.append(tid)
        _prio_cv.notify()
        return list(_prio).index(tid) + 1


def queued(tid):
    if STATE.get("refreshing") == tid:
        return 0
    q = list(_prio)
    return q.index(tid) + 1 if tid in q else None


def _drain(c, done):
    while True:
        with _prio_cv:
            if not _prio:
                return
            tid = _prio[0]
            STATE["refreshing"] = tid
        try:
            m = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
            r = m.execute("SELECT t.name, ar.name FROM tracks t JOIN artists ar ON ar.id = t.artist_id WHERE t.id = ?",
                          (tid,)).fetchone()
            m.close()
            if r:
                _ask(c, tid, r[0], r[1], LOOKUPS, done)
        finally:
            with _prio_cv:
                if _prio and _prio[0] == tid:
                    _prio.popleft()
                STATE["refreshing"] = None


def worker():
    init_db()
    c = sqlite3.connect(EXT_DB, timeout=10)
    done = set(c.execute("SELECT track_id, source FROM hits"))
    jobs = _jobs()
    STATE.update(running=True, total=len(jobs), checked=0)   # tracks asked before are passed at once and count too
    for tid, name, artist, _n in jobs:
        _drain(c, done)
        _ask(c, tid, name, artist, [s for s in LOOKUPS if (tid, s) not in done], done)
        STATE["checked"] += 1
    STATE.update(running=False, current=None)
    activity.idle("ext")
    while True:  # all asked: keep serving refresh requests
        with _prio_cv:
            while not _prio:
                _prio_cv.wait()
        _drain(c, done)
        STATE["current"] = None
        activity.idle("ext")


def entry(tid):
    """-> {source: {status: ok | none | missing, album, checked_at}} for the source indicators."""
    out = {s: {"status": "missing"} for s in LOOKUPS}
    if EXT_DB.exists():
        c = sqlite3.connect(f"file:{EXT_DB.as_posix()}?mode=ro", uri=True)
        for source, st, album, at in c.execute("SELECT source, status, album, checked_at FROM hits WHERE track_id = ?",
                                               (tid,)):
            out[source] = {"status": st, "album": album, "checked_at": at}
        c.close()
    return out


def info(tid):
    """What iTunes knows about a track, for the About block, or None. (Older answers have no genre and length.)"""
    if not EXT_DB.exists():
        return None
    c = sqlite3.connect(f"file:{EXT_DB.as_posix()}?mode=ro", uri=True)
    try:
        r = c.execute("SELECT album, data FROM hits WHERE track_id = ? AND source = 'itunes' AND status = 'ok'", (tid,)).fetchone()
    finally:
        c.close()
    if not r:
        return None
    d = json.loads(r[1] or "{}")
    return {"album": r[0], "released": (d.get("release") or "")[:10] or None, "genre": d.get("genre"), "length": d.get("length"),
            "link": f"https://music.apple.com/album/{d['collection_id']}" if d.get("collection_id") else None}


def start():
    if off():
        return False
    threading.Thread(target=worker, daemon=True, name="deezer-itunes").start()
    return True


# ---------------------------------------------------------------- read side
def albums_for(track_ids):
    """track id -> {source: album title} for the hits we have."""
    if not EXT_DB.exists() or not track_ids:
        return {}
    c = sqlite3.connect(f"file:{EXT_DB.as_posix()}?mode=ro", uri=True)
    out = {}
    ids = list(track_ids)
    for i in range(0, len(ids), 900):
        part = ids[i:i + 900]
        for tid, source, album in c.execute(
                f"SELECT track_id, source, album FROM hits WHERE status = 'ok' AND album IS NOT NULL "
                f"AND track_id IN ({','.join('?' * len(part))})", part):
            out.setdefault(tid, {})[source] = album
    c.close()
    return out


def status():
    return {"enabled": not off(), "running": STATE["running"], "checked": STATE["checked"], "total": STATE["total"],
            "current": STATE["current"], "last_error": STATE["last_error"]}
