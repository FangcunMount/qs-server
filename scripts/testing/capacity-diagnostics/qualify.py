"""Load the exact prior QS OCI archives and verify running read-only shells."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import zipfile

from qs_capacity_fixture_host import Binding

BASE=Path(__file__).resolve().parent
LABEL='org.fangcunmount.qs.cap-test'


def one(raw):
    value,=json.loads(raw)
    return value


def oci_blob(source, desc, parse=False):
    algo, value=desc['digest'].split(':')
    assert algo=='sha256' and len(value)==64
    member=source.getmember('blobs/sha256/'+value)
    assert member.isfile() and member.size==desc['size']
    with source.extractfile(member) as data:
        if not parse:
            assert hashlib.file_digest(data,'sha256').hexdigest()==value
        else:
            raw=data.read()
            assert hashlib.sha256(raw).hexdigest()==value
            return json.loads(raw)


def examine(original, expected, target):
    assert original.stat().st_size==expected['zip_bytes']
    with original.open('rb') as stream:
        assert 'sha256:'+hashlib.file_digest(stream,'sha256').hexdigest()==expected['zip_sha256']
    with zipfile.ZipFile(original) as archive:
        assert set(archive.namelist())=={'qualification.json','image.tar.gz'} and len(archive.infolist())==2
        assert archive.testzip() is None
        report=json.loads(archive.read('qualification.json'))
        assert report['archive_manifest']==expected['manifest'] and report['config']==expected['config']
        assert report['archive_sha256']==expected['archive_sha256']
        assert report['runtime_files']==expected['runtime_files'] and report['source']==expected['source']
        with archive.open('image.tar.gz') as src,target.open('xb') as dst:
            shutil.copyfileobj(src,dst,1024*1024)
    assert target.stat().st_size==expected['archive_bytes']
    with target.open('rb') as stream:
        assert hashlib.file_digest(stream,'sha256').hexdigest()==expected['archive_sha256']
    with tarfile.open(target) as archive:
        index=json.load(archive.extractfile('index.json'))
        descriptor,=index['manifests']
        assert descriptor['digest']==expected['manifest']
        manifest=oci_blob(archive,descriptor,True)
        assert manifest['config']['digest']==expected['config']
        config=oci_blob(archive,manifest['config'],True)
        assert config['architecture']=='amd64' and config['os']=='linux'
        assert len(manifest['layers'])==expected['layers']
        for layer in manifest['layers']:
            oci_blob(archive,layer)
        row,=json.load(archive.extractfile('manifest.json'))
        tag,=row['RepoTags']
        diffids=config['rootfs']['diff_ids']
    return tag, diffids


def review_engine(binding):
    assert binding.verified()=='amd64'
    cli=binding.command()
    def docker(*args, timeout=25):
        return subprocess.check_output([*cli,*args],timeout=timeout,text=True)
    engine=json.loads(docker('info','--format','{{json .}}'))
    assert engine['ID']!=os.environ['QS_SYSTEM_ENGINE_ID']
    assert engine['DockerRootDir']==os.environ['QS_OWNED_DOCKER_ROOT']
    assert engine['Driver']=='overlayfs' and engine['CgroupVersion']=='2'
    assert ['driver-type','io.containerd.snapshotter.v1'] in engine['DriverStatus']
    return docker


def probe(docker, role, cid, expected, layers):
    cfg=one(docker('container','inspect',cid))
    assert cfg['State']['Running'] and not cfg['State']['OOMKilled']
    assert cfg['Image']==expected['manifest'] and cfg['ImageManifestDescriptor']['digest']==expected['manifest']
    assert cfg['HostConfig']['NetworkMode']=='none' and not cfg['HostConfig']['PortBindings']
    assert cfg['HostConfig']['ReadonlyRootfs'] and cfg['Config']['User']=='www'
    assert cfg['HostConfig']['CapDrop']==['ALL'] and 'no-new-privileges' in str(cfg['HostConfig']['SecurityOpt'])
    pid=cfg['State']['Pid']
    assert pid>0 and Path(f'/proc/{pid}/cgroup').read_text().startswith('0::/')
    runtime=docker('exec',cid,'sh','-ec','id -u; id -g; sha256sum "$@"','verify',*expected['runtime_files'])
    uid,gid,*checks=runtime.splitlines()
    assert uid.isdecimal() and gid.isdecimal() and int(uid)>0 and int(gid)>0
    paths={name:digest for digest,name in (row.split() for row in checks)}
    assert paths==expected['runtime_files']
    return dict(role=role,source=expected['source'],manifest=expected['manifest'],config=expected['config'],
                process_started=True,cgroup_v2_process_observed=True,network_disabled=True,
                runtime_files_verified=len(paths),layers_verified=len(layers),uid=int(uid),gid=int(gid))


def main():
    assert os.environ['GITHUB_REF']=='refs/heads/codex/qs-capacity-three-images-20261130'
    bindings=Binding.load(os.environ['QS_CAPACITY_HOST_BINDING'])
    docker=review_engine(bindings)
    assert not docker('ps','-aq').strip()
    records=json.loads((BASE/'expected.json').read_bytes())
    data=Path(os.environ['RUNNER_TEMP'])/'qs-capacity-originals'
    owned=[]
    results={}
    try:
        for role, record in records.items():
            target=data/(role+'.tar.gz')
            tag,layers=examine(data/(role+'.zip'),record,target)
            docker('load','-i',str(target),timeout=180)
            image=one(docker('image','inspect',tag))
            assert image['Descriptor']['digest']==image['Id']==record['manifest']
            assert (image['Os'],image['Architecture'])==('linux','amd64')
            assert image['Config']['User']=='www'
            assert image['Config']['Labels']['org.opencontainers.image.revision']==record['source']
            assert image['Config']['Entrypoint']==['/app/'+role]
            assert image['RootFS']['Layers']==layers and len(layers)==record['layers']
            cid=docker('run','-d','--name','qs-capacity-original-'+role,'--label',LABEL,'--pull','never',
                       '--platform','linux/amd64','--network','none','--read-only','--cap-drop','ALL',
                       '--security-opt','no-new-privileges','--memory','64m','--pids-limit','8',
                       '--entrypoint','/bin/sh',tag,'-c','exec sleep 180').strip()
            owned.append((role,cid,record,layers))
        for args in owned:
            result=probe(docker,*args)
            results[result['role']]=result
    finally:
        for _,cid,_,_ in reversed(owned):
            docker('rm','-f','-v',cid)
    assert not docker('ps','-aq').strip()
    print(json.dumps(dict(schema='qs-capacity-original-image-process/v1', diagnostic_sha=os.environ['GITHUB_SHA'],
                          isolated_daemon=True,resources_removed=True,application_startups_exercised=False,
                          production_access=False,formal_capacity_run_executed=False,images=results),indent=2))


if __name__=='__main__':
    main()
