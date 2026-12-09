import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zipfile import ZipFile
import pytest
from shipsmith_agent import self_upgrade


@pytest.fixture
def install(tmp_path, monkeypatch):
    venv = tmp_path / 'venv'
    site = venv / 'site'
    package = site / 'shipsmith_agent'
    package.mkdir(parents=True)
    (package / '__init__.py').write_text('original agent')
    monkeypatch.setattr(self_upgrade, 'supported', lambda: True)
    monkeypatch.setattr(self_upgrade.sys, 'prefix', str(venv))
    monkeypatch.setattr(self_upgrade.sysconfig, 'get_paths', lambda: {'purelib': str(site)})
    data = io.BytesIO()
    with ZipFile(data, 'w') as archive:
        archive.writestr('shipsmith_agent-0.1.0+new.dist-info/METADATA', 'Name: shipsmith-agent\nVersion: 0.1.0+new\n')
    body = data.getvalue()
    response = Mock()
    response.iter_bytes.return_value = [body]
    context = Mock()
    context.__enter__ = Mock(return_value=response)
    context.__exit__ = Mock(return_value=False)
    client = Mock(base_url='https://core.example/api/v1')
    client._get_client.return_value.stream.return_value = context
    release = {'version': '0.1.0+new', 'sha256': hashlib.sha256(body).hexdigest(),
               'filename': 'shipsmith_agent-0.1.0+new-py3-none-any.whl'}
    return client, release, tmp_path / 'state/pending.json', package


def test_tampered_wheel_never_invokes_pip(install, monkeypatch):
    client, release, pending, package = install
    release['sha256'] = '0' * 64
    run = Mock()
    monkeypatch.setattr(self_upgrade.subprocess, 'run', run)
    with pytest.raises(ValueError, match='checksum'):
        self_upgrade.install_release(client, release, 12, pending)
    run.assert_not_called()
    assert not pending.exists()


def test_install_failure_restores_original_files(install, monkeypatch):
    client, release, pending, package = install
    def fail(*args, **kwargs):
        (package / '__init__.py').write_text('damaged install')
        raise RuntimeError('pip failed')
    monkeypatch.setattr(self_upgrade.subprocess, 'run', fail)
    with pytest.raises(RuntimeError):
        self_upgrade.install_release(client, release, 12, pending)
    assert (package / '__init__.py').read_text() == 'original agent'
    assert not pending.exists()


def test_success_is_pending_until_replacement_process_confirms_version(install, monkeypatch):
    client, release, pending, package = install
    run = Mock(return_value=SimpleNamespace(stdout=release['version']))
    monkeypatch.setattr(self_upgrade.subprocess, 'run', run)
    self_upgrade.install_release(client, release, 12, pending)
    assert json.loads(pending.read_text()) == {'task_id': 12, 'version': release['version']}
    assert '--no-index' in run.call_args_list[0].args[0]
    client.finish_task.assert_not_called()
    monkeypatch.setattr(self_upgrade.importlib.metadata, 'version', lambda _: release['version'])
    client.finish_task.return_value = False
    self_upgrade.complete_upgrade(client, pending)
    assert pending.exists()
    client.finish_task.return_value = True
    self_upgrade.complete_upgrade(client, pending)
    assert not pending.exists()
    assert client.finish_task.call_args.kwargs['health_result']['restart_verified'] is True
