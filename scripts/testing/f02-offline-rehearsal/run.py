"""Start a disposable RocketMQ fixture and verify local TLS identity."""
from pathlib import Path
import datetime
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

repo=Path(os.environ['F02_INFRA_SOURCE']).resolve()
iam=Path(os.environ['F02_IAM_SOURCE']).resolve()
expected='1b84100967b8241804193d5c4f9586542c2cecd8'
receipt_dir=Path(__file__).resolve().parent
image_file=receipt_dir/'broker-image.id'
image=image_file.read_text().strip()
sys.path.insert(0,str(repo/'scripts/rocketmq'))
from render import render

docker=['docker','--context','default']
project='f02-six-hosted-'+secrets.token_hex(6)
def run(args,timeout=30,env=None,check=True):
    result=subprocess.run(args,capture_output=True,text=True,timeout=timeout,env=env)
    if result.returncode and check:
        if args[0]=='docker' and len(args)>3 and args[3]=='run':
            message=next((line[:512] for line in result.stderr.splitlines()
                          if line.startswith('docker: Error response from daemon:')), None)
            if message:
                raise RuntimeError(message)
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
assert dc('image','inspect',image,'--format','{{index .Config.Labels "org.fangcunmount.m1.fixture"}}')=='f02-hosted'
assert dc('image','inspect',image,'--format','{{.Architecture}}')=='amd64'
before=live_ids()
receipt=dict(schema='qs-isolated-capacity-runtime/v1', operation_id=project, iam_source=expected,image=image,
             isolated=True,actual_business_verified=False)
for part in ('gate-proof.py', 'process-proof.py', 'qs-proof.py'):
    exec(compile((receipt_dir/part).read_text(), part,'exec'))
with tempfile.TemporaryDirectory(prefix=project+'-') as raw:
    directory=Path(raw)
    assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=iam,text=True).strip()==expected
    assert not subprocess.check_output(['git','status','--porcelain'],cwd=iam)
    iam_record=json.loads((receipt_dir/'hosted-iam'/'verification.json').read_text())
    assert iam_record['source']==expected
    oci_image=iam_record['engine_id']
    receipt['maintenance_sha256']=iam_record['runtime_files']['/app/iam-maintenance']
    receipt['apiserver_sha256']=iam_record['runtime_files']['/app/apiserver']
    receipt['iam_oci_manifest']=iam_record['oci_manifest']
    receipt['iam_hosted_run']=iam_record['hosted_run']
    receipt['iam_hosted_archive_sha256']=iam_record['archive_sha256']
    config,data=directory/'config',directory/'data'
    (config/'tls').mkdir(parents=True);data.mkdir()
    accounts={role:{'username':'m1-dev-'+role,'password':secrets.token_hex(24)} for role in ('admin','inner','publisher','receiver')}
    templates=repo/'components/rocketmq'
    render(accounts,config,'127.0.0.1',templates)
    broker_config=config/'broker.conf'
    with broker_config.open('a') as out:
        out.write('\nmappedFileSizeCommitLog=1048576\n')
    ca=directory/'ca.crt'
    run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=rocketmq-m1-fixture',
         '-addext','subjectAltName=IP:127.0.0.1,DNS:localhost,DNS:nameserver,DNS:broker,DNS:mysql,DNS:redisfault',
         '-keyout',str(config/'tls/server.key'),'-out',str(config/'tls/server.crt')])
    shutil.copyfile(config/'tls/server.crt',ca)
    ports=set()
    while len(ports)<13:
        ports.add(socket_port())
    grpc,metrics,mysql_port,redis_port,mongo_port,image_http,image_grpc,qs_api_http,qs_collection_http,qs_worker_http,qs_collection2_http,qs_worker2_http,qs_worker3_http=sorted(ports)
    qs_ports={'api':(18082,qs_api_http),'collection':(18083,qs_collection_http),'worker':(19092,qs_worker_http),
              'collection-2':(18084,qs_collection2_http),'worker-2':(19093,qs_worker2_http),'worker-3':(19094,qs_worker3_http)}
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
    dc('run','--rm','--network','none','--user','0','--entrypoint','bash','--label','org.fangcunmount.m1.fixture='+project,
       '-v',str(config)+':/config','-v',str(data)+':/data',image,'-c',
       'mkdir -p /data/store /data/auth /data/logs /data/nameserver-logs; chown -R 3000:3000 /data /config; chmod 750 /config /config/tls; chmod 640 /config/broker.conf /config/proxy.json /config/tools.yml /config/tls/server.key')
    env={**os.environ,'ROCKETMQ_IMAGE':image,'ROCKETMQ_BIND_IP':'127.0.0.1','ROCKETMQ_GRPC_PORT':str(grpc),
         'ROCKETMQ_METRICS_PORT':str(metrics),'ROCKETMQ_DATA_ROOT':str(data),'ROCKETMQ_CONFIG_ROOT':str(config)}
    base=['compose','-p',project]
    spec=json.loads(dc(*base,'-f',str(templates/'docker-compose.yml'),'config','--format','json',env=env))
    assert os.environ.get('GITHUB_ACTIONS') == 'true'
    spec.pop('name',None)
    for network in spec['networks'].values():
        network.pop('name',None)
    for service in spec['services'].values():
        service['restart']='no'
        service['pull_policy']='never'
    broker_service=spec['services']['broker']
    labels=broker_service.setdefault('labels', {})
    labels['org.fangcunmount.qs.perf-isolated']='true'
    runtime_env=broker_service.setdefault('environment', {})
    if not runtime_env.get('JAVA_TOOL_OPTIONS'):
        runtime_env['JAVA_TOOL_OPTIONS']=dc('image','inspect',image,'--format','{{range .Config.Env}}{{println .}}{{end}}').split('JAVA_TOOL_OPTIONS=',1)[1].splitlines()[0]
    runtime_env['JAVA_TOOL_OPTIONS']+=' -Dfangcun.standaloneReviveAppendCandidate=true -Dfangcun.standaloneTimerRecoveryCandidate=true'
    broker_store='/home/rocketmq/store'
    store_mount,=[v for v in broker_service['volumes'] if v['target']==broker_store]
    broker_service['volumes'].remove(store_mount)
    broker_service['tmpfs']=[broker_store+':rw,nosuid,nodev,size=1536m,uid=3000,gid=3000,mode=0700']
    broker_service['ports'].extend({'target':port,'published':str(host),'protocol':'tcp','host_ip':'127.0.0.1'}
                                   for port,host in [(9080,image_http),(9090,image_grpc),*qs_ports.values()])
    (grpc_binding,)=[item for item in broker_service['ports'] if item['target']==8081]
    grpc_binding['target']=grpc
    broker_service['healthcheck']['test'][-1]=f'exec 3<>/dev/tcp/127.0.0.1/{grpc}'
    for port in spec['services']['broker']['ports']:
        assert port['host_ip']=='127.0.0.1'
    spec['services']['mysql']={
        'image':os.environ['F02_MYSQL_IMAGE'],
        'environment':{'MYSQL_ROOT_PASSWORD':mysql_password,'MYSQL_ROOT_HOST':'%','MYSQL_DATABASE':'iam_test'},
        'ports':[f'127.0.0.1:{mysql_port}:3306'],'networks':['rocketmq'],'tmpfs':['/var/lib/mysql:size=768m'],
        'volumes':[str(mysql_tls)+':/m5-tls:ro'],
        'command':['--innodb-buffer-pool-size=128M','--skip-log-bin','--ssl-ca=/m5-tls/server.crt','--ssl-cert=/m5-tls/server.crt','--ssl-key=/m5-tls/server.key'], 'mem_limit':'960m','cpus':1,'pull_policy':'never',
        'healthcheck':{'test':['CMD-SHELL', 'MYSQL_PWD="$$MYSQL_ROOT_PASSWORD" mysql --protocol=TCP -h127.0.0.1 -uroot -N -e "SELECT 1"'],
                       'interval':'2s','timeout':'3s','retries':45},
    }
    spec['services']['redis']={
        'image':os.environ['F02_REDIS_IMAGE'],'pull_policy':'never',
        'ports':[f'127.0.0.1:{redis_port}:6379'],'networks':['rocketmq'],'tmpfs':['/data:size=128m'],
        'command':['redis-server','--requirepass',redis_password,'--save','','--appendonly','no'],
        'healthcheck':{'test':['CMD','redis-cli','-a',redis_password,'ping'],'interval':'2s','timeout':'2s','retries':30},
    }
    fault = directory / "redis-close-control"
    fault.mkdir(mode=0o755)
    relay = os.environ['F02_RELAY_IMAGE']
    assert dc('image','inspect',relay,'--format','{{.Architecture}}') == 'amd64'
    spec['services']['redisfault']={
        'image': relay,'pull_policy':'never','networks':['rocketmq'],'read_only':True,
        'volumes':[str(receipt_dir/'redis-tls-sidecar.py')+':/app/redis-tls-sidecar.py:ro',
                   str(config/'tls')+':/tls:ro',str(fault)+':/control'],
        'entrypoint':['python3','-B','/app/redis-tls-sidecar.py'],
        'healthcheck':{'test':['CMD','python3','-c','from pathlib import Path; assert Path("/control/tls-events.jsonl").is_file()'],
                       'interval':'1s','timeout':'2s','retries':30},
    }
    spec['services']['mongo']={
        'image':os.environ['F02_MONGO_IMAGE'],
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
        run(compose+['up','-d','--wait','--wait-timeout','120'],timeout=140)
        print('owned Broker, MySQL, Redis, TLS sidecar and Mongo ready',flush=True)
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
        assert run(['docker','context','show']).stdout.strip()=='default'
        prepare_qs_data(directory,compose,mysql_port,mongo_port,mysql_password)
        print('owned QS MySQL 111 and Mongo 44 initialized',flush=True)
        provision_started=time.monotonic()
        provision=run(['python3',str(repo/'scripts/rocketmq/provision.py'),'--container',broker_name,
                     '--project',project,'--manifest',str(manifest_file),'--credentials',str(creds)],timeout=420,check=False)
        (receipt_dir/'provision.log').write_text(provision.stdout+provision.stderr)
        assert provision.returncode==0
        receipt['provision']=json.loads(provision.stdout)
        receipt['provision_seconds']=round(time.monotonic()-provision_started,2)
        assert receipt['provision']['verified']
        print('isolated RocketMQ routes provisioned',flush=True)
        deadline=time.monotonic()+900
        while not (receipt_dir/'images-verified-and-loaded.json').is_file():
            if time.monotonic()>=deadline:
                raise RuntimeError('qualified candidate image load deadline')
            time.sleep(2)
        publisher=directory/'app-publisher.json'
        publisher.write_text(json.dumps(accounts['m3-iam']));publisher.chmod(0o600)
        process_proof(directory,compose,broker_name,route,publisher,ca,mysql_tls,mysql_port,redis_port,mysql_password,redis_password,grpc,image_http,image_grpc)
    finally:
        if (directory/"redis-close-control/tls-events.jsonl").exists():
            shutil.copyfile(directory/"redis-close-control/tls-events.jsonl",receipt_dir/"redis-tls-events.jsonl")
        result=run(compose+['down','-v','--remove-orphans','--timeout','25'],timeout=65,check=False)
        receipt['compose_down']=result.returncode==0
        after = live_ids()
        receipt['existing_objects_unchanged'] = {key: value == after[key] for key, value in before.items()}
        receipt['existing_object_id_deltas'] = {
            key: {'added': sorted(set(after[key]) - set(value)),
                  'removed': sorted(set(value) - set(after[key]))}
            for key, value in before.items()
        }
        # The initialization container could change ownership only inside this
        # directory. Restore the caller's ability to remove its own fixture.
        dc('run','--rm','--network','none','--user','0','--entrypoint','bash','--label','org.fangcunmount.m1.fixture='+project,
           '-v',str(directory)+':/owned',image,'-c',f'chown -R {os.getuid()}:{os.getgid()} /owned; chmod -R u+rwX /owned')
        receipt['at']=datetime.datetime.now(datetime.timezone.utc).isoformat()
        (receipt_dir/'receipt.json').write_text(json.dumps(receipt,indent=2)+'\n')
assert receipt['compose_down'] and all(receipt['existing_objects_unchanged'].values())
assert not directory.exists()
print(json.dumps(receipt))
