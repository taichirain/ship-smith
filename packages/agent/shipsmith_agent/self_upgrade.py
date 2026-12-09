"""Pinned wheel installation with a venv lock and restoration on failure."""
import hashlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from email.parser import BytesParser
from zipfile import ZipFile


def supported():
    return (os.name == 'posix' and sys.prefix != sys.base_prefix and
            os.access(sys.prefix, os.W_OK) and importlib.util.find_spec('pip') is not None)


def pending_path(workdir):
    key = hashlib.sha256(str(workdir).encode()).hexdigest()[:24]
    return Path.home() / '.local/state/shipsmith/upgrades' / key / 'pending.json'


def install_release(client, release, task_id, pending):
    import fcntl
    if not supported():
        raise RuntimeError('Self-upgrade requires a writable virtual environment with pip')
    digest = release.get('sha256', '')
    filename = release.get('filename', '')
    if not re.fullmatch(r'[0-9a-f]{64}', digest) or not re.fullmatch(r'shipsmith_agent-[A-Za-z0-9_.+]+-py3-none-any\.whl', filename):
        raise ValueError('Invalid pinned Agent release')
    with open(Path(sys.prefix) / '.shipsmith-upgrade.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another Agent sharing this environment is upgrading; retry later')
        with tempfile.TemporaryDirectory(prefix='shipsmith-upgrade-') as temp:
            wheel = Path(temp) / filename
            # Use only the authenticated Core connection, never an arbitrary
            # URL supplied by a user or a public package index.
            with client._get_client().stream('GET', f'{client.base_url}/agents/releases/{digest}', timeout=60) as response:
                response.raise_for_status()
                size = 0
                hasher = hashlib.sha256()
                with wheel.open('wb') as output:
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > 20 * 1024 * 1024:
                            raise ValueError('Agent wheel exceeds size limit')
                        hasher.update(chunk)
                        output.write(chunk)
            if hasher.hexdigest() != digest:
                raise ValueError('Agent wheel checksum mismatch')
            with ZipFile(wheel) as archive:
                names = [n for n in archive.namelist() if n.endswith('.dist-info/METADATA')]
                if len(names) != 1:
                    raise ValueError('Invalid wheel metadata')
                meta = BytesParser().parsebytes(archive.read(names[0]))
            if meta['Name'] != 'shipsmith-agent' or meta['Version'] != release.get('version'):
                raise ValueError('Agent wheel version mismatch')
            site = Path(sysconfig.get_paths()['purelib'])
            backup = Path(temp) / 'backup'
            backup.mkdir()
            for package in site.glob('shipsmith_agent*'):
                if package.is_dir():
                    shutil.copytree(package, backup / package.name)
            pending.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                subprocess.run([sys.executable, '-m', 'pip', 'install', '--no-index', '--no-deps',
                                '--disable-pip-version-check', '--force-reinstall', str(wheel)],
                               check=True, timeout=120, capture_output=True, text=True)
                probe = subprocess.run([sys.executable, '-c',
                    'import shipsmith_agent.main; import importlib.metadata; print(importlib.metadata.version("shipsmith-agent"))'],
                    check=True, timeout=20, capture_output=True, text=True)
                if probe.stdout.strip() != release['version']:
                    raise RuntimeError('Installed Agent version verification failed')
                temporary = pending.with_suffix('.tmp')
                temporary.write_text(json.dumps({'task_id': task_id, 'version': release['version']}))
                os.chmod(temporary, 0o600)
                temporary.replace(pending)
            except Exception:
                for package in site.glob('shipsmith_agent*'):
                    if package.is_dir():
                        shutil.rmtree(package)
                for package in backup.iterdir():
                    shutil.copytree(package, site / package.name)
                raise


def complete_upgrade(client, pending):
    if not pending.exists():
        return
    state = json.loads(pending.read_text())
    actual = importlib.metadata.version('shipsmith-agent')
    ok = actual == state['version']
    if client.finish_task(state['task_id'], status='success' if ok else 'failed',
                          failure_phase=None if ok else 'agent_upgrade',
                          error_code=None if ok else 'agent_version_mismatch',
                          health_result={'agent_version': actual, 'restart_verified': ok}):
        pending.unlink()
