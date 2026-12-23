# FoundFM

A private, local **scrobbler, viewer and editor** for your listening history: your Last.fm past plus everything
you play on Spotify from now on.

Last.fm still stores everything you ever listened to, but since December 2026 getting it back out through the
API needs a Pro subscription. FoundFM does four things on your own machine:

- **Keeps your history.** It takes a CSV export of your Last.fm scrobbles and turns it into a fast, Last.fm-style
  web app: charts, top lists, calendar heatmap, artist / album / track pages, MusicBrainz details and artwork.
- **Keeps scrobbling.** Connect Spotify and FoundFM records what you play (it checks every 10 minutes) and imports
  Spotify's full streaming history files, so the library keeps growing after your last Last.fm export and gaps get
  filled. Plays that are already in the export are not counted twice. See [Spotify scrobbling](#spotify-scrobbling).
- **Fixes the history.** Merge duplicate artists, give orphan tracks an album, rename, delete a scrobble, swap an
  image, delete whole tracks in bulk, replace a wrongly filed track, album or artist with the one a MusicBrainz link
  points at. Every change is undoable and applies to Last.fm and Spotify scrobbles alike; your original CSV is never
  modified.
- **Builds playlists.** "New artists" and "Discovery" (artists you have never played, found through the ones you play
  most), "Nostalgia" (songs you loved and stopped playing), or your own rules; preview them in FoundFM and save them
  to Spotify. See [Playlists](#playlists).

- Zero dependencies: Python standard library, SQLite, plain JavaScript. No build step, no Docker.
- Everything stays on your machine. The server listens on `127.0.0.1` only.
- Built for one person's library (61k scrobbles rebuild in a few seconds).

## Quick start

You need Python 3.10 or newer (tested on 3.10, 3.11 and 3.14; there is nothing to install).

1. **Get your data** as CSV, see [Getting your scrobbles](#getting-your-scrobbles).
2. Put the file in the project folder, named like `recenttracks-<yourname>.csv`. No Last.fm history? Create that file
   with only the header line (`uts,utc_time,artist,artist_mbid,album,album_mbid,track,track_mbid`) and use Spotify
   as your only source.
3. Start the server:

   ```bash
   python app/server.py
   ```

4. Open <http://127.0.0.1:8790>.

The first start builds the library from the CSV into `data/` (a couple of seconds). After that, restarts are
instant. Optional settings are in [Configuration](#configuration). To keep scrobbling, set up
[Spotify scrobbling](#spotify-scrobbling) and keep the server [running in the background](#running-in-the-background).

## Getting your scrobbles

Last.fm has no official export button. Free options as of December 2026:

- **<https://lastfm.ghan.nl/export/>**: a third-party exporter. Enter your username, keep *Scrobbles* and
  *CSV*, press *Export*, wait for the progress counter to finish, save the file. It works as long as its author's
  API key stays valid, so export early and keep the file.
- Your own script against `user.getRecentTracks`: needs an API key, and since 2026-12-01 a key needs Last.fm Pro.

The CSV columns must be `uts,utc_time,artist,artist_mbid,album,album_mbid,track,track_mbid`. Some browsers leave
the download named `*.csv.crdownload`; the content is complete, just rename it to `.csv`. Roughly 2% of rows
share a timestamp with another row; that is normal, FoundFM keeps them all.

An AI agent doing this for you should follow [AGENTS.md](AGENTS.md).

## What you get

| Page | What it shows |
| --- | --- |
| Overview | Totals, time listened, and scrobbles over time as a chart or a calendar (the chosen year, else the last 52 weeks); top artists, albums, tracks and genres for a period (7D to All, or a year); latest scrobbles |
| Scrobbles | Full history by day, search by track, artist or album, filter by artist / album / track; a green dot marks plays scrobbled from Spotify |
| Artists, Albums | Photo / cover grid, most played first, for a period |
| Tracks | List with covers and bars, most played first, for a period, in up to three columns; `#/albums?artist_id=…` and `#/tracks?artist_id=…` list everything of one artist (all time) |
| Artist, Album, Track | One layout: picture, rank, first / last scrobble and a history chart on top; below it recent scrobbles and the **About** block from MusicBrainz (genres, country, label, release date, links, credits), with what it lacks filled in from Discogs, Deezer and iTunes, and a row of site logos linking to the same page elsewhere. An artist adds a row of albums and the top tracks, with links to all of them. An album adds the release's tracks in album order (or most played first) with play counts; tracks you never played are dimmed. A track adds the albums it was scrobbled on and more tracks by the artist |
| Stats | All-time totals with a chart per year or a calendar of any year; when you listen (weekday by hour) and top genres for a period; year-by-year table with the top artist and album, best day, longest streak |
| Playlists | Playlists built from rules, with a preview, saved to Spotify; see [Playlists](#playlists) |
| Settings | Chart style, play buttons, the Spotify connection and history import |

The sidebar holds the pages and your last scrobble; on a narrow window it shrinks to icons, on a phone it becomes a bar
at the bottom.

The small ring beside the logo shows how far the background [lookups](#musicbrainz-details) are; a dot circles in it while
they run. A click opens a window with the progress for artists, albums and tracks, the name being looked up right now and
the latest answers.

**Settings**, at the bottom of the sidebar:

- **Chart style**: the overview's chart as bars or as a smooth wave.
- **Display Play Buttons**: off by default. When on, a ▶ on covers and on the last scrobble opens a Spotify search for that
  artist, album or track in a new tab; FoundFM does not play music itself.
- **Spotify**: connect, check now, disconnect, and import your streaming history, see
  [Spotify scrobbling](#spotify-scrobbling).

The interface remembers where you left it: the period, the open tabs and views, unsaved playlist rules and marked clean-up
fixes stay in the browser, also after a restart, and a page reload returns to the same place in a list. Another browser
or device has its own.

Periods like 7D or 12M are counted back from your **last scrobble**, not from today, so an old export still
shows something. Times use the timezone you configure.

Every search box ignores case in any script (Cyrillic, Greek, accented Latin…) and treats ё as е, so `море`
finds *Море* and `зеленый` finds *Зелёный*.

## Edit mode

Press **Edit** in the sidebar. Edit buttons appear on artist, album and track pages, a delete cross on every
scrobble row, and two extra pages appear below it: Clean-up and History.

Next to the edit buttons, small labels show which data FoundFM already has for that artist, album or track. For
artists and albums they form the *About* chain **MusicBrainz › Discogs › Deezer** plus the image, for tracks
**MusicBrainz › Deezer › iTunes** plus the cover: the sources the page shows are outlined in green, and a line below
names them. ✓ found, ✗ looked up and nothing found, … not looked up yet, – off; hover for the date and what was found.
Click a label to correct its source by hand: **MusicBrainz** replaces the entry from a pasted link (below), **Discogs**
and **Deezer** let you choose the right page (see [Discogs](#discogs-optional) and [Deezer](#deezer-fallback)).
**Refresh data** asks every source again: MusicBrainz first, the others after its answer (it may link their pages), or
all at once when MusicBrainz has nothing. Each request is the next job of its
source's queue (so the MusicBrainz limit of one request a second holds; expect anything from a few seconds to a
minute when MusicBrainz is busy). While it runs, a spinner marks the source being asked, `#n` its place in the queue,
and the line below says what is happening; the page reloads when all are done. A refreshed
image replaces the cached one only when one is found; an image you set yourself is never touched.

The extra pages:

- **Clean-up**: five queues, each with what is left in it. Fixes are collected first: mark as many rows as you like, on
  any tab and page, then press **Apply** in the bar at the bottom. All of them are made in one rebuild and one undo
  takes them back; **Review** lists them. Marks survive a reload or a restart.
  - *Without album*: tracks that have scrobbles with no album. Suggestions come from the same track's other scrobbles,
    from a MusicBrainz tracklist, and from Deezer and iTunes (see [Album suggestions from Deezer and
    iTunes](#album-suggestions-from-deezer-and-itunes)). A click on a row accepts its suggestion; **Choose…** shows the
    artist's albums, takes a new name, and can set the same album for the artist's other tracks at once. **Accept all
    sure ones** applies every suggestion that does not rest on Deezer or iTunes alone. Names a player writes when it
    knows no album ("Other", "Unknown Album") are not suggested, unless MusicBrainz has such an album.
  - *On compilations*: tracks filed under an album MusicBrainz marks as a compilation ("Greatest Hits", "The Best
    of …"), with the original album suggested from the track's other scrobbles or from MusicBrainz. Only the
    scrobbles under the compilation move.
  - *Singles*: tracks filed under a single that also came out on a full album by the same artist, one card per album.
    An album is offered when at least two of your tracks belong to it, or one when you already have the album. Click
    the card to move them (only the scrobbles filed under the single); **Leave out** keeps a track where it is,
    **Not this album** hides the offer. It uses the MusicBrainz answers already stored, so the list grows with the lookups.
  - *Duplicates*: artists, albums and tracks that differ only by spaces, case, punctuation or "feat.", plus
    very similar names, and albums / tracks that differ only by a remaster or edition tag ("- Remastered 2011",
    "(Deluxe Edition)"), and names MusicBrainz resolved to the same entry (an old band name or alias, a
    transliteration). Groups with a name that only came from Spotify are listed first, with Spotify's spelling
    suggested unless it only adds such a tag. Click the right name and the others are merged into it; **Keep apart**
    leaves one name out, **Not duplicates** hides the group. Nothing is merged without **Apply**.
  - *No MusicBrainz match*: the names MusicBrainz could not find, which are usually typos. Rename, merge or link the
    right page in place; a renamed entry is looked up again.
- **History**: every edit by day, with search, **Undo** / **Redo**. Changes applied together are one entry.

**Replacing from MusicBrainz** (click the MusicBrainz label) fixes an entry that is simply the wrong artist or title: paste
the link of the right MusicBrainz page and FoundFM replaces the entry with what MusicBrainz says, keeping every scrobble.

- *Track*: paste a **recording** page. The track takes MusicBrainz's title and its first credited artist (the one in
  your library when you have that artist, also under another spelling or script), and you pick
  the album from the recording's releases (ordinary albums, EPs and singles first, or no album). Every scrobble of
  the track moves to that artist and album, replacing the old album. If the artist or track is already in your
  library the scrobbles join it, otherwise it is created with its MusicBrainz id.
- *Album*: paste a **release** or **release-group** page. The album takes MusicBrainz's title and id (replacing the
  id it had, for example the one Last.fm tagged, and the release you chose is used as it is); if the page
  belongs to another artist you can also move the album, with the tracks scrobbled on it, to that artist
  (never offered for Various Artists).
- *Artist*: paste an **artist** page. The artist takes MusicBrainz's name and id, and merges into the one already in
  your library if there is one.

A preview shows what will change before anything is saved, and the answer it shows is the data the entry gets: MusicBrainz
is not asked about it a second time. It is one undoable step like any other edit.

**Deleting whole tracks.** In edit mode a click on a row of the Tracks page marks that track (the cover opens it), and
so does a click on a row of an album's tracklist or an artist's top tracks (the name opens it). Mark any number of
tracks, on one page or across pages, then press **Delete…** in the bar at the bottom: the confirmation lists each track
with its total scrobble count (all years, not the period shown) and one rebuild removes them all, undoable in one
click. A track page has **Delete track…** for a single one. The delete covers the plays the track has now; if you play
it again later (Spotify), those plays are new scrobbles and show up as usual. Undo brings the deleted ones back.
After a delete from the track's own page you land on its artist, or on the overview if that was the artist's last track.

Operations: merge (artist, album, track), rename, set / clear album, replace from MusicBrainz, delete scrobble(s) or
whole tracks, change or reset an artist / album image (upload, drag and drop, or a link). Merging tracks carries the
album over: scrobbles without one get the merged track's most scrobbled album.

Your CSV stays untouched. Edits are a log (`data/edits.db`) replayed on top of the CSV at every rebuild, so they
survive a re-export: export again later, replace the CSV, rebuild, and your fixes apply to the new data.
See [docs/architecture.md](docs/architecture.md).

## Spotify scrobbling

Optional. FoundFM scrobbles what you play on Spotify into the same library as your Last.fm export, in two ways:

- **Live**: while the server runs, it asks Spotify for your recently played tracks every 10 minutes
  (`GET /me/player/recently-played`, scope `user-read-recently-played`) and stores each new play.
- **Import**: Spotify only hands out your last 50 plays, so older listening comes from the files Spotify sends on
  request: [Account → Privacy](https://www.spotify.com/account/privacy/) → *Extended streaming history* (it takes up
  to 30 days). Unzip it and add the `Streaming_History_Audio_*.json` files under **Settings → Spotify**, or
  run `python app/spotify.py import <file-or-folder>`.

### Setting it up

Spotify only lets an app read your listening if you register one yourself (free, two minutes):

1. Go to <https://developer.spotify.com/dashboard>, log in, accept the terms, and press **Create app**.
2. Any name and description. **Redirect URI**: `http://127.0.0.1:8790/api/admin/spotify/callback` exactly (use your
   port if you changed it; Spotify accepts `127.0.0.1`, not `localhost`). Under *Which API/SDKs are you planning to
   use?* tick **Web API**. Save.
3. Open the app's **Settings** and copy the **Client ID**. There is no need for the client secret: FoundFM logs in
   with PKCE and never stores one.
4. Put it in `data/config.json` as `"spotify_client_id": "<your client id>"` and restart the server.
5. Open **Settings**, press **Connect Spotify** and agree. You come back to FoundFM, which checks
   right away.

New apps run in Spotify's *Development Mode*: the app owner needs Spotify Premium, and only accounts added under
*User Management* in the app's settings (up to 5) can connect, so add yours there if Connect is refused. Each person
uses their own app; the Client ID is not shared.

### What counts

- **Live**: every play Spotify reports. In practice Spotify lists a track in *recently played* once it has played
  to the end; a track you skip after half a minute did not show up there in a test on a real account
  (December 2026). Those plays are in the streaming history files, so an import later fills them in.
- **Import**: Last.fm's rule. A record counts if it played at least 30 seconds and either at least 4 minutes, or
  to the end (`reason_end` is `trackdone`), or at least half of the track. The files carry no track length, so half
  only works when the length is known from a live poll of the same track or from MusicBrainz; importing again later
  counts records that qualify by then. Podcasts and audiobooks are skipped.
- The scrobble time is when playback **started**, like Last.fm: the file's end time minus the time played. For live
  plays Spotify gives the end time only, so the start is the end minus the track length.

### Duplicates

- A Spotify play with the same artist and track as a CSV scrobble within **3 minutes** is the same play (a
  Spotify-to-Last.fm scrobbler was running); the CSV row is kept. Names are compared with letters and digits only
  and without "feat. …". A live play does not say how long it played, so it may have started anywhere between
  its end minus the track length and its end minus 30 seconds; the 3 minutes are counted from that span.
- The same play seen live and in an imported file is counted once (the imported copy stays). Both know when the
  play ended, so they are matched on the end time.
- Matching is one to one, so playing a track twice in a row keeps both plays.
- A name Spotify spells differently from Last.fm (beyond case, spaces, punctuation and "feat.") becomes a separate
  artist, album or track. Such groups are listed first under **Clean-up → Duplicates**, see
  [Edit mode](#edit-mode).

Spotify scrobbles show a small green dot in the scrobble lists. Edits (merge, rename, set album, replace from MusicBrainz, delete) apply to
them like to any other scrobble, and they survive a rebuild: the raw plays are kept in `data/spotify.db`.

Limits: polling only works while FoundFM is running. 50 plays is about 2 to 3 hours of listening, so if the server
is off longer than that, the plays in between are only recovered by a later history import. Keep the server
running, see [Running in the background](#running-in-the-background). `FOUNDFM_NO_SPOTIFY=1`
switches all Spotify requests off (test instances).

## Playlists

Open **Playlists**. Pick a builder, adjust its rules if you like, press **Build preview**, check
the list, then **Save to Spotify**. Three builders come ready-made; change their rules freely (**Reset to template**
brings the shipped ones back), or press **+ New** for your own.

| Builder | Rules |
| --- | --- |
| **New artists** | 36 tracks, one per artist, by artists with **no scrobbles at all** that are similar to the ones you play most. At most 3 artists through the same seed artist and 6 per genre. Artists saved in the last 8 weeks are left out. |
| **Discovery** | The same, but small artists (200 to 50,000 Deezer fans), two similarity steps away, and none from the last **New artists** preview. |
| **Nostalgia** | 38 tracks you played at least 10 times but not in the last 3 years, at most 2 per artist, shuffled. |

Rules you can set: a period (the last N days, or from / to), minimum and maximum plays in it, "not played for N
days", genres to keep or leave out (MusicBrainz genres; discovery also uses ListenBrainz and Deezer genres), artists
to keep or leave out, size, per-artist and per-genre limits and the order. *Artists I never played* builders also
have: the number of seed artists, artists per seed, a Deezer fan range, one or two similarity steps, "no repeat for N
weeks" and other builders whose artists to leave out. Artists and genres are picked from your library (search, click to
mark); **Leave out** on a preview row adds an artist you never played. Changed rules are kept while you look at other
pages and are saved with **Save rules** or **Build preview**.

How the discovery works: the seed artists are your top 10 plus a random draw from your top 150, weighted by your
plays (all time 40 %, last 12 months 35 %, last 90 days 25 %), so every build is a different mix. Similar artists
come from [ListenBrainz](https://listenbrainz.org) (by MusicBrainz id) and Deezer, the tracks from the artist's Deezer
top tracks. "Never played" is strict: any scrobble of the artist, alone or credited ("A feat. B"), any spelling, and
(with Spotify connected) any artist in your saved tracks or your own playlists counts as known. Requests are slow on
purpose (at most four a second to Deezer, less than one a second to ListenBrainz, 20 per 30 seconds to Spotify) and
the answers are kept (30 days or longer), so the first build takes a few minutes and later ones are quicker.

Saving finds each track on Spotify (Spotify search; karaoke, cover and tribute versions are rejected, the original
wins over live, remix and compilation versions). Tracks Spotify does not have are listed under the preview and left
out. In the preview a click on a found track opens exactly that track in Spotify, so you can listen before
saving. The first save creates a private playlist with the builder's title; later saves **replace its tracks**. FoundFM
only ever changes playlists it created itself, never deletes one, and never touches your Liked Songs or other
playlists. If you delete the playlist in Spotify, the next save creates a new one.

Saving needs the playlist permissions: if you connected Spotify before this feature, the page asks you to
**Reconnect Spotify** once (scrobbling keeps working meanwhile). From the command line, for example from a weekly
scheduled task:

```bash
python app/playlists.py list
python app/playlists.py build new-artists --save
```

`FOUNDFM_NO_DISCOVERY=1` switches the ListenBrainz and Deezer requests of the discovery builders off (test
instances).

## MusicBrainz details

FoundFM can fetch everything MusicBrainz knows about your artists, releases and recordings: genres, tags,
country, formation date, labels, ISRCs, track lengths, credits, links. It runs in the background, most-played
items first, and is resumable.

- It sends **at most one request per second** (hard-coded 1.1 s gap, a single worker, back-off when the server is
  busy). MusicBrainz is a volunteer-run service; please keep it that way.
- MusicBrainz asks every client to identify itself, so you must set `contact` (your e-mail or a URL) in the
  configuration. Without it the lookups stay off and the rest of the app works normally.
- A full library takes days (about 40k lookups for 60k scrobbles, and the server is often busy). The interface
  fills in as results arrive; the ring beside the logo shows progress.
- *Time listened* is the sum of the known track lengths, extrapolated for tracks not looked up yet, and labelled
  as an estimate.
- Raw answers are stored compressed in `data/mb.db`.
- Names are matched, not just searched: an artist is found under an old name or alias, and albums and tracks are
  searched by the artist's MusicBrainz id, so a release credited as "Old Name", "A, B & C" or "A feat. B" still
  counts. A track whose album is already known is taken from that album's tracklist.
- A song usually exists as several MusicBrainz *recordings* (studio, live, remaster, a compilation edit). FoundFM
  takes the one released on the album you scrobbled, else one on an ordinary album / EP / single, so lengths and
  the *About* block belong to the version you listened to. Lookups made before December 2026 picked the first hit
  instead; `python app/mb.py mismatched 50` lists the most-played tracks whose stored recording is not on their
  album, and `python app/mb.py recheck 20` looks the first 20 up again. Stop the server first (recheck refuses to
  run next to it, it would be a second MusicBrainz caller) and keep the number small: with MusicBrainz's frequent
  "busy" answers a track takes 3 to 25 seconds.
- An album is one MusicBrainz *release*, one edition among several (an early 6-track digital release, the full
  album, a deluxe). Last.fm's album id is used when the export has one; otherwise the search takes, of the releases
  with that title, an official ordinary album / EP / single with the most tracks. Either way, if tracks you scrobbled
  from that album are missing from the release, FoundFM looks through the other releases of the same release group
  and switches to the one that has most of them (two more requests, only for such albums). A release you chose with
  the MusicBrainz label in edit mode is kept as it is.

## Album suggestions from Deezer and iTunes

For tracks that never had an album, a background worker asks Deezer and iTunes Search (no keys) for "artist +
track", one track at a time (Deezer at most one request a second, iTunes one every 3.5 seconds), most-scrobbled first,
each track once (cached in `data/ext.db`). A hit counts only when artist and title match. Cyrillic artists are
looked up in iTunes' Russian store, and of several iTunes hits the earliest release wins, so the original album beats
a later "best of".

In *Without album* the sources vote. An album two sources agree on (Deezer + iTunes, or either of them +
the MusicBrainz tracklist) is a full suggestion and part of **Accept all sure ones**; it is filed under the album the library
already has when the names match apart from edition tags. A single Deezer or iTunes hit is shown as "Deezer
only" or "iTunes only" and waits for your click (or **Accept all on this page**). `FOUNDFM_NO_EXT=1` switches the worker off.

## Discogs (optional)

MusicBrainz sometimes has neither the artist nor the album. With a Discogs token, FoundFM asks Discogs about exactly
those: artists and albums whose MusicBrainz lookup found nothing (most scrobbled first), plus any you press
**Refresh data** on. MusicBrainz stays the main source; Discogs never replaces anything MusicBrainz found, it adds what is missing there
(profile, real name, members, styles). For entries MusicBrainz does have, Discogs is asked when you open the page, by
the Discogs link MusicBrainz lists when there is one; the page fills in a few seconds later.

What you get, in the *About* block with a "From Discogs" note: for an artist the profile text, real name, other
names, members or groups and links; for an album the year, label and catalogue number, format, genres and styles,
barcode and the tracklist. Track lengths from the tracklist count towards *Time listened* where MusicBrainz has no
length (while the Discogs lookup is on; remove the token and they no longer count).

Matching is careful. The artist name must be the same (case, spaces and punctuation aside), and for an album the
title too. A Discogs *master* (all versions of an album) is preferred over one release. Several candidates count as
no match, so nothing is guessed. *No MusicBrainz match* in Clean-up shows per entry whether Discogs found it
(✓), found nothing (✗) or found several (?). For the last two, click the Discogs label in
edit mode: it lists the pages with that name, for artists with their number of releases, a
line of the profile (or the first titles) and how many of the releases are in your library. You can also type another spelling or paste a
Discogs link (artist, master or release page). **Match automatically** undoes the choice.

Set it up:

1. Log in at discogs.com (a free account is enough) and open
   [Settings → Developers](https://www.discogs.com/settings/developers).
2. Press **Generate new token** and copy the token.
3. Put it in `data/config.json` as `"discogs_token": "<token>"` (or the variable `FOUNDFM_DISCOGS_TOKEN`) and
   restart FoundFM. It prints "Discogs: looking up artists and albums MusicBrainz has no match for." and
   Clean-up → *No MusicBrainz match* shows a Discogs pill per entry as answers arrive.

The token is a password: it stays in `data/` (git-ignored), is sent only in the `Authorization` header to
api.discogs.com, and never appears in logs or API answers. Without a token nothing is sent to Discogs.

- At most one request every 1.2 seconds (Discogs allows 60 a minute), one worker, a one-minute pause when Discogs'
  `X-Discogs-Ratelimit-Remaining` runs low or it answers 429, and a stop when the token is refused.
- Each artist / album is looked up once in the background; answers are kept in `data/discogs.db`, so a restart
  carries on where it left off. An album takes three requests (search, master, its main release), an artist two.
- Only data Discogs publishes under CC0 is kept (names, notes, dates, formats, labels, tracklists, identifiers,
  links, genres and styles), trimmed to what the page shows. Discogs images are *restricted data* under the
  [API Terms of Use](https://support.discogs.com/hc/en-us/articles/360009334593-API-Terms-of-Use), so FoundFM does
  not use them; covers and pictures still come from the Cover Art Archive and Deezer.
- The terms allow showing Discogs data at most six hours behind Discogs and keeping it only as long as needed. So
  an answer older than six hours is not shown: its page says "Updating from Discogs…", asks again ahead of the
  background lookups and reloads once the new answer is in. For entries MusicBrainz has, an answer that old is dropped (a link you pasted stays).
- As the terms require, Discogs data is shown with "Data provided by Discogs" linking to the Discogs page.
  This application uses Discogs' API but is not affiliated with, sponsored or endorsed by Discogs. 'Discogs' is a
  trademark of Zink Media, LLC.
- `FOUNDFM_NO_DISCOGS=1` switches it off (test instances).

## Deezer fallback

Deezer knows many small and recent artists the other two lack. FoundFM asks it about every artist, album and track
MusicBrainz was asked about, most scrobbled first; a page you open before its turn is asked about at once. No key; one
worker, a request start every 0.25 s at most (Deezer allows 50 per 5 s), answers kept in `data/deezer.db`.

Every field comes from MusicBrainz, else Discogs, else Deezer, else iTunes (tracks only, from the album lookups below),
genres and other names from all of them together; a line below says what was added from where. An entry without genres
shows those of its album, artist or, for an artist, its albums. Links are collected from every source, one per site. Deezer
gives for an artist the number of releases and fans on Deezer and the latest
releases, for an album the release type and date, label, genres, track count, length and UPC, for a
track the length, date, ISRC, album and BPM. An album page shows
Deezer's tracklist with lengths, and those lengths count towards *Time listened* where MusicBrainz and Discogs have
none. An artist MusicBrainz links to a Deezer page is taken from that page (the one with most fans if there are several). Otherwise the
artist name must match exactly (Deezer's artist search, else the artists of a track search); an album is
looked for in that artist's Deezer discography, then in an album search, and its title must match apart from edition
tags (a "Vol. 1" that only one side has is ignored); a track needs the same artist and title, and remixes and live
versions count as other tracks. **Refresh data** asks again.

Several artists can share a name. When another one of that name recorded one of your most played tracks and has more of your
titles than the page in use, the Deezer label shows an orange **?**. Nothing changes by itself: click it to compare, the
suggested page is on top; **Use this page** on the present one settles it too.

A namesake was taken? Click the Deezer label in edit mode: it lists the pages with that name, for artists with their number
of releases and fans, the first titles and how many of them are in your library; whoever recorded your most played track
comes first. You can also type another spelling or paste a Deezer link (from the address bar or the app's Share button).
The chosen page is used from then on, its picture included, and an artist's albums are looked for on it. **Match
automatically** undoes the choice. `FOUNDFM_NO_DEEZER=1` switches the
fallback off (test instances).

## Artwork

Artist pictures come from Deezer: from the page you chose or MusicBrainz links, else the one found by name. Album covers come from the Cover Art Archive by exact MusicBrainz id when one is
known (the release MusicBrainz data is about first, then the id from the export), otherwise from Deezer, matched the
same way as the [Deezer fallback](#deezer-fallback). Images are fetched lazily, cached in `data/img/`, and anything not found shows a
coloured placeholder. Custom images you set in edit mode win over both.

Deezer answers for an artist it has no picture of with a grey silhouette; FoundFM recognises it and shows the
coloured initials instead (silhouettes cached earlier are moved to `data/img/.placeholders/`).

A track shows the cover of the album it was scrobbled on most, and its artist's picture when that album has none.
The track switches to the album's cover as soon as one exists, even if it is found later (the track page waits for
it like for any other refresh, and a borrowed picture is never remembered for good). A *not found* is remembered in
`data/img/` as a `.miss` file so the same lookup is not repeated on every page view; an album with a miss is looked
up again once Cover Art Archive has an id for it that was not known before (it got a MusicBrainz id). A miss
written by an older Deezer matcher is tried once more with the current one, and **Refresh data** forces a new lookup.

## Configuration

Optional. Put a `data/config.json`, or use environment variables (variables win):

```json
{
  "timezone": "Europe/Berlin",
  "timezone_offset_hours": 1,
  "contact": "you@example.com",
  "username": "yourname",
  "csv": "C:/path/to/recenttracks-yourname.csv",
  "port": 8790,
  "spotify_client_id": "<client id of your Spotify app>"
}
```

| Setting | Variable | Default |
| --- | --- | --- |
| `timezone` (IANA name, used by the browser) | `FOUNDFM_TZ` | `UTC` |
| `timezone_offset_hours` (fixed offset for per-day and per-hour statistics) | `FOUNDFM_TZ_OFFSET_HOURS` | `0` |
| `contact` (MusicBrainz User-Agent) | `FOUNDFM_CONTACT` | none, lookups off |
| `username` | `FOUNDFM_USERNAME` | from the CSV file name (only in `/api/summary`, not shown) |
| `csv` | `FOUNDFM_CSV` | newest `recenttracks-*.csv` in the project folder |
| `port` | `FOUNDFM_PORT` | `8790` |
| `spotify_client_id` (see [Spotify scrobbling](#spotify-scrobbling)) | `FOUNDFM_SPOTIFY_CLIENT_ID` | none, Spotify off |
| `spotify_poll_minutes` | `FOUNDFM_SPOTIFY_POLL_MINUTES` | `10` |
| `discogs_token` (see [Discogs](#discogs-optional)) | `FOUNDFM_DISCOGS_TOKEN` | none, Discogs off |
| data folder | `FOUNDFM_DATA` | `./data` |

The offset is fixed, so places with daylight saving time will see statistics shift by an hour for part of the
year.

## Rebuilding and re-exporting

```bash
python app/db.py          # rebuild data/foundfm.db from the CSV + Spotify plays + the edit log
```

To bring in newer scrobbles, export again, replace the CSV, run the command above (or restart the server).
Ids stay stable and your edits are replayed; check **History** for edits that no longer apply.

## Backups

`data/foundfm.db` and the artwork cache are derived and can be rebuilt. These cannot, so copy them regularly:

| File | Why |
| --- | --- |
| `recenttracks-<user>.csv` | your Last.fm history (the exporter may stop working) |
| `data/edits.db` | every edit you made |
| `data/ids.db` | stable ids; without it MusicBrainz data and custom images no longer match |
| `data/spotify.db` | Spotify plays; Spotify will not hand out old live plays again |
| `data/ext.db` | Deezer / iTunes answers; rebuildable, but at one track every few seconds it takes hours |
| `data/mb.db` | MusicBrainz answers; rebuildable, but that takes days at one request per second |
| `data/discogs.db` | Discogs answers and the Discogs links you set; the links cannot be rebuilt |
| `data/deezer.db` | Deezer answers and the Deezer pages you chose; the choices cannot be rebuilt |
| `data/playlists.db` | your playlist builders, the ids of the Spotify playlists FoundFM created, and which artists it showed when |
| `data/img/custom/` | images you set in edit mode |
| `data/config.json`, `data/spotify.token.json` | settings and the Spotify login (or just connect again) |

Copy the SQLite files with SQLite's backup API (`sqlite3 data/edits.db ".backup backups/edits.db"` or Python's
`Connection.backup`) rather than a plain file copy while the server runs. `backups/` is git-ignored, so a dated
backup folder inside the project never gets committed.

## Running in the background

Spotify polling needs the server running. Start it with your system's autostart (Task Scheduler at logon on
Windows, a `systemd --user` service on Linux, a LaunchAgent on macOS) and let it restart the server if it exits.
Run only one instance per data folder and port. `service/` is git-ignored for such local start-up scripts.

## Tests

```bash
python -m unittest discover -s tests          # edit-log engine, search, clean-up queues, Spotify, playlists (all fakes)
```

`tests/e2e_admin.py` exercises the admin API against a **throwaway instance**; its header explains how to start
one. Never run it against your real data folder.

## Files

```
app/server.py       HTTP server, read API, images, admin routes
app/db.py           CSV -> SQLite, replays the edit log, stable ids
app/edits.py        edit log, undo, rebuild
app/admin.py        edit requests, clean-up queues, custom images
app/activity.py     what the lookups ask about now and found last
app/mb.py           MusicBrainz harvester (1 request per second), recording re-check
app/links.py        one link per site from every source, for the logos in About
app/ext.py          Deezer / iTunes album lookups for tracks without an album
app/discogs.py      Discogs fallback for artists / albums MusicBrainz has no match for (needs a token)
app/deezer.py       Deezer fallback for artists / albums neither has, and the Deezer matcher behind artwork
app/spotify.py      Spotify scrobbling: login, recently-played poller, streaming history import
app/playlists.py    playlist builders: rules, discovery (ListenBrainz, Deezer), Spotify matching and saving
app/config.py       settings
app/static/         the web app (index.html, app.js, lookups.js, admin.js, cleanup.js, controls.js, playlists.js, style.css)
tests/              unit tests and the admin end-to-end check
docs/architecture.md
AGENTS.md           instructions for an AI agent handling an export
data/               your private library (git-ignored, never commit it)
backups/, service/  local backups and start-up scripts (git-ignored)
```

## Privacy

All data stays in `data/`, the CSV and `backups/`, all git-ignored; what you choose in the interface (period, views,
marks) is kept in your browser. The only outgoing requests are to musicbrainz.org
(names, the MusicBrainz ids of links you paste, and your `contact`), coverartarchive.org / archive.org (MusicBrainz ids), and api.deezer.com (artist and
album names for artwork and for entries MusicBrainz has no match for, and artist and track names of tracks without an album or after **Refresh data** on a track), and
itunes.apple.com (artist and track names, in the same cases). With a Discogs token, also api.discogs.com (the names
of artists and albums MusicBrainz has no match for and of those whose page you open, the Discogs ids of links you paste, and the token). With Spotify connected, also accounts.spotify.com (login and token refresh) and api.spotify.com
(your recently played tracks); the Spotify tokens are kept in `data/spotify.token.json`. Building a playlist also
asks api.deezer.com and api.listenbrainz.org / labs.api.listenbrainz.org (names and MusicBrainz ids of your top
artists and of the artists found through them; its preview loads the found tracks' covers from Deezer), and api.spotify.com (track searches, your saved tracks and
playlists, and creating / filling FoundFM's own playlists when you save). Nothing is sent when you
only browse already-cached pages; a ▶ button opens open.spotify.com with the names in the search link, only when you
click it. The server refuses requests with a foreign
`Host` header and requires a local token for every write.

## License

MIT, see [LICENSE](LICENSE). Site logos are from [Simple Icons](https://simpleicons.org) (CC0); they are
trademarks of their owners.
