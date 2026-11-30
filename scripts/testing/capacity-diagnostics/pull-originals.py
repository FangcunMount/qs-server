"""Download checked GitHub artifacts using only the owning job's read token."""
import hashlib
import json
import os
from pathlib import Path
import subprocess

BASE = Path(__file__).resolve().parent


def entry(role, expected, target):
    artifact=expected['artifact_id']
    path=f'repos/FangcunMount/qs-server/actions/artifacts/{artifact}'
    output=subprocess.run(['gh','api',path],check=True,capture_output=True,timeout=30).stdout
    info=json.loads(output)
    assert info['id']==artifact and info['workflow_run']['id']==expected['run']
    assert info['expired'] is False and info['digest']==expected['zip_sha256']
    assert info['size_in_bytes']==expected['zip_bytes']
    original=target/(role+'.zip')
    with original.open('xb') as file:
        result=subprocess.run(['gh','api',path+'/zip'],stdout=file,stderr=subprocess.PIPE,timeout=100)
    if result.returncode:
        raise RuntimeError(f'original GitHub artifact download failed for {role}')
    assert original.stat().st_size==expected['zip_bytes']
    with original.open('rb') as file:
        assert 'sha256:'+hashlib.file_digest(file,'sha256').hexdigest()==expected['zip_sha256']


def main():
    assert os.environ.get('GITHUB_ACTIONS')=='true' and os.environ.get('RUNNER_ENVIRONMENT')=='github-hosted'
    assert os.environ.get('GITHUB_REPOSITORY')=='FangcunMount/qs-server'
    assert os.environ.get('GITHUB_REF')=='refs/heads/codex/qs-capacity-three-images-20261130'
    target=Path(os.environ['RUNNER_TEMP'])/'qs-capacity-originals'
    target.mkdir(mode=0o700)
    for role, record in json.loads((BASE/'expected.json').read_bytes()).items():
        entry(role,record,target)


if __name__=='__main__':
    main()
