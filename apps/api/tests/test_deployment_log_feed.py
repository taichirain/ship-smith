"""Log feed regression tests. Only local in-memory SQLite is used.

SQLite cannot prove PostgreSQL row-lock serialization; the lock test additionally
checks PostgreSQL compilation of the actual ORM query executed by the writer.
"""
import importlib.util
from datetime import datetime
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, text
from sqlalchemy.dialects import postgresql

from shipsmith_api import deps
from shipsmith_db import Deployment, DeploymentLog, DeploymentLogEvent, DeploymentTarget


@pytest.fixture
def log_setup(client, test_session, test_deployment, test_project):
    targets = [DeploymentTarget(
        deployment_id=test_deployment.id, agent_id=agent_id, status="running",
    ) for agent_id in (test_project.agent_id, "second-agent")]
    test_session.add_all(targets)
    test_session.commit()
    identity = {"project_id": test_project.id, "agent_id": targets[0].agent_id}
    client.app.dependency_overrides[deps.get_current_agent] = lambda: identity

    def append(seq, content, target=0, phase="build"):
        identity["agent_id"] = targets[target].agent_id
        response = client.post(
            f"/api/v1/agents/tasks/{test_deployment.id}/logs",
            json={"seq": seq, "phase": phase, "content": content},
        )
        assert response.status_code == 200, response.text
        return response.json()

    return test_deployment, targets, identity, append


def _feed(client, auth_headers, deployment_id, **params):
    response = client.get(
        f"/api/v1/deployments/{deployment_id}/logs/feed",
        headers=auth_headers, params=params,
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_feed_handles_multi_target_late_low_seq_and_pagination(client, auth_headers, log_setup):
    deployment, targets, _, append = log_setup
    append(100, "a100")
    first = _feed(client, auth_headers, deployment.id, limit=1)
    assert first["next_cursor"] == 1
    assert first["has_more"] is False
    append(1, "b1", target=1)
    append(1, "a1-late")
    append(101, "a101")
    second = _feed(client, auth_headers, deployment.id, after_cursor=1, limit=2)
    assert [item["content"] for item in second["items"]] == ["b1", "a1-late"]
    assert [item["deployment_target_id"] for item in second["items"]] == [targets[1].id, targets[0].id]
    assert [item["cursor"] for item in second["items"]] == [2, 3]
    assert second["next_cursor"] == 3
    assert second["has_more"] is True
    third = _feed(client, auth_headers, deployment.id, after_cursor=3, limit=2)
    assert [item["content"] for item in third["items"]] == ["a101"]
    assert third["has_more"] is False
    assert _feed(client, auth_headers, deployment.id, after_cursor=4) == {
        "items": [], "next_cursor": 4, "has_more": False,
    }
    assert _feed(client, auth_headers, deployment.id, after_cursor=999)["next_cursor"] == 999


def test_updates_are_immutable_snapshots_and_identical_retries_are_noops(
    client, auth_headers, test_session, log_setup,
):
    deployment, _, _, append = log_setup
    append(1, "original")
    original = _feed(client, auth_headers, deployment.id)["items"][0]
    append(1, "original")
    append(1, "corrected")
    append(1, "corrected", phase="health")
    append(1, "corrected", phase=None)  # Preserve existing phase, like the old API.
    page = _feed(client, auth_headers, deployment.id)
    assert [item["content"] for item in page["items"]] == ["original", "corrected", "corrected"]
    assert [item["phase"] for item in page["items"]] == ["build", "build", "health"]
    assert [item["cursor"] for item in page["items"]] == [1, 2, 3]
    assert {item["id"] for item in page["items"]} == {original["id"]}
    assert {item["created_at"] for item in page["items"]} == {original["created_at"]}
    assert test_session.query(DeploymentLog).count() == 1
    assert test_session.query(DeploymentLog).one().content == "corrected"
    assert _feed(client, auth_headers, deployment.id, after_cursor=1)["items"][0]["content"] == "corrected"


def test_detail_capability_legacy_logs_and_download(client, auth_headers, log_setup):
    deployment, targets, _, append = log_setup
    detail_url = f"/api/v1/deployments/{deployment.id}/detail"
    detail = client.get(detail_url, headers=auth_headers).json()
    assert detail["log_cursor_version"] == 1
    assert detail["last_log_cursor"] == 0
    append(7, "first-target")
    append(7, "second-target", target=1)
    append(2, "late")
    detail = client.get(detail_url, headers=auth_headers).json()
    assert detail["last_log_cursor"] == 3
    assert detail["last_log_seq"] == 7
    assert detail["total_logs"] == 3
    legacy = client.get(
        f"/api/v1/deployments/{deployment.id}/logs",
        headers=auth_headers, params={"after_seq": 2},
    ).json()
    assert isinstance(legacy, list)
    assert [item["seq"] for item in legacy] == [7, 7]
    assert all("cursor" not in item for item in legacy)
    downloaded = client.get(
        f"/api/v1/deployments/{deployment.id}/logs/download", headers=auth_headers,
    )
    assert downloaded.status_code == 200
    assert f"[target={targets[0].id} seq=7]" in downloaded.text
    assert f"[target={targets[1].id} seq=7]" in downloaded.text
    assert downloaded.text.index("late") < downloaded.text.index("first-target") < downloaded.text.index("second-target")


@pytest.mark.parametrize("params", [{"after_cursor": -1}, {"limit": 0}, {"limit": 5001}, {"after_cursor": "oops"}])
def test_feed_rejects_invalid_parameters(client, auth_headers, test_deployment, params):
    assert client.get(
        f"/api/v1/deployments/{test_deployment.id}/logs/feed",
        headers=auth_headers, params=params,
    ).status_code == 422


def test_feed_auth_and_missing_deployment(client, auth_headers):
    assert client.get("/api/v1/deployments/987654/logs/feed").status_code == 401
    assert client.get("/api/v1/deployments/987654/logs/feed", headers=auth_headers).status_code == 404


def test_writer_auth_scope_and_missing_target(client, test_session, log_setup):
    deployment, _, identity, _ = log_setup
    identity["project_id"] += 1000
    url = f"/api/v1/agents/tasks/{deployment.id}/logs"
    assert client.post(url, json={"seq": 1, "content": "forbidden"}).status_code == 404
    identity["project_id"] = deployment.project_id
    identity["agent_id"] = "unassigned-agent"
    assert client.post(url, json={"seq": 1, "content": "forbidden"}).status_code == 404
    assert test_session.query(DeploymentLogEvent).count() == 0


def test_writer_locks_parent_before_log_read_and_keeps_lock_until_commit(test_session, log_setup):
    deployment, _, _, append = log_setup
    statements = []
    committed = []

    def record(state):
        statements.append(str(state.statement.compile(dialect=postgresql.dialect())))

    def before_commit(session):
        committed.append(len(statements))

    event.listen(test_session, "do_orm_execute", record)
    event.listen(test_session, "before_commit", before_commit)
    try:
        append(1, "locked")
    finally:
        event.remove(test_session, "do_orm_execute", record)
        event.remove(test_session, "before_commit", before_commit)
    lock_index = next(i for i, sql in enumerate(statements) if "FOR UPDATE" in sql)
    assert "FROM deployments" in statements[lock_index]
    log_index = next(i for i, sql in enumerate(statements) if "FROM deployment_logs" in sql)
    assert lock_index < log_index < committed[0]
    assert len(committed) == 1
    assert test_session.get(Deployment, deployment.id).log_cursor == 1


def test_failed_transaction_rolls_back_log_and_event(test_session, log_setup, monkeypatch):
    _, _, _, append = log_setup

    def fail_commit():
        test_session.flush()
        raise RuntimeError("simulated commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(test_session, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="simulated commit failure"):
            append(1, "must rollback")
    test_session.rollback()
    assert test_session.query(DeploymentLog).count() == 0
    assert test_session.query(DeploymentLogEvent).count() == 0
    assert test_session.query(Deployment).one().log_cursor == 0
    append(1, "retry")
    assert test_session.query(DeploymentLogEvent).one().cursor == 1


def test_original_log_deletion_preserves_snapshots_and_cursor(test_session, log_setup):
    deployment, _, _, append = log_setup
    append(1, "retained snapshot")
    original = test_session.query(DeploymentLogEvent).one()
    original_id = original.log_id
    test_session.query(DeploymentLog).delete(synchronize_session=False)
    test_session.commit()
    append(2, "new log")
    events = test_session.query(DeploymentLogEvent).order_by(DeploymentLogEvent.cursor).all()
    assert [item.cursor for item in events] == [1, 2]
    assert events[0].log_id == original_id
    assert events[0].content == "retained snapshot"


def test_target_deletion_preserves_snapshot_identity(client, auth_headers, test_session, log_setup):
    deployment, targets, _, append = log_setup
    append(1, "target snapshot")
    target_id = targets[0].id
    test_session.delete(targets[0])
    test_session.commit()
    assert test_session.query(DeploymentLog).count() == 0
    snapshot = _feed(client, auth_headers, deployment.id)["items"][0]
    assert snapshot["deployment_target_id"] == target_id
    assert snapshot["content"] == "target snapshot"
    append(2, "surviving target", target=1)
    assert _feed(client, auth_headers, deployment.id)["next_cursor"] == 2


def test_lease_cleanup_locks_parent_before_reading_targets(test_session, log_setup):
    from shipsmith_api.routers.agents import _cleanup_expired_tasks

    _, targets, _, _ = log_setup
    targets[0].lease_expires_at = datetime(2020, 1, 1)
    test_session.commit()
    statements = []

    def record(state):
        statements.append(str(state.statement.compile(dialect=postgresql.dialect())))

    event.listen(test_session, "do_orm_execute", record)
    try:
        _cleanup_expired_tasks(test_session)
    finally:
        event.remove(test_session, "do_orm_execute", record)
    parent_index = next(i for i, sql in enumerate(statements) if "FOR UPDATE" in sql)
    target_index = next(i for i, sql in enumerate(statements) if "SELECT deployment_targets.id" in sql)
    assert "FROM deployments" in statements[parent_index]
    assert "ORDER BY deployments.id ASC FOR UPDATE" in statements[parent_index]
    assert parent_index < target_index
    test_session.refresh(targets[0])
    assert targets[0].status == "failed"


def test_cursor_is_per_deployment(client, auth_headers, test_session, test_project, log_setup):
    first, _, identity, append = log_setup
    append(1, "first")
    other = Deployment(project_id=test_project.id, kind="deploy", status="running")
    test_session.add(other)
    test_session.flush()
    test_session.add(DeploymentTarget(deployment_id=other.id, agent_id=identity["agent_id"]))
    test_session.commit()
    response = client.post(f"/api/v1/agents/tasks/{other.id}/logs", json={"seq": 9, "content": "other"})
    assert response.status_code == 200
    assert _feed(client, auth_headers, first.id)["next_cursor"] == 1
    assert _feed(client, auth_headers, other.id)["items"][0]["cursor"] == 1


def test_migration_backfills_each_deployment_by_log_id(test_engine, test_session, test_deployment, test_project):
    other = Deployment(project_id=test_project.id, kind="deploy", status="success")
    test_session.add(other)
    test_session.flush()
    timestamp = datetime(2020, 1, 2, 3, 4, 5)
    for deployment_id, seq, content in [
        (test_deployment.id, 100, "a-high"), (other.id, 50, "other"),
        (test_deployment.id, 1, "a-low"),
    ]:
        test_session.add(DeploymentLog(deployment_id=deployment_id, seq=seq, content=content, created_at=timestamp))
    test_session.commit()
    source = [(row.id, row.deployment_id, row.seq) for row in test_session.query(DeploymentLog).order_by(DeploymentLog.id)]
    migration_path = Path(__file__).resolve().parents[3] / "packages/db/migrations/versions/0027_add_deployment_log_events.py"
    spec = importlib.util.spec_from_file_location("log_event_migration", migration_path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with test_engine.begin() as connection:
        DeploymentLogEvent.__table__.drop(connection)
        connection.execute(text("ALTER TABLE deployments DROP COLUMN log_cursor"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        rows = connection.execute(text("SELECT log_id, deployment_id, seq, cursor, created_at FROM deployment_log_events ORDER BY log_id")).all()
        assert [(row.log_id, row.deployment_id, row.seq) for row in rows] == source
        assert [row.cursor for row in rows] == [1, 1, 2]
        assert connection.execute(text("SELECT log_cursor FROM deployments ORDER BY id")).scalars().all() == [2, 1]
        assert all(str(row.created_at).startswith("2020-01-02 03:04:05") for row in rows)
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
        connection.execute(text("ALTER TABLE deployments ADD COLUMN log_cursor BIGINT NOT NULL DEFAULT 0"))
        DeploymentLogEvent.__table__.create(connection)


def test_cleanup_expires_events_but_counter_never_resets(test_session, log_setup):
    from shipsmith_api.cleanup import cleanup_deployment_logs

    deployment, _, _, append = log_setup
    append(1, "old")
    old_time = datetime(2020, 1, 1)
    test_session.query(DeploymentLog).update({"created_at": old_time}, synchronize_session=False)
    test_session.query(DeploymentLogEvent).update({"created_at": old_time}, synchronize_session=False)
    test_session.commit()
    result = cleanup_deployment_logs(test_session, retention_days=30)
    assert result["deleted_count"] == result["deleted_event_count"] == 1
    assert test_session.query(DeploymentLogEvent).count() == 0
    test_session.refresh(deployment)
    assert deployment.log_cursor == 1
    append(2, "new")
    assert test_session.query(DeploymentLogEvent).one().cursor == 2
