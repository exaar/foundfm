"""FoundFM admin: turns UI requests (which speak ids) into edit-log operations (which speak keys),
and builds the clean-up queues (tracks without album, possible duplicates, no MusicBrainz match)."""
import difflib
import json
import re
import sqlite3
import zlib
import shutil
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

import db as dbmod
import edits
import ext
import mb

IMG_DIR = dbmod.DATA / "img"
CUSTOM_DIR = IMG_DIR / "custom"
REPLACED_DIR = CUSTOM_DIR / ".replaced"
MAX_IMAGE = 12 * 1024 * 1024


class Bad(ValueError):
    """A request the UI should show as an error message (HTTP 400)."""


def _alnum(s):
    return re.sub(r"[^\w]+", "", (s or "").casefold())


# ---------------------------------------------------------------- id -> key
def _artist(c, i):
    r = c.execute("SELECT id, key, name FROM artists WHERE id = ?", (i,)).fetchone()
    if not r:
        raise Bad(f"artist {i} not found")
    return r


def _album(c, i):
    r = c.execute("SELECT al.id, al.key, al.name, al.artist_id, ar.key akey, ar.name artist FROM albums al "
                  "JOIN artists ar ON ar.id = al.artist_id WHERE al.id = ?", (i,)).fetchone()
    if not r:
        raise Bad(f"album {i} not found")
    return r


def _track(c, i):
    r = c.execute("SELECT t.id, t.key, t.name, t.artist_id, ar.key akey, ar.name artist FROM tracks t "
                  "JOIN artists ar ON ar.id = t.artist_id WHERE t.id = ?", (i,)).fetchone()
    if not r:
        raise Bad(f"track {i} not found")
    return r


def _clean(name):
    name = " ".join((name or "").split())
    if not name:
        raise Bad("name is empty")
    if len(name) > 300:
        raise Bad("name is too long")
    return name


def to_ops(c, requests):
    """UI requests -> [(type, payload, label)]. Raises Bad on anything invalid."""
    out = []
    for r in requests:
        t = r.get("type")
        if t == "merge":
            kind = r.get("kind")
            f, i = int(r["from"]), int(r["into"])
            if f == i:
                raise Bad("can't merge something into itself")
            if kind == "artist":
                a, b = _artist(c, f), _artist(c, i)
                out.append(("merge_artist", {"from": a["key"], "into": b["key"]},
                            f"Merge artist “{a['name']}” into “{b['name']}”"))
            elif kind == "album":
                a, b = _album(c, f), _album(c, i)
                if a["artist_id"] != b["artist_id"]:
                    raise Bad("albums must belong to the same artist (merge the artists first)")
                out.append(("merge_album", {"a": a["akey"], "from": a["key"], "into": b["key"]},
                            f"Merge album “{a['name']}” into “{b['name']}” ({a['artist']})"))
            elif kind == "track":
                a, b = _track(c, f), _track(c, i)
                if a["artist_id"] != b["artist_id"]:
                    raise Bad("tracks must belong to the same artist (merge the artists first)")
                out.append(("merge_track", {"a": a["akey"], "from": a["key"], "into": b["key"]},
                            f"Merge track “{a['name']}” into “{b['name']}” ({a['artist']})"))
            else:
                raise Bad("unknown kind")
        elif t == "rename":
            kind, i, name = r.get("kind"), int(r["id"]), _clean(r.get("name"))
            if kind == "artist":
                e = _artist(c, i)
                out.append(("rename", {"kind": "artist", "a": e["key"], "name": name}, f"Rename artist “{e['name']}” to “{name}”"))
            elif kind == "album":
                e = _album(c, i)
                out.append(("rename", {"kind": "album", "a": e["akey"], "k": e["key"], "name": name},
                            f"Rename album “{e['name']}” to “{name}” ({e['artist']})"))
            elif kind == "track":
                e = _track(c, i)
                out.append(("rename", {"kind": "track", "a": e["akey"], "k": e["key"], "name": name},
                            f"Rename track “{e['name']}” to “{name}” ({e['artist']})"))
            else:
                raise Bad("unknown kind")
        elif t == "set_album":
            out.append(_set_album_op(c, r))
        elif t == "relink":
            out.append(_relink_op(c, r))
        elif t == "hide":
            e = _track(c, int(r["track_id"]))
            ts = r.get("ts")
            payload = {"a": e["akey"], "t": e["key"], "ts": int(ts) if ts is not None else None}
            if ts is None:   # whole track: the plays it has now; one that comes later is a new play
                payload["until"] = c.execute("SELECT MAX(ts) FROM scrobbles WHERE track_id = ?", (e["id"],)).fetchone()[0]
            out.append(("hide", payload,
                        f"Delete {'a scrobble of' if ts is not None else 'all scrobbles of'} “{e['name']}” ({e['artist']})"))
        elif t == "apply_suggestions":
            op = _suggestions_op(c)
            if not op:
                raise Bad("no suggestions to apply")
            out.append(op)
        else:
            raise Bad("unknown operation")
    return out


def track_totals(c, q):
    """What deleting whole tracks would take with it: [{id, name, artist, n}] (every scrobble counts, not a period)."""
    try:
        ids = sorted({int(i) for i in (q.get("ids") or "").split(",") if i.strip()})
    except ValueError:
        raise Bad("bad track ids")
    if not ids:
        raise Bad("no tracks selected")
    if len(ids) > 5000:
        raise Bad("too many tracks at once")
    marks = ",".join("?" * len(ids))
    items = [dict(r) for r in c.execute(
        f"SELECT t.id, t.name, ar.name artist, COUNT(s.track_id) n FROM tracks t JOIN artists ar ON ar.id = t.artist_id "
        f"LEFT JOIN scrobbles s ON s.track_id = t.id WHERE t.id IN ({marks}) GROUP BY t.id "
        f"ORDER BY n DESC, t.name COLLATE NOCASE", ids)]
    return {"items": items, "scrobbles": sum(i["n"] for i in items)}


def _set_album_op(c, r):
    tracks = [_track(c, int(i)) for i in r.get("tracks", [])]
    if not tracks:
        raise Bad("no tracks selected")
    if len({t["artist_id"] for t in tracks}) > 1:
        raise Bad("select tracks of one artist at a time")
    scope = "all" if r.get("scope") == "all" else "missing"
    if r.get("album_id") is not None:
        al = _album(c, int(r["album_id"]))
        if al["artist_id"] != tracks[0]["artist_id"]:
            raise Bad("that album belongs to another artist")
        alk, name = al["key"], al["name"]
    elif r.get("album_name"):
        name = _clean(r["album_name"])
        alk = " ".join(name.split()).casefold()
    else:
        alk, name, scope = None, None, "all"
    items = [{"a": t["akey"], "t": t["key"], "al": alk, "al_name": name} for t in tracks]
    who = f"{len(tracks)} track{'s' if len(tracks) != 1 else ''} of {tracks[0]['artist']}"
    label = f"Set album “{name}” for {who}" if name else f"Remove album from {who}"
    if r.get("from_album_id") is not None:  # move only the scrobbles filed under this album (off a compilation)
        frm = _album(c, int(r["from_album_id"]))
        if frm["artist_id"] != tracks[0]["artist_id"]:
            raise Bad("that album belongs to another artist")
        if frm["key"] == alk:
            raise Bad("the track is already on that album")
        for it in items:
            it["from_al"] = frm["key"]
        label = f"Move {who} from “{frm['name']}” to “{name}”" if name else f"Remove album “{frm['name']}” from {who}"
    return "set_album", {"items": items, "scope": scope}, label


# ---------------------------------------------------------------- Replace from MusicBrainz
# The user pastes a MusicBrainz page; the entity is replaced by what that page says (name, artist, album, MBID).
_PAGES = {"artist": ("artist",), "album": ("release", "release-group"), "track": ("recording",)}
VARIOUS_ARTISTS = "89ad4ac3-39f7-470e-963a-56509c546377"


def mb_lookup(kind, text):
    """Start the lookup of a pasted MusicBrainz link (in the MusicBrainz queue, so 1 request/s holds). -> its key."""
    if not mb.STATE.get("enabled_worker"):
        raise Bad("MusicBrainz lookups are off")
    try:
        mtype, mbid = mb.parse_url(text)
    except ValueError as e:
        raise Bad(str(e))
    pages = _PAGES[kind]
    if mtype is None:
        mtype = pages[0]
    elif mtype not in pages:
        raise Bad(f"That is a MusicBrainz {mtype} page; for a {kind} paste a {' or '.join(pages)} link")
    return mb.lookup(mtype, mbid)


def _primary(credit):
    """The first credited artist of a MusicBrainz artist-credit -> {name, mbid} (guests stay in the title's world).
    The artist's own name, but the credited one when the two are in different scripts: that is what the page shows."""
    for cr in credit or []:
        a = cr.get("artist") or {}
        if a.get("id"):
            name, shown = a.get("name") or cr.get("name"), cr.get("name") or a.get("name")
            return {"name": shown if _latin(name) != _latin(shown) else name, "mbid": a["id"]}
    return None


def _latin(s):
    return bool(re.search(r"[a-z]", unicodedata.normalize("NFKD", s or ""), re.I))


def _in_library(c, a, credited, own):
    """The library's artist for a MusicBrainz one: by its id from the export, its name, the id our lookup settled on
    ("X feat. Y" entries aside; `own` = key of the present artist, preferred), then the credited name. -> row or None."""
    row = (c.execute("SELECT id, key, name FROM artists WHERE mbid = ?", (a["mbid"],)).fetchone()
           or c.execute("SELECT id, key, name FROM artists WHERE key = ?", (dbmod.norm(a["name"]),)).fetchone())
    if row:
        return row
    ids = [i for i, m in _mbids(c, "artist").items() if m == a["mbid"]]
    rows = [r for r in c.execute("SELECT a.id, a.key, a.name FROM artists a JOIN scrobbles s ON s.artist_id = a.id "
                                 f"WHERE a.id IN ({','.join('?' * len(ids))}) GROUP BY a.id ORDER BY COUNT(*) DESC", ids)
            if not mb._FEAT.search(r["name"])]
    return (next((r for r in rows if r["key"] == own), None) or (rows[0] if rows else None)
            or c.execute("SELECT id, key, name FROM artists WHERE key = ?", (dbmod.norm(credited),)).fetchone())


def _known_target(c, t, credit, own):
    """`t` with its artist replaced by the one the library already has ({name, mbid, key}), if any."""
    a = t["artist"]
    if not a or a["mbid"] == VARIOUS_ARTISTS:
        return t
    credited = next((cr.get("name") for cr in credit or [] if (cr.get("artist") or {}).get("id") == a["mbid"]), None)
    hit = _in_library(c, a, credited or a["name"], own)
    return {**t, "artist": {"name": hit["name"], "mbid": a["mbid"], "key": hit["key"]}} if hit else t


def _credit_text(credit):
    return "".join((cr.get("name") or "") + (cr.get("joinphrase") or "") for cr in credit or [])


def _release_options(rec):
    """The releases of a recording as album choices: ordinary albums, then EPs, then singles, then the rest; earliest first."""
    opts = []
    for r in rec.get("releases") or []:
        rg = r.get("release-group") or {}
        typ = " + ".join(t for t in [rg.get("primary-type"), *(rg.get("secondary-types") or [])] if t)
        opts.append({"mbid": r["id"], "name": r.get("title") or "", "date": r.get("date") or "", "type": typ,
                     "studio": bool(mb._studio(r)), "official": r.get("status") == "Official"})
    kind_rank = {"Album": 0, "EP": 1, "Single": 2}   # the album a track belongs to beats the single that preceded it
    opts.sort(key=lambda o: (not o["studio"], kind_rank.get(o["type"], 3), not o["official"], o["date"] or "9999", o["name"]))
    seen, out = set(), []
    for o in opts:
        k = (mb.album_key(o["name"]), o["type"])
        if k not in seen:
            seen.add(k)
            out.append(o)
    return out[:20]


def _target(kind, mtype, d):
    """MusicBrainz answer -> what the entity becomes: {name, mbid, artist: {name, mbid} | None, credit}."""
    if kind == "artist":
        return {"name": d.get("name") or "", "mbid": d["id"], "artist": None, "credit": d.get("disambiguation") or ""}
    credit = d.get("artist-credit")
    if kind == "album" and mtype == "release-group":
        mbid = mb.first_release(d)
        if not mbid:
            raise Bad("That release group has no releases")
    else:
        mbid = d["id"]
    return {"name": d.get("title") or "", "mbid": mbid, "artist": _primary(credit), "credit": _credit_text(credit)}


def _answer(key, ready=True):
    st = mb.adhoc(key or "")
    if st is None:
        raise Bad("That MusicBrainz answer expired, paste the link again")
    if ready and st["status"] != "ok":
        raise Bad("MusicBrainz has not answered for that link yet")
    return st


def relink_preview(c, kind, eid, key):
    """The state of a lookup started by mb_lookup and, once it is in, what the replacement would do."""
    st = _answer(key, ready=False)
    if st["status"] != "ok":
        return {"status": st["status"], "error": st.get("error")}
    t = _target(kind, key.split(":")[0], st["data"])
    if not t["name"]:
        raise Bad("MusicBrainz sent no name for that page")
    out = {"status": "ok", "to": t}
    if kind == "artist":
        e = _artist(c, eid)
        out["from"] = {"name": e["name"]}
        hit = c.execute("SELECT id, name FROM artists WHERE (mbid = ? OR key = ?) AND id != ?",
                        (t["mbid"], dbmod.norm(t["name"]), eid)).fetchone()
        out["merges_into"] = hit["name"] if hit else None
    elif kind == "album":
        e = _album(c, eid)
        out["from"] = {"name": e["name"], "artist": e["artist"]}
        out["to"] = t = _known_target(c, t, st["data"].get("artist-credit"), e["akey"])
        a = t["artist"]
        out["other_artist"] = bool(a and a["mbid"] != VARIOUS_ARTISTS and a.get("key") != e["akey"])
    else:
        e = _track(c, eid)
        out["from"] = {"name": e["name"], "artist": e["artist"]}
        out["albums"] = _release_options(st["data"])
        out["to"] = t = _known_target(c, t, st["data"].get("artist-credit"), e["akey"])
        out["artist_in_library"] = t["artist"]["name"] if (t["artist"] or {}).get("key") else None
    return out


def _relink_op(c, r):
    kind = r.get("kind")
    if kind not in _PAGES:
        raise Bad("unknown kind")
    eid, key = int(r["id"]), r.get("key")
    t = _target(kind, (key or ":").split(":")[0], _answer(key)["data"])
    if not t["name"]:
        raise Bad("MusicBrainz sent no name for that page")
    if kind == "artist":
        e = _artist(c, eid)
        return ("relink_artist", {"a": e["key"], "to": {"name": t["name"], "mbid": t["mbid"]}},
                f"Replace artist “{e['name']}” with “{t['name']}” (MusicBrainz)")
    if kind == "album":
        e = _album(c, eid)
        t = _known_target(c, t, _answer(key)["data"].get("artist-credit"), e["akey"])
        move = bool(r.get("move_artist")) and t["artist"]
        return ("relink_album", {"a": e["akey"], "k": e["key"], "to": {"name": t["name"], "mbid": t["mbid"]},
                                 "artist": t["artist"] if move else None},
                f"Replace album “{e['name']}” ({e['artist']}) with “{t['name']}” (MusicBrainz)")
    e = _track(c, eid)
    if not t["artist"]:
        raise Bad("MusicBrainz sent no artist for that recording")
    t = _known_target(c, t, _answer(key)["data"].get("artist-credit"), e["akey"])
    album = None
    if r.get("album_mbid"):
        album = next((o for o in _release_options(_answer(key)["data"]) if o["mbid"] == r["album_mbid"]), None)
        if not album:
            raise Bad("that album is not one of the recording's releases")
    return ("relink_track", {"a": e["akey"], "t": e["key"],
                             "to": {"artist": t["artist"], "track": {"name": t["name"], "mbid": t["mbid"]},
                                    "album": {"name": album["name"], "mbid": album["mbid"]} if album else None}},
            f"Replace track “{e['name']}” ({e['artist']}) with “{t['name']}” by {t['artist']['name']} (MusicBrainz)")


def relink_answers(requests):
    """The MusicBrainz answers the relink requests were made from, {(kind, mbid): data}: nothing to look up twice."""
    out = {}
    for r in requests:
        if r.get("type") == "relink":
            st = _answer(r.get("key"))
            d = st.get("release") if r["key"].startswith("release-group:") else st["data"]
            if d:
                out[(r["kind"], d["id"])] = d
    return out


def _relinked(ops):
    """[(kind, table, mbid)] the relink ops point at, the replaced entity first."""
    out = []
    for typ, p, _ in ops:
        if typ == "relink_track":
            out += [("track", "tracks", p["to"]["track"]["mbid"]), ("artist", "artists", p["to"]["artist"]["mbid"])]
            if p["to"].get("album"):
                out.append(("album", "albums", p["to"]["album"]["mbid"]))
        elif typ == "relink_album":
            out.append(("album", "albums", p["to"]["mbid"]))
        elif typ == "relink_artist":
            out.append(("artist", "artists", p["to"]["mbid"]))
    return out


def relink_targets(c, ops):
    """After the rebuild: the library entities the relink ops produced, [{kind, id, mbid}] (the replaced one first)."""
    out = []
    for kind, table, mbid in _relinked(ops):
        r = c.execute(f"SELECT id FROM {table} WHERE mbid = ?", (mbid,)).fetchone()
        if r:
            out.append({"kind": kind, "id": r[0], "mbid": mbid})
    return out


def relink_leftovers(c, ops):
    """After relink ops were undone: entities that still hold the data of the page they pointed at, [(kind, id)]."""
    return [(kind, r[0]) for kind, table, mbid in _relinked(ops) for r in c.execute(
        f"SELECT e.id FROM {table} e JOIN mb.mb_raw r ON r.kind = ? AND r.local_id = e.id "
        "WHERE r.mbid = ? AND e.mbid IS NOT ?", (kind, mbid, mbid)).fetchall()]


# ---------------------------------------------------------------- queues: tracks without album
_NO_NAME = re.compile(r"^\W*(?:other|unknown(?: album)?|неизвест\w*\W*(?:альбом)?)[\W\d]*$", re.I)


def _placeholder_albums(c):
    """Ids of albums named by a player that knew no album ("Other", "Unknown Album"): never suggested, unless
    MusicBrainz has an album of that name for the artist."""
    return {i for i, name, st in c.execute("SELECT al.id, al.name, r.status FROM albums al LEFT JOIN mb.mb_raw r "
                                           "ON r.kind = 'album' AND r.local_id = al.id") if st != "ok" and _NO_NAME.match(name)}


def _best_known_albums(c):
    """track_id -> (album_id, scrobbles) from the track's own scrobbles that do have an album."""
    best, skip = {}, _placeholder_albums(c)
    for tid, al, n in c.execute("SELECT track_id, album_id, COUNT(*) FROM scrobbles WHERE album_id IS NOT NULL "
                                "GROUP BY track_id, album_id"):
        if al in skip:
            continue
        if tid not in best or n > best[tid][1]:
            best[tid] = (al, n)
    return best


_mb_idx_cache = {}   # artist_id -> (expires, {normalised title: album_id})


def _mb_album_index(c, artist_id, album_ids):
    """normalised track title -> album_id, from MusicBrainz tracklists of this artist's albums (cached 2 min)."""
    hit = _mb_idx_cache.get(artist_id)
    if hit and hit[0] > time.time():
        return hit[1]
    idx = {}
    for al in album_ids:
        for t in (mb.info("album", al) or {}).get("tracklist", []):
            idx.setdefault(_alnum(t.get("title")), al)
    _mb_idx_cache[artist_id] = (time.time() + 120, idx)
    return idx


def _albums_with_mb(c):
    """artist_id -> [album ids that already have MusicBrainz data]."""
    out = defaultdict(list)
    for al, ar in c.execute("SELECT al.id, al.artist_id FROM albums al JOIN mb.mb_raw r "
                            "ON r.kind = 'album' AND r.local_id = al.id AND r.status = 'ok'"):
        out[ar].append(al)
    return out


def _suggestion_rows(c, where="", args=()):
    rows = c.execute(
        "SELECT t.id tid, t.name tname, ar.id aid, ar.name artist, SUM(s.album_id IS NULL) n_without, "
        "SUM(s.album_id IS NOT NULL) n_with FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
        f"JOIN artists ar ON ar.id = s.artist_id{where} GROUP BY t.id HAVING n_without > 0 "
        "ORDER BY n_without DESC, ar.name COLLATE NOCASE, t.name COLLATE NOCASE", args).fetchall()
    best = _best_known_albums(c)
    names = {i: n for i, n in c.execute("SELECT id, name FROM albums")}
    by_artist = _artist_albums(c)
    with_mb, out = _albums_with_mb(c), []
    hits = ext.albums_for([r["tid"] for r in rows if r["tid"] not in best])
    for r in rows:
        sug = None
        if r["tid"] in best:
            al, n = best[r["tid"]]
            sug = {"album_id": al, "album": names.get(al), "source": "other scrobbles of this track", "n": n,
                   "strong": True}
        else:
            # votes: MusicBrainz tracklist of one of the artist's albums, Deezer, iTunes (same album = same key)
            votes = {}
            al = _mb_album_index(c, r["aid"], with_mb[r["aid"]]).get(_alnum(r["tname"])) if r["aid"] in with_mb else None
            if al:
                votes.setdefault(mb.album_key(names.get(al)), []).append(("MusicBrainz tracklist", names.get(al), al))
            for source, title in sorted(hits.get(r["tid"], {}).items()):
                k = mb.album_key(title)
                if k:
                    votes.setdefault(k, []).append(({"deezer": "Deezer", "itunes": "iTunes"}[source], title, None))
            if votes:
                k, vs = max(votes.items(), key=lambda kv: (len(kv[1]), any(v[2] for v in kv[1])))
                al = next((v[2] for v in vs if v[2]), None) or by_artist.get((r["aid"], k))
                name = names.get(al) if al else vs[0][1]
                sources = [v[0] for v in vs]
                # strong = two sources agree, or MusicBrainz alone (as before); a lone Deezer / iTunes hit is shown
                # but left out of "Accept all sure ones"
                sug = {"album_id": al, "album": name, "source": " + ".join(sources), "n": None,
                       "strong": len(vs) >= 2 or sources == ["MusicBrainz tracklist"]}
        out.append({"track_id": r["tid"], "track": r["tname"], "artist_id": r["aid"], "artist": r["artist"],
                    "n_without": r["n_without"], "n_with": r["n_with"], "suggestion": sug})
    return out


def _artist_albums(c):
    """(artist id, album_key) -> album id, to file a suggestion under an album the library already has."""
    out = {}
    for i, name, ar, n in c.execute("SELECT al.id, al.name, al.artist_id, COUNT(s.id) FROM albums al "
                                    "LEFT JOIN scrobbles s ON s.album_id = al.id GROUP BY al.id ORDER BY 4 DESC"):
        out.setdefault((ar, mb.album_key(name)), i)
    return out


_rows_cache = {}
ROWS_SECONDS = 60   # searching and paging a queue must not compute it again; new lookups show up after this long


def _queue(name, compute):
    stamp = (dbmod.DB_PATH, dbmod.DB_PATH.stat().st_mtime)
    hit = _rows_cache.get(name)
    if hit and hit[0] == stamp and time.monotonic() - hit[1] < ROWS_SECONDS:
        return hit[2]
    rows = compute()
    _rows_cache[name] = (stamp, time.monotonic(), rows)
    return rows


def _by_suggestion(rows, q):
    only = "yes" if q.get("only_suggested") == "1" else q.get("sug")
    return [r for r in rows if bool(r["suggestion"]) == (only == "yes")] if only in ("yes", "no") else rows


def no_album(c, q):
    rows = everything = _queue("no-album", lambda: _suggestion_rows(c))
    if q.get("artist_id"):
        rows = [r for r in rows if r["artist_id"] == int(q["artist_id"])]
    search = dbmod.fold((q.get("q") or "").strip())
    if search:
        rows = [r for r in rows if search in dbmod.fold(r["track"]) or search in dbmod.fold(r["artist"])]
    rows = _by_suggestion(rows, q)
    off, lim = int(q.get("offset") or 0), min(int(q.get("limit") or 50), 200)
    same = Counter(r["artist_id"] for r in everything)   # tracks without an album, per artist
    return {"total": len(rows), "with_suggestion": sum(1 for r in rows if r["suggestion"] and r["suggestion"]["strong"]),
            "scrobbles": sum(r["n_without"] for r in rows),
            "items": [dict(r, n_artist=same[r["artist_id"]]) for r in rows[off:off + lim]]}


def cleanup_counts(c):
    """How much is left in every queue."""
    return {"noalbum": no_album(c, {"limit": 1})["total"], "comp": compilations(c, {"limit": 1})["total"],
            "singles": singles(c, {"limit": 1})["total"],
            "dups": {k: len(duplicates(c, k)["groups"]) for k in ("artist", "album", "track")},
            "mb": {k: mb_missing(c, {"kind": k, "limit": 1})["total"] for k in ("artist", "album", "track")}}


def _suggestions_op(c):
    items, names = [], defaultdict(int)
    for r in _suggestion_rows(c):
        s = r["suggestion"]
        if not s or not s["strong"]:
            continue
        t = _track(c, r["track_id"])
        if s["album_id"]:
            al = _album(c, s["album_id"])
            if t["artist_id"] != al["artist_id"]:
                continue
            items.append({"a": t["akey"], "t": t["key"], "al": al["key"], "al_name": al["name"]})
        else:  # a new album named by two agreeing sources
            name = _clean(s["album"])
            items.append({"a": t["akey"], "t": t["key"], "al": " ".join(name.split()).casefold(), "al_name": name})
        names[t["artist_id"]] += 1
    if not items:
        return None
    return ("set_album", {"items": items, "scope": "missing"},
            f"Fill missing albums from suggestions: {len(items)} tracks of {len(names)} artists")


# ---------------------------------------------------------------- queues: tracks on a compilation
_comp_cache = {}


def _compilations():
    """album id -> MusicBrainz says its release group is a compilation (cached until mb.db changes)."""
    stamp = mb.MB_DB.stat().st_mtime if mb.MB_DB.exists() else 0
    if _comp_cache.get("stamp") == stamp:
        return _comp_cache["ids"]
    ids = set()
    if stamp:
        m = sqlite3.connect(f"file:{mb.MB_DB.as_posix()}?mode=ro", uri=True)
        for lid, blob in m.execute("SELECT local_id, data FROM mb_raw WHERE kind = 'album' AND status = 'ok'"):
            rg = json.loads(zlib.decompress(blob)).get("release-group") or {}
            if "Compilation" in (rg.get("secondary-types") or []):
                ids.add(lid)
        m.close()
    _comp_cache.update(stamp=stamp, ids=ids)
    return ids


def _original_release(track_id):
    """The recording's earliest ordinary album (else EP, else single) from MusicBrainz, or None. Needs a track
    looked up with release-groups (newer lookups); older ones carry no release types."""
    _mbid, d = mb._blob("track", track_id)
    best = None
    for rel in (d or {}).get("releases") or []:
        rg = rel.get("release-group") or {}
        if rg.get("secondary-types") or rg.get("primary-type") not in ("Album", "EP", "Single"):
            continue
        rank = (("Album", "EP", "Single").index(rg["primary-type"]), rg.get("first-release-date") or rel.get("date") or "9999")
        if best is None or rank < best[0]:
            best = (rank, rg.get("title") or rel.get("title"))
    return best[1] if best else None


def _compilation_rows(c):
    comp = _compilations()
    if not comp:
        return []
    marks = ",".join("?" * len(comp))
    rows = c.execute(
        "SELECT t.id tid, t.name tname, ar.id aid, ar.name artist, al.id alid, al.name alname, COUNT(*) n "
        "FROM scrobbles s JOIN tracks t ON t.id = s.track_id JOIN artists ar ON ar.id = s.artist_id "
        f"JOIN albums al ON al.id = s.album_id WHERE s.album_id IN ({marks}) GROUP BY t.id, al.id "
        "ORDER BY n DESC, ar.name COLLATE NOCASE, t.name COLLATE NOCASE", list(comp)).fetchall()
    other, skip = {}, _placeholder_albums(c)
    for tid, al, n in c.execute(f"SELECT track_id, album_id, COUNT(*) FROM scrobbles WHERE album_id IS NOT NULL "
                                f"AND album_id NOT IN ({marks}) GROUP BY track_id, album_id", list(comp)):
        if al not in skip and (tid not in other or n > other[tid][1]):
            other[tid] = (al, n)
    names = {i: n for i, n in c.execute("SELECT id, name FROM albums")}
    by_artist = _artist_albums(c)
    items = []
    for r in rows:
        sug = None
        if r["tid"] in other:
            al, n = other[r["tid"]]
            sug = {"album_id": al, "album": names.get(al), "source": "other scrobbles of this track", "n": n}
        else:
            title = _original_release(r["tid"])
            if title and mb.album_key(title) != mb.album_key(r["alname"]):
                al = by_artist.get((r["aid"], mb.album_key(title)))
                sug = {"album_id": al, "album": names.get(al) if al else title, "source": "MusicBrainz: original release", "n": None}
        items.append({"track_id": r["tid"], "track": r["tname"], "artist_id": r["aid"], "artist": r["artist"],
                      "album_id": r["alid"], "album": r["alname"], "n": r["n"], "suggestion": sug})
    return items


def compilations(c, q):
    items = _by_suggestion(_queue("comp", lambda: _compilation_rows(c)), q)
    search = dbmod.fold((q.get("q") or "").strip())
    if search:
        items = [i for i in items if search in dbmod.fold(i["track"]) or search in dbmod.fold(i["artist"])
                 or search in dbmod.fold(i["album"])]
    off, lim = int(q.get("offset") or 0), min(int(q.get("limit") or 50), 200)
    return {"total": len(items), "albums": len({i["album_id"] for i in items}), "scrobbles": sum(i["n"] for i in items),
            "with_suggestion": sum(1 for i in items if i["suggestion"]), "items": items[off:off + lim]}


# ---------------------------------------------------------------- queues: singles that came out on an album later
_rel_cache = {}   # (kind, id) -> (checked_at, what _album_type / _track_releases took from the stored answer)


def _from_mb(m, kind, ids, take):
    """id -> take(MusicBrainz answer) for the entities that have one; an answer is unpacked once."""
    out, ids = {}, set(ids)
    for lid, at in m.execute("SELECT local_id, checked_at FROM mb_raw WHERE kind = ? AND status = 'ok'", (kind,)).fetchall():
        if lid not in ids:
            continue
        hit = _rel_cache.get((mb.MB_DB, kind, lid))
        if not hit or hit[0] != at:
            blob = m.execute("SELECT data FROM mb_raw WHERE kind = ? AND local_id = ?", (kind, lid)).fetchone()[0]
            hit = _rel_cache[(mb.MB_DB, kind, lid)] = (at, take(json.loads(zlib.decompress(blob))))
        out[lid] = hit[1]
    return out


def _album_type(d):
    return (d.get("release-group") or {}).get("primary-type")


def _track_releases(d):
    """-> [(title, date, type, year the album first came out, or None when it is no ordinary official album by the
    track's own artist)]"""
    def artists(x):
        return {(cr.get("artist") or {}).get("id") for cr in x.get("artist-credit") or []} - {None, VARIOUS_ARTISTS}
    mine, out = artists(d), []
    for r in d.get("releases") or []:
        rg = r.get("release-group") or {}
        album = rg.get("primary-type") == "Album" and mb._studio(r) and r.get("status") == "Official" and artists(r) & mine
        first = (rg.get("first-release-date") or r.get("date") or "")[:4]
        out.append((r.get("title") or "", r.get("date") or "", rg.get("primary-type"), first if album else None))
    return out


def _single_rows(c):
    """-> (tracks filed under a single, each with the albums it came out on: {album_key: (title, date, year)}; ids of the
    library's albums that are singles). No request."""
    if not mb.MB_DB.exists():
        return [], set()
    rows = c.execute(
        "SELECT t.id tid, t.name tname, ar.id aid, ar.name artist, al.id alid, al.name alname, COUNT(*) n "
        "FROM scrobbles s JOIN tracks t ON t.id = s.track_id JOIN artists ar ON ar.id = s.artist_id "
        "JOIN albums al ON al.id = s.album_id GROUP BY t.id, al.id").fetchall()
    m = sqlite3.connect(f"file:{mb.MB_DB.as_posix()}?mode=ro", uri=True)
    try:
        types = _from_mb(m, "album", {r["alid"] for r in rows}, _album_type)
        rows = [r for r in rows if types.get(r["alid"]) in (None, "Single")]
        releases = _from_mb(m, "track", {r["tid"] for r in rows}, _track_releases)
    finally:
        m.close()
    out = []
    for r in rows:
        here, rels = mb.album_key(r["alname"]), releases.get(r["tid"]) or []
        named = {typ for title, _d, typ, _a in rels if mb.album_key(title) == here}
        if named & {"Album", "EP"} or (types.get(r["alid"]) or ("Single" if "Single" in named else None)) != "Single":
            continue   # an album of that name exists: the track is in its place
        albums = {}
        for title, date, _typ, year in rels:
            k = mb.album_key(title)
            if year is not None and k and (k not in albums or (date or "9999") < (albums[k][1] or "9999")):
                albums[k] = (title, date, year)
        if albums:
            out.append({"track_id": r["tid"], "track": r["tname"], "artist_id": r["aid"], "artist": r["artist"],
                        "album_id": r["alid"], "album": r["alname"], "n": r["n"], "albums": albums})
    return out, {i for i, typ in types.items() if typ == "Single"}


def _single_groups(c):
    """[{the album, members: tracks now on singles}]: at least two of them, or one when the library has the album.
    A track is offered for one album only: the one the library has, then the one with most of them, then the earliest."""
    no, skip, by_artist = edits.dismissed("single"), _placeholder_albums(c), _artist_albums(c)
    names = {i: n for i, n in c.execute("SELECT id, name FROM albums")}
    left = {}
    rows, single_ids = _queue("singles", lambda: _single_rows(c))
    for r in rows:
        for k, (title, _date, year) in r["albums"].items():
            gkey = f"{r['artist_id']}:{k}"
            if gkey in no:
                continue
            al = by_artist.get((r["artist_id"], k))
            al = None if al in skip or al in single_ids else al
            g = left.setdefault(gkey, {"kind": "single", "gkey": gkey, "artist_id": r["artist_id"], "artist": r["artist"],
                                       "album_id": al, "album": names[al] if al else title, "year": year, "members": []})
            g["year"] = min(g["year"] or "9999", year or "9999")
            g["members"].append(r)
    out, taken = [], set()

    def rank(g):
        return g["album_id"] is None, -len({r["track_id"] for r in g["members"]}), g["year"], g["gkey"]
    while left:
        g = left.pop(min(left, key=lambda k: rank(left[k])))
        g["members"] = [r for r in g["members"] if (r["track_id"], r["album_id"]) not in taken]
        if len({r["track_id"] for r in g["members"]}) < (1 if g["album_id"] else 2):
            continue
        taken |= {(r["track_id"], r["album_id"]) for r in g["members"]}
        for other in left.values():
            other["members"] = [r for r in other["members"] if (r["track_id"], r["album_id"]) not in taken]
        g["year"] = g["year"].replace("9999", "")
        g["members"] = [{k: r[k] for k in ("track_id", "track", "album_id", "album", "n")}
                        for r in sorted(g["members"], key=lambda r: (-r["n"], r["track"].casefold()))]
        out.append(g)
    out.sort(key=lambda g: (-len(g["members"]), -sum(r["n"] for r in g["members"]), g["artist"].casefold()))
    return out


def singles(c, q):
    items = _single_groups(c)
    search = dbmod.fold((q.get("q") or "").strip())
    if search:
        items = [g for g in items if any(search in dbmod.fold(x) for x in
                                         (g["artist"], g["album"], *(r["track"] for r in g["members"])))]
    off, lim = int(q.get("offset") or 0), min(int(q.get("limit") or 50), 200)
    return {"total": len(items), "tracks": len({r["track_id"] for g in items for r in g["members"]}),
            "items": items[off:off + lim]}


# ---------------------------------------------------------------- queues: duplicates
_dup_cache = {}


def _feat_stripped(name):
    return re.sub(r"\s*[\(\[]?\s*(feat\.?|ft\.?|featuring)\b.*$", "", name, flags=re.I)


def _similar_groups(items, key_fn, threshold=0.9):
    """items: [(id, name, ...)]. Group names that are NOT identical after normalisation but very alike."""
    buckets = defaultdict(list)
    for it in items:
        k = key_fn(it[1])
        if len(k) >= 5:
            buckets[k[:3]].append((it, k))
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for lst in buckets.values():
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                (a, ka), (b, kb) = lst[i], lst[j]
                if ka == kb or abs(len(ka) - len(kb)) > 3:
                    continue
                sm = difflib.SequenceMatcher(None, ka, kb)
                if sm.real_quick_ratio() >= threshold and sm.quick_ratio() >= threshold and sm.ratio() >= threshold:
                    parent[find(a[0])] = find(b[0])
    groups = defaultdict(list)
    for lst in buckets.values():
        for it, _ in lst:
            if it[0] in parent:
                groups[find(it[0])].append(it)
    return [g for g in groups.values() if len(g) > 1]


def duplicates(c, kind):
    stamp = (dbmod.DB_PATH.stat().st_mtime, mb.MB_DB.stat().st_mtime if mb.MB_DB.exists() else 0)
    hit = _dup_cache.get(kind)
    if hit and hit[0] == stamp:
        groups = hit[1]
    else:
        groups = _compute_duplicates(c, kind)
        _dup_cache[kind] = (stamp, groups)
    dismissed = edits.dismissed(kind)
    return {"groups": [g for g in groups if g["gkey"] not in dismissed][:300]}


# A release tag that streaming services add to the same recording or album: " - Remastered 2011", "(Deluxe Edition)".
# Only used to group candidates; "Live", "Remix", "Edit" etc. are real versions and are left alone.
_VTAG = re.compile(r"\s*(?:-\s+|[\(\[])[^\(\)\[\]]*?\b(?:remaster(?:ed)?|deluxe|expanded|anniversary|reissue|"
                   r"(?:special|collector'?s|legacy|bonus) edition|bonus tracks?(?: version)?)\b[^\(\)\[\]]*[\)\]]?\s*$", re.I)


_REAL_VERSION = re.compile(r"\b(?:re)?mix(?:es)?\b|\blive\b|\bacoustic\b|\binstrumental\b|\bedit\b", re.I)


def _untagged(name):
    prev = None
    while prev != name:  # "(Anniversary Remix)" is a different recording, not a tag
        prev, name = name, _VTAG.sub(lambda m: m.group(0) if _REAL_VERSION.search(m.group(0)) else "", name)
    return name


def _spotify_counts(c, kind):
    """entity id -> number of its scrobbles that came from Spotify (none when the sources table is empty/missing)."""
    col = {"artist": "artist_id", "album": "album_id", "track": "track_id"}[kind]
    try:
        return dict(c.execute(f"SELECT s.{col}, COUNT(*) FROM scrobbles s JOIN sources src ON src.scrobble_id = s.id "
                              f"WHERE s.{col} IS NOT NULL GROUP BY s.{col}").fetchall())
    except Exception:
        return {}


def _mbids(c, kind):
    """local id -> MusicBrainz id the lookup settled on (empty when mb.db is not attached)."""
    try:
        return dict(c.execute("SELECT local_id, mbid FROM mb.mb_raw WHERE kind = ? AND status = 'ok' "
                              "AND mbid IS NOT NULL", (kind,)))
    except sqlite3.OperationalError:
        return {}


def _compute_duplicates(c, kind):
    sp = _spotify_counts(c, kind)
    mbids = _mbids(c, kind)
    if kind == "artist":
        rows = c.execute("SELECT a.id, a.name, COUNT(s.id) n FROM artists a JOIN scrobbles s ON s.artist_id = a.id "
                         "GROUP BY a.id").fetchall()
        scopes = [(None, [(r["id"], r["name"], r["n"]) for r in rows])]
        keyf = _alnum
    else:
        table = "albums" if kind == "album" else "tracks"
        col = "album_id" if kind == "album" else "track_id"
        rows = c.execute(f"SELECT x.id, x.name, x.artist_id, ar.name artist, COUNT(s.id) n FROM {table} x "
                         f"JOIN artists ar ON ar.id = x.artist_id JOIN scrobbles s ON s.{col} = x.id GROUP BY x.id").fetchall()
        by_artist = defaultdict(list)
        for r in rows:
            by_artist[(r["artist_id"], r["artist"])].append((r["id"], r["name"], r["n"]))
        scopes = list(by_artist.items())
        keyf = (lambda n: _alnum(_feat_stripped(n))) if kind == "track" else _alnum
    out = []
    for scope, items in scopes:
        if len(items) < 2:
            continue
        exact = defaultdict(list)
        for it in items:
            exact[keyf(it[1])].append(it)
        seen = set()
        for k, g in exact.items():
            if len(g) > 1 and k:
                out.append(_group(kind, "same name apart from spaces, case or punctuation", g, scope, sp))
                seen.add(out[-1]["gkey"])
        for g in _similar_groups(items, keyf):
            out.append(_group(kind, "very similar names", g, scope, sp))
            seen.add(out[-1]["gkey"])
        if kind != "artist":  # "Song - Remastered 2011" vs "Song": Spotify adds these tags, Last.fm often doesn't
            tagged = defaultdict(list)
            for it in items:
                tagged[keyf(_untagged(it[1]))].append(it)
            for k, g in tagged.items():
                if len(g) > 1 and k and len({keyf(it[1]) for it in g}) > 1:
                    grp = _group(kind, "same name apart from a remaster / edition tag", g, scope, sp)
                    if grp["gkey"] not in seen:
                        out.append(grp)
                        seen.add(grp["gkey"])
        by_mbid = defaultdict(list)
        for it in items:
            if it[0] in mbids:
                by_mbid[mbids[it[0]]].append(it)
        for g in by_mbid.values():
            if len(g) > 1:
                grp = _group(kind, "same MusicBrainz entry", g, scope, sp)
                if grp["gkey"] not in seen:
                    out.append(grp)
                    seen.add(grp["gkey"])
    # Groups where a name came only from Spotify go first: those are the new spellings to sort out.
    out.sort(key=lambda g: (not g["spotify"], -g["scrobbles"]))
    return out


def _group(kind, why, members, scope, sp=None):
    sp = sp or {}
    members = sorted(members, key=lambda m: -m[2])
    ids = sorted(m[0] for m in members)
    only = [m for m in members if sp.get(m[0], 0) >= m[2]]  # every scrobble of it came from Spotify
    pick = members[0][0]
    if only and len(only) < len(members):
        # Spotify's spelling wins, except a Spotify name that only differs by a release tag ("- Remastered 2011"):
        # then the plain name is kept.
        plain = [m for m in members if _untagged(m[1]) == m[1]]
        s = only[0]
        pick = s[0] if _untagged(s[1]) == s[1] or not plain else plain[0][0]
    return {"kind": kind, "gkey": ",".join(map(str, ids)), "why": why, "artist": scope[1] if scope else None,
            "artist_id": scope[0] if scope else None, "scrobbles": sum(m[2] for m in members),
            "spotify": bool(only) and len(only) < len(members), "pick": pick,
            "members": [{"id": m[0], "name": m[1], "scrobbles": m[2], "spotify": sp.get(m[0], 0)} for m in members]}


# ---------------------------------------------------------------- queues: no MusicBrainz match, pickers
def mb_missing(c, q):
    kind = q.get("kind", "artist")
    limit, offset = min(int(q.get("limit") or 50), 200), int(q.get("offset") or 0)
    if kind == "artist":
        sql = ("SELECT a.id, a.name, NULL artist, NULL artist_id, COUNT(s.id) n FROM mb.mb_raw r JOIN artists a ON a.id = r.local_id "
               "JOIN scrobbles s ON s.artist_id = a.id WHERE r.kind = 'artist' AND r.status = 'none' GROUP BY a.id")
    elif kind == "album":
        sql = ("SELECT al.id, al.name, ar.name artist, ar.id artist_id, COUNT(s.id) n FROM mb.mb_raw r JOIN albums al ON al.id = r.local_id "
               "JOIN artists ar ON ar.id = al.artist_id JOIN scrobbles s ON s.album_id = al.id "
               "WHERE r.kind = 'album' AND r.status = 'none' GROUP BY al.id")
    elif kind == "track":
        sql = ("SELECT t.id, t.name, ar.name artist, ar.id artist_id, COUNT(s.id) n FROM mb.mb_raw r JOIN tracks t ON t.id = r.local_id "
               "JOIN artists ar ON ar.id = t.artist_id JOIN scrobbles s ON s.track_id = t.id "
               "WHERE r.kind = 'track' AND r.status = 'none' GROUP BY t.id")
    else:
        raise Bad("unknown kind")
    search = dbmod.fold((q.get("q") or "").strip())
    args = ("%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",)
    sql = f"SELECT * FROM ({sql}) WHERE fold(name || ' ' || coalesce(artist, '')) LIKE ? ESCAPE '\\'"
    total = c.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]
    # wrapped: albums / tracks join artists too, so a bare `name` in ORDER BY is ambiguous
    rows = c.execute(f"SELECT x.*, d.status discogs, d.dgtype, d.dgid FROM ({sql}) x "
                     "LEFT JOIN dg.dg_raw d ON d.kind = ? AND d.local_id = x.id "
                     "ORDER BY x.n DESC, x.name COLLATE NOCASE LIMIT ? OFFSET ?", (*args, kind, limit, offset)).fetchall()
    items = []
    for r in rows:   # discogs: what the Discogs fallback made of it (ok | none | ambiguous | None = not asked yet)
        it = dict(r)
        t, i = it.pop("dgtype"), it.pop("dgid")
        it["discogs_url"] = f"https://www.discogs.com/{t}/{i}" if t and it["discogs"] == "ok" else None
        items.append(it)
    return {"kind": kind, "total": total, "items": items}


def pick(c, q):
    kind, s = q.get("kind"), dbmod.fold((q.get("q") or "").strip())
    like = "%" + s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    if kind == "artist":
        rows = c.execute("SELECT a.id, a.name, NULL artist, COUNT(s.id) n FROM artists a JOIN scrobbles s ON s.artist_id = a.id "
                         "WHERE fold(a.name) LIKE ? ESCAPE '\\' GROUP BY a.id ORDER BY n DESC LIMIT 15", (like,))
    elif kind in ("album", "track") and q.get("artist_id"):
        table, col = ("albums", "album_id") if kind == "album" else ("tracks", "track_id")
        rows = c.execute(f"SELECT x.id, x.name, NULL artist, COUNT(s.id) n FROM {table} x JOIN scrobbles s ON s.{col} = x.id "
                         "WHERE x.artist_id = ? AND fold(x.name) LIKE ? ESCAPE '\\' GROUP BY x.id ORDER BY n DESC LIMIT 60",
                         (int(q["artist_id"]), like))
    else:
        raise Bad("bad picker request")
    return {"items": [dict(r) for r in rows]}


# ---------------------------------------------------------------- custom images
EXT = {b"\xff\xd8\xff": "jpg", b"\x89PNG": "png", b"GIF8": "gif"}


def _sniff(body):
    for magic, ext in EXT.items():
        if body.startswith(magic):
            return ext
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "webp"
    return None


def custom_path(kind, eid):
    for ext in ("jpg", "png", "webp", "gif"):
        p = CUSTOM_DIR / f"{kind}-{eid}.{ext}"
        if p.exists():
            return p
    return None


def _retire_custom(kind, eid):
    REPLACED_DIR.mkdir(parents=True, exist_ok=True)
    p = custom_path(kind, eid)
    while p:
        shutil.move(str(p), str(REPLACED_DIR / f"{int(time.time())}-{p.name}"))
        p = custom_path(kind, eid)


def save_image(kind, eid, body):
    if kind not in ("artist", "album"):
        raise Bad("images can be changed for artists and albums")
    if len(body) > MAX_IMAGE:
        raise Bad("image is larger than 12 MB")
    ext = _sniff(body)
    if not ext:
        raise Bad("that file is not a JPEG, PNG, WebP or GIF image")
    CUSTOM_DIR.mkdir(parents=True, exist_ok=True)
    _retire_custom(kind, eid)
    (CUSTOM_DIR / f"{kind}-{eid}.{ext}").write_bytes(body)


def reset_image(kind, eid):
    _retire_custom(kind, eid)


def download_image(url):
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise Bad("the link must start with http:// or https://")
    req = urllib.request.Request(url, headers={"User-Agent": "FoundFM/0.1 (local personal scrobbler)"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read(MAX_IMAGE + 1)
    except Exception as e:
        raise Bad(f"could not download that link: {e}")
    return body


def history():
    return {"items": edits.history()}
