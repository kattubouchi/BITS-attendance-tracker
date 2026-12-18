"""
Tiny database layer with two interchangeable backends:

* Local development: a plain SQLite file (attendance.db).
* Production (Vercel): Turso — hosted SQLite — spoken to over its HTTP API.
  Vercel's filesystem is read-only and wiped between requests, so a local
  SQLite file cannot persist there. Turso keeps the exact same SQL/schema.

Backend is picked by environment variables:
    TURSO_DATABASE_URL  e.g. libsql://attendance-yourname.turso.io
    TURSO_AUTH_TOKEN    database token from `turso db tokens create ...`

API (identical for both):
    batch([(sql, args), ...]) -> [Result, ...]   one network round trip on Turso
    query(sql, args)          -> [dict, ...]
    one(sql, args)            -> dict | None
    execute(sql, args)        -> Result (lastrowid, rowcount)
"""
import base64
import os
import sqlite3

TURSO_URL = os.environ.get("TURSO_DATABASE_URL", "").strip()
TURSO_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
SQLITE_PATH = os.environ.get("SQLITE_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "attendance.db"
)


class IntegrityError(Exception):
    """Raised for UNIQUE/CHECK constraint violations on either backend."""


class Result:
    __slots__ = ("rows", "lastrowid", "rowcount")

    def __init__(self, rows, lastrowid=None, rowcount=0):
        self.rows, self.lastrowid, self.rowcount = rows, lastrowid, rowcount


# ---------------------------------------------------------------- local SQLite
def _local_batch(stmts):
    con = sqlite3.connect(SQLITE_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        out = []
        for sql, args in stmts:
            cur = con.execute(sql, tuple(args))
            out.append(Result([dict(r) for r in cur.fetchall()], cur.lastrowid, cur.rowcount))
        con.commit()  # whole batch is one transaction locally
        return out
    except sqlite3.IntegrityError as e:
        con.rollback()
        raise IntegrityError(str(e)) from e
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


# ---------------------------------------------------------------- Turso (HTTP)
_http = None


def _turso_arg(v):
    if v is None:
        return {"type": "null"}
    if isinstance(v, bool):
        v = int(v)
    if isinstance(v, int):
        return {"type": "integer", "value": str(v)}
    if isinstance(v, float):
        return {"type": "float", "value": v}
    return {"type": "text", "value": str(v)}


def _turso_val(v):
    t = v.get("type")
    if t == "null":
        return None
    if t == "integer":
        return int(v["value"])
    if t == "float":
        return float(v["value"])
    if t == "blob":
        return base64.b64decode(v.get("base64", ""))
    return v.get("value")


def _turso_batch(stmts):
    global _http
    if _http is None:  # reuse one keep-alive connection per warm serverless instance
        import requests

        _http = requests.Session()
        _http.headers["Authorization"] = f"Bearer {TURSO_TOKEN}"
    base = TURSO_URL.replace("libsql://", "https://", 1).rstrip("/")
    reqs = [
        {"type": "execute", "stmt": {"sql": sql, "args": [_turso_arg(a) for a in args]}}
        for sql, args in stmts
    ]
    reqs.append({"type": "close"})
    resp = _http.post(f"{base}/v2/pipeline", json={"requests": reqs}, timeout=15)
    resp.raise_for_status()
    out = []
    for res in resp.json()["results"][: len(stmts)]:
        if res.get("type") != "ok":
            msg = (res.get("error") or {}).get("message", "database error")
            if "constraint" in msg.lower():
                raise IntegrityError(msg)
            raise RuntimeError(msg)
        rs = res["response"]["result"]
        cols = [c["name"] for c in rs["cols"]]
        rows = [dict(zip(cols, (_turso_val(v) for v in row))) for row in rs["rows"]]
        lid = rs.get("last_insert_rowid")
        out.append(Result(rows, int(lid) if lid is not None else None, rs.get("affected_row_count", 0)))
    return out


# ---------------------------------------------------------------- public API
def batch(stmts):
    stmts = [(s, tuple(a)) for s, a in stmts]
    return _turso_batch(stmts) if TURSO_URL else _local_batch(stmts)


def query(sql, args=()):
    return batch([(sql, args)])[0].rows


def one(sql, args=()):
    rows = query(sql, args)
    return rows[0] if rows else None


def execute(sql, args=()):
    return batch([(sql, args)])[0]


def _upgrade():
    """Add columns that databases created by an earlier version don't have yet."""
    try:
        query("SELECT cancelled FROM attendance LIMIT 0")
        return
    except Exception:  # column missing (a real outage will raise again just below)
        pass
    try:
        execute("ALTER TABLE attendance ADD COLUMN cancelled INTEGER NOT NULL DEFAULT 0")
    except Exception as e:
        if "duplicate column" not in str(e).lower():  # another instance just added it
            raise


def init_schema(path):
    """Run schema.sql (all statements are IF NOT EXISTS, so this is idempotent)."""
    with open(path, encoding="utf-8") as f:
        # drop "--" comments first (they may contain ';'), then split into statements
        code = "\n".join(line.split("--", 1)[0] for line in f.read().splitlines())
    stmts = [(s.strip(), ()) for s in code.split(";") if s.strip()]
    batch(stmts)
    _upgrade()
    if not TURSO_URL:
        con = sqlite3.connect(SQLITE_PATH)
        con.execute("PRAGMA journal_mode=WAL")
        con.close()
