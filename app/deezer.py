"""FoundFM: Deezer as the last fallback for artists, albums and tracks, and the matcher behind Deezer covers and pictures.

MusicBrainz comes first, Discogs second. One background thread asks Deezer about everything MusicBrainz was asked
about (most scrobbles first), pages opened before their turn and Refresh data ahead of the rest.
What it finds fills what the others leave empty in the About block, the album tracklist and track lengths.

Matching: a page chosen in edit mode (`link`) is used as it is. An artist MusicBrainz links to Deezer is taken by that
link. Else the artist's name must be equal after normalisation (the artist search, else the artists of a track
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


def artist_page(name, ids=()):
    """-> the Deezer artist: of the known pages (`ids`) the one with most fans, else the one found by name, or None."""
    pages = [p for p in (_get(f"/artist/{i}") for i in ids[:5]) if p]   # some artists have a stray second page
    return max(pages, key=lambda p: p.get("nb_fan") or 0) if pages else find_artist(name)


def find_album(album, artist, ids=()):
    """-> Deezer album (list answer, with an `artist`) titled `album` by `artist`, or None. Albums first, then
    EPs, then singles; the earliest of those. ids: the artist's Deezer pages when they are known."""
    rank = {"album": 0, "ep": 1, "single": 2}
    known = [{"id": i, "name": artist} for i in ids[:5]] or [ar for ar in [find_artist(artist)] if ar and ar.get("id")]
    hits = [dict(it, artist=ar) for ar in known
            for it in (_get(f"/artist/{int(ar['id'])}/albums", {"limit": 100}) or {}).get("data", [])
            if same_album(it.get("title"), album)]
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
            if key(it.get("title")) == want and it.get("artist")
            and (name_key(it["artist"].get("name")) == name_key(artist) or it["artist"].get("id") in ids)]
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


_URL = re.compile(r"deezer\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?(artist|album|track)/(\d+)", re.I)
_SHARED = re.compile(r"https://link\.deezer\.com/s/\w+", re.I)   # what the app's Share button copies


def page_url(kind, dzid):
    return f"https://www.deezer.com/{kind}/{dzid}"


def parse_url(kind, text):
    """A Deezer page link -> its id. Raises ValueError when it is none, or not a page of that kind."""
    m = _URL.search(text or "")
    if not m:
        raise ValueError("That is not a Deezer link (an artist, album or track page)")
    if m[1].lower() != kind:
        raise ValueError(f"That is a Deezer {m[1].lower()} page; paste the page of the {kind}")
    return int(m[2])


def _unshare(url):
    """The page a share link leads to."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}, method="HEAD"), timeout=15) as r:
            return r.geturl()
    except urllib.error.HTTPError as e:
        return e.geturl() or ""


def linked(lid):
    """Deezer ids of the artist pages MusicBrainz links this artist to."""
    _mbid, d = mb._blob("artist", lid)
    urls = [(r.get("url") or {}).get("resource") or "" for r in (d or {}).get("relations") or []]
    return [int(m[2]) for m in map(_URL.search, urls) if m and m[1].lower() == "artist"]


def pinned(kind, lid):
    """The Deezer id chosen by hand for this entry, or None."""
    if not dbmod.DZ_DB.exists():
        return None
    c = _ro()
    try:
        r = c.execute("SELECT dzid FROM dz_pin WHERE kind = ? AND local_id = ?", (kind, lid)).fetchone()
    finally:
        c.close()
    return r and r[0]


def pages(lid):
    """The known Deezer pages of a library artist: the one chosen by hand, else those MusicBrainz links."""
    pin = pinned("artist", lid)
    return [pin] if pin else linked(lid)


def fetch_page(kind, dzid):
    """-> the trimmed data of one Deezer page, or None when there is no such page."""
    d = _get(f"/{kind}/{int(dzid)}")
    if not d or kind != "artist":
        return d and (_album_data if kind == "album" else _track_data)(d)
    albums = (_get(f"/artist/{int(dzid)}/albums", {"limit": 100}) or {}).get("data", [])
    return _artist_data(d, sorted(albums, key=lambda x: x.get("release_date") or "", reverse=True))


def fetch(kind, name, artist, ids=(), album=None):
    """-> (deezer id, trimmed data) or (None, None). ids: the artist's Deezer pages when they are known; album: the one
    a track was scrobbled with most."""
    hit = (find_track(name, artist, album, ids) if kind == "track" else find_album(name, artist, ids) if kind == "album"
           else artist_page(name, ids))
    data = fetch_page(kind, hit["id"]) if hit and hit.get("id") else None
    return (hit["id"], data) if data else (None, None)


# ---------------------------------------------------------------- namesakes
def better_page(lid, name, dzid):
    """An artist matched by name may be a namesake. -> (id, track) of the page of that name which recorded one of the most
    played tracks and has more of the library's titles than the matched page `dzid` (None: nothing matched), or (None, None)."""
    want = name_key(name)
    for title in mb._top_tracks(name, 3):
        d = _get("/search", {"q": f"{name} {mb._FEAT.sub('', title) or title}", "limit": 25}) or {}
        ids = [it["artist"].get("id") for it in d.get("data", []) if name_key((it.get("artist") or {}).get("name")) == want
               and mb.title_key(it.get("title")) == mb.title_key(title)]
        if dzid in ids:
            break
        if ids:
            if dzid and len(candidate(lid, ids[0])["mine"]) <= len(candidate(lid, dzid)["mine"]):
                break
            return ids[0], title
    return None, None


def check_namesake(out, lid):
    """Judge the page stored for an artist once (`dz_hint`). The one known page (chosen by hand, linked by MusicBrainz)
    is right; of several linked ones the wrong one may be in use."""
    job = _job_for("artist", lid)
    r = out.execute("SELECT dzid FROM dz_raw WHERE kind = 'artist' AND local_id = ?", (lid,)).fetchone()
    if not job or not r:
        return
    better, track = (None, None) if len(job[2]) == 1 else better_page(lid, job[0], r[0])
    out.execute("INSERT OR REPLACE INTO dz_hint VALUES (?,?,?,?,?)", (lid, r[0], better, track, int(time.time())))
    out.commit()


def hint(lid):
    """-> {id, track} of the page that fits an artist better than the one in use, or None."""
    if not dbmod.DZ_DB.exists():
        return None
    c = _ro()
    try:
        r = c.execute("SELECT h.better, h.track FROM dz_hint h JOIN dz_raw r ON r.kind = 'artist' AND r.local_id = h.artist_id "
                      "AND r.dzid IS h.dzid WHERE h.artist_id = ? AND h.better IS NOT NULL", (lid,)).fetchone()
    finally:
        c.close()
    return {"id": r[0], "track": r[1]} if r and len(pages(lid)) != 1 else None


# ---------------------------------------------------------------- choosing a page by hand
def candidates(kind, lid, text=""):
    """Deezer pages to choose from, equal names first. text: another spelling, or a pasted link.
    -> {items: [{id, url, name, note, same}], current: url or None, pinned}. Nothing is stored."""
    if off():
        raise ValueError("Deezer is switched off (FOUNDFM_NO_DEEZER)")
    job = _job_for(kind, lid)
    if not job:
        raise ValueError("not in the library")
    (name, artist, _ids, _album), text = job, (text or "").strip()

    def search(path, q, n=25):
        return [it for it in (_get(path, {"q": q, "limit": n}) or {}).get("data", []) if it.get("id")]

    def same(it):
        if kind == "artist":
            return name_key(it.get("name")) == name_key(text or name)
        return name_key((it.get("artist") or {}).get("name")) == name_key(artist) and \
            (same_album(it.get("title"), name) if kind == "album" else mb.title_key(it.get("title")) == mb.title_key(name))

    def note(it):
        if kind == "artist":
            return ""
        if kind == "track":
            s = it.get("duration") or 0
            about = [(it.get("album") or {}).get("title"), f"{s // 60}:{s % 60:02d}" if s else ""]
        else:
            n = it.get("nb_tracks")
            about = [(it.get("record_type") or "").capitalize(), (it.get("release_date") or "")[:4], n and f"{n} track{'' if n == 1 else 's'}"]
        return " · ".join(x for x in about if x)
    tip = hint(lid) if kind == "artist" and not text else None
    if _SHARED.search(text):
        text = _unshare(_SHARED.search(text)[0])
    if "deezer.com/" in text:
        page = _get(f"/{kind}/{parse_url(kind, text)}")
        if not page:
            raise ValueError("Deezer has no such page")
        found, same = [page], lambda it: True
    elif kind == "artist":
        # whoever recorded the most played track comes first: that tells namesakes apart, and the artist search misses some
        top = mb._top_tracks(name, 1)
        found = [a for a in ({"id": 0, **(t.get("artist") or {})} for t in search("/search", f"{text or name} {mb._FEAT.sub('', top[0])}"))
                 if a["id"] and same(a)] if top else []
        found += search("/search/artist", text or name, 100)
        if tip:
            page = next((a for a in found if a["id"] == tip["id"]), None) or _get(f"/artist/{tip['id']}")
            found = [page, *found] if page else found
    else:
        found = search("/search/album" if kind == "album" else "/search", text or f"{artist} {mb._FEAT.sub('', name) or name}")
    once = {}
    for it in found:
        once.setdefault(it["id"], it)
    items = [{"id": i, "tip": tip["track"] if tip and tip["id"] == i else None, "url": page_url(kind, i), "same": same(it), "note": note(it),
              "name": it.get("name") or f"{(it.get('artist') or {}).get('name')} - {it.get('title')}"} for i, it in once.items()]
    items.sort(key=lambda it: not it["same"])
    e = entry(kind, lid)
    return {"items": items[:max(8, min(15, sum(it["same"] for it in items)))], "pinned": e["pinned"],
            "current": page_url(kind, e["id"]) if e.get("id") else None}


def candidate(lid, dzid):
    """What tells one artist from a namesake -> {note, mine: titles of the library found among the albums and top tracks}."""
    a = _get(f"/artist/{int(dzid)}")
    if not a:
        return {"note": "", "mine": []}
    albums = (_get(f"/artist/{int(dzid)}/albums", {"limit": 100}) or {}).get("data", [])
    top = (_get(f"/artist/{int(dzid)}/top", {"limit": 100}) or {}).get("data", [])
    ours, n, fans = mb.library_titles(lid), a.get("nb_album") or len(albums), a.get("nb_fan") or 0
    keys = dict.fromkeys(mb.album_key(x.get("title")) for x in albums + top)
    note = [f"{n} release{'' if n == 1 else 's'}", f"{fans:,} fan{'' if fans == 1 else 's'}",
            ", ".join(list(dict.fromkeys(x["title"] for x in albums if x.get("title")))[:4])]
    return {"note": " · ".join(x for x in note if x), "mine": [ours[k] for k in keys if k and k in ours]}


def link(kind, lid, text):
    """Edit mode: use this Deezer page (an empty text goes back to automatic matching). -> place in the queue."""
    if off():
        raise ValueError("Deezer is switched off (FOUNDFM_NO_DEEZER)")
    dzid = parse_url(kind, text) if (text or "").strip() else None
    c = sqlite3.connect(dbmod.DZ_DB, timeout=10)
    try:
        if dzid:
            c.execute("INSERT OR REPLACE INTO dz_pin VALUES (?,?,?,?)", (kind, lid, dzid, int(time.time())))
        else:
            c.execute("DELETE FROM dz_pin WHERE kind = ? AND local_id = ?", (kind, lid))
        c.execute("DELETE FROM dz_raw WHERE kind = ? AND local_id = ?", (kind, lid))   # the old match no longer counts
        if kind != "artist":
            c.execute(f"DELETE FROM track_len WHERE {kind}_id = ?", (lid,))
        c.commit()
    finally:
        c.close()
    return request(kind, lid)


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
            r = c.execute("SELECT al.name, ar.name, ar.id FROM albums al JOIN artists ar ON ar.id = al.artist_id "
                          "WHERE al.id = ?", (lid,)).fetchone()
        if not r:
            return None
        al = c.execute("SELECT al.name FROM scrobbles s JOIN albums al ON al.id = s.album_id WHERE s.track_id = ? "
                       "GROUP BY al.id ORDER BY COUNT(*) DESC", (lid,)).fetchone() if kind == "track" else None
        return r[0], r[1], pages(r[2]), al and al[0]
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
    pin = pinned(kind, lid)
    dzid, data = (pin, fetch_page(kind, pin)) if pin else fetch(kind, name, artist, ids, album)
    if not data and out.execute("SELECT 1 FROM dz_raw WHERE kind = ? AND local_id = ? AND status = 'ok'",
                                (kind, lid)).fetchone():
        out.execute("UPDATE dz_raw SET checked_at = ? WHERE kind = ? AND local_id = ?", (int(time.time()), kind, lid))
        out.commit()
    else:
        store(out, kind, lid, dzid, data)
    if kind == "artist":
        check_namesake(out, lid)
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


def _unjudged():
    """Artists whose stored page was not compared with its namesakes yet, most scrobbles first."""
    c = dbmod.connect()
    try:
        return [r[0] for r in c.execute(
            "SELECT s.artist_id FROM scrobbles s JOIN dz.dz_raw r ON r.kind = 'artist' AND r.local_id = s.artist_id "
            "WHERE NOT EXISTS (SELECT 1 FROM dz.dz_hint h WHERE h.artist_id = s.artist_id AND h.dzid IS r.dzid) "
            "GROUP BY 1 ORDER BY COUNT(*) DESC")]
    finally:
        c.close()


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
        for lid in _unjudged():
            _drain(out)
            try:
                check_namesake(out, lid)
            except Exception as e:  # judged on the next pass
                STATE["last_error"] = f"{type(e).__name__}: {e}"
                time.sleep(5)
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
    """-> {status: ok | none | missing, id, url, pinned, checked_at} for the source indicators."""
    pin = bool(pinned(kind, lid))
    if not dbmod.DZ_DB.exists():
        return {"status": "missing", "pinned": pin}
    c = _ro()
    try:
        r = c.execute("SELECT status, data, checked_at, dzid FROM dz_raw WHERE kind = ? AND local_id = ?", (kind, lid)).fetchone()
    finally:
        c.close()
    if not r:
        return {"status": "missing", "pinned": pin}
    return {"status": r[0], "checked_at": r[2], "id": r[3], "pinned": pin, "url": json.loads(r[1]).get("link") if r[1] else None}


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
        ids = pages(lid)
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
