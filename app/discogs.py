"""FoundFM: Discogs as a fallback for artists and albums MusicBrainz has no match for.

MusicBrainz stays the primary source. One background thread asks Discogs only about artists and albums whose
MusicBrainz lookup ended in "not found" (most scrobbles first), plus the ones you press Refresh data on or link by
hand. What it finds fills the About block, the album tracklist and track lengths where MusicBrainz has nothing;
MusicBrainz data is never replaced (the read side shows Discogs only when MusicBrainz has no answer).

Matching is conservative: the normalised artist name must be equal (and, for an album, the album title too).
Several candidates count as "ambiguous" and are never guessed; a Discogs link pasted in edit mode decides instead.
For albums a master (all versions of an album) is preferred over a single release.

Discogs requires a personal access token (`discogs_token`). Without one nothing is ever sent to Discogs.
Rate: >= 1.2 s between requests (Discogs allows 60 a minute), a pause when X-Discogs-Ratelimit-Remaining runs low,
back-off on 429 / 5xx, and a full stop when the token is refused. FOUNDFM_NO_DISCOGS=1 switches it off (test
instances). The token goes only into the Authorization header: never into URLs, logs, errors or API answers.

API terms (https://support.discogs.com/hc/en-us/articles/360009334593-API-Terms-of-Use): only fields Discogs lists
as CC0 data (names, notes, dates, formats, labels, tracklists, identifiers, links, genres and styles) are kept,
trimmed, in data/discogs.db; images are not used. Shown data may be at most six hours behind Discogs and may be kept
only as long as needed, so an older answer is asked again when its page is opened (`fresh`) and answers MusicBrainz
has made unnecessary are dropped (`prune`). The UI shows "Data provided by Discogs" linking to the page.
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
import config  # noqa: E402
import db as dbmod  # noqa: E402
import mb  # noqa: E402

BASE = "https://api.discogs.com"
UA = "FoundFM/0.4 +https://github.com/exaar/foundfm"
# plaintext: text fields such as an artist's profile also come as "<field>_plaintext" without Discogs markup
# ("profile" itself keeps the [a=…] / [url=…] tags)
ACCEPT = "application/vnd.discogs.v2.plaintext+json"
TOKEN = config.CFG["discogs_token"]
GAP = 1.2            # seconds between request starts: at most 50 a minute (the limit is 60)
LOW = 2              # X-Discogs-Ratelimit-Remaining at or below this: wait for the window to clear
WINDOW = 60          # Discogs counts requests over a moving 60-second window
RESCAN = 600         # seconds between looks for new MusicBrainz misses once the queue is empty
FRESH = 6 * 3600     # API terms: shown data may be at most six hours behind Discogs
STATE = {"running": False, "current": None, "last_error": None, "requests": 0, "checked": 0, "total": 0,
         "max_per_min": 0, "refused": False, "refreshing": None}
_last = [-1e9]
_backoff = [0.0]
_recent = collections.deque(maxlen=120)
_prio = collections.deque()   # (kind, local id): Refresh data and pasted links, served before the background jobs
_prio_cv = threading.Condition()
KINDS = ("artist", "album")


class Refused(Exception):
    """Discogs rejected the token (HTTP 401 / 403): no further requests until the server restarts."""


def off():
    return not TOKEN or bool(os.environ.get("FOUNDFM_NO_DISCOGS"))


def init_db():
    dbmod.DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(dbmod.DG_DB)
    c.executescript(dbmod.DG_SCHEMA)
    c.commit()
    c.close()


def _ro():
    return sqlite3.connect(f"file:{dbmod.DG_DB.as_posix()}?mode=ro", uri=True)


# ---------------------------------------------------------------- the one HTTP door
def _open(req):
    return urllib.request.urlopen(req, timeout=30)


def _note_limit(headers):
    """Read X-Discogs-Ratelimit-Remaining; when it is low, pause until the 60-second window has cleared."""
    try:
        left = int((headers or {}).get("X-Discogs-Ratelimit-Remaining"))
    except (TypeError, ValueError):
        return
    STATE["remaining"] = left
    if left <= LOW:
        _backoff[0] = max(_backoff[0], time.monotonic() + WINDOW)
        STATE["last_error"] = f"rate limit nearly used up ({left} left), waiting {WINDOW}s"


_turn = threading.Lock()   # the worker and the page picker share one rate limit


def _get(path, params=None, patience=None):
    """One rate-limited GET -> parsed JSON, or None for 404. Waits on 429 / 5xx, raises Refused on 401 / 403.
    patience: seconds somebody at the page is ready to wait; ValueError when it takes longer."""
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    while True:
        if STATE["refused"]:
            raise Refused("Discogs refused the token")
        with _turn:
            now = time.monotonic()
            wait = max(_backoff[0] - now, _last[0] + GAP - now)
            if wait <= 0:
                _last[0] = now
        if wait > 0:
            if patience is not None and wait > patience:
                raise ValueError("Discogs is busy. Try again in a minute.")
            time.sleep(min(wait, 10))
            continue
        STATE["requests"] += 1
        _recent.append(now)
        # evidence for the rate rule: the most requests started inside any 60-second window
        STATE["max_per_min"] = max(STATE["max_per_min"], sum(1 for t in _recent if now - t < WINDOW))
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": ACCEPT,
                                                   "Authorization": f"Discogs token={TOKEN}"})
        try:
            with _open(req) as r:
                _note_limit(r.headers)
                return json.load(r)
        except urllib.error.HTTPError as e:
            e.close()
            _note_limit(e.headers)
            if e.code == 404:
                return None
            if e.code in (401, 403):
                STATE["refused"] = True
                STATE["last_error"] = f"Discogs refused the token (HTTP {e.code}); check discogs_token"
                raise Refused(STATE["last_error"]) from None
            if e.code == 429 or e.code >= 500:
                try:
                    delay = max(int((e.headers or {}).get("Retry-After") or 0), WINDOW if e.code == 429 else 30)
                except ValueError:
                    delay = WINDOW
                _backoff[0] = time.monotonic() + delay
                STATE["busy"] = STATE.get("busy", 0) + 1
                STATE["last_error"] = f"HTTP {e.code}, waiting {delay}s"
                continue
            raise


# ---------------------------------------------------------------- matching
_NUM = re.compile(r"\s+\(\d+\)$")   # Discogs numbers artists who share a name: "Nirvana (2)"


def name_key(s):
    """Artist names compared with Discogs: no "(2)" suffix, no ANV star, no "feat. …", letters and digits only."""
    s = _NUM.sub("", (s or "").strip()).rstrip("*").strip()
    s = mb._FEAT.sub("", s) or s
    return mb._norm(s.replace("ё", "е").replace("Ё", "Е"))


def _plain(title):
    """Album title for the search: without edition tags and "feat. …" (both sides are compared by album_key)."""
    prev, s = None, mb._FEAT.sub("", title or "") or title or ""
    while prev != s:
        prev, s = s, mb._RTAG.sub("", s)
    return s.strip() or title


def _same_album(it, artist, album):
    """A search hit titled "Artist - Album" (Discogs' form) for our artist and album? Artist names may contain " - "."""
    title, wa, wl = it.get("title") or "", name_key(artist), mb.album_key(album)
    for m in re.finditer(r" - ", title):
        if name_key(title[:m.start()]) == wa and mb.album_key(title[m.end():]) == wl:
            return True
    return False


def match_artist(name):
    """-> ("artist", id), "ambiguous", or None."""
    d = _get("/database/search", {"type": "artist", "q": name, "per_page": 25}) or {}
    want = name_key(name)
    ids = {it["id"] for it in d.get("results", []) or [] if it.get("type") == "artist" and it.get("id")
           and name_key(it.get("title")) == want}
    if len(ids) > 1:
        return "ambiguous"
    return ("artist", ids.pop()) if ids else None


def match_album(album, artist):
    """-> ("master" | "release", id), "ambiguous", or None. A master is preferred; releases count only when they
    all belong to one master (then that master) or when there is exactly one release without a master."""
    q = {"artist": artist, "release_title": _plain(album), "per_page": 25}
    d = _get("/database/search", {"type": "master", **q}) or {}
    masters = {it["id"] for it in d.get("results", []) or [] if it.get("id") and _same_album(it, artist, album)}
    if len(masters) > 1:
        return "ambiguous"
    if masters:
        return "master", masters.pop()
    d = _get("/database/search", {"type": "release", **q}) or {}
    hits = [it for it in d.get("results", []) or [] if it.get("id") and _same_album(it, artist, album)]
    if not hits:
        return None
    groups = {it.get("master_id") or 0 for it in hits}
    if len(groups) == 1 and 0 not in groups:
        return "master", groups.pop()
    if len(hits) == 1:
        return "release", hits[0]["id"]
    return "ambiguous"


# ---------------------------------------------------------------- choosing a page by hand
PATIENCE = 8


def candidates(kind, lid, text=""):
    """Discogs pages to choose from, equal names first. text: another spelling, or a pasted link.
    -> {items: [{type, id, url, name, note, same}], current: url or None, pinned}. Nothing is stored."""
    if off() or STATE["refused"]:
        raise ValueError("Discogs is off: set discogs_token (see README)")
    job = _job_for(kind, lid)
    if not job:
        raise ValueError("not in the library")
    (name, artist), text = job, (text or "").strip()

    def search(typ, **q):
        return [it for it in (_get("/database/search", {"type": typ, "per_page": 25, **q}, PATIENCE) or {}).get("results") or []
                if it.get("id")]

    def item(typ, it, same):
        about = [str(it.get("year") or ""), it.get("country"), ", ".join((it.get("format") or [])[:2]), (it.get("label") or [None])[0]]
        return {"type": typ, "id": it["id"], "url": page_url(typ, it["id"]), "name": it.get("title") or "", "same": same,
                "note": " · ".join(x for x in about if x)}
    if "discogs.com/" in text:
        typ, i = parse_url(kind, text)
        d = _get(f"/{typ}s/{i}", None, PATIENCE)
        if not d:
            raise ValueError("Discogs has no such page")
        who = _credit(d.get("artists"))
        items = [item(typ, {"id": i, "title": d.get("name") or f"{who} - {d.get('title')}", "year": d.get("year"),
                            "country": d.get("country")}, True)]
    elif kind == "artist":
        items = [item("artist", it, name_key(it.get("title")) == name_key(text or name)) for it in search("artist", q=text or name)]
    else:
        q = {"q": text} if text else {"artist": artist, "release_title": _plain(name)}
        masters = search("master", **q)
        known = {it["id"] for it in masters}
        items = [item("master", it, _same_album(it, artist, name)) for it in masters]
        items += [item("release", it, _same_album(it, artist, name)) for it in search("release", **q) if it.get("master_id") not in known]
    items.sort(key=lambda it: not it["same"])
    e = entry(kind, lid)
    return {"items": items[:max(8, min(15, sum(it["same"] for it in items)))], "current": e.get("url"), "pinned": e["pinned"]}


def candidate(lid, dgid):
    """What tells one artist from a namesake -> {note, mine: titles of the library found among the releases}."""
    a = _get(f"/artists/{int(dgid)}", None, PATIENCE)
    if not a:
        return {"note": "", "mine": []}
    d = _artist_data(a)
    r = _get(f"/artists/{int(dgid)}/releases", {"per_page": 100}, PATIENCE) or {}
    c = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    try:
        ours = {mb.album_key(n): n for t in ("tracks", "albums") for n, in c.execute(f"SELECT name FROM {t} WHERE artist_id = ?", (lid,))}
    finally:
        c.close()
    keys = dict.fromkeys(mb.album_key(x.get("title")) for x in r.get("releases") or [])
    n = (r.get("pagination") or {}).get("items") or len(keys)
    titles = dict.fromkeys(x["title"] for x in r.get("releases") or [] if x.get("title"))
    note = [f"{n} release{'' if n == 1 else 's'}", d["realname"],
            " ".join((d["profile"] or "").split())[:160] or ", ".join(d["members"][:4]) or ", ".join(list(titles)[:4])]
    return {"note": " · ".join(x for x in note if x), "mine": [ours[k] for k in keys if k and k in ours]}


# ---------------------------------------------------------------- what is kept (CC0 fields only, trimmed)
def _ms(duration):
    """'3:45' / '1:02:03' -> milliseconds, or None."""
    parts = (duration or "").strip().split(":")
    if len(parts) < 2 or not all(p.isdigit() for p in parts):
        return None
    s = 0
    for p in parts:
        s = s * 60 + int(p)
    return s * 1000 or None


def _tracks(tracklist):
    out = []
    for t in tracklist or []:
        if t.get("type_") == "index":   # a track split into parts: its parts are the tracks
            out += [{"n": s.get("position"), "title": s.get("title"), "length": _ms(s.get("duration"))}
                    for s in t.get("sub_tracks") or []]
        elif t.get("type_", "track") == "track":
            out.append({"n": t.get("position"), "title": t.get("title"), "length": _ms(t.get("duration"))})
    return out


def _names(items):
    return [_NUM.sub("", x.get("name") or "") for x in items or [] if x.get("name")]


def _credit(artists):
    """Discogs' artist list -> "A & B", "A, B" (the joins it gives)."""
    s = ""
    for a in artists or []:
        s += _NUM.sub("", a.get("anv") or a.get("name") or "")
        j = (a.get("join") or "").strip()
        s += ", " if j == "," else f" {j} " if j else ""
    return s.strip(" ,")


_TAG_URL = re.compile(r"\[url=[^\]]*\](.*?)\[/url\]", re.I | re.S)
_TAG_REF = re.compile(r"\[([alrmg])=([^\]]*)\]", re.I)     # [a=Name], [l=Label], [r=123], [m=123]
_TAG_ID = re.compile(r"\[[alrm]\d+\]", re.I)                # [a123]: an id only, nothing to show
_TAG_FMT = re.compile(r"\[/?(?:b|i|u|url)\]", re.I)


def unmark(s):
    """Discogs markup -> plain text: links and references keep their name, bare ids and formatting go."""
    s = _TAG_URL.sub(r"\1", s or "")
    s = _TAG_REF.sub(lambda m: "" if m.group(2).strip().isdigit() else _NUM.sub("", m.group(2).strip()), s)
    s = _TAG_FMT.sub("", _TAG_ID.sub("", s))
    return re.sub(r"[ \t]{2,}", " ", s).strip()


def _artist_data(a):
    seen, aliases = {name_key(a.get("name"))}, []
    for n in (a.get("namevariations") or []) + _names(a.get("aliases")):
        if n and name_key(n) not in seen:
            seen.add(name_key(n))
            aliases.append(n)
    profile = a.get("profile_plaintext") or unmark(a.get("profile"))   # older answers have no _plaintext
    return {"name": _NUM.sub("", a.get("name") or ""), "realname": a.get("realname"),
            "profile": unmark(profile) or None, "aliases": aliases[:8],
            "members": _names(a.get("members"))[:12], "groups": _names(a.get("groups"))[:8],
            "links": [u for u in a.get("urls") or [] if isinstance(u, str) and u.startswith("http")][:12]}


def _album_data(master, release):
    src = master or release or {}
    rel = release or {}
    fmts = [", ".join([f.get("name")] + (f.get("descriptions") or [])) for f in rel.get("formats") or [] if f.get("name")]
    return {"title": src.get("title"), "artist": _credit(src.get("artists") or rel.get("artists")),
            "year": src.get("year") or rel.get("year") or None,
            "released": re.sub(r"(-00)+$", "", rel.get("released") or "") or None,   # "1997-03-00": day unknown
            "country": rel.get("country"), "genres": src.get("genres") or rel.get("genres") or [],
            "styles": src.get("styles") or rel.get("styles") or [],
            "labels": [{"name": _NUM.sub("", li.get("name") or ""), "catno": li.get("catno")}
                       for li in rel.get("labels") or [] if li.get("name")][:6],
            "formats": fmts[:4],
            "barcode": next((i.get("value") for i in rel.get("identifiers") or [] if i.get("type") == "Barcode"), None),
            "tracklist": _tracks(src.get("tracklist") or rel.get("tracklist"))}


def fetch(dgtype, dgid):
    """-> the trimmed data of one Discogs artist / master / release, or None when Discogs has no such page."""
    if dgtype == "artist":
        a = _get(f"/artists/{int(dgid)}")
        return a and _artist_data(a)
    if dgtype == "master":
        m = _get(f"/masters/{int(dgid)}")
        if not m:
            return None
        r = _get(f"/releases/{int(m['main_release'])}") if m.get("main_release") else None
        return _album_data(m, r)
    r = _get(f"/releases/{int(dgid)}")
    return r and _album_data(None, r)


def page_url(dgtype, dgid):
    return f"https://www.discogs.com/{dgtype}/{dgid}"


_URL = re.compile(r"discogs\.com/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:[^/\s]+/)?(artist|master|release)/(\d+)", re.I)
_FOR = {"artist": ("artist",), "album": ("master", "release")}


def parse_url(kind, text):
    """A Discogs page link -> (type, id) that fits `kind`. Raises ValueError otherwise."""
    m = _URL.search(text or "")
    if not m:
        raise ValueError("That is not a Discogs link (an artist, master or release page)")
    dgtype, dgid = m.group(1).lower(), int(m.group(2))
    if dgtype not in _FOR[kind]:
        raise ValueError(f"For an {kind} paste {' or '.join('a ' + t for t in _FOR[kind])} page, "
                         f"not {'an' if dgtype == 'artist' else 'a'} {dgtype} page")
    return dgtype, dgid


# ---------------------------------------------------------------- store
def _job_for(kind, lid):
    """-> (name, artist) of one library artist / album, or None when it is gone."""
    c = sqlite3.connect(f"file:{dbmod.DB_PATH.as_posix()}?mode=ro", uri=True)
    try:
        if kind == "artist":
            r = c.execute("SELECT name, '' FROM artists WHERE id = ?", (lid,)).fetchone()
        else:
            r = c.execute("SELECT al.name, ar.name FROM albums al JOIN artists ar ON ar.id = al.artist_id "
                          "WHERE al.id = ?", (lid,)).fetchone()
        return tuple(r) if r else None
    finally:
        c.close()


def _store_lengths(out, lid, data):
    """An album's tracklist gives the lengths of the tracks scrobbled on it (kept apart from MusicBrainz's)."""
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


def store(out, kind, lid, dgtype, dgid, status, data):
    out.execute("INSERT OR REPLACE INTO dg_raw VALUES (?,?,?,?,?,?,?)",
                (kind, lid, dgtype, dgid, status,
                 json.dumps(data, ensure_ascii=False, separators=(",", ":")) if data else None, int(time.time())))
    if kind == "album":
        _store_lengths(out, lid, data)
    out.commit()
    activity.end("discogs", status == "ok")


def lookup(out, kind, lid):
    """Look one artist / album up (the pasted link when there is one, else a search) and store the answer.
    A search that now finds nothing (or several) keeps an earlier match; only the check date moves."""
    job = _job_for(kind, lid)
    if not job:
        return
    name, artist = job
    STATE["current"] = f"{kind}: {artist + ' - ' if artist else ''}{name}"
    activity.begin("discogs", kind, lid, name, artist)
    pin = out.execute("SELECT dgtype, dgid FROM dg_pin WHERE kind = ? AND local_id = ?", (kind, lid)).fetchone()
    if pin:
        dgtype, dgid = pin
        data = fetch(dgtype, dgid)
        store(out, kind, lid, dgtype, dgid, "ok" if data else "none", data)
        return
    data = None
    for hit in linked(kind, lid)[:3]:   # MusicBrainz knows the page: no search
        data = fetch(*hit)
        if data:
            break
    else:
        hit = match_artist(name) if kind == "artist" else match_album(name, artist)
    if isinstance(hit, tuple):
        data = data or fetch(*hit)
        if data:
            store(out, kind, lid, hit[0], hit[1], "ok", data)
            return
        hit = None
    old = out.execute("SELECT dgtype, dgid FROM dg_raw WHERE kind = ? AND local_id = ? AND status = 'ok'",
                      (kind, lid)).fetchone()
    if old:   # keep the earlier match, with its data fetched again so it stays current
        data = fetch(*old)
        if data:
            store(out, kind, lid, old[0], old[1], "ok", data)
            return
    store(out, kind, lid, None, None, hit or "none", None)


def link(kind, lid, text):
    """Edit mode: use this Discogs page for an artist / album (an empty text goes back to automatic matching).
    -> place in the queue."""
    if off():
        raise ValueError("Discogs is off: set discogs_token (see README)")
    init_db()
    c = sqlite3.connect(dbmod.DG_DB, timeout=10)
    try:
        if (text or "").strip():
            dgtype, dgid = parse_url(kind, text)
            c.execute("INSERT OR REPLACE INTO dg_pin VALUES (?,?,?,?,?)", (kind, lid, dgtype, dgid, int(time.time())))
        else:
            c.execute("DELETE FROM dg_pin WHERE kind = ? AND local_id = ?", (kind, lid))
        c.execute("DELETE FROM dg_raw WHERE kind = ? AND local_id = ?", (kind, lid))   # the old match no longer counts
        if kind == "album":
            c.execute("DELETE FROM track_len WHERE album_id = ?", (lid,))
        c.commit()
    finally:
        c.close()
    return request(kind, lid)


# ---------------------------------------------------------------- worker
def _jobs():
    """Artists and albums MusicBrainz found nothing for and Discogs was not asked about yet, most scrobbles first."""
    c = dbmod.connect()
    try:
        rows = c.execute(
            "SELECT 'artist', a.id, COUNT(s.id) n FROM mb.mb_raw r JOIN artists a ON a.id = r.local_id "
            "JOIN scrobbles s ON s.artist_id = a.id WHERE r.kind = 'artist' AND r.status = 'none' "
            "AND NOT EXISTS (SELECT 1 FROM dg.dg_raw d WHERE d.kind = 'artist' AND d.local_id = a.id) GROUP BY a.id "
            "UNION ALL "
            "SELECT 'album', al.id, COUNT(s.id) n FROM mb.mb_raw r JOIN albums al ON al.id = r.local_id "
            "JOIN scrobbles s ON s.album_id = al.id WHERE r.kind = 'album' AND r.status = 'none' "
            "AND NOT EXISTS (SELECT 1 FROM dg.dg_raw d WHERE d.kind = 'album' AND d.local_id = al.id) GROUP BY al.id "
            "ORDER BY n DESC").fetchall()
    finally:
        c.close()
    return [(k, i) for k, i, _n in rows]


def linked(kind, lid):
    """Discogs pages MusicBrainz links this artist / album to -> [(type, id)]."""
    out = []
    for li in (mb.info(kind, lid) or {}).get("links") or []:
        try:
            out.append(parse_url(kind, li["url"]))
        except ValueError:
            pass
    return out


def on_view(kind, lid):
    """A page MusicBrainz has data for is open: what Discogs adds is fetched now, not in the background (it could be
    shown for six hours only). Asked when it never was, or when MusicBrainz has linked another page since.
    -> True while an answer is on its way."""
    if off() or kind not in KINDS:
        return False
    if queued(kind, lid) is None:
        e, pages = entry(kind, lid), linked(kind, lid)
        newer = (mb.entry(kind, lid).get("checked_at") or 0) > (e.get("checked_at") or 0)
        if e["status"] != "missing" and not (pages and newer and not e.get("pinned")):
            return False
    return request(kind, lid) is not None


def request(kind, lid):
    """Queue one artist / album ahead of the background jobs. -> its place in the queue (1 = next), None when off."""
    if off() or STATE["refused"]:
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


def _drain(out):
    while True:
        with _prio_cv:
            if not _prio:
                return
            kind, lid = _prio[0]
            STATE["refreshing"] = (kind, lid)
        try:
            lookup(out, kind, lid)
        except Refused:
            with _prio_cv:
                _prio.clear()
            raise
        except Exception as e:  # stays as it was; Refresh data asks again
            STATE["last_error"] = f"{type(e).__name__}: {e}"
            time.sleep(5)
        finally:
            with _prio_cv:
                if _prio and _prio[0] == (kind, lid):
                    _prio.popleft()
                STATE["refreshing"] = None


def run_once(out):
    """One pass: queued requests first, then every MusicBrainz miss not asked about yet. Resumable: what is stored
    is never asked again, so a restart carries on where the last run stopped. -> how many were looked up."""
    _drain(out)
    prune(out)
    jobs = _jobs()
    STATE.update(running=True, total=len(jobs), checked=0)
    n = 0
    try:
        for kind, lid in jobs:
            _drain(out)
            if out.execute("SELECT 1 FROM dg_raw WHERE kind = ? AND local_id = ?", (kind, lid)).fetchone():
                continue   # answered meanwhile by a refresh
            try:
                lookup(out, kind, lid)
                n += 1
            except Refused:
                raise
            except Exception as e:  # not stored: asked again on the next pass
                STATE["last_error"] = f"{type(e).__name__}: {e}"
                time.sleep(5)
            STATE["checked"] += 1
    finally:
        STATE.update(running=False, current=None)
        activity.idle("discogs")
    return n


def worker():
    init_db()
    out = sqlite3.connect(dbmod.DG_DB, timeout=10)
    try:
        while True:
            run_once(out)
            with _prio_cv:   # new MusicBrainz misses appear as its harvest goes on: look again now and then
                if not _prio:
                    _prio_cv.wait(RESCAN)
    except Refused:   # a wrong or revoked token: stop asking; the status shows why
        STATE.update(running=False, current=None)


def start():
    if off():
        return False
    STATE["enabled_worker"] = True
    threading.Thread(target=worker, daemon=True, name="discogs").start()
    return True


# ---------------------------------------------------------------- read side
def entry(kind, lid):
    """-> {status: ok | none | ambiguous | missing, url, pinned, checked_at} for the source indicators."""
    if not dbmod.DG_DB.exists():
        return {"status": "missing"}
    c = _ro()
    try:
        r = c.execute("SELECT dgtype, dgid, status, checked_at FROM dg_raw WHERE kind = ? AND local_id = ?",
                      (kind, lid)).fetchone()
        pin = c.execute("SELECT 1 FROM dg_pin WHERE kind = ? AND local_id = ?", (kind, lid)).fetchone()
    finally:
        c.close()
    out = {"status": r[2], "checked_at": r[3], "url": r[0] and page_url(r[0], r[1])} if r else {"status": "missing"}
    out["pinned"] = bool(pin)
    return out


def info(kind, lid):
    """Display-ready Discogs data for the About block (beside or instead of MusicBrainz), or None."""
    if kind not in KINDS or not dbmod.DG_DB.exists():
        return None
    c = _ro()
    try:
        r = c.execute("SELECT dgtype, dgid, data, checked_at FROM dg_raw WHERE kind = ? AND local_id = ? AND status = 'ok'",
                      (kind, lid)).fetchone()
        pin = c.execute("SELECT 1 FROM dg_pin WHERE kind = ? AND local_id = ?", (kind, lid)).fetchone()
    finally:
        c.close()
    if not r or not r[2]:
        return None
    return {"source": "discogs", "type": r[0], "id": r[1], "url": page_url(r[0], r[1]), "pinned": bool(pin),
            "checked_at": r[3], **json.loads(r[2])}


def fresh(kind, lid, data):
    """The API terms do not allow showing Discogs data more than six hours behind Discogs. An older answer is not
    shown: it is asked again (ahead of the background jobs) and the page shows the new one once it is in.
    -> (data to show or None, True while a new answer is on its way)."""
    if data and time.time() - (data.get("checked_at") or 0) > FRESH:
        return None, request(kind, lid) is not None
    return data, False


def prune(out):
    """The terms allow keeping Discogs data only as long as it is needed: beside a MusicBrainz answer it is fetched when
    its page opens, so there an answer too old to be shown is dropped (a pasted link stays). -> how many were dropped."""
    c = dbmod.connect()
    try:
        gone = c.execute("SELECT d.kind, d.local_id FROM dg.dg_raw d JOIN mb.mb_raw r ON r.kind = d.kind "
                         "AND r.local_id = d.local_id AND r.status = 'ok' WHERE d.status = 'ok' AND d.checked_at < ? "
                         "AND NOT EXISTS (SELECT 1 FROM dg.dg_pin p WHERE p.kind = d.kind AND p.local_id = d.local_id)",
                         (time.time() - FRESH,)).fetchall()
    finally:
        c.close()
    for kind, lid in gone:
        out.execute("DELETE FROM dg_raw WHERE kind = ? AND local_id = ?", (kind, lid))
        if kind == "album":
            out.execute("DELETE FROM track_len WHERE album_id = ?", (lid,))
    out.commit()
    return len(gone)


def status():
    out = {"enabled": not off(), "running": STATE["running"], "current": STATE["current"], "checked": STATE["checked"],
           "total": STATE["total"], "last_error": STATE["last_error"], "requests": STATE["requests"],
           "max_requests_in_60s": STATE["max_per_min"], "min_interval_s": GAP, "queued": len(_prio)}
    if dbmod.DG_DB.exists():
        c = _ro()
        out["found"] = dict(c.execute("SELECT kind, COUNT(*) FROM dg_raw WHERE status = 'ok' GROUP BY kind").fetchall())
        c.close()
    return out
