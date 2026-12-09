from datetime import datetime
from zipfile import ZipFile
import pytest
from shipsmith_db import Deployment, ProjectStatus


@pytest.fixture
def release(tmp_path, monkeypatch):
    wheel = tmp_path / 'shipsmith_agent-0.1.0+upgrade-py3-none-any.whl'
    with ZipFile(wheel, 'w') as archive:
        archive.writestr('shipsmith_agent-0.1.0+upgrade.dist-info/METADATA',
                         'Name: shipsmith-agent\nVersion: 0.1.0+upgrade\n')
    monkeypatch.setenv('SHIPSMITH_AGENT_RELEASE_DIR', str(tmp_path))
    return wheel


def capable(test_session, project):
    status = test_session.query(ProjectStatus).filter_by(project_id=project.id).one()
    status.snapshot = {'agent_version': '0.1.0+old', 'runtime': {'agent_self_upgrade': 1}}
    status.agent_last_seen_at = datetime.utcnow()
    test_session.commit()
    return status


def test_upgrade_requires_authentication(client, test_project, release):
    assert client.post(f'/api/v1/projects/{test_project.id}/agent-upgrade').status_code == 401


def test_upgrade_pins_artifact_and_rejects_duplicate_task(client, auth_headers, test_project, test_session, release):
    capable(test_session, test_project)
    url = f'/api/v1/projects/{test_project.id}/agent-upgrade'
    info = client.get(url, headers=auth_headers).json()
    assert info['supported'] and info['release']['version'] == '0.1.0+upgrade'
    response = client.post(url, headers=auth_headers)
    assert response.status_code == 202, response.text
    task = test_session.get(Deployment, response.json()['deployment_id'])
    assert task.kind == 'agent_upgrade'
    assert task.health_result['agent_release']['sha256'] == info['release']['sha256']
    assert len(task.targets) == 1
    assert client.post(url, headers=auth_headers).status_code == 409


def test_legacy_and_offline_agents_are_not_sent_unknown_tasks(client, auth_headers, test_project, test_session, release):
    url = f'/api/v1/projects/{test_project.id}/agent-upgrade'
    assert client.post(url, headers=auth_headers).status_code == 409
    status = capable(test_session, test_project)
    status.agent_last_seen_at = datetime(2000, 1, 1)
    test_session.commit()
    assert client.post(url, headers=auth_headers).status_code == 409


def test_missing_release_never_queues_task(client, auth_headers, test_project, test_session, tmp_path, monkeypatch):
    capable(test_session, test_project)
    monkeypatch.setenv('SHIPSMITH_AGENT_RELEASE_DIR', str(tmp_path))
    assert client.post(f'/api/v1/projects/{test_project.id}/agent-upgrade', headers=auth_headers).status_code == 503
    assert test_session.query(Deployment).count() == 0


def test_restart_completion_does_not_replace_application_release(client, auth_headers, test_project, test_session, release):
    from shipsmith_api.deps import get_current_agent
    status = capable(test_session, test_project)
    status.current_commit_hash = 'abcdef1234567890'
    test_session.commit()
    queued = client.post(f'/api/v1/projects/{test_project.id}/agent-upgrade', headers=auth_headers).json()
    client.app.dependency_overrides[get_current_agent] = lambda: {
        'project_id': test_project.id, 'agent_id': test_project.agent_id}
    task_id = queued['deployment_id']
    task = client.get('/api/v1/agents/tasks').json()['task']
    assert task['kind'] == 'agent_upgrade' and task['agent_release']['version'] == '0.1.0+upgrade'
    package = client.get(f'/api/v1/agents/releases/{task["agent_release"]["sha256"]}')
    assert package.content == release.read_bytes()
    assert client.post(f'/api/v1/agents/tasks/{task_id}/start', json={}).status_code == 200
    done = client.post(f'/api/v1/agents/tasks/{task_id}/finish', json={
        'status': 'success', 'health_result': {'agent_version': '0.1.0+upgrade', 'restart_verified': True}})
    assert done.status_code == 200, done.text
    test_session.refresh(status)
    assert status.current_commit_hash == 'abcdef1234567890'
    assert status.last_deployment_id is None
