"""What the lookup workers (MusicBrainz, Discogs, Deezer, iTunes) ask about right now, and what they found last.
In memory only, shared by the workers; the read side is /api/lookups."""
import collections
import threading
import time

_lock = threading.Lock()
_now = {}                                  # worker -> the entity it asks about
_recent = collections.deque(maxlen=12)     # finished lookups, newest first


def begin(worker, kind, lid, name, artist="", source=None):
    with _lock:
        _now[worker] = {"source": source or worker, "kind": kind, "id": lid, "name": name, "artist": artist or ""}


def end(worker, found):
    with _lock:
        it = _now.pop(worker, None)
        if it:
            _recent.appendleft({**it, "found": bool(found), "ts": int(time.time())})


def idle(worker):
    """The worker has nothing to do. (After a failed lookup the entity stays until the next one begins.)"""
    with _lock:
        _now.pop(worker, None)


def now(worker):
    with _lock:
        return dict(_now[worker]) if worker in _now else None


def recent():
    with _lock:
        return list(_recent)
