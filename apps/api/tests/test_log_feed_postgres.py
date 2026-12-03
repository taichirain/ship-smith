"""Opt-in PostgreSQL checks; use ONLY a disposable, dedicated local database.

TEST_LOG_FEED_DATABASE_URL must identify shipsmith_log_feed_test on a random
127.0.0.1 port. Never falls back to DATABASE_URL, DB_* or an .env file.
Each test owns an independent schema and drops only that schema afterwards.
"""
import asyncio
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from shipsmith_api.cleanup import cleanup_deployment_logs
from shipsmith_api.routers.agents import append_task_logs, _cleanup_expired_tasks
from shipsmith_db import Base, Deployment, DeploymentLog, DeploymentLogEvent, DeploymentTarget, Project


@pytest.fixture
def pg_scope():
    value = os.environ.get("TEST_LOG_FEED_DATABASE_URL")
    if not value:
        pytest.skip("requires explicit disposable TEST_LOG_FEED_DATABASE_URL")
    url = make_url(value)
    assert url.get_backend_name() == "postgresql"
    assert url.host == "127.0.0.1" and url.port not in (None, 5432, 15436)
    assert url.database == "shipsmith_log_feed_test"
    root = create_engine(url)
    schema = "log_feed_test_" + uuid.uuid4().hex
    with root.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped_url = url.update_query_dict({"options": f"-csearch_path={schema}"})
    engine = create_engine(scoped_url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=8000 -cstatement_timeout=15000"})
    try:
        yield engine, scoped_url
    finally:
        engine.dispose()
        with root.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        root.dispose()


@pytest.fixture
def pg_logs(pg_scope):
    engine, _ = pg_scope
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with factory() as session:
        project = Project(name="pg-log-test", git_repo="https://example.invalid/test", deploy_workdir="/tmp/test", flags_file_path="/tmp/test/flags", agent_id="first", agent_token_hash="test-only")
        session.add(project)
        session.flush()
        deployment = Deployment(project_id=project.id, kind="deploy", status="running")
        session.add(deployment)
        session.flush()
        for agent in ("first", "second"):
            session.add(DeploymentTarget(deployment_id=deployment.id, agent_id=agent, status="running"))
        session.commit()
        identity = {"project_id": project.id, "agent_id": "first"}
        return engine, factory, deployment.id, identity


def _append(session, deployment_id, identity, seq, content):
    return asyncio.run(append_task_logs(deployment_id, {"seq": seq, "phase": "build", "content": content}, session, identity))


@pytest.mark.parametrize("duplicate", [False, True])
def test_pg_parent_lock_serializes_commit_and_duplicate_seq(pg_logs, duplicate):
    engine, factory, deployment_id, identity = pg_logs
    first_before_commit = threading.Event()
    release_first = threading.Event()
    second_lock_started = threading.Event()
    second_finished = threading.Event()
    second_pid = []

    def first():
        with factory() as session:
            def pause(_session):
                session.flush()
                first_before_commit.set()
                assert release_first.wait(10), "test failed to release first transaction"
            event.listen(session, "before_commit", pause)
            _append(session, deployment_id, identity, 7, "first")

    def second():
        try:
            with factory() as session:
                second_pid.append(session.execute(text("SELECT pg_backend_pid()")).scalar_one())
                def before_execute(state):
                    if state.statement._for_update_arg is not None:
                        second_lock_started.set()
                event.listen(session, "do_orm_execute", before_execute)
                other = identity if duplicate else {**identity, "agent_id": "second"}
                _append(session, deployment_id, other, 7 if duplicate else 1, "first" if duplicate else "second")
        finally:
            second_finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_future = pool.submit(first)
        try:
            assert first_before_commit.wait(10)
            second_future = pool.submit(second)
            assert second_lock_started.wait(10)
            # Poll actual server lock state, not merely thread scheduling.
            import time
            deadline = time.monotonic() + 5
            blocked = False
            while time.monotonic() < deadline and not second_finished.is_set():
                with engine.connect() as connection:
                    blocked = bool(connection.execute(text("SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid"), {"pid": second_pid[0]}).scalar())
                    assert connection.execute(text("SELECT count(*) FROM deployment_log_events")).scalar_one() == 0
                if blocked:
                    break
                second_finished.wait(0.02)
            assert blocked, "second writer never waited on PostgreSQL parent lock"
        finally:
            release_first.set()
        first_future.result(timeout=10)
        second_future.result(timeout=10)
    with factory() as session:
        rows = session.query(DeploymentLogEvent).order_by(DeploymentLogEvent.cursor).all()
        assert [row.cursor for row in rows] == ([1] if duplicate else [1, 2])
        assert [row.content for row in rows] == (["first"] if duplicate else ["first", "second"])
        assert session.query(DeploymentLog).count() == len(rows)


def test_pg_rollback_preserves_counter_and_no_event(pg_logs, monkeypatch):
    _, factory, deployment_id, identity = pg_logs
    with factory() as session:
        def fail_commit():
            session.flush()
            raise RuntimeError("injected precommit failure")
        with monkeypatch.context() as patch:
            patch.setattr(session, "commit", fail_commit)
            with pytest.raises(RuntimeError, match="injected"):
                _append(session, deployment_id, identity, 1, "rollback")
        session.rollback()
        assert session.query(DeploymentLogEvent).count() == 0
        assert session.query(DeploymentLog).count() == 0
        assert session.get(Deployment, deployment_id).log_cursor == 0
        _append(session, deployment_id, identity, 1, "committed")
        assert session.query(DeploymentLogEvent).one().cursor == 1
        assert session.get(Deployment, deployment_id).log_cursor == 1


def test_pg_cleanup_does_not_reset_cursor(pg_logs):
    _, factory, deployment_id, identity = pg_logs
    with factory() as session:
        _append(session, deployment_id, identity, 1, "old")
        session.query(DeploymentLog).update({DeploymentLog.created_at: datetime(2000, 1, 1)})
        session.query(DeploymentLogEvent).update({DeploymentLogEvent.created_at: datetime(2000, 1, 1)})
        session.commit()
        cleanup_deployment_logs(session, retention_days=1)
        assert session.query(DeploymentLogEvent).count() == 0
        _append(session, deployment_id, identity, 2, "new")
        assert session.query(DeploymentLogEvent).one().cursor == 2


def test_pg_expiry_cleanup_waits_for_parent_then_rechecks_renewed_lease(pg_logs):
    engine, factory, deployment_id, identity = pg_logs
    with factory() as session:
        session.query(DeploymentTarget).filter_by(agent_id="first").update({
            DeploymentTarget.lease_expires_at: datetime.utcnow() - timedelta(seconds=5),
        })
        session.commit()
    writer_ready = threading.Event()
    release_writer = threading.Event()
    cleanup_lock_started = threading.Event()

    def writer():
        with factory() as session:
            def pause(_session):
                session.flush()
                writer_ready.set()
                assert release_writer.wait(10)
            event.listen(session, "before_commit", pause)
            _append(session, deployment_id, identity, 1, "renew lease")

    def cleanup():
        with factory() as session:
            # Preload stale ORM state too: populate_existing must refresh it.
            preloaded = session.query(DeploymentTarget).all()
            def observe(state):
                if state.statement._for_update_arg is not None:
                    cleanup_lock_started.set()
            event.listen(session, "do_orm_execute", observe)
            _cleanup_expired_tasks(session)
            assert all(target.status == "running" for target in preloaded)

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer_future = pool.submit(writer)
        try:
            assert writer_ready.wait(10)
            cleanup_future = pool.submit(cleanup)
            assert cleanup_lock_started.wait(10)
        finally:
            release_writer.set()
        writer_future.result(timeout=10)
        cleanup_future.result(timeout=10)
    with factory() as session:
        target = session.query(DeploymentTarget).filter_by(agent_id="first").one()
        assert target.status == "running"
        assert target.lease_expires_at > datetime.utcnow()
        assert session.get(Deployment, deployment_id).status == "running"


def test_pg_upgrade_0026_backfill_and_downgrade(pg_scope, monkeypatch):
    engine, url = pg_scope
    root = Path(__file__).resolve().parents[3]
    config = Config(str(root / "packages/db/alembic.ini"))
    config.set_main_option("script_location", str(root / "packages/db/migrations"))
    # Alembic env.py reads DATABASE_URL; overwrite it with our validated disposable
    # URL, never use its ambient value. Monkeypatch restores it after the test.
    # Keep the search_path in libpq options: env.py passes the URL directly into
    # ConfigParser, which treats percent-encoded URL query values as interpolation.
    monkeypatch.setenv("PGOPTIONS", url.query["options"])
    monkeypatch.setenv("DATABASE_URL", url.set(query={}).render_as_string(hide_password=False))
    command.upgrade(config, "0026")
    with engine.begin() as connection:
        project_id = connection.execute(text("INSERT INTO projects (name,git_repo,deploy_workdir,flags_file_path,agent_id,agent_token_hash,created_at,updated_at) VALUES ('migration','https://example.invalid','/tmp/test','/tmp/flags','first','test-only',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) RETURNING id")).scalar_one()
        dep_ids = [connection.execute(text("INSERT INTO deployments (project_id,kind,status,queued_at) VALUES (:p,'deploy','success',CURRENT_TIMESTAMP) RETURNING id"), {"p": project_id}).scalar_one() for _ in range(2)]
        for deployment_id, seq in [(dep_ids[0], 100), (dep_ids[1], 5), (dep_ids[0], 1)]:
            connection.execute(text("INSERT INTO deployment_logs (deployment_id,seq,content,created_at) VALUES (:d,:seq,'historic','2020-01-02 03:04:05')"), {"d": deployment_id, "seq": seq})
    command.upgrade(config, "0027")
    with engine.connect() as connection:
        rows = connection.execute(text("SELECT cursor,seq,created_at FROM deployment_log_events ORDER BY log_id")).all()
        assert [(row.cursor, row.seq) for row in rows] == [(1, 100), (1, 5), (2, 1)]
        assert all(row.created_at == datetime(2020, 1, 2, 3, 4, 5) for row in rows)
        assert connection.execute(text("SELECT log_cursor FROM deployments ORDER BY id")).scalars().all() == [2, 1]
    with sessionmaker(bind=engine, autoflush=False)() as session:
        session.add(DeploymentTarget(deployment_id=dep_ids[0], agent_id="first", status="running"))
        session.commit()
        _append(session, dep_ids[0], {"project_id": project_id, "agent_id": "first"}, 0, "after migration")
        assert session.query(DeploymentLogEvent).filter_by(deployment_id=dep_ids[0], cursor=3).one().content == "after migration"
    command.downgrade(config, "0026")
    command.upgrade(config, "0027")
