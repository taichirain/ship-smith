"""Only artifacts shipped with this Core release may be installed remotely."""
import hashlib
import os
from email.parser import BytesParser
from pathlib import Path
from zipfile import ZipFile


def agent_release():
    root = Path(os.environ.get('SHIPSMITH_AGENT_RELEASE_DIR', '/app/agent-release'))
    wheels = list(root.glob('shipsmith_agent-*-py3-none-any.whl'))
    if len(wheels) != 1:
        raise ValueError('Agent release package is unavailable')
    wheel = wheels[0]
    data = wheel.read_bytes()
    with ZipFile(wheel) as archive:
        metadata = [n for n in archive.namelist() if n.endswith('.dist-info/METADATA')]
        if len(metadata) != 1:
            raise ValueError('Invalid Agent wheel metadata')
        info = BytesParser().parsebytes(archive.read(metadata[0]))
    if info['Name'] != 'shipsmith-agent':
        raise ValueError('Invalid Agent release package')
    return wheel, {'version': info['Version'], 'sha256': hashlib.sha256(data).hexdigest(),
                   'filename': wheel.name, 'size': len(data)}
