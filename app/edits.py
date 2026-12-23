"""FoundFM: the edit log. Every manual change is an operation in data/edits.db; the library is rebuilt from
the untouched CSV with the active operations replayed on top (see db.build). Undo = mark the op undone."""
import json
import secrets
import sqlite3
import threading
import time

import db as dbmod

EDITS_DB = dbmod.DATA / "edits.db"
TOKEN_FILE = dbmod.DATA / "admin.token"
_lock = threading.Lock()


def _c():
    dbmod.DATA.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(EDITS_DB, timeout=15)
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE IF NOT EXISTS ops (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, type TEXT NOT NULL,
            payload TEXT NOT NULL, label TEXT NOT NULL, undone INTEGER NOT NULL DEFAULT 0, status TEXT);
        CREATE TABLE IF NOT EXISTS dismissed (kind TEXT NOT NULL, gkey TEXT NOT NULL, PRIMARY KEY (kind, gkey));
    """)
    return c


def token():
    """Secret that writes must carry. Only same-origin JS can read it (GET without CORS + Host check)."""
    if not TOKEN_FILE.exists():
        dbmod.DATA.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(secrets.token_hex(16))
    return TOKEN_FILE.read_text().strip()


def add(ops):
    """ops: [(type, payload dict, label)] -> list of new op ids."""
    with _lock:
        c = _c()
        ids, now = [], int(time.time())   # one time for the whole batch: the history shows it as one entry
        for typ, payload, label in ops:
            cur = c.execute("INSERT INTO ops(ts, type, payload, label) VALUES (?,?,?,?)",
                            (now, typ, json.dumps(payload, ensure_ascii=False), label))
            ids.append(cur.lastrowid)
        c.commit()
        c.close()
    return ids


def get(op_ids):
    """The operations with these ids -> [(type, payload, label)]."""
    c = _c()
    rows = [c.execute("SELECT type, payload, label FROM ops WHERE id = ?", (i,)).fetchone() for i in op_ids]
    c.close()
    return [(r["type"], json.loads(r["payload"]), r["label"]) for r in rows if r]


def active():
    c = _c()
    rows = []
    for r in c.execute("SELECT id, type, payload, ts FROM ops WHERE undone = 0 ORDER BY id"):
        p = json.loads(r["payload"])
        if r["type"] == "hide" and p.get("ts") is None and p.get("until") is None:
            p["until"] = r["ts"]   # a whole-track delete made before the cut-off existed: it covers what existed when it was made
        rows.append({"id": r["id"], "type": r["type"], "payload": p})
    c.close()
    return rows


def history():
    c = _c()
    rows = [{"id": r["id"], "ts": r["ts"], "type": r["type"], "label": r["label"], "undone": bool(r["undone"]),
             "status": r["status"]} for r in c.execute("SELECT * FROM ops ORDER BY id DESC LIMIT 5000")]
    c.close()
    return rows


def set_undone(op_ids, flag):
    """One op id or several -> how many exist. The caller rebuilds once."""
    ids = [op_ids] if isinstance(op_ids, int) else list(op_ids)
    with _lock:
        c = _c()
        n = sum(c.execute("UPDATE ops SET undone = ? WHERE id = ?", (1 if flag else 0, i)).rowcount for i in ids)
        c.commit()
        c.close()
    return n


def dismiss(kind, gkey, back=False):
    c = _c()
    c.execute("DELETE FROM dismissed WHERE kind = ? AND gkey = ?" if back else "INSERT OR IGNORE INTO dismissed VALUES (?,?)",
              (kind, gkey))
    c.commit()
    c.close()


def dismissed(kind):
    c = _c()
    out = {r[0] for r in c.execute("SELECT gkey FROM dismissed WHERE kind = ?", (kind,))}
    c.close()
    return out


_rebuild_lock = threading.Lock()


def rebuild():
    """Rebuild the library from the CSV + active ops and record each op's outcome."""
    with _rebuild_lock:
        stats = dbmod.build(dbmod.DEFAULT_CSV, dbmod.DB_PATH, active())
        c = _c()
        c.executemany("UPDATE ops SET status = ? WHERE id = ?", [(v, k) for k, v in stats["op_status"].items()])
        c.execute("UPDATE ops SET status = NULL WHERE undone = 1")
        c.commit()
        c.close()
    return stats
