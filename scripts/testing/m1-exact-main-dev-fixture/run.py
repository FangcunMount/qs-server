"""Start a disposable RocketMQ fixture and verify local TLS identity."""
from pathlib import Path
import datetime
import ctypes
import hashlib
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time

assert os.environ.get('GITHUB_ACTIONS')=='true' and os.environ.get('RUNNER_ENVIRONMENT')=='github-hosted'
if os.environ['GITHUB_REF'] != 'refs/heads/codex/m1-main-0f77-launch-proof-20261206':
    raise RuntimeError('fixture branch is outside the exact-main diagnostic run')
assert os.environ['RUNNER_ARCH']=='X64' and not os.environ.get('DOCKER_HOST') and not os.environ.get('DOCKER_CONTEXT')
# Adopt the three daemons after Make exits so we can obtain their actual exit status.
assert ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0
repo=Path(os.environ['M1_INFRA_SOURCE']).resolve()
iam=Path(os.environ['M1_IAM_SOURCE']).resolve()
expected='dccb397811b1737c2472ff41a805ee449dbad089'
infra_expected='982ad74b8f4f64cc88436ba1ec440332e1afe158'
assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=repo,text=True).strip()==infra_expected
receipt_dir=Path(__file__).resolve().parent
image=os.environ['M1_BROKER_IMAGE']
sys.path.insert(0,str(repo/'scripts/rocketmq'))
from render import render

docker=['docker','--context','default']
project='qs-m1-manual-'+secrets.token_hex(6)
def run(args,timeout=30,env=None,check=True):
    result=subprocess.run(args,capture_output=True,text=True,timeout=timeout,env=env)
    if result.returncode and check:
        raise RuntimeError('fixture command failed '+args[0]+' '+str(result.returncode))
    return result
def dc(*args,**kw):
    return run(docker+list(args),**kw).stdout.strip()
def live_ids():
    return {
        'containers':sorted(dc('ps','-aq','--no-trunc').splitlines()),
        'networks':sorted(dc('network','ls','-q','--no-trunc').splitlines()),
        'volumes':sorted(dc('volume','ls','-q').splitlines()),
    }
def socket_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1',0))
        return s.getsockname()[1]
assert dc('context','inspect','default','--format','{{.Endpoints.docker.Host}}').startswith('unix://')
assert dc('image','inspect',image,'--format','{{index .Config.Labels "org.fangcunmount.m1.fixture"}}')=='m1-current-hosted'
assert dc('image','inspect',image,'--format','{{.Architecture}}')=='amd64'
before=live_ids()
receipt=dict(schema='qs-m1-manual-development/v1', operation_id=project, iam_source=expected,image=image,source=infra_expected,
             isolated=True,actual_business_verified=False)
for part in ('process-proof.py', 'qs-proof.py'):
    exec(compile((receipt_dir/part).read_text(), part,'exec'))
with tempfile.TemporaryDirectory(prefix=project+'-') as raw:
    directory=Path(raw)
    assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=iam,text=True).strip()==expected
    assert not subprocess.check_output(['git','status','--porcelain'],cwd=iam)
    receipt['maintenance_sha256']=source_build(directory/'iam-maintenance','./cmd/iam-maintenance')
    receipt['apiserver_sha256']=source_build(directory/'iam-apiserver','./cmd/apiserver')
    config,data=directory/'config',directory/'data'
    (config/'tls').mkdir(parents=True);data.mkdir()
    accounts={role:{'username':'m1-dev-'+role,'password':secrets.token_hex(24)} for role in ('admin','inner','publisher','receiver')}
    templates=repo/'components/rocketmq'
    render(accounts,config,'127.0.0.1',templates)
    ca=directory/'ca.crt'
    run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=rocketmq-m1-fixture',
         '-addext','subjectAltName=IP:127.0.0.1,DNS:localhost,DNS:nameserver,DNS:broker',
         '-keyout',str(config/'tls/server.key'),'-out',str(config/'tls/server.crt')])
    shutil.copyfile(config/'tls/server.crt',ca)
    grpc,metrics=socket_port(),socket_port()
    mysql_port, redis_port=socket_port(),socket_port()
    mongo_port=socket_port()
    assert len({grpc,metrics,mysql_port,redis_port,mongo_port})==5
    mysql_tls=directory/'mysql-tls';mysql_tls.mkdir(mode=0o755)
    shutil.copyfile(config/'tls/server.crt',mysql_tls/'server.crt')
    shutil.copyfile(config/'tls/server.key',mysql_tls/'server.key')
    mysql_tls.chmod(0o755)
    for f in mysql_tls.iterdir():f.chmod(0o644)
    redis_password=secrets.token_hex(20)
    mysql_password=secrets.token_hex(20)
    proxy_path=config/'proxy.json'
    proxy=json.loads(proxy_path.read_text())
    proxy['grpcServerPort']=grpc
    proxy_path.write_text(json.dumps(proxy))
    dc('run','--rm','--user','0','--entrypoint','bash','--label','org.fangcunmount.m1.fixture='+project,
       '-v',str(config)+':/config','-v',str(data)+':/data',image,'-c',
       'mkdir -p /data/store /data/auth /data/logs /data/nameserver-logs; chown -R 3000:3000 /data /config; chmod 750 /config /config/tls; chmod 640 /config/broker.conf /config/proxy.json /config/tools.yml /config/tls/server.key')
    env={**os.environ,'ROCKETMQ_IMAGE':image,'ROCKETMQ_BIND_IP':'127.0.0.1','ROCKETMQ_GRPC_PORT':str(grpc),
         'ROCKETMQ_METRICS_PORT':str(metrics),'ROCKETMQ_DATA_ROOT':str(data),'ROCKETMQ_CONFIG_ROOT':str(config)}
    base=['compose','-p',project]
    spec=json.loads(dc(*base,'-f',str(templates/'docker-compose.yml'),'config','--format','json',env=env))
    spec.pop('name',None)
    for network in spec['networks'].values():
        network.pop('name',None)
    for service in spec['services'].values():
        service['restart']='no'
        service['pull_policy']='never'
    broker_service=spec['services']['broker']
    store = '/home/rocketmq/store'
    mounts = broker_service['volumes']
    broker_service['volumes'] = [mount for mount in mounts if mount['target'] != store]
    assert len(broker_service['volumes']) == len(mounts) - 1
    broker_service['tmpfs'] = [f'{store}:rw,size=768m,mode=0700,uid=3000,gid=3000']
    (grpc_binding,)=[item for item in broker_service['ports'] if item['target']==8081]
    grpc_binding['target']=grpc
    broker_service['healthcheck']['test'][-1]=f'exec 3<>/dev/tcp/127.0.0.1/{grpc}'
    for port in spec['services']['broker']['ports']:
        assert port['host_ip']=='127.0.0.1'
    spec['services']['mysql']={
        'image':'mysql:8.4.13',
        'environment':{'MYSQL_ROOT_PASSWORD':mysql_password,'MYSQL_ROOT_HOST':'%','MYSQL_DATABASE':'iam_test'},
        'ports':[f'127.0.0.1:{mysql_port}:3306'],'networks':['rocketmq'],'tmpfs':['/var/lib/mysql:size=768m'],
        'volumes':[str(mysql_tls)+':/m5-tls:ro'],
        'command':['--innodb-buffer-pool-size=128M','--skip-log-bin','--ssl-ca=/m5-tls/server.crt','--ssl-cert=/m5-tls/server.crt','--ssl-key=/m5-tls/server.key'], 'mem_limit':'960m','cpus':1,'pull_policy':'never',
        'healthcheck':{'test':['CMD-SHELL', 'MYSQL_PWD="$$MYSQL_ROOT_PASSWORD" mysql --protocol=TCP -h127.0.0.1 -uroot -N -e "SELECT 1"'],
                       'interval':'2s','timeout':'3s','retries':45},
    }
    spec['services']['redis']={
        'image':'redis@sha256:db5f4f7bb77caf012de2902f3b4667ff020a9e6b67e4216a027b58f72ba90eb4','pull_policy':'never',
        'ports':[f'127.0.0.1:{redis_port}:6379'],'networks':['rocketmq'],'tmpfs':['/data:size=128m'],
        'command':['redis-server','--requirepass',redis_password,'--save','','--appendonly','no'],
        'healthcheck':{'test':['CMD','redis-cli','-a',redis_password,'ping'],'interval':'2s','timeout':'2s','retries':30},
    }
    spec['services']['mongo']={
        'image':'mongo@sha256:a8f480ae7d56f04302f9eb2e00ac2e41f7bbb7ff040730bbdc3a008d6b1fd50c',
        'pull_policy':'never','ports':[f'127.0.0.1:{mongo_port}:27017'],'networks':['rocketmq'],
        'tmpfs':['/data/db:size=512m','/data/configdb:size=64m'],'mem_limit':'768m',
        'command':['mongod','--bind_ip_all','--replSet','m1dev','--wiredTigerCacheSizeGB','0.25'],
        'healthcheck':{'test':['CMD','mongosh','--quiet','--eval','if (db.adminCommand({ping:1}).ok !== 1) quit(1)'],
                       'interval':'2s','timeout':'5s','retries':40},
    }
    path=directory/'compose.json'
    path.write_text(json.dumps(spec))
    compose=docker+base+['-f',str(path)]
    started=time.monotonic()
    try:
        print('phase owned_dependencies',flush=True)
        run(compose+['up','-d','--wait','--wait-timeout','120'],timeout=140)
        receipt['ready_seconds']=round(time.monotonic()-started,2)
        ctx=ssl.create_default_context(cafile=str(ca))
        ctx.set_alpn_protocols(['h2'])
        with socket.create_connection(('127.0.0.1',grpc),5) as tcp, ctx.wrap_socket(tcp,server_hostname='127.0.0.1') as channel:
            assert channel.selected_alpn_protocol()=='h2'
            receipt['alpn']=channel.selected_alpn_protocol()
            receipt['tls_version']=channel.version()
            receipt['peer_sha256']=hashlib.sha256(channel.getpeercert(binary_form=True)).hexdigest()
        try:
            with socket.create_connection(('127.0.0.1',grpc),5) as tcp,ctx.wrap_socket(tcp,server_hostname='wrong.m1.invalid'):
                raise RuntimeError('unexpected TLS identity match')
        except ssl.SSLCertVerificationError:
            receipt['incorrect_identity_rejected']=True
        receipt['loopback_only']=True
        upstream=json.loads((templates/'serverd-routes-readable-v3.json').read_text())
        route=next(row for row in upstream['routes'] if row['id']=='iam-authz-iam')
        manifest={key:upstream[key] for key in ('version','topic_options','group_options')}
        manifest.update(routes=upstream['routes'],accounts=upstream['accounts'])
        for role in manifest['accounts']:
            accounts[role]={'username':'m1-dev-'+role,'password':secrets.token_hex(24)}
        qs_credentials={role: private_json(directory/(role+'.json'),value) for role,value in accounts.items() if role.startswith('m3-qs-')}
        qs_routes=private_json(directory/'qs-routes.json',manifest)
        creds=directory/'broker-credentials.json'
        creds.write_text(json.dumps(accounts));creds.chmod(0o600)
        manifest_file=directory/'fixture-routes.json'
        manifest_file.write_text(json.dumps(manifest))
        broker=dc(*base,'-f',str(path),'ps','-q','broker')
        broker_name=dc('inspect','--format','{{.Name}}',broker).removeprefix('/')
        assert broker_name==project+'-broker-1'
        store_fs = dc('exec', broker_name, 'stat', '-f', '-c', '%T', store)
        store_owner = dc('exec', broker_name, 'stat', '-c', '%u:%g:%a', store)
        assert store_fs == 'tmpfs' and store_owner == '3000:3000:700'
        receipt['broker_store_fixture'] = {'filesystem': store_fs, 'owner_and_mode': store_owner,
                                           'bytes_limit': 768 * 1024 * 1024, 'disk_gate_unchanged': True}
        assert run(['docker','context','show']).stdout.strip()=='default'
        print('phase owned_mysql111_mongo44_bootstrap',flush=True)
        prepare_qs_data(directory,compose,mysql_port,mongo_port,mysql_password)
        print('phase owned_broker_route_provision',flush=True)
        provision_started=time.monotonic()
        provision=run(['python3',str(repo/'scripts/rocketmq/provision.py'),'--container',broker_name,
                     '--project',project,'--manifest',str(manifest_file),'--credentials',str(creds)],timeout=520,check=False)
        (receipt_dir/'provision.log').write_text(provision.stdout+provision.stderr)
        assert provision.returncode==0
        receipt['provision']=json.loads(provision.stdout)
        receipt['provision_seconds']=round(time.monotonic()-provision_started,2)
        assert receipt['provision']['verified']
        publisher=directory/'app-publisher.json'
        publisher.write_text(json.dumps(accounts['m3-iam']));publisher.chmod(0o600)
        print('phase iam_and_qs_development_start',flush=True)
        process_proof(directory,compose,broker_name,route,publisher,ca,mysql_tls,mysql_port,redis_port,mysql_password,redis_password,grpc)
    finally:
        print('phase owned_fixture_cleanup',flush=True)
        result=run(compose+['down','-v','--remove-orphans','--timeout','25'],timeout=65,check=False)
        receipt['compose_down']=result.returncode==0
        receipt['existing_objects_unchanged']={key:value==live_ids()[key] for key,value in before.items()}
        # The initialization container could change ownership only inside this
        # directory. Restore the caller's ability to remove its own fixture.
        dc('run','--rm','--user','0','--entrypoint','bash','--label','org.fangcunmount.m1.fixture='+project,
           '-v',str(directory)+':/owned',image,'-c',f'chown -R {os.getuid()}:{os.getgid()} /owned; chmod -R u+rwX /owned')
        receipt['at']=datetime.datetime.now(datetime.timezone.utc).isoformat()
        (receipt_dir/'receipt.json').write_text(json.dumps(receipt,indent=2)+'\n')
assert receipt['compose_down'] and all(receipt['existing_objects_unchanged'].values())
assert not directory.exists()
print(json.dumps(receipt))
