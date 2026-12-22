"""FoundFM: the links of an artist, album or track from every source, one per site, known sites first."""
import urllib.parse

# site key (= icon in static/icons.js), name, its domains; in the order of the page
SITES = [
    ("musicbrainz", "MusicBrainz", "musicbrainz.org"), ("spotify", "Spotify", "spotify.com"),
    ("applemusic", "Apple Music", "music.apple.com itunes.apple.com"), ("deezer", "Deezer", "deezer.com"),
    ("tidal", "TIDAL", "tidal.com"), ("youtubemusic", "YouTube Music", "music.youtube.com"),
    ("youtube", "YouTube", "youtube.com youtu.be"), ("soundcloud", "SoundCloud", "soundcloud.com"),
    ("bandcamp", "Bandcamp", "bandcamp.com"), ("beatport", "Beatport", "beatport.com"),
    ("traxsource", "Traxsource", "traxsource.com"), ("audiomack", "Audiomack", "audiomack.com"),
    ("amazon", "Amazon", "amazon.com amazon.co.uk amazon.de amazon.fr amazon.it amazon.es amazon.co.jp amazon.ca"),
    ("official", "Official site", ""), ("discogs", "Discogs", "discogs.com"), ("lastdotfm", "Last.fm", "last.fm"),
    ("genius", "Genius", "genius.com"), ("wikipedia", "Wikipedia", "wikipedia.org"),
    ("wikidata", "Wikidata", "wikidata.org"), ("imdb", "IMDb", "imdb.com"), ("songkick", "Songkick", "songkick.com"),
    ("bandsintown", "Bandsintown", "bandsintown.com"), ("instagram", "Instagram", "instagram.com"),
    ("facebook", "Facebook", "facebook.com"), ("x", "X", "twitter.com x.com"), ("tiktok", "TikTok", "tiktok.com"),
    ("threads", "Threads", "threads.com threads.net"), ("bluesky", "Bluesky", "bsky.app"), ("vk", "VK", "vk.com vk.ru"),
    ("telegram", "Telegram", "t.me"), ("twitch", "Twitch", "twitch.tv"), ("patreon", "Patreon", "patreon.com"),
    ("reddit", "Reddit", "reddit.com"), ("tumblr", "Tumblr", "tumblr.com"), ("myspace", "Myspace", "myspace.com"),
]
# sites without an icon that have a better name than their domain
NAMES = {"qobuz.com": "Qobuz", "allmusic.com": "AllMusic", "rateyourmusic.com": "Rate Your Music", "setlist.fm": "setlist.fm",
         "musixmatch.com": "Musixmatch", "whosampled.com": "WhoSampled", "ra.co": "Resident Advisor", "imvdb.com": "IMVDb",
         "junodownload.com": "Juno Download", "secondhandsongs.com": "SecondHandSongs", "bbc.co.uk": "BBC",
         "7digital.com": "7digital", "viaf.org": "VIAF", "worldcat.org": "WorldCat", "napster.com": "Napster",
         "pandora.com": "Pandora"}
GONE = {"play.google.com", "plus.google.com", "purevolume.com", "commons.wikimedia.org"}   # closed, or only a picture
OTHERS = 12   # links without an icon at most: a famous artist has dozens of library catalogues
_ORDER = {key: i for i, (key, _n, _d) in enumerate(SITES)}
_BY_DOMAIN = {d: (key, name) for key, name, domains in SITES for d in domains.split()}


def _site(url, official=False):
    """-> (site key or None, name, domain), or None for what is not worth showing."""
    try:
        u = urllib.parse.urlsplit(url or "")
        host = (u.hostname or "").removeprefix("www.")
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not host or host in GONE:
        return None
    parts = host.split(".")
    for i in range(len(parts) - 1):   # the longest domain that is known
        d = ".".join(parts[i:])
        if d in _BY_DOMAIN:
            return (*_BY_DOMAIN[d], d)
        if d in NAMES:
            return None, NAMES[d], d
    return ("official", "Official site", host) if official else (None, host, host)


def collect(*sources):
    """sources: lists of {url, type?}, the most trusted first. -> [{site, name, url}]: one link per site, the first one
    wins; `site` is None where there is no icon, those come last."""
    out = {}
    for links in sources:
        for li in links or []:
            s = _site(li.get("url"), li.get("type") == "official homepage")
            if s:
                out.setdefault(s[0] or s[1], {"site": s[0], "name": s[1], "url": li["url"]})
    known = sorted((li for li in out.values() if li["site"]), key=lambda li: _ORDER[li["site"]])
    named = set(NAMES.values())
    return known + sorted((li for li in out.values() if not li["site"]), key=lambda li: li["name"] not in named)[:OTHERS]
