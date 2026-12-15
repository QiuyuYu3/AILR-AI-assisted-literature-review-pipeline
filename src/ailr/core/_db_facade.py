"""Connection facade: a sqlite3-shaped wrapper over a SQLAlchemy Engine, plus row helpers."""

import json
import re
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from functools import lru_cache

from sqlalchemy import Integer, create_engine, event, make_url, text
from sqlalchemy.exc import IntegrityError as _SAIntegrityError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as _SAPoolTimeout

from ailr.core._db_schema import metadata
from ailr.core.pdf_paths import stored_path
from ailr.core.source import Source

# ── Connection facade ───────────────────────────────────────────────────────
_QMARK = re.compile(r"\?")


@lru_cache(maxsize=1024)
def _translate_qmarks(sql: str) -> str:
    """`?` -> :p0, :p1, ... left to right. Cached: the same statements run over and over,
    and the regex pass is pure string work."""
    counter = {"i": 0}

    def _sub(_m):
        n = counter["i"]
        counter["i"] += 1
        return f":p{n}"

    return _QMARK.sub(_sub, sql)


def _qmark_to_named(sql: str, params):
    """Translate sqlite3-style `?` placeholders into SQLAlchemy named params.

    The codebase has no literal `?` inside SQL strings (verified), so a positional
    left-to-right substitution is safe (works for CTEs too — order is textual).
    """
    if isinstance(params, dict):
        return sql, params
    if params is None:
        params = ()
    seq = list(params) if isinstance(params, (list, tuple)) else [params]
    return _translate_qmarks(sql), {f"p{j}": v for j, v in enumerate(seq)}


class _Result:
    """Buffered result with the slice of the sqlite3 cursor API the codebase uses."""

    __slots__ = ("_rows", "_keys", "lastrowid", "rowcount", "_i")

    def __init__(self, rows=None, keys=None, lastrowid=None, rowcount=-1):
        self._rows = rows if rows is not None else []
        self._keys = keys or []
        self.lastrowid = lastrowid
        self.rowcount = rowcount
        self._i = 0

    def fetchone(self):
        if self._i < len(self._rows):
            r = self._rows[self._i]
            self._i += 1
            return r
        return None

    def fetchall(self):
        out = self._rows[self._i:]
        self._i = len(self._rows)
        return out

    def keys(self):
        return list(self._keys)

    @property
    def description(self):  # raw_table reads d[0] for column names
        return [(k,) for k in self._keys]

    def __iter__(self):
        return iter(self.fetchall())


_INSERT_OR_IGNORE_RE = re.compile(r"^(\s*)INSERT\s+OR\s+IGNORE\s+INTO", re.IGNORECASE)
_INSERT_TABLE_RE = re.compile(r'^\s*INSERT\s+INTO\s+"?(\w+)"?', re.IGNORECASE)
_ID_TABLES: set | None = None


@lru_cache(maxsize=1024)
def _prepare_sql(sql: str) -> tuple[str, bool, bool]:
    """Make a hand-written statement dialect-agnostic. Returns (sql, want_id, is_write):
    - 'INSERT OR IGNORE INTO' → 'INSERT INTO ... ON CONFLICT DO NOTHING' (SQLite + Postgres).
    - INSERT into an integer-id-PK table gets 'RETURNING id' appended so the new id is
      available without cursor.lastrowid (which Postgres/psycopg doesn't provide).
    Cached: pure string work, and the same statements run over and over."""
    global _ID_TABLES
    if _ID_TABLES is None:
        _ID_TABLES = {
            t.name for t in metadata.tables.values()
            if "id" in t.c and t.c["id"].primary_key and isinstance(t.c["id"].type, Integer)
        }
    on_conflict = False
    if _INSERT_OR_IGNORE_RE.match(sql):
        sql = _INSERT_OR_IGNORE_RE.sub(r"\1INSERT INTO", sql, count=1)
        on_conflict = True
    upper = sql.lstrip().upper()
    is_write = upper.startswith(("INSERT", "UPDATE", "DELETE", "REPLACE"))
    want_id = False
    if upper.startswith("INSERT") and "RETURNING" not in upper:
        m = _INSERT_TABLE_RE.match(sql)
        if m and _ID_TABLES and m.group(1) in _ID_TABLES:
            want_id = True
    if on_conflict:
        sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
    if want_id:
        sql = sql.rstrip().rstrip(";") + " RETURNING id"
    return sql, want_id, is_write


_DISCONNECT_MARKERS = (
    "server closed the connection",
    "consuming input failed",
    "connection already closed",
    "ssl connection has been closed",
    "terminating connection",
    "eof detected",
)


def _is_disconnect(e) -> bool:
    """Whether a SQLAlchemyError signals a dropped connection (vs. a real query error)."""
    if getattr(e, "connection_invalidated", False):
        return True
    msg = str(e).lower()
    return any(m in msg for m in _DISCONNECT_MARKERS)


def _coerce_row(mapping) -> dict:
    """Row as a plain dict, with datetime/date coerced to strings and Decimal to float, so the rest
    of the codebase sees the same types regardless of dialect (Postgres returns datetime objects,
    and AVG over an integer column as a Decimal, which json.dumps refuses)."""
    return {
        k: (v.isoformat(sep=" ") if isinstance(v, (datetime, date)) else float(v) if isinstance(v, Decimal) else v)
        for k, v in mapping.items()
    }


class _EngineConn:
    """A sqlite3.Connection-shaped facade over a SQLAlchemy Engine.

    Keeps the existing call shape (`conn.execute(sql, params).fetchone()`,
    `conn.commit()`, `cur.lastrowid`) working unchanged while routing through
    SQLAlchemy. Each thread gets its own AUTOCOMMIT connection, so one statement costs
    one round trip; anything that needs several writes to land together MUST use the
    explicit `transaction()` context, which opens its own non-autocommit connection.
    Consecutive statements on the thread connection are NOT atomic, and `commit()` on
    it does nothing — it is kept only so the sqlite3-shaped call sites still read right.
    """

    def __init__(self, engine):
        self._engine = engine
        self._tls = threading.local()
        # Thread -> its held connection. A dead thread's connection returns to the pool only
        # when the garbage collector gets to it, and SQLAlchemy connection objects sit in
        # reference cycles, so refcounting alone does not do it. The web server runs one thread
        # per HTTP connection, so without an explicit reap the pool runs dry.
        self._held: dict = {}
        self._held_lock = threading.Lock()
        self._fresh_pool_after_idle = engine.dialect.name == "postgresql"  # pooled connections die unnoticed in a laptop sleep
        self._last_used = time.time()  # wall clock: macOS stops the monotonic clock during sleep
        _LIVE_FACADES.add(self)

    def renew_pool(self):
        """Drop every idle pooled connection; a request already waiting on a dead one still has to time out."""
        self._engine.dispose()  # closes them without waiting on the other end

    def _renew_pool_if_idle(self):
        now = time.time()
        if self._fresh_pool_after_idle and now - self._last_used > _IDLE_POOL_RESET_SECONDS:
            self.renew_pool()
        self._last_used = now

    def _thread_conn(self):
        c = getattr(self._tls, "conn", None)
        if c is None or c.closed:
            self._renew_pool_if_idle()
            self._reap_dead_threads()
            # Without AUTOCOMMIT every standalone statement costs three round trips
            # (implicit BEGIN, the statement, then ROLLBACK/COMMIT) instead of one:
            # ~210ms vs ~70ms against a remote Postgres such as Neon.
            c = self._engine.connect().execution_options(isolation_level="AUTOCOMMIT")
            self._tls.conn = c
            with self._held_lock:
                self._held[threading.current_thread()] = c
        return c

    def _reap_dead_threads(self) -> int:
        with self._held_lock:
            dead = [(t, c) for t, c in self._held.items() if not t.is_alive()]
            for t, _ in dead:
                del self._held[t]
        for _, c in dead:
            try:
                c.close()  # returns it to the pool; the owning thread is gone
            except Exception:
                pass
        return len(dead)

    def _discard_thread_conn(self):
        """Drop the cached thread-local connection so the next call reconnects.

        The connection is held for the thread's lifetime, so pool_pre_ping never re-runs
        on it; when the server closes an idle connection it becomes a zombie. Clearing it
        here lets _thread_conn check out a fresh (pre-pinged) connection.
        """
        conn = getattr(self._tls, "conn", None)
        self._tls.conn = None
        with self._held_lock:
            self._held.pop(threading.current_thread(), None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def release_thread_connection(self):
        """Give this thread's pooled connection back. The next statement checks out a fresh one.

        Called at the end of every web request: a request thread that sits idle on keep-alive
        must not keep a pool slot. A no-op inside transaction(), which owns its own connection.
        """
        if getattr(self._tls, "tx_conn", None) is not None:
            return
        self._discard_thread_conn()

    def execute(self, sql, params=()):
        sql, want_id, is_write = _prepare_sql(sql)
        stmt, pdict = _qmark_to_named(sql, params)
        compiled = text(stmt)
        try:
            return self._execute_once(compiled, pdict, want_id, is_write)
        except _SAIntegrityError as e:
            self._safe_rollback()
            raise sqlite3.IntegrityError(str(e)) from e
        except _SAPoolTimeout as e:
            # Pool exhausted. Threads that finished during the wait may still be listed as
            # holding a connection: reap them and try once more before failing.
            if self._reap_dead_threads():
                try:
                    return self._execute_once(compiled, pdict, want_id, is_write)
                except SQLAlchemyError as e2:
                    raise sqlite3.Error(str(e2)) from e2
            raise sqlite3.Error(str(e)) from e
        except SQLAlchemyError as e:
            # A held thread-local connection can go stale when the server closes it (e.g.
            # Neon dropping an idle connection). Retry once with a fresh connection, but
            # only for a standalone read — a write may already have been applied server-side
            # before the connection dropped, so retrying it could duplicate the row.
            if _is_disconnect(e) and self._can_retry_disconnect(is_write):
                self._discard_thread_conn()
                try:
                    return self._execute_once(compiled, pdict, want_id, is_write)
                except SQLAlchemyError as e2:
                    self._safe_rollback()
                    raise sqlite3.Error(str(e2)) from e2
            self._safe_rollback()
            raise sqlite3.Error(str(e)) from e

    def _can_retry_disconnect(self, is_write: bool) -> bool:
        return not is_write and getattr(self._tls, "tx_conn", None) is None

    def _execute_once(self, compiled, pdict, want_id, is_write):
        tx_conn = getattr(self._tls, "tx_conn", None)
        conn = tx_conn if tx_conn is not None else self._thread_conn()
        result = conn.execute(compiled, pdict)
        self._last_used = time.time()
        if is_write:
            if want_id:  # INSERT ... RETURNING id
                row = result.fetchone()
                lastid = row[0] if row is not None else None
            else:
                try:
                    lastid = result.lastrowid
                except Exception:
                    lastid = None
            try:
                rc = result.rowcount
            except Exception:
                rc = -1
            return _Result(lastrowid=lastid, rowcount=rc)
        keys = list(result.keys())
        rows = [_coerce_row(m) for m in result.mappings()]
        return _Result(rows=rows, keys=keys, rowcount=len(rows))

    def commit(self):
        """No-op outside transaction(): the thread connection is in AUTOCOMMIT, so each
        statement is already durable by the time it returns."""

    def rollback(self):
        if getattr(self._tls, "tx_conn", None) is not None:
            return
        self._safe_rollback()

    def _safe_rollback(self):
        if getattr(self._tls, "tx_conn", None) is not None:
            return
        conn = getattr(self._tls, "conn", None)
        if conn is not None:
            try:
                if conn.in_transaction():
                    conn.rollback()
            except Exception:
                pass

    @contextmanager
    def transaction(self):
        if getattr(self._tls, "tx_conn", None) is not None:
            yield  # already inside a transaction: reuse it
            return
        # Not registered in self._held: the finally below always returns it, and the only thing
        # that skips a finally is interpreter shutdown, which takes the pool with it.
        self._renew_pool_if_idle()
        conn = self._engine.connect()
        trans = conn.begin()
        self._tls.tx_conn = conn
        try:
            yield
            trans.commit()
        except Exception:
            trans.rollback()
            raise
        finally:
            self._tls.tx_conn = None
            conn.close()

    def close(self):
        with self._held_lock:
            held = list(self._held.values())
            self._held.clear()
        for c in held:  # includes other threads' connections; the database is going away
            try:
                c.close()
            except Exception:
                pass
        self._tls.conn = None
        self._engine.dispose()


# Every live facade, so a web request can hand back its connections without knowing which
# project (and therefore which Database) served it.
_LIVE_FACADES: "weakref.WeakSet[_EngineConn]" = weakref.WeakSet()


def release_thread_connections() -> None:
    """Return the calling thread's pooled connection on every open database."""
    for facade in list(_LIVE_FACADES):
        try:
            facade.release_thread_connection()
        except Exception:
            pass


def _normalize_db_url(url: str) -> str:
    """Standardize PostgreSQL URLs on the psycopg (v3) driver.

    A plain `postgresql://` (or `postgres://`) makes SQLAlchemy default to psycopg2, which
    this project does not depend on; rewrite the driver so any of these just work.
    """
    for prefix in ("postgresql+psycopg2://", "postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


_POOL_SIZE = 10
_POOL_OVERFLOW = 20
# The default 30s meant an exhausted pool froze the UI for half a minute before erroring.
_POOL_TIMEOUT = 10
# Idle longer than this and the pool is presumed dead (laptop slept, network changed).
_IDLE_POOL_RESET_SECONDS = 300
# Bounds on a silent or unreachable server, which otherwise blocks a request until the OS gives up.
_CONNECT_TIMEOUT = 10
_PG_KEEPALIVES = {
    "keepalives": 1,
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 30000,  # ms; Linux only, libpq ignores it elsewhere
}


def _pg_network_args(url: str) -> dict:
    """Timeout and keepalive settings, leaving out any the URL already sets."""
    given = make_url(url).query
    defaults = {"connect_timeout": _CONNECT_TIMEOUT, **_PG_KEEPALIVES}
    return {k: v for k, v in defaults.items() if k not in given}


def _unicode_lower(text):
    return text.lower() if isinstance(text, str) else text


def _make_engine(url: str):
    if url.startswith("sqlite"):
        engine = create_engine(
            url,
            future=True,
            connect_args={"check_same_thread": False},
            pool_size=_POOL_SIZE,
            max_overflow=_POOL_OVERFLOW,
            pool_timeout=_POOL_TIMEOUT,
        )

        @event.listens_for(engine, "connect")
        def _set_sqlite_pragma(dbapi_conn, _record):  # noqa: ARG001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.close()
            # SQLite's own lower() is ASCII only: "émotion" would miss "Émotion" here but not on Postgres.
            dbapi_conn.create_function("lower", 1, _unicode_lower, deterministic=True)

        return engine
    # psycopg auto-promotes statements to server-side PREPARE after a few executions, which
    # breaks on PgBouncer transaction-pooling endpoints (e.g. Neon's `-pooler` host) where a
    # connection is reassigned per transaction. Disable auto-prepare so poolers work.
    connect_args = {"prepare_threshold": None} if "psycopg" in url else {}
    connect_args.update(_pg_network_args(url))
    return create_engine(
        url,
        future=True,
        pool_pre_ping=True,
        connect_args=connect_args,
        pool_size=_POOL_SIZE,
        max_overflow=_POOL_OVERFLOW,
        pool_timeout=_POOL_TIMEOUT,
    )


def _opt_col(row, name: str):
    """A column that may be absent because the query selected a subset (rows are plain dicts)."""
    try:
        return row[name]
    except (KeyError, IndexError):
        return None


def _row_to_source(row) -> Source:
    authors_raw = row["authors"]
    metadata_raw = row["metadata_json"]
    imported_at = row["imported_at"]

    return Source(
        id=row["id"],
        project_id=row["project_id"],
        doi=row["doi"],
        pmid=row["pmid"],
        title=row["title"],
        abstract=row["abstract"],
        authors=json.loads(authors_raw) if authors_raw else [],
        year=row["year"],
        journal=row["journal"],
        source_database=row["source_database"],
        identification_route=_opt_col(row, "identification_route") or "database",
        pdf_path=stored_path(row["pdf_path"]) if row["pdf_path"] else None,
        markdown_path=stored_path(row["markdown_path"]) if row["markdown_path"] else None,
        full_text_not_retrieved=bool(_opt_col(row, "full_text_not_retrieved") or 0),
        study_group_id=_opt_col(row, "study_group_id"),
        metadata=json.loads(metadata_raw) if metadata_raw else {},
        imported_at=datetime.fromisoformat(imported_at) if isinstance(imported_at, str) else imported_at,
    )
