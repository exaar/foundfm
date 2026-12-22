"""FoundFM: Deezer as the last fallback for artists, albums and tracks, and the matcher behind Deezer covers and pictures.

MusicBrainz comes first, Discogs second. One background thread asks Deezer about everything MusicBrainz was asked
about (most scrobbles first), pages opened before their turn and Refresh data ahead of the rest.
What it finds fills what the others leave empty in the About block, the album tracklist and track lengths.

Matching: an artist MusicBrainz links to Deezer is taken by that link. Else the artist's name must be equal after normalisation (the artist search, else the artists of a track
search, since Deezer's artist search misses some); an album is looked for in that artist's own discography first,
then in an album search, and its title must be equal by `mb.album_key` ("Vol. 1" on one side only is ignored). A
track needs the artist's name and an equal `mb.title_key` ("Original Mix" is ignored, other versions are not).

No key. One request start every 0.25 s at most (Deezer allows 50 per 5 s), playlist builds included (`turn`); its
quota error waits 5 s.
FOUNDFM_NO_DEEZER=1 switches the fallback off (test instances); covers still use `find_artist` / `find_album`.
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

BASE = "https://api.deezer.com"
UA = "FoundFM/0.4 +https://github.com/exaar/foundfm"
GAP = 0.25
RESCAN = 600
KINDS = ("artist", "album", "track")
STATE = {"running": False, "current": None, "last_error": None, "requests": 0, "checked": 0, "total": 0,
         "refreshing": None}
_lock = threading.Lock()
_last = [0.0]
_prio = collections.deque()
_prio_cv = threading.Condition()


def off():
    return bool(os.environ.get("FOUNDFM_NO_DEEZER"))


def init_db():
    dbmod.DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(dbmod.DZ_DB)
    c.executescript(dbmod.DZ_SCHEMA)
    c.commit()
    c.close()


def _ro():
    return sqlite3.connect(f"file:{dbmod.DZ_DB.as_posix()}?mode=ro", uri=True)


# ---------------------------------------------------------------- the one HTTP door
def _open(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def turn(sleep=time.sleep):
    """Wait until the next request to Deezer may start. The worker, the images and the playlist builder
    (app/playlists.py) all start here, so together they stay GAP apart."""
    with _lock:
        wait = _last[0] + GAP - time.monotonic()
        if wait > 0:
            sleep(wait)
        _last[0] = time.monotonic()


def _get(path, params=None):
    """One rate-limited GET -> parsed JSON, or None when Deezer has no such entry."""
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for _ in range(6):
        turn()
        STATE["requests"] += 1
        try:
            d = _open(url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (429, 503):
                time.sleep(5)
                continue
            raise
        err = (d or {}).get("error") if isinstance(d, dict) else None
        if err:
            if err.get("code") == 4:   # "Quota limit exceeded"
                STATE["last_error"] = "quota limit, waiting 5s"
                time.sleep(5)
                continue
            return None   # 800 "no data" and the like
        return d
    raise RuntimeError("Deezer kept answering 'quota limit exceeded'")


# ---------------------------------------------------------------- matching
def name_key(s):
    return mb._norm((s or "").replace("ё", "е").replace("Ё", "Е"))


_VOL1 = re.compile(r"[,\s\-:]*\(?\s*vol(?:ume|\.)?\s*(?:1|one|i)\s*\)?\s*$", re.I)


def same_album(a, b):
    ka, kb = mb.album_key(a), mb.album_key(b)
    if ka and ka == kb:
        return True
    return bool(ka or kb) and mb.album_key(_VOL1.sub("", a or "")) == mb.album_key(_VOL1.sub("", b or ""))


def find_artist(name):
    """-> Deezer artist (search answer) whose name equals `name`, or None."""
    want = name_key(name)
    if not want:
        return None
    for it in (_get("/search/artist", {"q": name, "limit": 10}) or {}).get("data", []):
        if name_key(it.get("name")) == want:
            return it
    for it in (_get("/search", {"q": name, "limit": 25}) or {}).get("data", []):
        a = it.get("artist") or {}
        if name_key(a.get("name")) == want:
            return a
    return None


def find_album(album, artist):
    """-> Deezer album (list answer, with an `artist`) titled `album` by `artist`, or None. Albums first, then
    EPs, then singles; the earliest of those."""
    rank = {"album": 0, "ep": 1, "single": 2}
    ar = find_artist(artist)
    hits = []
    if ar and ar.get("id"):
        d = _get(f"/artist/{int(ar['id'])}/albums", {"limit": 100}) or {}
        hits = [dict(it, artist=ar) for it in d.get("data", []) if same_album(it.get("title"), album)]
    if not hits:
        plain = mb._FEAT.sub("", album or "") or album
        d = _get("/search/album", {"q": f"{artist} {plain}", "limit": 25}) or {}
        hits = [it for it in d.get("data", []) if name_key((it.get("artist") or {}).get("name")) == name_key(artist)
                and same_album(it.get("title"), album)]
    if not hits:
        return None
    return min(hits, key=lambda it: (rank.get(it.get("record_type"), 3), it.get("release_date") or "9999"))


_ORIGINAL = re.compile(r"\s*(?:-\s*|[\(\[]\s*)original(?: mix| version)?\s*[\)\]]?\s*$", re.I)


def find_track(title, artist, album=None, ids=()):
    """-> Deezer track (search answer) titled `title` by `artist`, or None. Preferred: by one of the artist's known
    Deezer pages (`ids`), then on `album`, then Deezer's own order."""
    def key(s):
        return mb.title_key(_ORIGINAL.sub("", s or "") or s)
    plain, want = mb._FEAT.sub("", title or "") or title, key(title)
    if not want:
        return None
    hits = [it for it in (_get("/search", {"q": f"{artist} {plain}", "limit": 25}) or {}).get("data", [])
            if name_key((it.get("artist") or {}).get("name")) == name_key(artist) and key(it.get("title")) == want]
    return min(hits, default=None, key=lambda it: (
        bool(ids) and it["artist"].get("id") not in ids,
        bool(album) and not same_album((it.get("album") or {}).get("title"), album)))


# ---------------------------------------------------------------- what is kept
def _album_data(a):
    tracks = [{"n": i + 1, "title": t.get("title"), "length": (t.get("duration") or 0) * 1000 or None}
              for i, t in enumerate(((a.get("tracks") or {}).get("data")) or [])]
    return {"title": a.get("title"), "artist": (a.get("artist") or {}).get("name"), "link": a.get("link"),
            "released": a.get("release_date"), "label": a.get("label"), "type": a.get("record_type"),
            "genres": [g.get("name") for g in ((a.get("genres") or {}).get("data")) or [] if g.get("name")],
            "upc": a.get("upc"), "nb_tracks": a.get("nb_tracks"), "duration": a.get("duration"),
            "tracklist": tracks}


def _artist_data(a, albums):
    return {"name": a.get("name"), "link": a.get("link"), "nb_album": a.get("nb_album"), "nb_fan": a.get("nb_fan"),
            "releases": [{"title": x.get("title"), "type": x.get("record_type"), "date": x.get("release_date")}
                         for x in albums[:10]]}


def _track_data(t):
    return {"title": t.get("title"), "artist": (t.get("artist") or {}).get("name"), "link": t.get("link"),
            "album": (t.get("album") or {}).get("title"), "released": t.get("release_date"), "isrc": t.get("isrc"),
            "length": (t.get("duration") or 0) * 1000 or None, "bpm": round(t.get("bpm") or 0) or None}


_ARTIST_URL = re.compile(r"deezer\.com/(?:[a-z]{2}/)?artist/(\d+)", re.I)


def linked(lid):
    """Deezer ids of the artist pages MusicBrainz links this artist to."""
    _mbid, d = mb._blob("artist", lid)
    urls = [(r.get("url") or {}).get("resource") or "" for r in (d or {}).get("relations") or []]
    return [int(m[1]) for m in map(_ARTIST_URL.search, urls) if m]


def fetch(kind, name, artist, ids=(), album=None):
    """-> (deezer id, trimmed data) or (None, None). ids: the artist's Deezer pages when they are known; album: the one
    a track was scrobbled with most."""
    if kind == "track":
        hit = find_track(name, artist, album, ids)
        full = _get(f"/track/{int(hit['id'])}") if hit and hit.get("id") else None
        return (hit["id"], _track_data(full)) if full else (None, None)
    if kind == "artist":
        pages = [p for p in (_get(f"/artist/{i}") for i in ids[:5]) if p]   # some artists have a stray second page
        a = max(pages, key=lambda p: p.get("nb_fan") or 0) if pages else find_artist(name)
        if not a or not a.get("id"):
            return None, None
        full = _get(f"/artist/{int(a['id'])}") or a
        albums = (_get(f"/artist/{int(a['id'])}/albums", {"limit": 100}) or {}).get("data", [])
        albums.sort(key=lambda x: x.get("release_date") or "", reverse=True)
        return a["id"], _artist_data(full, albums)
    hit = find_album(name, artist)
    if not hit or not hit.get("id"):
        return None, None
    full = _get(f"/album/{int(hit['id'])}")
    return (hit["id"], _album_data(full)) if full else (None, None)


# ---------------------------------------------------------------- store
def _job_for(kind, lid):
    """-> (name, artist, the artist's Deezer pages, the track's main album) or None."""
    c = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    try:
        if kind == "artist":
            r = c.execute("SELECT name, '', id FROM artists WHERE id = ?", (lid,)).fetchone()
        elif kind == "track":
            r = c.execute("SELECT t.name, ar.name, ar.id FROM tracks t JOIN artists ar ON ar.id = t.artist_id "
                          "WHERE t.id = ?", (lid,)).fetchone()
        else:
            r = c.execute("SELECT al.name, ar.name, NULL FROM albums al JOIN artists ar ON ar.id = al.artist_id "
                          "WHERE al.id = ?", (lid,)).fetchone()
        if not r:
            return None
        al = c.execute("SELECT al.name FROM scrobbles s JOIN albums al ON al.id = s.album_id WHERE s.track_id = ? "
                       "GROUP BY al.id ORDER BY COUNT(*) DESC", (lid,)).fetchone() if kind == "track" else None
        return r[0], r[1], linked(r[2]) if r[2] else (), al and al[0]
    finally:
        c.close()


def store(out, kind, lid, dzid, data):
    out.execute("INSERT OR REPLACE INTO dz_raw VALUES (?,?,?,?,?,?)",
                (kind, lid, dzid, "ok" if data else "none",
                 json.dumps(data, ensure_ascii=False, separators=(",", ":")) if data else None, int(time.time())))
    if kind == "track" and (data or {}).get("length"):
        out.execute("INSERT OR REPLACE INTO track_len VALUES (?,?,?,?)", (lid, data["length"], None, int(time.time())))
    if kind == "album":
        out.execute("DELETE FROM track_len WHERE album_id = ?", (lid,))
        main = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
        ours = main.execute("SELECT DISTINCT t.id, t.name FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
                            "WHERE s.album_id = ?", (lid,)).fetchall()
        main.close()
        by_name = {mb.title_key(n): i for i, n in ours}
        for t in (data or {}).get("tracklist") or []:
            tid = by_name.get(mb.title_key(t.get("title")))
            if tid and t.get("length"):
                out.execute("INSERT OR REPLACE INTO track_len VALUES (?,?,?,?)", (tid, t["length"], lid, int(time.time())))
    out.commit()


def lookup(out, kind, lid):
    """Ask Deezer about one artist / album / track. Finding nothing keeps an earlier answer (only the date moves)."""
    job = _job_for(kind, lid)
    if not job:
        return
    name, artist, ids, album = job
    STATE["current"] = f"{kind}: {artist + ' - ' if artist else ''}{name}"
    activity.begin("deezer", kind, lid, name, artist)
    dzid, data = fetch(kind, name, artist, ids, album)
    if not data and out.execute("SELECT 1 FROM dz_raw WHERE kind = ? AND local_id = ? AND status = 'ok'",
                                (kind, lid)).fetchone():
        out.execute("UPDATE dz_raw SET checked_at = ? WHERE kind = ? AND local_id = ?", (int(time.time()), kind, lid))
        out.commit()
    else:
        store(out, kind, lid, dzid, data)
    activity.end("deezer", data)


# ---------------------------------------------------------------- worker
def _jobs():
    """Artists, albums and tracks MusicBrainz was asked about and Deezer was not yet, most scrobbles first."""
    c = dbmod.connect()
    try:
        rows = [r for kind in KINDS for r in c.execute(
            f"SELECT '{kind}', s.{kind}_id, COUNT(*) n FROM scrobbles s JOIN mb.mb_raw r ON r.kind = '{kind}' "
            f"AND r.local_id = s.{kind}_id WHERE NOT EXISTS (SELECT 1 FROM dz.dz_raw z WHERE z.kind = '{kind}' "
            f"AND z.local_id = s.{kind}_id) GROUP BY 2")]
    finally:
        c.close()
    return [(k, i) for k, i, _n in sorted(rows, key=lambda r: -r[2])]


def on_view(kind, lid):
    """A page is open: ask now if Deezer never was. -> True while an answer is on its way."""
    if queued(kind, lid) is None and entry(kind, lid)["status"] != "missing":
        return False
    return kind in KINDS and request(kind, lid) is not None


def request(kind, lid):
    if off():
        return None
    with _prio_cv:
        if (kind, lid) not in _prio:
            _prio.append((kind, lid))
        _prio_cv.notify()
        return list(_prio).index((kind, lid)) + 1


def queued(kind, lid):
    if STATE["refreshing"] == (kind, lid):
        return 0
    q = list(_prio)
    return q.index((kind, lid)) + 1 if (kind, lid) in q else None


def _one(out, kind, lid):
    try:
        lookup(out, kind, lid)
    except Exception as e:  # not stored: asked again on the next pass
        STATE["last_error"] = f"{type(e).__name__}: {e}"
        time.sleep(5)


def _drain(out):
    while True:
        with _prio_cv:
            if not _prio:
                return
            kind, lid = _prio[0]
            STATE["refreshing"] = (kind, lid)
        try:
            _one(out, kind, lid)
        finally:
            with _prio_cv:
                if _prio and _prio[0] == (kind, lid):
                    _prio.popleft()
                STATE["refreshing"] = None


def run_once(out):
    _drain(out)
    jobs = _jobs()
    STATE.update(running=True, total=len(jobs), checked=0)
    try:
        for kind, lid in jobs:
            _drain(out)
            if not out.execute("SELECT 1 FROM dz_raw WHERE kind = ? AND local_id = ?", (kind, lid)).fetchone():
                _one(out, kind, lid)
            STATE["checked"] += 1
    finally:
        STATE.update(running=False, current=None)
        activity.idle("deezer")


def worker():
    init_db()
    out = sqlite3.connect(dbmod.DZ_DB, timeout=10)
    while True:
        run_once(out)
        with _prio_cv:   # new MusicBrainz misses appear as its harvest goes on
            if not _prio:
                _prio_cv.wait(RESCAN)


def start():
    if off():
        return False
    STATE["enabled_worker"] = True
    threading.Thread(target=worker, daemon=True, name="deezer").start()
    return True


# ---------------------------------------------------------------- read side
def entry(kind, lid):
    """-> {status: ok | none | missing, url, checked_at} for the source indicators."""
    if not dbmod.DZ_DB.exists():
        return {"status": "missing"}
    c = _ro()
    try:
        r = c.execute("SELECT status, data, checked_at FROM dz_raw WHERE kind = ? AND local_id = ?", (kind, lid)).fetchone()
    finally:
        c.close()
    if not r:
        return {"status": "missing"}
    return {"status": r[0], "checked_at": r[2], "url": json.loads(r[1]).get("link") if r[1] else None}


def info(kind, lid):
    """Display-ready Deezer data for the About block, or None."""
    if kind not in KINDS or not dbmod.DZ_DB.exists():
        return None
    c = _ro()
    try:
        r = c.execute("SELECT dzid, data, checked_at FROM dz_raw WHERE kind = ? AND local_id = ? AND status = 'ok'",
                      (kind, lid)).fetchone()
    finally:
        c.close()
    if not r or not r[1]:
        return None
    if kind == "artist":   # found by name before MusicBrainz knew the page: a namesake is not shown
        ids = linked(lid)
        if ids and r[0] not in ids:
            return None
    return {"source": "deezer", "id": r[0], "checked_at": r[2], **json.loads(r[1])}


def status():
    out = {"enabled": not off(), "running": STATE["running"], "current": STATE["current"], "checked": STATE["checked"],
           "total": STATE["total"], "last_error": STATE["last_error"], "requests": STATE["requests"],
           "min_interval_s": GAP, "queued": len(_prio)}
    if dbmod.DZ_DB.exists():
        c = _ro()
        out["found"] = dict(c.execute("SELECT kind, COUNT(*) FROM dz_raw WHERE status = 'ok' GROUP BY kind").fetchall())
        c.close()
    return out
