"""Download the original image ZIPs and verify each exact OCI image before loading it."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
from zipfile import ZipFile

root = Path(__file__).resolve().parent
repo = 'FangcunMount/qs-server'
run_id = int(os.environ['F02_EXPORT_RUN'])
run_head = os.environ['F02_EXPORT_HEAD']
source = '4872f74c51dda1630f9a8256cd0da709f8da5eb0'
names = {'apiserver':'qs-apiserver','collection':'collection-server','worker':'qs-worker'}
repo_names = dict(names,collection='qs-collection-server')

def gh(*args):
    return subprocess.check_output(['gh',*args],timeout=35)

def digest(path):
    with path.open('rb') as stream:
        return file_digest(stream,'sha256').hexdigest()

def read(path):
    return json.loads(path.read_bytes())

build=read(root/'build-receipt.json')
assert build['source']==source
prior=[dict(row,service=service) for service,row in build['services'].items()]
run = json.loads(gh('run','view',str(run_id),'-R',repo,'--json','databaseId,headSha,status,conclusion,event,jobs'))
assert (run['databaseId'],run['headSha'],run['event']) == (run_id,run_head,'push')
qualification = [job for job in run['jobs'] if job['name'].startswith('qualification (')]
assert len(qualification)==3 and all(job['conclusion']=='success' for job in qualification)
index = json.loads(gh('api',f'repos/{repo}/actions/runs/{run_id}/artifacts'))
index['artifacts'] = [row for row in index['artifacts'] if row['name'].startswith('qs-m5-qualification-')]
assert len(index['artifacts'])==3
qs_images = root/'qs-images'
qs_images.mkdir(mode=0o700,exist_ok=True)

def fetch(baseline):
    service=baseline['service']
    directory=qs_images/names[service]
    directory.mkdir(mode=0o700,exist_ok=True)
    artifact,=[row for row in index['artifacts'] if row['name']==f'qs-m5-qualification-{repo_names[service]}-1']
    assert not artifact['expired'] and artifact['workflow_run']['id']==run_id and artifact['workflow_run']['head_sha']==run_head
    assert 0 < artifact['size_in_bytes'] < 170_000_000
    zipped=directory/'artifact.zip'
    partial=directory/'.download.partial'
    if not zipped.exists():
        try:
            with partial.open('xb') as output:
                subprocess.run(['gh','api',f'repos/{repo}/actions/artifacts/{artifact["id"]}/zip'],stdout=output,
                               check=True,timeout=220)
                output.flush()
                os.fsync(output.fileno())
            assert partial.stat().st_size==artifact['size_in_bytes'] and artifact['digest']=='sha256:'+digest(partial)
            os.link(partial,zipped)
        finally:
            partial.unlink(missing_ok=True)
    assert zipped.stat().st_size==artifact['size_in_bytes'] and artifact['digest']=='sha256:'+digest(zipped)
    image=directory/'image.tar.gz'
    with ZipFile(zipped) as archive:
        assert sorted(archive.namelist())==['image.tar.gz','qualification.json'] and archive.testzip() is None
        qualification=archive.read('qualification.json')
        proof=json.loads(qualification)
        assert proof['source']==source and proof['runtime_uid']==proof['runtime_gid']==2000
        for field in ('registry_ref','config'):
            assert proof[field]==baseline[field]
        expected_platform = baseline['registry_ref'].split('@', 1)[0] + '@' + baseline['platform_descriptor']
        assert proof['registry_platform_ref'] == expected_platform
        assert proof['offline_image_reload_verified'] and proof['network']=='none' and not proof['production_deployed']
        if not image.exists():
            with archive.open('image.tar.gz') as origin,image.open('xb') as target:
                shutil.copyfileobj(origin,target,1024*1024)
        assert image.stat().st_size==proof['archive_bytes'] and digest(image)==proof['archive_sha256']
    with tarfile.open(image) as saved:
        descriptor,=json.load(saved.extractfile('index.json'))['manifests']
        assert descriptor['digest']==proof['archive_manifest']
        def verify(row, structured=False):
            algo, value = row['digest'].split(':')
            assert algo=='sha256'
            member=saved.getmember('blobs/sha256/'+value)
            assert member.isfile() and member.size==row['size']
            with saved.extractfile(member) as stream:
                if structured:
                    raw=stream.read()
                    assert sha256(raw).hexdigest()==value
                    return json.loads(raw)
                assert file_digest(stream,'sha256').hexdigest()==value
        manifest=verify(descriptor,True)
        assert manifest['config']['digest']==proof['config']
        config=verify(manifest['config'],True)
        assert config['os']=='linux' and config['architecture']=='amd64'
        assert config['config']['Labels']['org.opencontainers.image.revision']==source
        assert config['config']['Entrypoint']==['/app/'+names[service]]
        for layer in manifest['layers']:
            verify(layer)
        assert len(manifest['layers'])==proof['layers_verified']
    (directory/'qualification.json').write_bytes(qualification)
    record=dict(service=names[service],source=source,engine_id=proof['config'],config_digest=proof['config'],oci_manifest=proof['archive_manifest'],
                registry_platform_digest=proof['registry_platform_ref'].split('@')[1],
                runtime_files=proof['runtime_files'],rootfs_diff_ids=config['rootfs']['diff_ids'],
                entrypoint=config['config']['Entrypoint'],user=config['config']['User'],archive_sha256=proof['archive_sha256'],archive_bytes=proof['archive_bytes'],
                original_zip_sha256=artifact['digest'],original_zip_bytes=artifact['size_in_bytes'],
                artifact_id=artifact['id'],registry_ref=proof['registry_ref'],layers_verified=proof['layers_verified'])
    (directory/'verification.json').write_text(json.dumps(record,indent=2)+'\n')
    return record

with ThreadPoolExecutor(max_workers=3) as pool:
    images={record['service']:record for record in pool.map(fetch,prior)}
assert set(images)==set(names.values())
for name,value in (('image-run',run),('image-artifacts',index),
                   ('composition',dict(qs=dict(source=source,verified_archives=images),archive_run=run_id))):
    (root/(name+'.json')).write_text(json.dumps(value,indent=2)+'\n')
print(json.dumps({service:dict(config=row['engine_id'],bytes=row['archive_bytes']) for service,row in images.items()}))

for service, record in images.items():
    record['local_compose_reference']=f'm5-qualification/{service}:{source}'
    record['target_host']='serverd' if service=='qs-worker' else 'servera'

if os.environ.get('F02_LOAD_IMAGES') != 'yes':
    (root/'images-verified.json').write_text(json.dumps(dict(source=source,export_run=run_id,images=images),indent=2)+'\n')
    raise SystemExit(0)

assert os.environ.get('GITHUB_ACTIONS') == 'true'
docker=['docker','--context','default']
assert subprocess.check_output(docker+['context','inspect','default','--format','{{.Endpoints.docker.Host}}'],text=True).strip().startswith('unix://')
for service, record in images.items():
    archive=qs_images/service/'image.tar.gz'
    subprocess.run(docker+['load','-i',str(archive)],check=True,timeout=90)
    tag=f'm5-qualification/{service}:{source}'
    actual,=json.loads(subprocess.check_output(docker+['image','inspect',tag],timeout=15))
    assert actual['Id'] in (record['config_digest'],record['oci_manifest'],record['registry_platform_digest'])
    assert actual['RootFS']['Layers']==record['rootfs_diff_ids']
    record['engine_id']=actual['Id']
    assert actual['Config']['Labels']['org.opencontainers.image.revision']==source
    assert actual['Config']['Entrypoint']==record['entrypoint'] and actual['Config']['User']==record['user']
    entry=record['entrypoint'][0]
    verified=subprocess.check_output(docker+['run','--rm','--pull=never','--platform','linux/amd64',
        '--network','none','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges',
        '--entrypoint','/bin/sh',tag,'-ec','sha256sum "$1"','probe',entry],text=True,timeout=20)
    assert verified.split()[0]==record['runtime_files'][entry]

tmp=root/'images-verified-and-loaded.tmp'
tmp.write_text(json.dumps(dict(source=source, export_run=run_id, images=images),indent=2)+'\n')
tmp.replace(root/'images-verified-and-loaded.json')
