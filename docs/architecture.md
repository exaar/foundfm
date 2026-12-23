# Architecture

FoundFM is a local scrobbler and a web app over one SQLite library. The library is **derived data**: it can always
be rebuilt from its sources, the Last.fm CSV export, the Spotify plays FoundFM scrobbled (`data/spotify.db`, filled by
the poller and by history imports) and the edit log. The web app only reads the library; edits and new plays go to
their source and trigger a rebuild.

```
recenttracks-<user>.csv ───┐
data/spotify.db (plays) ───┼─► db.build() ─► data/foundfm.db ─► read API ─► static web app
data/edits.db (edit log) ──┘        ▲
data/ids.db (stable ids) ───────────┘
data/mb.db (MusicBrainz answers) ──► attached read-only as `mb`
data/ext.db (Deezer / iTunes answers) ──► album suggestions in the clean-up queues
data/discogs.db (Discogs fallback answers) ──► attached read-only as `dg`
data/deezer.db (Deezer fallback answers) ──► attached read-only as `dz`
data/img/ (artwork cache, custom images)
```

## Build (`app/db.py`)

1. `load_csv` reads the export into memory: rows `[ts, artist_key, album_key|None, track_key, source]` and the
   entity tables. A *key* is the name with whitespace collapsed and case folded. `source` is `None` for the CSV.
2. `load_spotify` + `add_spotify` add the counted Spotify plays (see below) that are not already there. Two plays
   are the same when their *play keys* (artist and track with letters and digits only, track without "feat. …")
   match and they are at most `SAME_PLAY_SECONDS` (180) apart. A live play's start is only known to lie in
   `[played_at - duration, played_at - 30 s]`, so against the CSV the distance is measured to that span; live and
   import copies are compared by their end times (`played_at` and `ts`). Matching is one to one, smallest distance
   first (`drop_same_plays`), so a track on repeat is never collapsed. Order: import copies beat live copies of the
   same play, then the CSV beats both. Because this happens before the edit log, every edit applies to Spotify rows too.
3. `apply_ops` replays the **active** edit-log operations in order (see below). A broken or stale operation is
   skipped with a reason, never fatal.
4. Entities nobody scrobbles any more are pruned, ids are assigned from `ids.db`, and the result is written to a
   scratch database. Rows that did not come from the CSV get a line in `sources(scrobble_id, source)`
   (`spotify:live` or `spotify:import`); without Spotify data that table is empty and the rest is byte-for-byte
   what it was before.
5. `_swap_in` copies the scratch content into the live `foundfm.db` in a single transaction. Readers keep working
   and switch to the new data at commit. (Replacing the file would fail on Windows while a request has it open.)

## Edit log (`app/edits.py`, `app/admin.py`)

Operations reference entities by **key**, not by id, so they stay valid when the CSV is replaced by a newer export.

| type | payload |
| --- | --- |
| `merge_artist` | `from`, `into` (artist keys); tracks and albums with the same key are merged too; a merged track's scrobbles without an album get its most scrobbled album |
| `merge_album` | `a`, `from`, `into` |
| `merge_track` | `a`, `from`, `into`; scrobbles without an album get the merged track's most scrobbled album |
| `rename` | `kind`, `a`, `k`, `name`: display name only, the key stays |
| `set_album` | `items: [{a, t, al, al_name, from_al?}]`, `scope: missing | all`; creates the album if needed, `al: null` clears; with `from_al` only the scrobbles filed under that album move (off a compilation) and `scope` is ignored |
| `hide` | `a`, `t`, `ts|null`: drop one scrobble or all scrobbles of a track (with `null`, `until` = the newest play it had when the op was made: only plays up to then are dropped, later ones are new plays; ops made before `until` existed use their creation time) |
| `relink_track` | `a`, `t`, `to: {artist: {name, mbid}, track: {name, mbid}, album: {name, mbid} | null}`: every scrobble of the track moves to that artist / track / album (existing entries, found by MBID or key, are joined and get the MBID filled in; otherwise created); the old album is dropped from those scrobbles |
| `relink_album` | `a`, `k`, `to: {name, mbid}`, `artist: {name, mbid} | null`: the album takes that name and MBID (joining an existing one, whose MBID it replaces; the same for the track and album of `relink_track` and the artist of `relink_artist`, while merges only fill a missing MBID); with `artist` the album and the tracks scrobbled on it move to that artist |
| `relink_artist` | `a`, `to: {name, mbid}`: the artist takes that name and MBID, merging into an existing artist with that MBID or name |

The UI speaks ids; `admin.to_ops` translates them to keys and writes a human label. An op is never deleted:
**undo** sets `undone = 1` and rebuilds, **redo** clears it. Each rebuild stores every op's outcome
(`applied`, `skipped: …`).

## Stable ids (`data/ids.db`)

`(kind, key) → id`, assigned once and never reused. Because of this, anything keyed by id (MusicBrainz data, image
cache, custom images) survives rebuilds, merges and undo. A merged-away entity keeps its id and gets it back on undo.
Do not delete `ids.db` unless you also discard `mb.db` and `data/img/`.

## Read API (`app/server.py`)

`/api/summary`, `/api/period`, `/api/top`, `/api/scrobbles`, `/api/timeline`, `/api/heatmap`, `/api/dist`,
`/api/years`, `/api/search`, `/api/genres`, `/api/mb`, `/api/lookups`, `/api/artist|album|track/<id>`, `/img/<kind>/<id>`,
`/img/deezer/<album id>`.
Period filters are `from` / `to` Unix timestamps; `artist_id` / `album_id` / `track_id` narrow any of them
(`/api/top?type=albums&artist_id=…` is the per-artist album list). Per-day and per-hour statistics use the configured
fixed offset.

Text search goes through `fold()`, a SQLite function registered on every read connection (`db.fold`: NFKC, Unicode
case folding, ё → е). SQLite's own `lower()` and `LIKE` only fold ASCII, which made Cyrillic search case-sensitive.
Scrobble search matches entity names first (`track_id IN (SELECT id FROM tracks WHERE fold(name) LIKE ?)` …) so the
Python function runs over ~40k names, not over every scrobble.

Images answer `200` (cached), `202` (queued, the client retries) or `404` (nothing found). The client loads them
through a small pool instead of `<img>` tags so slow lookups never block API calls (browsers cap connections per
host).

A track has no image of its own: `image_for` walks `_track_chain` (top album, then artist) and answers with the first
that is not a miss. `X-Img-Final: 0` marks a borrowed fallback or no image for a track; the client keeps those for
20 s only (`tmpCache`), final answers for the session (`urlCache`). Track images are sent `no-cache` with an `ETag`
(file name, mtime, size, final flag), so the browser revalidates (304) instead of holding yesterday's fallback;
artist and album images keep `max-age=86400`, bust by `?v=` after a refresh. `/img/deezer/<album id>` is the cover of a
found track in a playlist preview; ids that are in no preview (`playlists.has_cover`) get a 404. In edit mode a track's **Cover** label
is its top album's (or artist's) image and its queue state, so the page waits for the cover like for any refresh.

`PLACEHOLDERS` holds the md5 of Deezer's grey "no picture" silhouettes: `_fetch_image` treats such a download as nothing
found, and `purge_placeholders` (at start-up) moves already cached ones to `data/img/.placeholders/` with a `.miss`.

A `.miss` marker (`dz2` = `server.MISS_TAG`, the Deezer matcher version, and for albums `caa:<n>`) records which sources were tried and how many Cover Art
Archive ids existed; `_miss_is_final` lets an album retry when there are more ids now, so a MusicBrainz id found
later gets its cover without a manual refresh. Markers written before the count existed read as `caa:0`; markers
without the current `MISS_TAG` (an older Deezer matcher) are not final, so each is tried once more. The Deezer
search is `deezer.find_artist` / `find_album` (see [Deezer fallback](#deezer-fallback-appdeezerpy)); Cover Art
Archive is tried with the release `mb_raw` is about first, then the album's MBID from the export.

## Admin API (`/api/admin/*`)

Reads are checked against the `Host` header (DNS-rebinding guard). Writes also need the `X-Admin-Token` header; the
token lives in `data/admin.token` and is served to same-origin JavaScript by `GET /api/admin/token`.

`POST ops`, `undo`, `dismiss`, `image`, `image-reset`, `refresh`, `mb-lookup`, `discogs-link`, `deezer-link`; `GET discogs-candidates`, `discogs-candidate`, `deezer-candidates`, `deezer-candidate`, `no-album`, `compilations`,
`singles`, `cleanup-counts`, `duplicates`, `mb-missing`, `pick`, `history`, `sources`, `mb-lookup`, `track-totals`.

`GET track-totals?ids=1,2,3` returns the scrobble count of every listed track (all time) for the bulk-delete
confirmation. The UI keeps the marked track ids in `DEL` (`admin.js`) across page changes and sends one `hide` op
without `ts` per track in a single `POST ops`, so there is one rebuild and one undo.

**Replace from MusicBrainz.** `POST mb-lookup {kind, url}` parses a pasted MusicBrainz link (`mb.parse_url`: artist,
release, release-group or recording page, or a bare MBID; the page type must fit `kind`) and queues a one-off lookup
in the MusicBrainz worker (`mb.lookup`, answers kept 10 minutes in `mb.ADHOC`). It goes through the same `_get` as
everything else and is served before the refresh queues, so the one-request-a-second rule holds. It returns a `key`;
`GET mb-lookup?kind=&id=&key=` answers `pending`, `none`, `error` or `ok` with the preview (current entry, what it
becomes, the album choices of a recording, whether an album page names another artist, whether the artist is
already in the library). `POST ops {type: "relink", kind, id, key, album_mbid?, move_artist?}` turns the cached
answer into a `relink_*` op (`admin._relink_op`), so the client never sends names. The credited artist is matched to a library
one first (`_in_library`: MBID from the export, name, the MBID our lookup stored in `mb_raw`, credited name) and the op
carries its `key`; a new artist gets its main name, or the credited one when they are in different scripts. The lookup asks for the full
answer (`LOOKUP_INC` = `INC`; a release-group page brings its release along), so after the rebuild `server._fill_relinked`
stores it as the entry's `mb_raw` row (`mb.adopt`) without a second request. Only the entries that came along (a track's artist
and album) are queued for a normal MusicBrainz refresh, when they have no answer or one of another MBID. Undo drops the rows that still hold the
page's data (`relink_leftovers`, `mb.drop`) and queues a refresh. The response carries `go`, the new
entity the UI navigates to.

`GET sources?kind=&id=` lists per source (`mb`, `discogs`, `deezer` and `img` for artists / albums, the first three with `chain: true`, `shown` for those About uses; `mb`, `deezer`, `itunes` (the chain) and `img` for tracks) a status
(`ok`, `none` = asked and nothing found, `missing` = not asked yet, `custom` image, `off`), the check date, a detail
(MBID, found album) and `queued` (null, 0 = being looked up now, n = place in the queue). `POST refresh {kind, id}`
puts the entity at the end of the *refresh* queue of each worker: `mb.request` (cache ignored; the image is fetched
again through `mb.AFTER_REFRESH` once the answer is stored, or right away when MusicBrainz is off) and, for tracks,
`ext.request`. Both workers drain their refresh queue before every regular job and keep waiting for refreshes after
the harvest is done; the in-flight job is never interrupted. Refreshed images overwrite the cache only on success, and
a MusicBrainz refresh that finds nothing keeps the earlier answer (only `checked_at` moves). `{bulk: true}` queues a
MusicBrainz-only refresh behind all manual ones (for scripts that re-check many entities); `/api/mb` `queued` counts
both queues.
The Spotify routes are listed under [Spotify](#spotify-appspotifypy), the playlist routes under
[Playlists](#playlists-appplaylistspy).

Clean-up queues:

- **no-album**: per track, scrobbles with and without album; the suggestion is the track's most common album from
  its other scrobbles, else a vote between a MusicBrainz tracklist of one of the artist's albums that contains the
  title, Deezer and iTunes (see [Deezer / iTunes](#deezer--itunes-appextpy)). Only `strong` suggestions go into
  `apply_suggestions` (**Accept all sure ones**). Placeholder names ("Other", "Unknown Album": `_placeholder_albums`) are
  never suggested unless MusicBrainz knows that album.
- **compilations**: tracks filed under an album whose MusicBrainz release group has the secondary type Compilation.
  The suggestion is the track's most common non-compilation album, else the earliest ordinary Album (then EP, then
  Single) among the recording's releases. Applying sends `set_album` with `from_album_id`, so only the scrobbles
  under the compilation move.
- **singles**: tracks on an album MusicBrainz types as Single (its own answer, else the release of that name on the
  recording), grouped by the official studio albums of the same artist among the recording's releases (`_single_rows`,
  no request; unpacked answers are kept in `_rel_cache`). `_single_groups` offers each track for one album: one the
  library has first, then the one with most tracks, then the earliest. **Not this album** is a `dismiss` of kind
  `single`. Applying sends `set_album` with `from_album_id`.
- **duplicates**: names are compared with letters and digits only (so spaces, case and punctuation vanish; tracks also
  drop "feat. …"); groups of identical normalised names, plus pairs with a similarity of at least 0.9 inside an
  artist (or inside a three-letter bucket for artists). Albums and tracks are also grouped after `_untagged` strips a
  trailing release tag (remaster, deluxe, expanded, anniversary, special edition, bonus track; never remix / live /
  edit / acoustic / instrumental). A member whose scrobbles all came from Spotify (`sources`) moves its group to the
  top and becomes the preselected `pick`, unless its name carries such a tag. Entities whose `mb_raw` row has the same
  MBID (status ok) form "same MusicBrainz entry" groups (`_mbids`). The cache is keyed by the mtime of both
  `foundfm.db` and `mb.db`, so these groups appear as lookups finish. Dismissed groups are remembered. The UI
  refuses to mark two merges that share a name, since making both at once would chain.
- **mb-missing**: artists, albums or tracks whose MusicBrainz lookup returned nothing, by play count, with what the
  Discogs fallback made of each (`discogs`: `ok`, `none`, `ambiguous` or null = not asked).

The page collects changes from all queues in `STAGE` (`cleanup.js`, kept in localStorage) and sends them in one `POST ops`:
renames, then `set_album` (joined per album), then merges of tracks, albums and artists, so no operation refers to a name
an earlier one merged away. Operations of one request share their `ts`, which is how the history groups them; `POST undo`
takes `ids` and rebuilds once. `no_album` and `compilations` rows are cached for `ROWS_SECONDS`, so search and paging do not
compute them again; `GET cleanup-counts` has what is left in each queue. `POST dismiss {back: true}` shows a group again. After a
rename the entry is looked up again when MusicBrainz had nothing for it.

## MusicBrainz worker (`app/mb.py`)

One daemon thread, jobs ordered by play count across artists, releases and recordings. Every HTTP call goes
through `_get`: at least 1.1 s between request starts, 429 and 503 answers wait 60 s and 5 s, and
`/api/mb` reports `max_requests_in_1s` as evidence (it must stay 1).

Lookup is by the Last.fm MBID when the export has one, otherwise a search (below) whose hits must have the same
normalised name, then a lookup with sub-resources (`aliases`, `tags`, `genres`, `url-rels`, `recordings`,
`labels`, `release-groups`, `isrcs`, `work-rels`, `artist-rels` where valid for the entity). The full answer is stored
zlib-compressed in `mb_raw`; derived tables are `mb_genre` (for genre stats) and `track_len` (track lengths, also
filled from release tracklists). Anything not found is stored as `none` so it is not asked again.

Searches (`_search`). A name is never accepted on score alone; the normalised names must be equal.

- **Artists**: free-text search (a field query `artist:"…"` ignores aliases), a hit counts when its name, sort name or
  an alias equals ours, so an old band name or a name in another script resolves; failing that, a hit (score >= 90,
  top two) counts when it has recordings credited under our name. A local
  "X (feat. Y)" artist is looked up as X. Several artists of that name: each (up to 4) is asked for the user's two
  most played tracks of it, by `arid`; the first that has one wins, else the first exact name.
- **Albums**: `release:(words) AND arid:<artist MBID>` when the artist is already resolved (title equal, else equal
  `album_key`), then `release:"…" AND (artist:"…" OR artistname:"…")`. Of several equal titles `_release_rank` takes
  the official one on an ordinary Album / EP / Single release group with the most tracks, earliest first.
  After any album lookup (Last.fm MBID or search) `fuller` compares the release's tracklist with the tracks scrobbled
  from the album (`title_key`): when some are missing, it browses the release group (`release?release-group=…&inc=recordings`)
  and switches to the release holding most of them (ties by `_release_rank`). Two extra requests, only for such
  albums. An MBID set by a `relink_*` op (`_pinned`, read from `edits.db`) is used as it is.
- **Tracks**: first the tracklist of the track's album when that release is already stored (no request), then
  `recording:(words) AND arid:<artist MBID>` (25 hits), then the old `recording:"…" AND artist:"…"`. The artist id
  is what finds recordings credited to an alias, to several artists or as "X feat. Y"; words instead of a phrase
  find "Song - Rework" as "Song (Rework)".

Titles are compared with `title_key` (no "feat. …", no edition tag, letters and digits only, ё = е) and albums with
`album_key` (also without " - Single" / " EP"). `pick_recording` ranks equal titles by (released on the scrobbled
album, credits every guest named in our "(feat. …)", on an ordinary Album / EP / Single release group without
secondary types, has a length, search order). The scrobbled album is the one the track has most scrobbles with
(`main_albums`). A Last.fm MBID
whose recording is not on that album triggers one search, and the found recording wins if it is on the album.
Track lookups include `release-groups`, so every release carries its primary and secondary types.
`python app/mb.py mismatched N` / `recheck N` list and re-look-up stored tracks that predate this; recheck refuses
to run while the server answers on its port.

Never add a second caller (for example another server instance, or tests, against musicbrainz.org): the limit
is per client. A throwaway test instance must set `FOUNDFM_NO_MB=1`.

## Deezer / iTunes (`app/ext.py`)

One daemon thread over the tracks that have scrobbles but never an album, most scrobbles first. Per track it asks
Deezer search (plain "artist track" words; the `artist:"…" track:"…"` syntax returned nothing in December 2026) and
iTunes Search (`entity=song`, `country=ru` for Cyrillic artists, Various Artists collections skipped, earliest
`releaseDate` wins). A hit needs the same artist and the same title after dropping "feat." and edition tags. Results
(hit or none) go to `data/ext.db` `hits(track_id, source, status, album, …)`, so each track is asked once; 403 / 429 /
503 back off two minutes. `admin._suggestion_rows` turns MusicBrainz tracklist, Deezer and iTunes into votes keyed by
`album_key`; two votes (or MusicBrainz alone, as before) make a strong suggestion that **Accept all sure ones** may use.
`FOUNDFM_NO_EXT=1` turns it off.

## Discogs fallback (`app/discogs.py`)

Off unless `discogs_token` is set, and then off again with `FOUNDFM_NO_DISCOGS=1`. One daemon thread over the
artists and albums whose `mb.mb_raw` row is `none` and that have no `dg_raw` row yet, most scrobbles first
(`_jobs`); it looks for new MusicBrainz misses every 10 minutes and serves the refresh queue (`request`) first.
`server.refresh` queues an entity only when `wanted`: MusicBrainz found nothing, or a Discogs link was pasted.

Every call goes through `_get`: a unique User-Agent, the token only in the `Authorization` header,
at least 1.2 s between request starts, a 60 s pause when `X-Discogs-Ratelimit-Remaining` is 2 or less, 429 / 5xx
wait `max(Retry-After, 60 s / 30 s)`, and 401 / 403 stop the worker for the rest of the run (`Refused`). `status()`
reports `max_requests_in_60s`.

Matching (`match_artist`, `match_album`) uses `name_key` (Discogs' "(2)" suffix and ANV star dropped, then
`mb._norm`) and `mb.album_key`. An artist needs exactly one search hit with the same key. An album searches masters
(`artist` + `release_title` without edition tags): one master whose "Artist - Title" has both keys equal wins; two
or more are `ambiguous`. With no master, release hits count when they all belong to one master (that master) or when
there is a single release without a master. An ambiguous result is stored as such and never resolved by guessing.

`data/discogs.db` (schema `db.DG_SCHEMA`):

- `dg_raw(kind, local_id, dgtype, dgid, status, data, checked_at)`: `status` is `ok`, `none` or `ambiguous`; `data`
  is the trimmed JSON shown in About (CC0 fields only, no image URLs). A later search that finds nothing keeps an
  earlier `ok` match and fetches its page again.
- `dg_pin(kind, local_id, dgtype, dgid)`: pages chosen in edit mode from `candidates` / `candidate` (asked live, not stored;
  the request thread and the worker share the rate limit through `_turn`) or pasted (`POST /api/admin/discogs-link {kind, id, url}`,
  `parse_url`: artist, master or release page). A pinned entity is fetched by id, never searched; an empty url
  removes the pin.
- `track_len(track_id, length_ms, album_id)`: lengths from a matched album's tracklist, joined to the album's
  scrobbled tracks by `mb.title_key`.

API terms: shown data may be at most six hours behind Discogs and kept only as long as needed. `server.about` calls
`discogs.fresh`: an `ok` answer older than `FRESH` (6 h) is not returned (`discogs: null`, `discogs_updating: true`)
and is queued ahead of the background jobs; the entity page polls every 3 s and reloads once the new answer is in.
Beside a MusicBrainz answer Discogs is only asked when the page opens (`on_view`, by the page MusicBrainz links,
`linked`). Each worker pass starts with `prune`, which drops such answers once they are older than `FRESH`, pins excepted.
`server.listened` uses `dg.track_len` only while Discogs is on.

Artist profiles are requested with `Accept: application/vnd.discogs.v2.plaintext+json`, which adds
`profile_plaintext` (`profile` keeps Discogs markup such as `[a=Name]`); without it `unmark` strips the markup.

`db.connect()` attaches it as `dg` (an empty in-memory stand-in when the file does not exist). `server.about` returns
what every source has, `listened()` uses `dg.track_len` only
where `mb.track_len` has no `ok` row, and nothing in `discogs.py` writes to `mb.db`. `sources()` adds a `discogs`
label for artists and albums MusicBrainz has no match for; `mb-missing` rows carry `discogs` (status) and
`discogs_url`.

## Deezer fallback (`app/deezer.py`)

Artists, albums and tracks MusicBrainz was asked about, whatever it answered (`_jobs`, most scrobbles first, re-scanned
every 10 minutes), plus opened pages Deezer was never asked about (`on_view`) and **Refresh data**. One daemon thread; every call goes through `_get` (>= 0.25 s between request
starts, shared with the image worker; Deezer's quota error code 4 waits 5 s). `FOUNDFM_NO_DEEZER=1` turns the worker
off; the image matcher still works.

Matching: a pinned entry is fetched by id, never searched. An artist MusicBrainz links to Deezer is fetched by that id (`linked`; the page with most fans if there are several), and `info` hides an answer with another
id (a namesake found by name earlier). Otherwise `find_artist` takes an exact `name_key` match from `/search/artist`, else the artist of a `/search` track
hit (the artist search misses some). `find_album` looks in that artist's `/artist/{id}/albums` first, then
`/search/album` with plain words (the `artist:"…" album:"…"` syntax returns nothing for many artists); the title
must match by `mb.album_key`, ignoring a "Vol. 1" only one side has (`same_album`); albums before EPs before
singles, earliest first. `find_track` searches "artist title" and needs both equal (`mb.title_key`, "Original Mix"
ignored, other versions kept apart), preferring the artist's linked page, then the album the track was scrobbled with most.

`data/deezer.db` (schema `db.DZ_SCHEMA`): `dz_raw(kind, local_id, dzid, status, data, checked_at)` with trimmed
JSON (artist: link, release and fan counts, latest releases; album: link, date, label, type, genres, UPC, track
count, length, tracklist; track: link, album, date, ISRC, length, BPM), and `track_len` filled from the album tracklist
or the track. `dz_pin(kind, local_id, dzid)` holds the pages chosen in edit mode (`link`, `POST deezer-link {kind, id, url}`, an empty url
removes the pin) from `candidates` / `candidate` (asked live, not stored; `turn` spaces them with the worker) or a pasted link
(`parse_url`; `link.deezer.com` share links are followed first). `pages` = the pinned page of an artist, else the linked ones: its albums,
tracks and picture use them (`server._fetch_image`). `dz_hint(artist_id, dzid, better, track)` is the verdict on an artist page
matched by name (`check_namesake`, after each artist lookup and, for older rows, at the end of a worker pass, `_unjudged`): `better_page` looks for
a page of the same name with one of the three most played tracks and compares both pages' library titles. It counts only while `dzid` is the
stored page and the artist does not have exactly one known page (`hint`; MusicBrainz may link several, of which one may be a namesake's); `sources` sends it as `better`. A lookup that finds nothing keeps an
earlier answer. `server.about` always returns what is stored, so nothing disappears when MusicBrainz finds the entry; `listened()` uses `dz.track_len` after MusicBrainz and Discogs.

## Spotify (`app/spotify.py`)

Raw plays live in `data/spotify.db` and are never rewritten by a rebuild:

- `plays`: `source` (`live` | `import`), `ended_ms` (Spotify's end time), `ts` (start, see below), names, Spotify
  URIs, `ms_played` (import only), `duration_ms`, `reason_end`, `counted` + `why` (the rule's verdict). Unique on
  `(source, ended_ms, track_key)`, where `track_key` is the track URI (or the artist + track keys), so storing the
  same play twice is a no-op.
- `lengths`: track URI → duration, learned from live polls; used to judge "half the track" on import.
- `state`: the poll cursor, last poll time, last error.

Login is OAuth Authorization Code with PKCE (S256), so there is no client secret. `connect_url` keeps the verifier in
memory per `state` (single use, 10 minutes); `GET /api/admin/spotify/callback` exchanges the code and redirects to
`#/settings`. Tokens are in `data/spotify.token.json` (mode 0600 where the OS supports it) and are refreshed when they
expire or when the API answers 401. A refresh answered with `invalid_grant` drops the token (connect again).

The poller is one daemon thread like the MusicBrainz worker: `GET /me/player/recently-played?limit=50&after=<cursor>`,
up to 5 pages per round, then the cursor (the newest `played_at` in ms) is stored so a restart resumes. A 429 waits
exactly `Retry-After`; other errors back off 2, 4, 8 … minutes up to an hour and are shown as `last_error`. The
library is rebuilt only when new plays arrived. `played_at` is the end of the play (not documented by Spotify, but
observed and relied on by other scrobblers; the history file's `ts` is the end too), so `ts = played_at - duration`,
which is the start if the track played to the end.

Import reads Extended streaming history records: skips records without a track name (podcasts, audiobooks) and those
under 30 s, then counts `ms_played >= 240 s`, `reason_end == "trackdone"`, or `ms_played >= 50 %` of a known length
(from `lengths` or MusicBrainz `track_len`). `ts = ts_end - ms_played`. Records that do not count are stored with
`counted = 0` so a later import can count them once a length is known. The verdict is stored, so a rebuild never
depends on what MusicBrainz knows at that moment.

Admin routes: `GET spotify` (status), `GET spotify/callback`; `POST spotify/connect`, `spotify/disconnect`,
`spotify/poll`, `spotify/import` (body: the JSON file, up to 64 MB). `FOUNDFM_NO_SPOTIFY=1` turns all requests off.

Scopes: `user-read-recently-played` for scrobbling plus `PLAYLIST_SCOPES` (`playlist-read-private`,
`playlist-modify-private`, `playlist-modify-public`, `user-library-read`) for the playlist builder. The granted scopes
come from the token answer's `scope`; a refresh answer without `scope` keeps the stored one, so an old login is never
taken for a new one. `missing_scopes()` (also in `GET spotify` as `scopes_missing`) drives the **Reconnect Spotify**
prompt; the poller only needs the first scope and keeps working with an old token.

`api_call(method, path, params, body)` is the door for the playlist builder (the poller keeps `api_get` and its own
back-off): at least `CALL_GAP` (0.25 s) between calls, one refresh on 401, a 429 with `Retry-After` up to 10 s is
waited out, a longer one (or the fourth in a row, or `reason: QUOTA_EXCEEDED`) raises `RateLimited` and blocks that
endpoint family until Spotify's deadline; 5xx is retried with growing waits for GET only, so a POST that may have
created a playlist is never sent twice.

Spotify request guard (`app/spotify_guard.py`, file `data/spotify_guard.db`, shared by the server, CLI builds and
restarts; stdlib SQLite). Spotify counts calls in a rolling 30 s window, and an app in Development Mode also has a
daily quota per developer account, shared by every app of that account; going over it gives a 429 with a
`Retry-After` of about a day (2026-12-21: search and playlists blocked ~20 h after ~1,500 requests in one day by two
apps of one account). So every `api_call` first asks the guard: at most `PER_WINDOW` (20) calls in any `WINDOW`
(30 s) for all processes together; at most `DAILY_TOTAL` (400) per 24 h, `/search` at most 200 (`DAILY_FAMILY`; over
it: `BudgetExhausted`, nothing sent); and a stored block of the family (`search`, `me/playlists`, `playlists/items`,
`me/tracks`, ...) refuses the call before it is sent. The poller (`api_get`) goes through the guard without a budget
and only its own family (`me/player`) can block it, so scrobbling goes on while search or playlists are blocked.
A second instance on a copy of `data/` has its own guard file: start it with `FOUNDFM_NO_SPOTIFY=1`.
`spotify.guard_status()` shows usage and blocks.

## Playlists (`app/playlists.py`)

A builder is a name, a title and a rules dict (`DEFAULTS`, checked by `validate`). `TEMPLATES` ships three
(`new-artists`, `discovery`, `nostalgia`); they are ordinary rows of `builders` and **Reset to template** writes the
shipped rules back. Everything is in `data/playlists.db`:

- `builders(name, title, rules, playlist_id, playlist_url, saved_at)`, `previews(builder, built_at, data)` (the last
  build, JSON), `owned(playlist_id, builder)` (every playlist FoundFM created), `shown(builder, artist_key, ts)`
  (artists saved, for "no repeat for N weeks"; a year is kept);
- `http_cache(key, fetched_at, body)` (Deezer / ListenBrainz answers, 30 days; Deezer album genres 180 days),
  `sp_match(q, uri, …)` (Spotify search results: a found track 365 days, "not found" 30 days; a cached answer is used
  even while search is blocked or capped), `sp_library` + `state` (artists of
  the Spotify library, refreshed daily).

**History builders** (`build_history`) read `foundfm.db`: per track the plays in the period, all plays and the last
play; tracks are grouped by (`artist_key`, `track_key`) so "Song", "Song (2011 Remaster)" and "Song feat. X" are one
entry with summed plays (the most played spelling names it). Then min / max plays, "not played for N days" (counted
back from the last scrobble, not today, so an old export still works), artists, MusicBrainz genres (`mb_genre`, top
5), order and the per-artist / per-genre caps.

**Discover builders** (`build_discover`): seeds are the top 10 of `taste()` (share of plays all time 40 %, last
12 months 35 %, last 90 days 25 %) plus an Efraimidis-Spirakis weighted draw from the top 150, so each build differs;
podcast / noise names and excluded genres are skipped. Per seed: ListenBrainz similar artists (labs API, by the
seed's MBID from `mb_raw` or the export) and Deezer `artist/{id}/related`, ranked by closeness. With `hops: 2` the two
closest new artists of each seed are expanded the same way at half weight, which reaches smaller artists. A candidate
is dropped when any of its keys (`artist_keys`: the whole credit and each credited artist; case, accents, punctuation,
Cyrillic transliteration and a leading "the" ignored) is a library artist, an excluded artist, an artist of the
Spotify library (saved tracks and the user's own playlists, FoundFM's excluded), an artist of an `avoid_builders`
preview, or was shown within `no_repeat_weeks`. Then per candidate (best first, randomly jittered): tags (ListenBrainz
`metadata/artist`, else the Deezer album genres), the Deezer fan count against `min_fans` / `max_fans`, the Deezer top
tracks; a track crediting a known artist drops the candidate, karaoke / cover / tribute titles are skipped and the
plain version comes first. Caps: `per_artist`, `per_seed`, `per_genre`.

Network (`Net`): `PARALLEL` (4) threads fetch, the build's own thread decides. Stage 1 expands the seeds side by side
and merges them in seed order; stage 2 looks up to `AHEAD` (8) candidates ahead of the one being picked, so the waits
for Spotify's pace are used. The picks therefore do not depend on which answer comes first; looking ahead costs a few
requests for candidates the build does not reach (cached, so the next build has them). Connections are kept and
reused (`_http`; opening one to ListenBrainz takes seconds), one the server closed is reopened at once, and behind a
system proxy the requests go through `urllib`. Only Deezer is asked in parallel, 0.25 s between request starts
through `deezer.turn`, which the background worker uses too (Deezer allows 50 per 5 s for both). ListenBrainz gets one
request at a time and a 1 s break after each answer: its limit is one call a second, and when calls arrive closer
together it starts to answer with a "Verifying your browser" page instead of JSON.
At most `MAX_REQUESTS` per build (the build stops early and says so; answers are cached so the next build goes
further). 429 / 5xx and Deezer quota errors (codes 4, 700, which come with HTTP 200) pause the host for all threads
with growing waits honouring `Retry-After` (5 tries per URL). A request without an answer is dropped after 10, 10, 20,
30 and 30 s (`TIMEOUTS`) and asked again on a new connection; a refused or broken connection gets 3 tries. A host that
fails `NET_FAILS` (3) URLs in a row (URLs that fail side by side count once) is left out for the rest of the build
(`SourceDown`, one note) and the build goes on with the other source. `FOUNDFM_NO_DISCOVERY=1` turns these requests
off.

Spotify calls (`spotify.api_call`) wait 0.25 s apart, refresh the token once on 401, wait a short `Retry-After` and
stop on a long one (`RateLimited`). A GET is tried 4 times on 5xx or no connection; a POST never twice, since it may
have arrived (`NetworkError` / `SpotifyError`, shown as is). The builder stops searching after a rate limit, after
the daily budget, after `MAX_SEARCHES` (150) search requests in one build (`SearchCapReached`, one note; the next
build goes further, since answers are cached) or after `NET_FAILS` searches in a row that could not reach Spotify:
the preview is still built, its tracks listed as not found. `stats.spotify_searches` counts the searches of a build.

**Matching** (`find_track`): first the URIs Spotify already reported for played tracks (`spotify.db`), else
`GET /search` with `artist:"…" track:"…"` (then the main artist of a "A feat. B" credit, then plain words). A hit needs
the same artist (`artist_matches`) and title core (`track_key`, or a close / prefix match at a lower score);
karaoke, cover, tribute, "in the style of" and similar versions are rejected unless the query asked for one; an
unrequested live / remix / edit version loses 0.2, a compilation 0.05, an unplayable track 0.3. After a `RateLimited`
the build stops searching and lists the rest as "not found".

**Saving** (`save`): `GET /me` and `GET /me/playlists` check that the builder's playlist still exists and belongs to
the user; otherwise `POST /me/playlists` creates a private one and its id goes to `owned`. Then one
`PUT /playlists/{id}/items` with up to 100 URIs replaces the tracks. `_replace_items` refuses any id that is not in
`owned`, so no other playlist can be changed; nothing is ever deleted and Liked Songs are only read.

Builds run in a background thread (one at a time, `JOB`); the page polls. Admin routes: `GET playlists` (builders,
defaults, Spotify readiness, job), `GET playlists/preview?name=`; `POST playlists/put {name, title, rules}`,
`playlists/delete`, `playlists/build`, `playlists/save` (all `{name}`). Command line:
`python app/playlists.py list | build <name> [--save]`.

## Frontend (`app/static`)

Plain JavaScript, hash routing, no framework or build. `app.js` renders the pages and exposes `window.FFM`;
`admin.js` adds edit mode, its dialogs and the Spotify section of Settings (`FFM_ADMIN`); `cleanup.js` adds the Clean-up and
History pages (`FFM_PAGES`); `controls.js` has the form controls (stepper, segments, date picker, artist / genre picker): each keeps its value in an
`<input data-k>` and sends `change`, so a page reads the form without knowing the control. `playlists.js` adds the Playlists page the same way (the rule form shows the history or discover groups by
`data-mode`; beside it the preview with its actions, one of them accented: the next step). Charts are
hand-written SVG. Nothing is loaded from a CDN.

The *About* block (`mergedAbout`) takes each field from MusicBrainz, else Discogs, else Deezer, else iTunes (`ext.info`);
genres and other names are joined from all. A note names what the others added, with "Data provided by Discogs" linking to
the Discogs page whenever Discogs is used (its API terms). `server.about` also returns `near` (genres of the album / artist
/ albums when no source has any, `near_genres`) and `links` (`links.collect`: one per site, drawn by `siteLinks` with the
logos of `static/icons.js`; a site in `links.SITES` needs a logo there). While `discogs_updating` or `deezer_updating` is
set, `pollSources` asks every 2 s and swaps only the block, the tracklist and *Time listened* of the open page.

The album page's *Tracks* section (`albumTracks`) merges the MusicBrainz tracklist (else Discogs', else Deezer's; lengths it lacks come from the next source) with the album's scrobbled tracks:
titles are matched with letters and digits only, without "feat. …" / "п.у. …", ё = е. Tracks never played are dimmed;
scrobbled tracks that are not on the MusicBrainz release are listed underneath. Without a tracklist the section falls
back to the scrobbled tracks.

The shell (`index.html`) is a sidebar (nav, the Edit toggle with the edit-mode pages under it, last scrobble) and a top bar (page title, search); pages carry no
title of their own, `route()` sets `#ptitle` from the active nav link. Below 1180 px the sidebar shrinks to icons, below
640 px it is a bottom bar. `lastCard()` refreshes the last scrobble every 30 s, and the summary when a newer play is in.

The ring beside the logo and its window (`lookups.js`) read `/api/lookups` (every 30 s, every 2 s while the window is open,
not at all in a hidden tab): `mb.status()`, `now` and `recent` from `activity.py`, where every lookup worker reports the
entity it asks about (`begin`) and the answer (`end`). It is kept in memory only, so it starts empty after a restart.

`api()` keeps library-wide answers (`KEEP`) for a minute; every admin POST, `reload()` and a new scrobble empty them
(`forget`). Images seen before are written into the HTML by `art()`, so only new ones fade in. Toggling edit mode calls
`rerender()`: the page is drawn again from these answers in one step, with its scroll position, list page and filter.

The Artists and Albums pages use the full width too, with the overview's `artistCard` / `albumCard` in a smaller grid
(`.at-grid`), and the Tracks page with its `trackRow` in CSS columns (`.tr-list`); in edit mode its whole row is
the checkbox (`.mark`). The Stats page (`pStats`, `drawStats`) uses the overview's block and `calendar`; `weekGrid` draws
weekday by hour with the sums on two sides. Calendars, charts and bars on all pages share seven shades of
the accent (`--h1`…`--h7`): `shades` ranks cells, `barShade` goes by the share of the maximum.

The artist, album and track pages (`artistPage`, `albumPage`, `trackPage`) share the top block with the cover, facts and history
chart (`entityTop`; `drawHistory` redraws it with the width); below, three columns end with About. A track's main column has its
albums (with the scrobbles that have none) and the artist's top tracks with this one marked (`tlRow`). The Scrobbles page (`dayList`) has one block per day with the day's total from `/api/heatmap`.
Settings (`pSettings`) and everything chosen on the pages (`saved`: views, tabs, chart style, playlist rule
drafts, clean-up marks) live in the browser's localStorage, keys `ffm.*`; the place in a list is kept in sessionStorage for a
reload. When an edit removes the entry whose page is open, `route` goes to its artist, or to the overview if the artist is gone
too (`PARENT`, filled by the entity pages visited). `body.noplay` hides every play button. `barChart` with `wave` draws a monotone cubic line (`waveShape`).

The overview (`pOverview`) uses the full width. `drawOverview()` runs after the page is in the DOM and whenever its width
changes: it draws the chart (`barChart` with `fit`, real pixels) or the calendar (`calendar`, days from `calSpan`: the chosen year, else the last 52 weeks), and shows as many
artists and albums as fit one row (`.ov-rail`; hidden ones load no image). In a card or row the name's link covers the whole box; the other controls sit above it.

Layout: list
rows hide their extra columns (and the column heads) below 980 px, clean-up rows become two-line cards on a phone. The yearly chart fills years without scrobbles (`yearAxis`) and caps bar width.

In edit mode the entity header (`entityBar`) has Rename, Merge into…, Set album… (tracks), Change image (artists,
albums), for artists and albums without a MusicBrainz match **Choose Discogs page…** (also behind the Discogs label) when Discogs
is on, and ends with the source labels from `GET /api/admin/sources`. A click on MusicBrainz opens `relinkDialog` (paste a link, wait while the
lookup runs, check the preview, Replace), on Discogs or Deezer `pageDialog` (choose the page). Then comes the
**Refresh data** button; while anything is queued the labels poll every 2 s and the page reloads (with a fresh image
URL) once the refresh is stored.
