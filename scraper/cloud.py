"""Supabase (Postgres): the online copy of the agent's database.

The dashboard works on the fast local file (data/leads.db). Every table is mirrored to Supabase and kept
up to date while the dashboard runs (only tables that changed are sent). If the laptop is lost,
`restore` rebuilds the local file from Supabase.

    .venv/bin/python -m scraper.cloud sync      # copy everything to Supabase now
    .venv/bin/python -m scraper.cloud check     # compare row counts, local vs Supabase
    .venv/bin/python -m scraper.cloud restore   # rebuild data/leads.db from Supabase (keeps a backup)

Needs DATABASE_URL in .env (Supabase > Connect > Session pooler URI). The link is never printed.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

PG_TYPE = {"INTEGER": "BIGINT", "REAL": "DOUBLE PRECISION", "TEXT": "TEXT", "BLOB": "BYTEA"}
STATE = {"last_sync": None, "error": None, "tables": 0, "rows": 0}
_HASHES: dict[str, str] = {}          # table -> fingerprint of what Supabase already has
_READY: set = set()                   # (table, columns) already set up in Supabase this session


class CloudError(Exception):
    pass


def url() -> str:
    return os.environ.get("DATABASE_URL", "").strip()


def enabled() -> bool:
    return url().startswith(("postgres://", "postgresql://"))


def _safe(e: Exception) -> str:
    """Error text without the connection link or password."""
    msg = str(e).split("\n")[0]
    u = url()
    if u:
        msg = msg.replace(u, "<link>")
        if ":" in u and "@" in u:
            pw = u.split("://", 1)[-1].split(":", 1)[-1].rsplit("@", 1)[0]
            for part in {pw, *pw.split("%40")} - {""}:
                msg = msg.replace(part, "<password>")
    return f"{e.__class__.__name__}: {msg[:200]}"


def connect():
    import psycopg
    if not enabled():
        raise CloudError("DATABASE_URL is not set in .env")
    try:
        return psycopg.connect(url(), connect_timeout=15, prepare_threshold=None)
    except Exception as e:
        raise CloudError(f"Could not connect to Supabase ({_safe(e)})") from None


def online_copy(pg) -> str | None:
    """The address of the online copy when it is the active one ('' if it has no address), else None."""
    if pg.execute("SELECT to_regclass('public.agent_host')").fetchone()[0] is None:
        return None
    row = pg.execute("SELECT url FROM agent_host WHERE id=1").fetchone()
    return (row[0] or "") if row else None


def _tables(lite) -> list[str]:
    return [r[0] for r in lite.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def _columns(lite, table: str) -> list[tuple[str, str, bool]]:
    """(name, postgres type, is primary key) for each column."""
    out = []
    for _, name, typ, _, _, pk in lite.execute(f'PRAGMA table_info("{table}")'):
        base = (typ or "TEXT").split("(")[0].split()[0].upper()
        out.append((name, PG_TYPE.get(base, "TEXT"), bool(pk)))
    return out


def _ensure_table(pg, table: str, cols) -> None:
    """Create the table in Supabase, and add any column the local file has gained since.
    Runs once per table per session (each step is a round trip to the server)."""
    key = (table, tuple(c for c, _, _ in cols))
    if key in _READY:
        return
    pks = [c for c, _, pk in cols if pk]
    defs = ", ".join(f'"{c}" {t}' for c, t, _ in cols)
    pkey = f', PRIMARY KEY ({", ".join(chr(34) + c + chr(34) for c in pks)})' if pks else ""
    pg.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ({defs}{pkey})')
    # Supabase serves the public schema over its web API. Row Level Security with no policies means the
    # API cannot read or change these rows; our direct database connection (table owner) still can.
    pg.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
    have = {r[0] for r in pg.execute("SELECT column_name FROM information_schema.columns "
                                     "WHERE table_schema='public' AND table_name=%s", (table,))}
    for c, t, _ in cols:
        if c not in have:
            pg.execute(f'ALTER TABLE "{table}" ADD COLUMN "{c}" {t}')
    _READY.add(key)


def _fingerprint(rows) -> str:
    h = hashlib.sha1()
    for r in rows:
        h.update(repr(tuple(r)).encode())
    return h.hexdigest()


def sync(db_path, force: bool = False) -> dict:
    """Mirror every changed table to Supabase. Each table is replaced in one transaction,
    so anyone looking at Supabase never sees half a table."""
    lite = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    try:
        todo = []
        for t in _tables(lite):
            cols = _columns(lite, t)
            names = [c for c, _, _ in cols]
            order = ", ".join(f'"{c}"' for c, _, pk in cols if pk) or "rowid"
            rows = lite.execute(f'SELECT {", ".join(chr(34) + n + chr(34) for n in names)} FROM "{t}" ORDER BY {order}').fetchall()
            fp = _fingerprint(rows) + str(names)
            if force or _HASHES.get(t) != fp:
                todo.append((t, cols, names, rows, fp))
    finally:
        lite.close()
    if not todo:
        STATE.update(last_sync=_now(), error=None)
        return {"changed": 0}
    sent = 0
    try:
        with connect() as pg:
            from . import host
            if not host.hosted() and online_copy(pg) is not None:
                raise CloudError("The online copy is active, so this computer does not write to Supabase.")
            for t, cols, names, rows, fp in todo:
                with pg.transaction():
                    _ensure_table(pg, t, cols)
                    pg.execute(f'DELETE FROM "{t}"')
                    if rows:
                        cur = pg.cursor()
                        with cur.copy(f'COPY "{t}" ({", ".join(chr(34) + n + chr(34) for n in names)}) FROM STDIN') as cp:
                            for r in rows:
                                cp.write_row(r)
                _HASHES[t] = fp
                sent += len(rows)
    except CloudError as e:
        STATE["error"] = str(e)
        raise
    except Exception as e:
        STATE["error"] = f"Supabase sync failed ({_safe(e)})"
        raise CloudError(STATE["error"]) from None
    STATE.update(last_sync=_now(), error=None, tables=len(todo), rows=sent)
    return {"changed": len(todo), "rows": sent}


def counts(db_path) -> list[tuple[str, int, int | None]]:
    """(table, rows here, rows in Supabase)."""
    lite = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    local = {t: lite.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in _tables(lite)}
    lite.close()
    with connect() as pg:
        remote = {}
        for t in local:
            try:
                remote[t] = pg.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
            except Exception:
                pg.rollback()
                remote[t] = None
    return [(t, local[t], remote[t]) for t in local]


def restore(db_path) -> str:
    """Rebuild the local database from Supabase. The current file is kept as a backup first."""
    db_path = Path(db_path)
    backup = db_path.with_name(f"{db_path.stem}.before-restore-{datetime.now():%Y%m%d-%H%M%S}.db")
    if db_path.exists():
        src = sqlite3.connect(db_path)
        dst = sqlite3.connect(backup)
        src.backup(dst)
        src.close(); dst.close()
    lite = sqlite3.connect(db_path)
    with connect() as pg:
        tables = [r[0] for r in pg.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema='public' ORDER BY table_name")]
        local = set(_tables(lite))
        for t in tables:
            cols = pg.execute("""SELECT column_name FROM information_schema.columns
                                 WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position""", (t,)).fetchall()
            names = [c[0] for c in cols]
            rows = pg.execute(f'SELECT {", ".join(chr(34) + n + chr(34) for n in names)} FROM "{t}"').fetchall()
            if t not in local:
                continue          # the app creates its own tables; only fill the ones it knows
            have = {r[1] for r in lite.execute(f'PRAGMA table_info("{t}")')}
            keep = [n for n in names if n in have]
            idx = [names.index(n) for n in keep]
            lite.execute(f'DELETE FROM "{t}"')
            lite.executemany(f'INSERT INTO "{t}" ({", ".join(chr(34) + n + chr(34) for n in keep)}) VALUES ({", ".join("?" * len(keep))})',
                             [tuple(r[i] for i in idx) for r in rows])
    lite.commit()
    lite.close()
    _HASHES.clear()
    _READY.clear()
    return str(backup)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def main(argv: list[str]) -> int:
    from .config import Settings, load_env
    load_env()
    db = Settings.from_env().db_path
    cmd = (argv or ["check"])[0]
    try:
        if cmd == "sync":
            t = time.time()
            r = sync(db, force=True)
            print(f"Copied {r.get('rows', 0)} rows in {r['changed']} tables to Supabase ({time.time() - t:.1f}s).")
        elif cmd == "check":
            ok = True
            for t, here, there in counts(db):
                same = here == there
                ok &= same
                print(f"{'✓' if same else '✗'} {t:20} here {here:5}   Supabase {there if there is not None else '-':>5}")
            print("Everything matches." if ok else "Some tables differ: run sync.")
        elif cmd == "restore":
            print("Restored from Supabase. Previous file kept as:", restore(db))
        else:
            print(__doc__)
            return 2
    except CloudError as e:
        print(e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
