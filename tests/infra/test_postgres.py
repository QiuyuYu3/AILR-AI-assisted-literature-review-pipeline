"""What only a real Postgres server shows. Set AILR_TEST_POSTGRES_URL to a server where the tests may
create and drop databases; without it they skip."""

import os

import pytest
from sqlalchemy import make_url
from typer.testing import CliRunner

from ailr.cli import app
from ailr.core.database import Database
from ailr.core.project import Project
from ailr.core.source import Source
from ailr.exceptions import DatabaseError
from tests.helpers import add_source, component_text, count_decisions, set_config, settle, vote

SERVER = os.environ.get("AILR_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not SERVER, reason="AILR_TEST_POSTGRES_URL is not set")


@pytest.fixture
def pg_project(tmp_project, pg_url):
    return set_config(tmp_project, "storage", database_url=pg_url)


@pytest.fixture
def pg_db(pg_url):
    db = Database(pg_url)
    db.init_schema()
    yield db
    db.close()


# ----- db-migrate -----


@pytest.mark.sqlite_project
def test_rows_added_after_db_migrate_take_ids_past_the_copied_ones(tmp_project, pg_url):
    """Copied rows keep their ids, so each sequence has to be moved past them or the next insert collides."""
    first = add_source(tmp_project, "A", doi="10.1/a")
    second = add_source(tmp_project, "B", doi="10.1/b")
    settle(tmp_project.db, first, "include", stage="abstract")
    result = CliRunner().invoke(app, ["db-migrate", str(tmp_project.root), "--to", pg_url])
    assert result.exit_code == 0, result.output

    on_pg = set_config(tmp_project, "storage", database_url=pg_url)
    third = add_source(on_pg, "C", doi="10.1/c")
    vote(on_pg.db, third, "exclude", "amber", stage="abstract")

    assert on_pg.db.dialect == "postgresql"
    assert third == second + 1
    assert count_decisions(on_pg.db, on_pg.project_id) == 3
    assert on_pg.db.get_or_create_project("another") == on_pg.project_id + 1
    assert on_pg.db.create_tag(on_pg.project_id, "later") == 1     # empty when copied, so it starts at 1


# ----- Paging -----


@pytest.mark.parametrize("sort_by", ["year_desc", "title", "author", "confidence_asc"])
def test_paging_through_tied_sort_values_shows_every_paper_once(pg_project, sort_by):
    """Postgres may order ties differently for each OFFSET; SQLite happens not to."""
    ids = [add_source(pg_project, "Same title", year=2020, authors=["Lee, J"]) for _ in range(60)]
    seen = []
    for page in range(9):
        rows, total, _ = pg_project.db.list_sources_page(
            pg_project.project_id, "amber", sort_by=sort_by, page=page, page_size=7,
        )
        seen += [s.id for s in rows]
    assert total == 60
    assert sorted(seen) == ids


# ----- Dropped connections -----


def _backend_pid(db) -> int:
    return db._conn.execute("SELECT pg_backend_pid() AS pid").fetchone()["pid"]


def _terminate(pg_admin, db_url, pid=None):
    """The server ending a session, as Neon does to idle ones; waits until the backend is gone."""
    target = f"pid = {pid}" if pid else f"datname = '{make_url(db_url).database}'"
    with pg_admin.connect() as c:
        c.exec_driver_sql(f"SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity WHERE {target}")


def test_a_read_after_the_server_ends_the_session_reconnects(pg_db, pg_url, pg_admin):
    sid = pg_db.insert_source(Source(title="A", project_id=pg_db.get_or_create_project("p")))
    pid = _backend_pid(pg_db)
    _terminate(pg_admin, pg_url, pid)

    assert pg_db.get_source(sid).title == "A"
    assert _backend_pid(pg_db) != pid


def test_a_write_after_the_server_ends_the_session_fails_and_is_not_stored(pg_db, pg_url, pg_admin):
    """The server may have applied a write before the drop, so the facade must not retry it."""
    pid_project = pg_db.get_or_create_project("p")
    _terminate(pg_admin, pg_url, _backend_pid(pg_db))

    with pytest.raises(DatabaseError):
        pg_db.insert_source(Source(title="once", project_id=pid_project))
    assert pg_db.list_sources(pid_project) == []


def test_a_write_on_a_pooled_session_the_server_ended_goes_through(pg_db, pg_url, pg_admin):
    """Between web requests the connection sits in the pool, where pool_pre_ping has to catch it:
    a write is not retried, so a vote cast after an idle spell would otherwise fail."""
    pid_project = pg_db.get_or_create_project("p")
    pg_db._conn.release_thread_connection()
    _terminate(pg_admin, pg_url)

    pg_db.insert_source(Source(title="after idle", project_id=pid_project))
    assert [s.title for s in pg_db.list_sources(pid_project)] == ["after idle"]


def test_a_project_created_on_postgres_makes_no_local_sqlite_file(tmp_path, pg_url):
    project = Project.init(tmp_path / "shared", database_url=pg_url)
    try:
        assert project.db.dialect == "postgresql"
        assert not (tmp_path / "shared" / "data" / "review.sqlite").exists()
    finally:
        project.db.close()


# ----- a laptop that slept -----


def test_after_an_idle_spell_the_next_request_starts_a_fresh_pool(pg_db):
    """Pooled connections can die unnoticed while a laptop sleeps, and pre-ping would wait out the OS timeout on each."""
    pid_project = pg_db.get_or_create_project("p")
    pg_db._conn.release_thread_connection()
    pool = pg_db._engine.pool
    pg_db.list_sources(pid_project)
    pg_db._conn.release_thread_connection()
    assert pg_db._engine.pool is pool  # a short pause keeps the pool

    pg_db._conn._last_used -= 301
    pg_db.list_sources(pid_project)
    assert pg_db._engine.pool is not pool


def test_a_transaction_after_an_idle_spell_also_starts_a_fresh_pool(pg_db):
    pid_project = pg_db.get_or_create_project("p")
    pg_db._conn.release_thread_connection()
    pool = pg_db._engine.pool
    pg_db._conn._last_used -= 301
    with pg_db._conn.transaction():
        pg_db.insert_source(Source(title="after sleep", project_id=pid_project))
    assert pg_db._engine.pool is not pool
    assert [s.title for s in pg_db.list_sources(pid_project)] == ["after sleep"]


def _app_callbacks():
    from ailr.ui.app import build_app

    return {c["callback"].__wrapped__.__name__: c["callback"].__wrapped__
            for c in build_app().callback_map.values() if "callback" in c}


def test_reconnect_in_the_header_starts_a_fresh_pool(pg_project):
    callbacks = _app_callbacks()
    assert "Reconnect to the database" in component_text(callbacks["_app_header"]("dashboard"))
    pg_project.db.list_sources(pg_project.project_id)
    pool = pg_project.db._engine.pool
    assert callbacks["_reconnect_database"](1).startswith("Reconnected at")
    assert pg_project.db._engine.pool is not pool
    assert pg_project.db.list_sources(pg_project.project_id) == []
