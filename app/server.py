"""FoundFM: local read-only web service over the scrobble library (stdlib only)."""
import hashlib
import json
from collections import Counter
import mimetypes
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db as dbmod  # noqa: E402
import mb  # noqa: E402
import activity  # noqa: E402
import admin  # noqa: E402
import edits  # noqa: E402
import spotify  # noqa: E402
import ext  # noqa: E402
import discogs  # noqa: E402
import deezer  # noqa: E402
import links  # noqa: E402
import playlists  # noqa: E402

ROOT = dbmod.ROOT
STATIC = Path(__file__).resolve().parent / "static"
IMG_DIR = dbmod.DATA / "img"
import os  # noqa: E402
import config  # noqa: E402
HOST, PORT = "127.0.0.1", config.CFG["port"]
USERNAME = config.username()
TZ_OFFSET = int(config.CFG["timezone_offset_hours"] * 3600)
TZ_NAME = config.CFG["timezone"]


def conn():
    return dbmod.connect()


def ints(q, name, default=None):
    v = q.get(name, [None])[0]
    if v in (None, ""):
        return default
    try:
        return int(v)
    except ValueError:
        return default


def strv(q, name, default=""):
    return (q.get(name, [default])[0] or default).strip()


def where_clause(q, alias="s"):
    """Common filters: from/to (unix ts), artist_id, album_id, track_id."""
    parts, args = [], []
    f, t = ints(q, "from"), ints(q, "to")
    if f is not None:
        parts.append(f"{alias}.ts >= ?"); args.append(f)
    if t is not None:
        parts.append(f"{alias}.ts <= ?"); args.append(t)
    for k in ("artist_id", "album_id", "track_id"):
        v = ints(q, k)
        if v is not None:
            parts.append(f"{alias}.{k} = ?"); args.append(v)
    return (" WHERE " + " AND ".join(parts)) if parts else "", args


def like(q):
    s = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{dbmod.fold(s)}%"


# ---------------------------------------------------------------- API
def listened(c, w, a):
    """Time listened, from MusicBrainz track lengths (else Discogs', only while the Discogs fallback is on, else
    Deezer's). Unknown lengths are extrapolated from the known share."""
    r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(m.status = 'ok' OR d.length_ms IS NOT NULL OR z.length_ms IS NOT NULL), 0) k, "
                  "COALESCE(SUM(CASE WHEN m.status = 'ok' THEN m.length_ms ELSE COALESCE(d.length_ms, z.length_ms) END), 0) ms "
                  "FROM scrobbles s LEFT JOIN mb.track_len m ON m.track_id = s.track_id "
                  f"LEFT JOIN dg.track_len d ON d.track_id = s.track_id AND {int(not discogs.off())} "
                  f"LEFT JOIN dz.track_len z ON z.track_id = s.track_id{w}", a).fetchone()
    cov = (r["k"] / r["n"]) if r["n"] else 0
    known = r["ms"] / 1000
    return {"known_seconds": known, "coverage": cov, "est_seconds": (known / cov) if cov else None}


def api_mb(q):
    return mb.status()


def api_lookups(q):
    """The lookup window: MusicBrainz progress, what each worker asks about now and what they found last."""
    now = [n for n in map(activity.now, ("musicbrainz", "discogs", "deezer", "ext")) if n]
    return {"mb": mb.status(), "now": now, "recent": activity.recent()}


def api_genres(q):
    """Top genres by scrobbles: every scrobble counts for the top-3 MusicBrainz genres of its artist."""
    w, a = where_clause(q)
    c = conn()
    base = ("WITH g AS (SELECT local_id, name, ROW_NUMBER() OVER (PARTITION BY local_id ORDER BY votes DESC, name) rn "
            "FROM mb.mb_genre WHERE kind = 'artist') ")
    rows = c.execute(base + "SELECT g.name, COUNT(*) c FROM scrobbles s JOIN g ON g.local_id = s.artist_id AND g.rn <= 3"
                     f"{w} GROUP BY g.name ORDER BY c DESC, g.name LIMIT ?", a + [ints(q, "limit", 15)]).fetchall()
    cov = c.execute(base + "SELECT COUNT(*) FROM scrobbles s WHERE EXISTS (SELECT 1 FROM g WHERE g.local_id = s.artist_id)"
                    + (" AND " + w[7:] if w else ""), a).fetchone()[0]
    tot = c.execute(f"SELECT COUNT(*) FROM scrobbles s{w}", a).fetchone()[0]
    return {"items": [{"name": r["name"], "c": r["c"]} for r in rows], "coverage": (cov / tot) if tot else 0}


def api_summary(q):
    c = conn()
    r = c.execute("SELECT COUNT(*) n, MIN(ts) f, MAX(ts) l, COUNT(DISTINCT artist_id) ar, "
                  "COUNT(DISTINCT album_id) al, COUNT(DISTINCT track_id) tr FROM scrobbles").fetchone()
    days = [d[0] for d in c.execute(
        "SELECT DISTINCT date(ts + ?, 'unixepoch') FROM scrobbles ORDER BY 1", (TZ_OFFSET,))]
    best = c.execute("SELECT date(ts + ?, 'unixepoch') d, COUNT(*) n FROM scrobbles GROUP BY d "
                     "ORDER BY n DESC LIMIT 1", (TZ_OFFSET,)).fetchone()
    longest = cur = 0
    prev = None
    for d in days:
        dd = date.fromisoformat(d)
        cur = cur + 1 if prev and (dd - prev).days == 1 else 1
        longest = max(longest, cur)
        prev = dd
    meta = dict(c.execute("SELECT k, v FROM meta").fetchall())
    return {"user": USERNAME, "tz": TZ_NAME, "tz_offset": TZ_OFFSET, "total": r["n"], "first_ts": r["f"], "last_ts": r["l"],
            "artists": r["ar"], "albums": r["al"], "tracks": r["tr"], "active_days": len(days),
            "longest_streak": longest,
            "best_day": {"date": best["d"], "count": best["n"]} if best else {"date": None, "count": 0},
            "source": meta.get("source"), "imported_at": int(meta.get("imported_at", 0)),
            "spotify": int(meta.get("spotify", 0)), "listened": listened(c, "", [])}


def api_period(q):
    """Stats for an arbitrary period (from/to)."""
    c = conn()
    w, a = where_clause(q)
    r = c.execute(f"SELECT COUNT(*) n, COUNT(DISTINCT artist_id) ar, COUNT(DISTINCT album_id) al, "
                  f"COUNT(DISTINCT track_id) tr, COUNT(DISTINCT date(ts + {TZ_OFFSET}, 'unixepoch')) d, "
                  f"MIN(ts) f, MAX(ts) l FROM scrobbles s{w}", a).fetchone()
    return {"scrobbles": r["n"], "artists": r["ar"], "albums": r["al"], "tracks": r["tr"],
            "active_days": r["d"], "first_ts": r["f"], "last_ts": r["l"], "listened": listened(c, w, a)}


TOP_SQL = {
    "artists": ("SELECT a.id id, a.name name, NULL artist, NULL artist_id, COUNT(*) c FROM scrobbles s "
                "JOIN artists a ON a.id = s.artist_id{w} GROUP BY a.id", "a.name"),
    "albums": ("SELECT al.id id, al.name name, a.name artist, a.id artist_id, COUNT(*) c FROM scrobbles s "
               "JOIN albums al ON al.id = s.album_id JOIN artists a ON a.id = al.artist_id{w} GROUP BY al.id",
               "al.name || ' ' || a.name"),
    "tracks": ("SELECT t.id id, t.name name, a.name artist, a.id artist_id, COUNT(*) c FROM scrobbles s "
               "JOIN tracks t ON t.id = s.track_id JOIN artists a ON a.id = t.artist_id{w} GROUP BY t.id",
               "t.name || ' ' || a.name"),
}


def api_top(q):
    kind = strv(q, "type", "artists")
    if kind not in TOP_SQL:
        return {"error": "bad type"}, 400
    limit = min(ints(q, "limit", 20), 200)
    offset = ints(q, "offset", 0)
    search = strv(q, "q")
    w, a = where_clause(q)
    sql, search_col = TOP_SQL[kind]
    sql = sql.format(w=w)
    if search:
        # filter on names via a HAVING-free wrapper
        sql = f"SELECT * FROM ({sql}) WHERE fold(name || ' ' || coalesce(artist, '')) LIKE ? ESCAPE '\\'"
        a = a + [like(search)]
    c = conn()
    stat = c.execute(f"SELECT COUNT(*) n, MAX(c) m FROM ({sql})", a).fetchone()
    rows = c.execute(f"SELECT * FROM ({sql}) ORDER BY c DESC, name COLLATE NOCASE LIMIT ? OFFSET ?",
                     a + [limit, offset]).fetchall()
    items = [dict(r) for r in rows]
    for i, it in enumerate(items):
        it["rank"] = offset + i + 1
    return {"type": kind, "total": stat["n"], "max": stat["m"] or 0, "items": items}


def api_scrobbles(q):
    limit = min(ints(q, "limit", 50), 200)
    offset = ints(q, "offset", 0)
    search = strv(q, "q")
    w, a = where_clause(q)
    if search:
        cond = ("(s.track_id IN (SELECT id FROM tracks WHERE fold(name) LIKE ? ESCAPE '\\') "
                "OR s.artist_id IN (SELECT id FROM artists WHERE fold(name) LIKE ? ESCAPE '\\') "
                "OR s.album_id IN (SELECT id FROM albums WHERE fold(name) LIKE ? ESCAPE '\\'))")
        w = (w + " AND " + cond) if w else (" WHERE " + cond)
        a = a + [like(search)] * 3
    base = ("FROM scrobbles s JOIN tracks t ON t.id = s.track_id JOIN artists ar ON ar.id = s.artist_id "
            "LEFT JOIN albums al ON al.id = s.album_id" + w)
    c = conn()
    total = c.execute(f"SELECT COUNT(*) {base}", a).fetchone()[0]
    rows = c.execute(
        f"SELECT s.ts, t.id track_id, t.name track, ar.id artist_id, ar.name artist, al.id album_id, al.name album, "
        f"(SELECT source FROM sources WHERE scrobble_id = s.id) source "
        f"{base} ORDER BY s.ts DESC, s.id DESC LIMIT ? OFFSET ?", a + [limit, offset]).fetchall()
    return {"total": total, "items": [dict(r) for r in rows]}


def api_timeline(q):
    unit = strv(q, "unit", "month")
    fmt = {"day": "%Y-%m-%d", "month": "%Y-%m", "year": "%Y"}.get(unit)
    if not fmt:
        return {"error": "bad unit"}, 400
    w, a = where_clause(q)
    c = conn()
    got = {r[0]: r[1] for r in c.execute(
        f"SELECT strftime('{fmt}', ts + {TZ_OFFSET}, 'unixepoch') k, COUNT(*) FROM scrobbles s{w} GROUP BY k", a)}
    if not got:
        return {"unit": unit, "items": []}
    keys = sorted(got)
    first, last = keys[0], keys[-1]
    f, t = ints(q, "from"), ints(q, "to")
    # clamp the filled range to the requested period so empty edges show
    if f is not None:
        first = datetime.fromtimestamp(f + TZ_OFFSET, timezone.utc).strftime(fmt)
    if t is not None:
        last = datetime.fromtimestamp(t + TZ_OFFSET, timezone.utc).strftime(fmt)
    out = []
    if unit == "year":
        out = [{"k": str(y), "c": got.get(str(y), 0)} for y in range(int(first), int(last) + 1)]
    elif unit == "month":
        y, m = map(int, first.split("-")); ly, lm = map(int, last.split("-"))
        while (y, m) <= (ly, lm):
            k = f"{y:04d}-{m:02d}"
            out.append({"k": k, "c": got.get(k, 0)})
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    else:
        d, ld = date.fromisoformat(first), date.fromisoformat(last)
        while d <= ld:
            k = d.isoformat()
            out.append({"k": k, "c": got.get(k, 0)})
            d += timedelta(days=1)
    return {"unit": unit, "items": out}


def api_heatmap(q):
    year = ints(q, "year")
    c = conn()
    w, a = where_clause(q)
    cond = f"strftime('%Y', ts + {TZ_OFFSET}, 'unixepoch') = ?"
    if year is not None:
        w = (w + " AND " + cond) if w else (" WHERE " + cond)
        a = a + [str(year)]
    rows = c.execute(f"SELECT date(ts + {TZ_OFFSET}, 'unixepoch') d, COUNT(*) n FROM scrobbles s{w} GROUP BY d", a)
    return {"days": {r[0]: r[1] for r in rows}}


def api_dist(q):
    w, a = where_clause(q)
    c = conn()
    grid = [[0] * 24 for _ in range(7)]  # Monday = 0, then the hour
    for d, h, n in c.execute(f"SELECT (CAST(strftime('%w', ts + {TZ_OFFSET}, 'unixepoch') AS INT) + 6) % 7, "
                             f"CAST(strftime('%H', ts + {TZ_OFFSET}, 'unixepoch') AS INT), COUNT(*) "
                             f"FROM scrobbles s{w} GROUP BY 1, 2", a):
        grid[d][h] = n
    return {"hours": [sum(col) for col in zip(*grid)], "weekdays": [sum(row) for row in grid], "grid": grid}


def api_years(q):
    c = conn()
    rows = c.execute(
        f"SELECT strftime('%Y', ts + {TZ_OFFSET}, 'unixepoch') y, COUNT(*) n, COUNT(DISTINCT artist_id) ar, "
        f"COUNT(DISTINCT track_id) tr, MIN(ts) f, MAX(ts) l FROM scrobbles GROUP BY y ORDER BY y").fetchall()
    out = []
    for r in rows:
        def top(kind):
            t = c.execute(f"SELECT x.id, x.name, COUNT(*) n FROM scrobbles s JOIN {kind}s x ON x.id = s.{kind}_id "
                          f"WHERE s.ts BETWEEN ? AND ? GROUP BY x.id ORDER BY n DESC LIMIT 1", (r["f"], r["l"])).fetchone()
            return {"id": t["id"], "name": t["name"], "count": t["n"]} if t else None
        out.append({"year": int(r["y"]), "scrobbles": r["n"], "artists": r["ar"], "tracks": r["tr"],
                    "first_ts": r["f"], "last_ts": r["l"],
                    "top_artist": top("artist"), "top_album": top("album")})
    return {"items": out}


def entity_basics(c, kind, eid):
    col = {"artist": "artist_id", "album": "album_id", "track": "track_id"}[kind]
    return c.execute(f"SELECT COUNT(*) n, MIN(ts) f, MAX(ts) l FROM scrobbles WHERE {col} = ?", (eid,)).fetchone()


def about(c, kind, eid):
    """The About block's data per source. The page takes each field from MusicBrainz, else Discogs, else Deezer, else
    iTunes. Opening a page asks Discogs and Deezer when they were not asked yet (`*_updating`: the page asks again)."""
    m = mb.info(kind, eid)
    d = None if discogs.off() else discogs.info(kind, eid)   # off: could not be kept current, so not shown
    d, updating = discogs.fresh(kind, eid, d)   # older than the API terms allow: hidden and asked again
    if m and not updating:
        updating = discogs.on_view(kind, eid)
    z = deezer.info(kind, eid)
    it = ext.info(eid) if kind == "track" else None
    own = [x for s in (m, d, z) if s for x in s.get("genres") or s.get("tags") or []] or (it or {}).get("genre")
    urls = [[{"url": (s or {}).get(k)}] for s, k in ((d, "url"), (z, "link"), (it, "link"))]
    return {"mb": m, "discogs": d, "discogs_on": not discogs.off(), "discogs_updating": updating, "deezer": z,
            "deezer_updating": deezer.on_view(kind, eid), "itunes": it, "near": None if own else near_genres(c, kind, eid),
            # the pages the data and the plays came from win over other pages MusicBrainz lists for the same site
            "links": links.collect([{"url": spotify.page(c, kind, eid)}], *urls, m and [{"url": m["url"]}, *m["links"]],
                                   [{"url": u} for u in (d or {}).get("links") or []])}


def near_genres(c, kind, eid):
    """Genres for an entity no source has any for: a track's album, else its artist; an album's artist; the most common
    ones of an artist's albums. -> {of, genres} or None."""
    def own(k, i):
        m = mb.info(k, i) or {}
        return m.get("genres") or m.get("tags") or (deezer.info(k, i) or {}).get("genres") or []
    albums = [r[0] for r in c.execute(f"SELECT album_id FROM scrobbles WHERE {kind}_id = ? AND album_id IS NOT NULL "
                                      "GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT 12", (eid,))]
    if kind == "artist":
        got = [g for g, _n in Counter(g for i in albums for g in own("album", i)).most_common(5)]
        return {"of": "its albums", "genres": got} if got else None
    ar = c.execute(f"SELECT artist_id FROM {kind}s WHERE id = ?", (eid,)).fetchone()[0]
    for of, k, i in [("its album", "album", i) for i in albums[:1] if kind == "track"] + [("the artist", "artist", ar)]:
        if got := own(k, i):
            return {"of": of, "genres": got[:5]}
    return None


def api_artist(eid):
    c = conn()
    a = c.execute("SELECT id, name FROM artists WHERE id = ?", (eid,)).fetchone()
    if not a:
        return {"error": "not found"}, 404
    r = entity_basics(c, "artist", eid)
    rank = c.execute("SELECT COUNT(*) + 1 FROM (SELECT COUNT(*) n FROM scrobbles GROUP BY artist_id) "
                     "WHERE n > ?", (r["n"],)).fetchone()[0]
    tracks = [dict(x) for x in c.execute(
        "SELECT t.id, t.name, COUNT(*) c FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
        "WHERE s.artist_id = ? GROUP BY t.id ORDER BY c DESC, t.name LIMIT 25", (eid,))]
    albums = [dict(x) for x in c.execute(
        "SELECT al.id, al.name, COUNT(*) c FROM scrobbles s JOIN albums al ON al.id = s.album_id "
        "WHERE s.artist_id = ? GROUP BY al.id ORDER BY c DESC, al.name LIMIT 24", (eid,))]
    ut, ua = c.execute("SELECT COUNT(DISTINCT track_id), COUNT(DISTINCT album_id) FROM scrobbles WHERE artist_id = ?",
                       (eid,)).fetchone()
    return {"id": a["id"], "name": a["name"], "total": r["n"], "first_ts": r["f"], "last_ts": r["l"],
            "rank": rank, "unique_tracks": ut, "unique_albums": ua, "top_tracks": tracks, "albums": albums,
            "listened": listened(c, " WHERE s.artist_id = ?", [eid]), **about(c, "artist", eid)}


def api_album(eid):
    c = conn()
    a = c.execute("SELECT al.id, al.name, ar.id artist_id, ar.name artist FROM albums al "
                  "JOIN artists ar ON ar.id = al.artist_id WHERE al.id = ?", (eid,)).fetchone()
    if not a:
        return {"error": "not found"}, 404
    r = entity_basics(c, "album", eid)
    rank = c.execute("SELECT COUNT(*) + 1 FROM (SELECT COUNT(*) n FROM scrobbles WHERE album_id IS NOT NULL "
                     "GROUP BY album_id) WHERE n > ?", (r["n"],)).fetchone()[0]
    tracks = [dict(x) for x in c.execute(
        "SELECT t.id, t.name, COUNT(*) c FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
        "WHERE s.album_id = ? GROUP BY t.id ORDER BY c DESC, t.name", (eid,))]
    return {**dict(a), "total": r["n"], "first_ts": r["f"], "last_ts": r["l"], "rank": rank, "tracks": tracks,
            "listened": listened(c, " WHERE s.album_id = ?", [eid]), **about(c, "album", eid)}


def api_track(eid):
    c = conn()
    a = c.execute("SELECT t.id, t.name, ar.id artist_id, ar.name artist FROM tracks t "
                  "JOIN artists ar ON ar.id = t.artist_id WHERE t.id = ?", (eid,)).fetchone()
    if not a:
        return {"error": "not found"}, 404
    r = entity_basics(c, "track", eid)
    rank = c.execute("SELECT COUNT(*) + 1 FROM (SELECT COUNT(*) n FROM scrobbles GROUP BY track_id) "
                     "WHERE n > ?", (r["n"],)).fetchone()[0]
    albums = [dict(x) for x in c.execute(
        "SELECT al.id, al.name, COUNT(*) c FROM scrobbles s JOIN albums al ON al.id = s.album_id "
        "WHERE s.track_id = ? GROUP BY al.id ORDER BY c DESC", (eid,))]
    return {**dict(a), "total": r["n"], "first_ts": r["f"], "last_ts": r["l"], "rank": rank, "albums": albums,
            "listened": listened(c, " WHERE s.track_id = ?", [eid]), **about(c, "track", eid)}


def api_search(q):
    s = strv(q, "q")
    if len(s) < 2:
        return {"artists": [], "albums": [], "tracks": []}
    p = like(s)
    c = conn()
    artists = [dict(x) for x in c.execute(
        "SELECT a.id, a.name, COUNT(*) c FROM scrobbles s JOIN artists a ON a.id = s.artist_id "
        "WHERE fold(a.name) LIKE ? ESCAPE '\\' GROUP BY a.id ORDER BY c DESC LIMIT 5", (p,))]
    albums = [dict(x) for x in c.execute(
        "SELECT al.id, al.name, ar.name artist, COUNT(*) c FROM scrobbles s JOIN albums al ON al.id = s.album_id "
        "JOIN artists ar ON ar.id = al.artist_id WHERE fold(al.name) LIKE ? ESCAPE '\\' GROUP BY al.id "
        "ORDER BY c DESC LIMIT 5", (p,))]
    tracks = [dict(x) for x in c.execute(
        "SELECT t.id, t.name, ar.name artist, COUNT(*) c FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
        "JOIN artists ar ON ar.id = t.artist_id WHERE fold(t.name) LIKE ? ESCAPE '\\' GROUP BY t.id "
        "ORDER BY c DESC LIMIT 5", (p,))]
    return {"artists": artists, "albums": albums, "tracks": tracks}


# ---------------------------------------------------------------- images (Deezer, cached on disk)
UA = {"User-Agent": "FoundFM/0.1 (local personal scrobbler)"}


import queue

_jobs = queue.Queue()
_queued = set()


def _caa_urls(eid):
    """Cover Art Archive URLs for an album, exact by MusicBrainz id: the release itself, then its release group."""
    c = conn()
    r = c.execute("SELECT mbid FROM albums WHERE id = ?", (eid,)).fetchone()
    c.close()
    mbids, groups = [], []
    used, data = mb._blob("album", eid)
    if used:   # the release MusicBrainz data is about (it may have replaced a shorter edition Last.fm tagged)
        mbids.append(used)
    if r and r["mbid"] and r["mbid"] not in mbids:
        mbids.append(r["mbid"])
    rg = ((data or {}).get("release-group") or {}).get("id")
    if rg:
        groups.append(rg)
    return ([f"https://coverartarchive.org/release/{m}/front-500" for m in mbids] +
            [f"https://coverartarchive.org/release-group/{g}/front-500" for g in groups])


def _download(url):
    """-> image bytes, or None when the archive has no cover (404)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
            body = r.read()
            return body if len(body) > 1000 and r.headers.get_content_type().startswith("image/") else None
    except urllib.error.HTTPError as e:
        if e.code in (404, 400):
            return None
        raise


# Deezer answers for an artist it has no picture of with a grey silhouette instead of an error
PLACEHOLDERS = {"786c9a9535eee5d3571cc8170e220d13", "c9d19c4bba2c1605876c762729974916",
                "df20544b62abb92f4ee81c87b18868a9"}


def is_placeholder(body):
    return hashlib.md5(body).hexdigest() in PLACEHOLDERS


def purge_placeholders():
    """Cached placeholder silhouettes (fetched before they were recognised) move to data/img/.placeholders/ and count as
    'no picture', so the coloured initials show and a track falls back to its album. -> how many moved."""
    moved = 0
    for p in IMG_DIR.glob("*.jpg"):
        if p.stat().st_size > 20000 or not is_placeholder(p.read_bytes()):
            continue
        (IMG_DIR / ".placeholders").mkdir(exist_ok=True)
        p.replace(IMG_DIR / ".placeholders" / p.name)
        p.with_suffix(".miss").write_bytes(MISS_TAG.encode())
        moved += 1
    return moved


def _fetch_image(kind, eid, force=False):
    """Worker: albums try Cover Art Archive (exact MusicBrainz ids) first, then Deezer. Caches the image,
    or a .miss marker that records which sources were tried (so a later MBID can trigger a retry).
    force ("Refresh data"): a found image replaces the cached one; finding nothing keeps the old one."""
    path, miss = IMG_DIR / f"{kind}-{eid}.jpg", IMG_DIR / f"{kind}-{eid}.miss"
    tried = [MISS_TAG]
    if kind == "deezer":   # the cover of a found track that is not in the library: a Deezer album id
        body = _download(f"{playlists.DEEZER}/album/{eid}/image?size=big")
        (path if body else miss).write_bytes(body or MISS_TAG.encode())
        return
    if kind == "album":
        urls = _caa_urls(eid)
        tried.append(f"caa:{len(urls)}")   # a later MusicBrainz id means more urls than this, which earns a retry
        for u in urls:
            body = _download(u)
            time.sleep(0.3)
            if body:
                path.write_bytes(body)
                miss.unlink(missing_ok=True)
                return
    c = conn()
    if kind == "artist":
        a = c.execute("SELECT name FROM artists WHERE id = ?", (eid,)).fetchone()
    else:
        a = c.execute("SELECT al.name, ar.name artist, ar.id artist_id FROM albums al JOIN artists ar ON ar.id = al.artist_id "
                      "WHERE al.id = ?", (eid,)).fetchone()
    c.close()
    url, pin = None, deezer.pinned(kind, eid)
    if a and kind == "artist":
        it = deezer.artist_page(a["name"], deezer.pages(eid)) or {}
        if it.get("id") and not it.get("picture_big"):   # artists found through a track search carry no picture
            it = deezer._get(f"/artist/{int(it['id'])}") or {}
        if "/images/artist//" not in (it.get("picture_big") or "/images/artist//"):
            url = it["picture_big"]
    elif a:
        it = deezer._get(f"/album/{pin}") if pin else deezer.find_album(a["name"], a["artist"], deezer.pages(a["artist_id"]))
        url = (it or {}).get("cover_big")
    body = None
    if url:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read()
    if body and not is_placeholder(body):
        path.write_bytes(body)
        miss.unlink(missing_ok=True)
    elif pin or not path.exists():   # nothing found, or only the service's grey "no picture" silhouette
        if path.exists():   # it was of the page matched before this one was chosen
            (IMG_DIR / ".replaced").mkdir(exist_ok=True)
            path.replace(IMG_DIR / ".replaced" / path.name)
        miss.write_bytes(",".join(tried).encode())


def _worker():
    while True:
        kind, eid, force = _jobs.get()
        try:
            _fetch_image(kind, eid, force)
        except Exception:
            pass  # network hiccup: not cached, next request enqueues again
        finally:
            _queued.discard((kind, eid))
            time.sleep(0.15)  # stay polite to the Deezer API


def refresh_image(kind, eid):
    """Fetch the image again (after a MusicBrainz refresh, which may bring a Cover Art Archive id)."""
    if kind in ("artist", "album"):
        _queued.add((kind, eid))
        _jobs.put((kind, eid, True))


mb.AFTER_REFRESH.append(refresh_image)


def _when(ts):
    return time.strftime("%d %b %Y", time.localtime(ts)) if ts else None


def sources(kind, eid):
    """Which data FoundFM has for one artist / album / track, per source, plus refresh-queue state."""
    out = []
    mb_on = bool(mb.STATE.get("enabled_worker"))
    e = mb.entry(kind, eid)
    out.append({"key": "mb", "label": "MusicBrainz", "status": e["status"] if mb_on or e["status"] != "missing" else "off",
                "when": _when(e.get("checked_at")), "detail": e.get("mbid"), "queued": mb.queued(kind, eid)})
    if kind in ("artist", "album"):
        st = _img_status(kind, eid)
        out.append({"key": "img", "label": "Cover" if kind == "album" else "Image", "status": st,
                    "detail": "set by you" if st == "custom" else None,
                    "queued": 1 if (kind, eid) in _queued else None})
        # the About chain, in order: each fills what the ones before it leave empty. `shown` marks those with data on the page
        d, z = discogs.entry(kind, eid), deezer.entry(kind, eid)
        dg_status = "off" if discogs.off() else d["status"]
        dz_shown = bool(deezer.info(kind, eid))
        tip = deezer.hint(eid) if kind == "artist" and not deezer.off() else None
        out[0].update(chain=True, shown=e["status"] == "ok")
        out.append({"key": "discogs", "label": "Discogs", "status": dg_status, "chain": True,
                    "shown": dg_status == "ok", "when": _when(d.get("checked_at")), "queued": discogs.queued(kind, eid),
                    "detail": "linked by you" if d.get("pinned") else d.get("url")})
        out.append({"key": "deezer", "label": "Deezer", "chain": True, "shown": dz_shown,
                    "status": "off" if deezer.off() and not dz_shown else z["status"],
                    "when": _when(z.get("checked_at")), "queued": deezer.queued(kind, eid), "better": tip and tip["track"],
                    "detail": "linked by you" if z["pinned"] else z.get("url")})
        out.append(out.pop(1))   # the image after the chain
    else:
        # the cover a track shows is the one of its top album (the artist's image when that has none): it is part of
        # what the page waits for, so the page reloads with the cover once it arrives
        k, i = _track_chain(eid)[0]
        q = mb.queued(k, i) if k == "album" and mb.STATE.get("enabled_worker") else None
        out.append({"key": "img", "label": "Cover", "status": _img_status(k, i),
                    "detail": "the album's cover" if k == "album" else "the artist's image",
                    "queued": q if q is not None else 1 if (k, i) in _queued else None})
        z, dz_shown, x = deezer.entry(kind, eid), bool(deezer.info(kind, eid)), ext.entry(eid)["itunes"]
        out[0].update(chain=True, shown=e["status"] == "ok")
        out[1:1] = [{"key": "deezer", "label": "Deezer", "chain": True, "shown": dz_shown,
                     "status": "off" if deezer.off() and not dz_shown else z["status"],
                     "when": _when(z.get("checked_at")), "queued": deezer.queued(kind, eid),
                     "detail": "linked by you" if z["pinned"] else z.get("url")},
                    {"key": "itunes", "label": "iTunes", "chain": True, "shown": x["status"] == "ok",
                     "status": x["status"] if not ext.off() or x["status"] != "missing" else "off",
                     "when": _when(x.get("checked_at")), "detail": x.get("album"), "queued": ext.queued(eid)}]
    return {"sources": out, "busy": any(s["queued"] is not None for s in out)}


def _kind(k):
    if k not in ("artist", "album", "track"):
        raise admin.Bad("kind must be artist, album or track")
    return k


PAGE_SITES = {"discogs": discogs, "deezer": deezer}   # their pages can be chosen by hand


def _site_kind(site, k):
    if k not in site.KINDS:
        raise admin.Bad(f"kind must be {' or '.join(site.KINDS)}")
    return k


def refresh(kind, eid, bulk=False):
    """'Refresh data': everything for this entity goes to the front of its source's queue (rate limits stay).
    bulk: MusicBrainz only, queued behind the manual refreshes (for scripts re-checking many entities)."""
    if bulk:
        if not mb.STATE.get("enabled_worker"):
            raise admin.Bad("MusicBrainz lookups are off")
        return {"queued": mb.request(kind, eid, bulk=True)}
    mb_on = bool(mb.STATE.get("enabled_worker"))
    if mb_on:
        mb.request(kind, eid)       # the image follows once MusicBrainz is stored (AFTER_REFRESH)
    else:
        refresh_image(kind, eid)
    if kind == "track" and not ext.off():
        ext.request(eid)
    if mb_on and mb.entry(kind, eid)["status"] == "ok":
        _deferred.add((kind, eid))      # the others follow its new answer, which may link their pages (_after_mb)
    else:
        _ask_fallbacks(kind, eid)       # MusicBrainz has nothing yet: all are asked at once
    return sources(kind, eid)


_deferred = set()


def _ask_fallbacks(kind, eid):
    if kind in discogs.KINDS and not discogs.off():
        discogs.request(kind, eid)
    deezer.request(kind, eid)


def _fill_relinked(targets, answers):
    """Data for the entries Replace from MusicBrainz produced. The answer the user has just confirmed is stored as it is;
    MusicBrainz is asked only about the entries that came along (a track's new artist and album)."""
    for t in targets:
        kind, eid, answer = t["kind"], t["id"], answers.get((t["kind"], t["mbid"]))
        e = mb.entry(kind, eid)
        if answer:
            mb.adopt(kind, eid, answer)
            refresh_image(kind, eid)
            if kind == "track" and not ext.off():
                ext.request(eid)
            _ask_fallbacks(kind, eid)
        elif e["status"] != "ok" or e["mbid"] != t["mbid"]:
            refresh(kind, eid)


def _after_mb(kind, eid):
    """A refreshed MusicBrainz answer is stored: the other sources are asked next. Runs before the entry leaves the
    MusicBrainz queue, so the page never sees a moment with nothing queued."""
    if (kind, eid) in _deferred:
        _deferred.discard((kind, eid))
        _ask_fallbacks(kind, eid)


mb.AFTER_REFRESH.append(_after_mb)


def _img_status(kind, eid):
    """custom | ok | none (looked for, not found) | missing (not looked for yet): files only, never starts a fetch."""
    if kind in ("artist", "album") and admin.custom_path(kind, eid):
        return "custom"
    if (IMG_DIR / f"{kind}-{eid}.jpg").exists():
        return "ok"
    return "none" if (IMG_DIR / f"{kind}-{eid}.miss").exists() else "missing"


MISS_TAG = "dz2"   # the Deezer matcher a miss was found with; markers of an older matcher are tried once more


def _miss_is_final(kind, eid, miss):
    """A miss stands unless it was written by an older Deezer matcher, or Cover Art Archive has more ids to try now
    than when the marker was written (the album got a MusicBrainz id since). No count recorded counts as 0 ids."""
    body = miss.read_bytes()
    if MISS_TAG.encode() not in body.split(b","):
        return False
    if kind != "album":
        return True
    m = re.search(rb"caa:(\d+)", body)
    return len(_caa_urls(eid)) <= (int(m[1]) if m else 0)


def _state(kind, eid):
    custom = admin.custom_path(kind, eid) if kind in ("artist", "album") else None
    if custom:
        return "ok", custom
    path, miss = IMG_DIR / f"{kind}-{eid}.jpg", IMG_DIR / f"{kind}-{eid}.miss"
    if path.exists():
        return "ok", path
    if miss.exists():
        if _miss_is_final(kind, eid, miss):
            return "miss", None
    if (kind, eid) not in _queued:
        _queued.add((kind, eid))
        _jobs.put((kind, eid, False))
    return "pending", None


def _track_chain(eid):
    """The images a track can show, best first: its top album's, then its artist's."""
    c = conn()
    r = c.execute("SELECT album_id FROM scrobbles WHERE track_id = ? AND album_id IS NOT NULL "
                  "GROUP BY album_id ORDER BY COUNT(*) DESC LIMIT 1", (eid,)).fetchone()
    t = c.execute("SELECT artist_id FROM tracks WHERE id = ?", (eid,)).fetchone()
    c.close()
    return ([("album", r[0])] if r else []) + ([("artist", t[0])] if t else [])


def image_for(kind, eid):
    """-> (state, path, final). state: ok | pending | miss. Tracks borrow their top album, then the artist; `final`
    is False for a borrowed fallback (or no image at all), which the client must look up again later, because the
    better image may turn up after this answer."""
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    chain = _track_chain(eid) if kind == "track" else [(kind, eid)]
    for n, (k, i) in enumerate(chain):
        st, p = _state(k, i)
        if st != "miss":
            return st, p, n == 0
    return "miss", None, kind != "track"


# ---------------------------------------------------------------- HTTP
ROUTES = {
    "/api/summary": api_summary, "/api/period": api_period, "/api/top": api_top,
    "/api/scrobbles": api_scrobbles, "/api/timeline": api_timeline, "/api/heatmap": api_heatmap,
    "/api/dist": api_dist, "/api/years": api_years, "/api/search": api_search, "/api/mb": api_mb, "/api/lookups": api_lookups, "/api/genres": api_genres,
}


class Handler(BaseHTTPRequestHandler):
    server_version = "FoundFM/0.1"

    def log_message(self, fmt, *args):
        if "--verbose" in sys.argv:
            super().log_message(fmt, *args)

    def send_json(self, obj, status=200, final=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if final is not None:
            self.send_header("X-Img-Final", "1" if final else "0")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path, cache="no-cache", etag=False, final=None):
        tag = None
        if etag:
            stt = path.stat()
            tag = f'"{path.name}-{stt.st_mtime_ns}-{stt.st_size}-{int(bool(final))}"'
            if self.headers.get("If-None-Match") == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", cache)
                self.end_headers()
                return
        data = path.read_bytes()
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        if tag:
            self.send_header("ETag", tag)
        if final is not None:
            self.send_header("X-Img-Final", "1" if final else "0")
        self.end_headers()
        self.wfile.write(data)

    # ---- admin (edit mode): reads are host-checked, writes also need the local token
    def _host_ok(self):
        if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            self.send_json({"error": "forbidden host"}, 403)
            return False
        return True

    def admin_get(self, p, q):
        if not self._host_ok():
            return
        flat = {k: v[0] for k, v in q.items()}
        c = conn()
        try:
            if p == "/api/admin/token":
                res = {"token": edits.token()}
            elif p == "/api/admin/no-album":
                res = {**admin.no_album(c, flat), "ext": ext.status()}
            elif p == "/api/admin/cleanup-counts":
                res = admin.cleanup_counts(c)
            elif p == "/api/admin/compilations":
                res = admin.compilations(c, flat)
            elif m := re.fullmatch(r"/api/admin/(discogs|deezer)-candidate(s?)", p):
                site = PAGE_SITES[m[1]]
                try:
                    res = (site.candidates(_site_kind(site, flat.get("kind")), int(flat["id"]), flat.get("q")) if m[2]
                           else site.candidate(int(flat["id"]), int(flat["page"])))
                except (ValueError, OSError, RuntimeError, discogs.Refused) as e:
                    raise admin.Bad(str(e))
            elif p == "/api/admin/singles":
                res = admin.singles(c, flat)
            elif p == "/api/admin/sources":
                res = sources(_kind(flat.get("kind")), int(flat["id"]))
            elif p == "/api/admin/duplicates":
                res = admin.duplicates(c, flat.get("kind", "artist"))
            elif p == "/api/admin/mb-missing":
                res = {**admin.mb_missing(c, flat), "discogs": discogs.status(), "deezer": deezer.status()}
            elif p == "/api/admin/mb-lookup":
                res = admin.relink_preview(c, _kind(flat.get("kind")), int(flat["id"]), flat.get("key"))
            elif p == "/api/admin/track-totals":
                res = admin.track_totals(c, flat)
            elif p == "/api/admin/pick":
                res = admin.pick(c, flat)
            elif p == "/api/admin/history":
                res = admin.history()
            elif p == "/api/admin/spotify":
                res = spotify.status()
            elif p == "/api/admin/playlists":
                res = playlists.overview()
            elif p == "/api/admin/playlists/preview":
                res = {"preview": playlists.preview(flat.get("name", "")), "job": playlists.job()}
            elif p == "/api/admin/spotify/callback":  # the browser comes back from Spotify's login page
                spotify.callback(flat)  # records its own error; the Settings page shows it
                self.send_response(302)
                self.send_header("Location", "/#/settings")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            else:
                res = ({"error": "not found"}, 404)
        except (admin.Bad, playlists.Bad) as e:
            res = ({"error": str(e)}, 400)
        finally:
            c.close()
        return self.send_json(*res) if isinstance(res, tuple) else self.send_json(res)

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            if not u.path.startswith("/api/admin/") or not self._host_ok():
                return self.send_json({"error": "not found"}, 404) if not u.path.startswith("/api/admin/") else None
            if self.headers.get("X-Admin-Token") != edits.token():
                return self.send_json({"error": "missing or wrong admin token"}, 403)
            n = int(self.headers.get("Content-Length") or 0)
            if n > (spotify.MAX_IMPORT if u.path == "/api/admin/spotify/import" else admin.MAX_IMAGE + 4096):
                return self.send_json({"error": "request too large"}, 413)
            raw = self.rfile.read(n)
            ctype = (self.headers.get("Content-Type") or "").split(";")[0]
            body = json.loads(raw or b"{}") if ctype == "application/json" or not ctype.startswith("image/") else None
            p = u.path
            if p == "/api/admin/ops":
                c = conn()
                try:
                    ops = admin.to_ops(c, body.get("ops", []))
                    answers = admin.relink_answers(body.get("ops", []))
                finally:
                    c.close()
                ids = edits.add(ops)
                stats = edits.rebuild()
                status = {i: stats["op_status"].get(i) for i in ids}
                c = conn()
                try:
                    targets = admin.relink_targets(c, ops)
                finally:
                    c.close()
                _fill_relinked(targets, answers)
                for r in body.get("ops", []):   # a fixed name may be one MusicBrainz knows
                    if r.get("type") == "rename" and mb.entry(r["kind"], int(r["id"]))["status"] != "ok":
                        refresh(r["kind"], int(r["id"]))
                return self.send_json({"ok": True, "ids": ids, "status": status, "seconds": stats["seconds"],
                                       "go": targets[0] if targets else None})
            if p == "/api/admin/mb-lookup":
                return self.send_json({"key": admin.mb_lookup(_kind(body.get("kind")), body.get("url"))})
            if m := re.fullmatch(r"/api/admin/(discogs|deezer)-link", p):
                site, eid = PAGE_SITES[m[1]], int(body["id"])
                kind = _site_kind(site, body.get("kind"))
                try:
                    site.link(kind, eid, body.get("url"))
                except ValueError as e:
                    raise admin.Bad(str(e))
                if site is deezer:
                    refresh_image(kind, eid)   # the picture comes from the same page
                return self.send_json(sources(kind, eid))
            if p == "/api/admin/undo":
                ids = [int(i) for i in body.get("ids") or [body["id"]]]
                if not edits.set_undone(ids, bool(body.get("undone", True))):
                    return self.send_json({"error": "operation not found"}, 404)
                stats, ops = edits.rebuild(), edits.get(ids)
                c = conn()
                try:
                    if body.get("undone", True):
                        for kind, eid in admin.relink_leftovers(c, ops):
                            mb.drop(kind, eid)
                            refresh(kind, eid)
                    else:
                        _fill_relinked(admin.relink_targets(c, ops), {})
                finally:
                    c.close()
                return self.send_json({"ok": True, "status": stats["op_status"].get(ids[0]), "seconds": stats["seconds"]})
            if p == "/api/admin/dismiss":
                edits.dismiss(body["kind"], body["gkey"], bool(body.get("back")))
                return self.send_json({"ok": True})
            if p == "/api/admin/image":
                data = admin.download_image(body["url"]) if body is not None else raw
                admin.save_image(q.get("kind", ""), int(q["id"]), data)
                return self.send_json({"ok": True})
            if p == "/api/admin/refresh":
                return self.send_json(refresh(_kind(body.get("kind")), int(body["id"]), bool(body.get("bulk"))))
            if p == "/api/admin/image-reset":
                admin.reset_image(body["kind"], int(body["id"]))
                return self.send_json({"ok": True})
            if p == "/api/admin/spotify/connect":
                return self.send_json({"url": spotify.connect_url()})
            if p == "/api/admin/spotify/disconnect":
                spotify.disconnect()
                return self.send_json({"ok": True})
            if p == "/api/admin/spotify/poll":
                if spotify.off() or not spotify.connected():
                    raise spotify.SpotifyError("not connected to Spotify")
                n = spotify.poll_once()
                stats = edits.rebuild() if n else None
                return self.send_json({"ok": True, "added": n, "seconds": stats and stats["seconds"]})
            if p == "/api/admin/spotify/import":
                res = spotify.import_records(body)
                stats = edits.rebuild()
                return self.send_json({"ok": True, **res, "in_library": stats["spotify"], "seconds": stats["seconds"]})
            if p == "/api/admin/playlists/put":
                return self.send_json(playlists.put_builder(body.get("name"), body.get("title"), body.get("rules") or {}))
            if p == "/api/admin/playlists/delete":
                return self.send_json({"ok": playlists.delete_builder(body.get("name", ""))})
            if p == "/api/admin/playlists/build":
                return self.send_json(playlists.start_build(body.get("name", "")))
            if p == "/api/admin/playlists/save":
                return self.send_json(playlists.save(body.get("name", "")))
            return self.send_json({"error": "not found"}, 404)
        except spotify.RateLimited as e:
            self.send_json({"error": str(e)}, 429)
        except (admin.Bad, playlists.Bad, spotify.SpotifyError) as e:
            self.send_json({"error": str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        p = u.path
        try:
            if p.startswith("/api/admin/"):
                return self.admin_get(p, q)
            if p in ROUTES:
                res = ROUTES[p](q)
            elif (m := re.fullmatch(r"/api/(artist|album|track)/(\d+)", p)):
                res = {"artist": api_artist, "album": api_album, "track": api_track}[m[1]](int(m[2]))
            elif (m := re.fullmatch(r"/img/(artist|album|track|deezer)/(\d+)", p)):
                if m[1] == "deezer" and not playlists.has_cover(int(m[2])):
                    return self.send_json({"error": "not found"}, 404)
                st, img, final = image_for(m[1], int(m[2]))
                if st == "ok":
                    # a track's image is whatever its album / artist has right now: always revalidate (304, no body)
                    return self.send_file(img, "no-cache" if "custom" in img.parts or m[1] == "track" else "public, max-age=86400",
                                          etag=True, final=final)
                return self.send_json({"state": st}, 202 if st == "pending" else 404, final=final)
            elif p.startswith("/api/"):
                res = ({"error": "not found"}, 404)
            else:
                f = (STATIC / ("index.html" if p in ("/", "") else p.lstrip("/"))).resolve()
                if STATIC.resolve() in f.parents and f.is_file():
                    return self.send_file(f)
                return self.send_file(STATIC / "index.html")  # SPA fallback
            if isinstance(res, tuple):
                return self.send_json(*res)
            return self.send_json(res)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # keep the service alive, surface the error to the UI
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)


class Server(ThreadingHTTPServer):
    # a page opens many connections at once; past the default queue of 5 Windows refuses them ("Failed to fetch")
    request_queue_size = 128


def main():
    if not dbmod.DB_PATH.exists():
        if not dbmod.DEFAULT_CSV.exists():
            raise SystemExit(f"No Last.fm export found. Put recenttracks-<name>.csv in {dbmod.ROOT} (see README).")
        print("building library...", dbmod.build(ops=edits.active()), flush=True)
    dbmod.ensure_schema()
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    purge_placeholders()
    mb.init_db()
    deezer.init_db()
    edits.token()
    if os.environ.get("FOUNDFM_NO_MB"):  # a test instance must never add a second MusicBrainz caller
        pass
    elif mb.CONTACT:
        mb.start()
    else:
        print("MusicBrainz lookups are off: set `contact` in data/config.json (see README).", flush=True)
    if ext.start():
        print("Deezer / iTunes: looking up albums for tracks scrobbled without one.", flush=True)
    if discogs.start():
        print("Discogs: looking up artists and albums MusicBrainz has no match for.", flush=True)
    if deezer.start():
        print("Deezer: looking up artists and albums neither MusicBrainz nor Discogs has.", flush=True)
    if spotify.start():
        print(f"Spotify: polling every {spotify.POLL_SECONDS // 60} min while connected.", flush=True)
    threading.Thread(target=_worker, daemon=True).start()
    srv = Server((HOST, PORT), Handler)
    print(f"FoundFM on http://{HOST}:{PORT}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
