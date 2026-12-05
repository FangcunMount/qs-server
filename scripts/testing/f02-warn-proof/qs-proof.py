import base64
import signal
from cryptography.hazmat.primitives.asymmetric import ec
import urllib.request
import urllib.error
import yaml
from runpy import run_path

qs = receipt_dir/'source'
qs_sha = '0dc6c3c05ee5204866daf79e80262b6b91544edf'
sql_name = 'qs_runtime_closure_20261110'
mongo_name = 'qs_m1_test'

def fixture_env():
    allowed = {'PATH','HOME','GOPATH','GOMODCACHE','GOCACHE','TMPDIR','USER','LOGNAME','SHELL','LANG','LC_ALL','SSH_AUTH_SOCK'}
    return {**{k:v for k,v in os.environ.items() if k in allowed},'GOWORK':'off','GOFLAGS':'-mod=readonly'}

def private_json(path, value):
    path.write_text(json.dumps(value)+'\n')
    path.chmod(0o600)
    return path

def log_run(name, argv, cwd, env, timeout=90):
    started = time.monotonic()
    child = subprocess.run(argv,cwd=cwd,env=env,text=True,capture_output=True,timeout=timeout)
    (receipt_dir/f'{name}.log').write_text(child.stdout+child.stderr)
    receipt[name]={'exit':child.returncode,'seconds':round(time.monotonic()-started,2)}
    if child.returncode:
        raise RuntimeError(f'{name} failed with exit {child.returncode}')

def prepare_qs_data(directory, compose, mysql_port, mongo_port, password):
    assert subprocess.check_output(['git','rev-parse','HEAD'],cwd=qs,text=True).strip()==qs_sha
    assert not subprocess.check_output(['git','status','--porcelain'],cwd=qs)
    receipt['qs_source'] = qs_sha
    # The names can only address databases inside this run's Compose project.
    query = f'CREATE DATABASE {sql_name} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci'
    subprocess.run(compose+['exec','-T','mysql','sh','-c','MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot'],input=query,text=True,check=True,timeout=15)
    mongo = compose+['exec','-T','mongo','mongosh','--quiet','--eval']
    run(mongo+['if (rs.initiate({_id:"m1dev",members:[{_id:0,host:"127.0.0.1:27017"}]}).ok !== 1) quit(1)'])
    for _ in range(25):
        if run(mongo+['if (!db.hello().isWritablePrimary) quit(1)'],check=False,timeout=7).returncode==0:
            break
        time.sleep(1)
    else:
        raise RuntimeError('owned Mongo replica set did not elect primary')
    overlay = private_json(directory/'go-overlay.json',{'Replace':{
        str(qs/'internal/apiserver/integration/runtimeclosure/m1_owned_bootstrap_test.go'): str(receipt_dir/'bootstrap_test.go')}})
    env = dict(fixture_env(),M1_TEST_SQL_DSN=f'root:{password}@tcp(127.0.0.1:{mysql_port})/{sql_name}?parseTime=true&multiStatements=true',
               M1_TEST_MONGO_URI=f'mongodb://127.0.0.1:{mongo_port}/?replicaSet=m1dev&directConnection=true')
    log_run('qs-bootstrap',['go','test','-tags=integration','-overlay',str(overlay),'-ldflags',
            '-X github.com/FangcunMount/qs-server/pkg/version.GitCommit='+qs_sha,'-run',
            '^TestM1OwnedDeveloperBootstrap$','-count=1','-v','./internal/apiserver/integration/runtimeclosure'],qs,env,timeout=480)
    receipt['qs_schema_pair']={'mysql':111,'mongo':44,'initial_bindings':['qs.mysql','qs.mongo']}

def qs_image_proof(directory,compose,broker_id,broker_state,ports,redis_password,broker_port,broker_ca,
                   routes,credentials,tls,iam_http,iam_grpc):
    import re
    assert dc('context','inspect','default','--format','{{.Endpoints.docker.Host}}').startswith('unix://')
    bindings=broker_state['HostConfig']['PortBindings']
    assert all(bind['HostIp']=='127.0.0.1' for values in bindings.values() for bind in values)
    for port,host in ports.values():
        assert bindings[f'{port}/tcp']==[{'HostIp':'127.0.0.1','HostPort':str(host)}]
    fixture=directory/'qs-oci-input'
    fixture.mkdir(mode=0o755); fixture.chmod(0o755)
    def add(name,path):
        target=fixture/name
        shutil.copyfile(path,target)
        target.chmod(0o644)
        return '/fixture/'+name
    tls_ca=add('service-ca.crt',tls['ca'])
    bca=add('broker-ca.crt',broker_ca)
    config_routes=add('routes.json',routes)
    broker_creds={role:add(role+'.json',path) for role,path in credentials.items()}
    def fixture_jwk(kid, include_private):
        private = ec.generate_private_key(ec.SECP256R1()).private_numbers()
        def encode(number):
            return base64.urlsafe_b64encode(number.to_bytes(32, 'big')).decode().rstrip('=')
        data = {'kty':'EC','crv':'P-256','kid':kid,'x':encode(private.public_numbers.x),
                'y':encode(private.public_numbers.y)}
        if include_private:
            data['d'] = encode(private.private_value)
        destination = fixture/(kid+'.json')
        destination.write_text(json.dumps(data)+'\n')
        destination.chmod(0o644)
        return '/fixture/'+destination.name

    signing = fixture_jwk('fixture-qs-sign', True)
    decrypt = fixture_jwk('fixture-qs-decrypt', True)
    recipient = fixture_jwk('fixture-ai-encrypt', False)
    ai_signer = fixture_jwk('fixture-ai-sign', False)
    mysql_pw=secrets.token_hex(24)
    admin=compose+['exec','-T','mysql','sh','-c','MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -uroot -N -B']
    def sql(statement):
        result=subprocess.run(admin,input=statement,capture_output=True,text=True,timeout=15)
        if result.returncode:
            raise RuntimeError('owned QS MySQL read or setup failed')
        return result.stdout.strip()
    sql(f"CREATE USER 'qs_runtime_fixture'@'%' IDENTIFIED BY '{mysql_pw}'; "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON {sql_name}.* TO 'qs_runtime_fixture'@'%';")
    grants=sql("SHOW GRANTS FOR 'qs_runtime_fixture'@'%'").splitlines()
    assert len(grants)==2 and grants[1].startswith(f'GRANT SELECT, INSERT, UPDATE, DELETE ON `{sql_name}`.*')
    settings={
        'api':('apiserver','qs-apiserver',18442),
        'collection':('collection-server','collection-server',18443),
        'worker':('worker','qs-worker',None),
    }
    replica_roles={'api':'api','worker':'worker','worker-2':'worker','worker-3':'worker',
                   'collection':'collection','collection-2':'collection'}
    images={}
    loaded_packs = json.loads((receipt_dir/'images-verified-and-loaded.json').read_bytes())
    assert loaded_packs['source'] == qs_sha
    projection=json.loads((receipt_dir/'production-log-projection.json').read_bytes())
    repair_path=receipt_dir/'qs-apiserver-repair'
    repair_source=(receipt_dir/'repair-source.txt').read_text().strip()
    repair_sha=hashlib.sha256(repair_path.read_bytes()).hexdigest()
    assert repair_sha==(receipt_dir/'repair-binary.sha256').read_text().strip()
    assert repair_source==os.environ['F02_FIX_SOURCE']
    assert projection['configuration_sha256']=='dffc348f4673c2215c5907819b218a637a67b20d7dc0b3650dbf731dd5b009f6'
    assert projection['log']['level']=='warn' and projection['log']['format']=='json'
    assert 'stdout' in projection['log']['level-output-paths']['all']
    assert 'stderr' in projection['log']['level-output-paths']['error']
    analyzer=run_path(str(receipt_dir/'shutdown-proof.py'))
    receipt['warn_shutdown_binding']={'production_configuration_sha256':projection['configuration_sha256'],
                                      'log':projection['log'],'repair_source':repair_source,'repair_binary_sha256':repair_sha,
                                      'repair_binary_mount_is_fixture_only':True}
    configured_redis_profiles=[]
    delegation=secrets.token_hex(40)
    for instance,role in replica_roles.items():
        template,service,https=settings[role]
        if instance=='collection-2':
            https=18444
        c=yaml.safe_load((qs/f'configs/{template}.dev.yaml').read_text())
        cert=add(role+'.crt',tls[role][0])
        key=add(role+'.key',tls[role][1])
        local_port,_=ports[instance]
        if role!='worker':
            policy=Path(c['cache']['policy_file'])
            assert policy.parts==('cache',f'{template}.dev.yaml')
            c['cache']['policy_file']='/app/configs/'+policy.as_posix()
            c['insecure'].update({'bind-address':'0.0.0.0','bind-port':local_port})
            c['secure'].update({'bind-address':'127.0.0.1','bind-port':https,
                                'tls':{'cert-file':cert,'private-key-file':key}})
            endpoint='127.0.0.1:9090'
            c['iam']['grpc'].update(address=endpoint,tls={'enabled':True,'ca-file':tls_ca,'cert-file':cert,'key-file':key})
            c['iam']['jwks'].update(url='http://127.0.0.1:9080/.well-known/jwks.json',**{'grpc-endpoint':endpoint})
            c['delegated-subject']={'enabled':True,'current-key':delegation,'ttl':'60s'}
        else:
            c['metrics'].update(bind_address='0.0.0.0',bind_port=local_port)
        if role in ('api','worker'):
            c['mysql'].update(host='mysql:3306',username='qs_runtime_fixture',password=mysql_pw,database=sql_name,
                              **{'log-level':1})
            c['mongodb'].update(database=mongo_name,url='mongodb://mongo:27017/?replicaSet=m1dev&directConnection=true',
                                **{'enable-logger':False,'max-pool-size':8})
            account='m3-qs-apiserver' if role=='api' else 'm3-qs-worker'
            c['messaging']['rocketmq'].update(endpoint=f'127.0.0.1:{broker_port}',routes_file=config_routes,
                                              ca_file=bca,credentials_file=broker_creds[account])
            if role=='api':
                c['messaging']['rocketmq']['transactions']['qs.mysql']['credentials_file']=broker_creds[account]
                c['messaging']['rocketmq']['transactions']['qs.mongo']['credentials_file']=broker_creds['m3-qs-mongo']
                rocket = c['messaging']['rocketmq']
                c['ai_workflow'] = {
                    'enabled':True,
                    'management':{'enabled':False,'address':'127.0.0.1:50061',
                                  'ca_file':tls_ca,'cert_file':cert,'key_file':key},
                    'messaging':{'enabled':True,'provider':'rocketmq',
                                 'signing_key_file':signing,'ai_recipient_key_file':recipient,
                                 'decrypt_key_files':{'fixture-qs-decrypt':decrypt},
                                 'ai_signer_files':{'fixture-ai-sign':ai_signer},
                                 'rocketmq':{**rocket,'instance_id':'m5-composed-ai-fixture',
                                             'publish_enabled':False}},
                }
                c['migration']['database']=''
                c['grpc'].update({'bind-address':'127.0.0.1','bind-port':19091,'healthz-port':19191,
                                  'tls-cert-file':cert,'tls-key-file':key})
                c['grpc']['mtls']['ca-file']=tls_ca
                c['grpc']['auth']['enabled']=False
                c['grpc']['acl'].update(enabled=True,**{'config-file':'/app/configs/grpc-acl.prod.yaml'})
            else:
                c['messaging']['rocketmq']['instance_id']='qs-m5-isolated-'+instance
                c['grpc']['apiserver-addr']='127.0.0.1:19091'
        else:
            c['grpc_client']['endpoint']='127.0.0.1:19091'
        if role!='api':
            client=c['grpc'] if role=='worker' else c['grpc_client']
            client.update({'tls-ca-file':tls_ca,'tls-cert-file':cert,'tls-key-file':key})
        for profile in [c['redis'],*c['redis_profiles'].values()]:
            profile.update(host='redis',port=6379,username='default',password=redis_password)
        if role=='api':
            configured_redis_profiles=sorted(c['redis_profiles'])
        if role=='api':
            assert configured_redis_profiles==projection['redis_profiles']
            c['log']=projection['log']
        else:
            c['log']['output-paths']=['stdout']
        path=fixture/f'{instance}.yaml'
        path.write_text(yaml.safe_dump(c)); path.chmod(0o644)
        if role=='api':
            for name in ('static_cache','meta_cache'):
                c['redis_profiles'][name].update(host='redisfault',port=6380,
                    **{'use-ssl':True,'ssl-insecure-skip-verify':False})
            path=fixture/'api-fault.yaml'
            path.write_text(yaml.safe_dump(c)); path.chmod(0o644)
        images[role]=loaded_packs['images'][service]
        assert images[role]['source']==qs_sha and images[role]['service']==service
        assert images[role]['local_compose_reference']==f'm5-qualification/{service}:{qs_sha}'
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def fetch(port,path,limit=65536):
        with opener.open(f'http://127.0.0.1:{port}{path}',timeout=2) as response:
            body=response.read(limit+1)
            if len(body)>limit:
                raise RuntimeError(f'owned fixture response exceeded {limit} bytes for {path}')
            return response.status,body
    label='org.fangcunmount.f06.fixture'
    def read_owners(stage):
        expected={'reliable_messaging_transaction_observation_available':1,
                  'reliable_messaging_transaction_observation_fresh':1,
                  'reliable_messaging_transaction_admission_protected':0}
        owners=('qs.mysql','qs.mongo')
        wanted={(key,owner):value for key,value in expected.items() for owner in owners}
        diagnostics={'reliable_messaging_transaction_'+name for name in
                     ('sampler_running','sdk_ready','observation_errors_total','native_limit_active','admission_open','unobserved_committed_branches','confirmation_gap_branches','unaged_confirmation_gap_branches')}
        for attempt in range(60):
            status,body=fetch(ports['api'][1],'/metrics',1_000_000)
            assert status==200
            rows={}
            detail={}
            for line in body.decode().splitlines():
                key,_,rest=line.partition('{')
                if key not in expected and key not in diagnostics:
                    continue
                labels,value=rest.rsplit('} ',1)
                match=re.search(r'\bowner="(qs\.mysql|qs\.mongo)"',labels)
                if match:
                    identity=(key,match[1])
                    target=rows if key in expected else detail
                    assert identity not in target
                    target[identity]=float(value)
            with (receipt_dir/f'{stage}-owner-observations.jsonl').open('a') as out:
                print(json.dumps({'attempt':attempt+1,'metrics':{owner:{key:value for (key,who),value in (rows|detail).items()
                      if who==owner} for owner in owners}}),file=out)
            if rows==wanted:
                return {owner:{key:rows[key,owner] for key in expected} for owner in owners}
            time.sleep(.8)
        raise RuntimeError('owned QS owner metrics did not converge')

    def run_stage(stage, chosen, children, *, restart=False, on_ready=None):
        started=time.monotonic()
        stage_images={}
        def inspect(instance):
            item,=json.loads(dc('container','inspect',children[instance]))
            material=chosen[replica_roles[instance]]
            assert item['Id']==children[instance]
            assert item['Image'] in (material['engine_id'], material.get('config_digest'),
                                     material.get('oci_manifest'), material.get('registry_platform_digest'))
            if 'local_compose_reference' in material:
                assert item['Config']['Image'] == material['local_compose_reference']
            assert item['Config']['Labels'][label]==project
            return item
        try:
            for instance,role in replica_roles.items():
                _,service,_=settings[role]
                image=chosen[role]
                patched=instance=='api' and stage=='candidate'
                if restart:
                    assert inspect(instance)['State']['Status']=='exited'
                    dc('start',children[instance],timeout=25)
                else:
                    children[instance]=dc('run','-d','--pull=never','--platform','linux/amd64','--name',project+'-'+stage+'-'+instance,
                        '--label',f'{label}={project}','--network',f'container:{broker_id}','--read-only','--cap-drop','ALL',
                    '--security-opt','no-new-privileges','--no-healthcheck','--mount',f'type=bind,src={fixture},dst=/fixture,readonly',
                    '--tmpfs','/tmp:rw,nosuid,nodev,size=32m,uid=2000,gid=2000,mode=0700',
                    '--tmpfs','/app/logs:rw,nosuid,nodev,size=32m,uid=2000,gid=2000,mode=0700',
                    '--tmpfs','/home/www/logs:rw,nosuid,nodev,size=32m,uid=2000,gid=2000,mode=0700',
                    '--tmpfs','/data/logs/qs:rw,nosuid,nodev,size=32m,uid=2000,gid=2000,mode=0700',
                    *(['--mount',f'type=bind,src={repair_path},dst=/app/qs-apiserver,readonly'] if patched else []),
                    *(['--env','SSL_CERT_FILE=/fixture/broker-ca.crt'] if instance=='api' and stage=='fault' else []),
                    image['local_compose_reference'],f'--config=/fixture/{"api-fault" if instance=="api" and stage=="fault" else instance}.yaml')
                state=inspect(instance)
                assert state['HostConfig']['NetworkMode']==f'container:{broker_id}' and state['HostConfig']['ReadonlyRootfs']
                assert state['Config']['Entrypoint']==[f'/app/{service}'] and state['Config']['User']=='www'
                raw=dc('exec',children[instance],'/bin/sh','-ec',f'id -u; id -g; sha256sum /app/{service}')
                uid,gid,entry=raw.splitlines()
                expected_binary=repair_sha if patched else image['runtime_files'][f'/app/{service}']
                assert uid==gid=='2000' and entry.split()[0]==expected_binary
                if instance=='api':
                    body=dc('exec',children[instance],'/bin/cat',
                            f'/fixture/{"api-fault" if stage=="fault" else "api"}.yaml')
                    assert yaml.safe_load(body)['log']==projection['log']
                    receipt.setdefault('warn_shutdown_runtime',{})[stage]={
                        'api_id':children[instance],'engine_id':state['Image'],'binary_sha256':expected_binary,
                        'repaired_binary':patched,'configuration_equal':True}
                for _ in range(120):
                    if not inspect(instance)['State']['Running']:
                        raise RuntimeError(f'owned QS {instance} exited before readiness')
                    try:
                        status,body=fetch(ports[instance][1],'/readyz')
                        assert status==200
                        if role=='worker':
                            assert json.loads(body)['redis']['summary']['ready'] is True
                            live=run(docker+['logs','--tail','300',children[instance]],timeout=12,check=False)
                            if 'Worker started, waiting for events' not in live.stdout+live.stderr:
                                time.sleep(.25)
                                continue
                        break
                    except (OSError,ValueError,AssertionError,KeyError):
                        time.sleep(.25)
                else:
                    raise RuntimeError(f'owned QS {instance} readiness deadline')
                stage_images[instance]=dict(role=role,oci_manifest=image['oci_manifest'],engine_id=image['engine_id'],
                    uid=2000,gid=2000,ready_http=status,readiness_sha256=hashlib.sha256(body).hexdigest())
                if role=='worker':
                    stage_images[instance]['worker_waiting_for_events']=True
            simultaneous={}
            for instance in replica_roles:
                current=inspect(instance)
                status,body=fetch(ports[instance][1],'/readyz')
                assert status==200 and current['State']['Running'] and current['RestartCount']==0
                simultaneous[instance]={'id':current['Id'],'http':status,'restart_count':current['RestartCount']}
            owners=read_owners(stage)
            status, exposition=fetch(ports['api'][1],'/metrics',1_000_000)
            assert status == 200
            new_names = ('qs_server_ai_mq_verified_anchor_commands',
                         'qs_server_ai_mq_verified_anchor_awaiting_command_receipts')
            values = {name:[float(row.split()[1]) for row in exposition.decode().splitlines()
                            if row.startswith(name + ' ')] for name in new_names}
            assert all(samples == ([0] if stage=='candidate' else [])
                       for samples in values.values()), (stage, values)
            receipt.setdefault('f02_metrics_by_stage',{})[stage] = values
            catalog='/api/v1/assessment-models?keyword=M1%20isolated%20catalog%20fixture'
            catalogs={}
            for replica in ('collection','collection-2'):
                status,body=fetch(ports[replica][1],catalog)
                response=json.loads(body)
                assert status==200 and response['code']==0 and response['data']['total']==1
                assert response['data']['models'][0]['code']=='M1-OWNED-CATALOG'
                status,miss=fetch(ports[replica][1],'/api/v1/assessment-models?keyword=M1%20absent%20fixture')
                assert status==200 and json.loads(miss)['data']['total']==0
                catalogs[replica]={'fixture_count':1,'negative_filter_count':0,'response_sha256':hashlib.sha256(body).hexdigest()}
            catalog_read=catalogs['collection']
            receipt.setdefault('admission_drain',{})[stage]=exercise_ingress_drain(ports)
            if on_ready:
                on_ready(stage, children, chosen)

        finally:
            terminal_states=receipt.setdefault('qs_terminal_by_stage',{}).setdefault(stage,{})
            for role,cid in reversed(children.items()):
                if inspect(role)['State']['Running']:
                    if role=='api' and stage=='fault' and role in stage_images:
                        control=directory/'redis-close-control'
                        assert not (control/'fault.ack').exists()
                        (control/'fault.request').touch()
                        deadline=time.monotonic()+6
                        while not (control/'fault.ack').is_file() and time.monotonic()<deadline:
                            time.sleep(.01)
                        injected=json.loads((control/'fault.ack').read_bytes())
                        assert injected['reset_connections']>0
                        private_json(receipt_dir/'redis-fault-injected.json',injected)
                    dc('stop','--time','-1',cid,timeout=55)
                terminal=inspect(role)['State']
                assert not terminal['Running']
                terminal_states[role]={'exit':terminal['ExitCode'],'oom_killed':terminal['OOMKilled'],
                                       'error_present':bool(terminal['Error'])}
                logs=run(docker+['logs','--tail','220',cid],timeout=15,check=False)
                (receipt_dir/f'{stage}-qs-{role}.log').write_text(logs.stdout+logs.stderr)
                if role in stage_images:
                    stage_images[role]['exit']=terminal['ExitCode']
        expected_exit={instance:int(instance=='api' and stage=='fault') for instance in replica_roles}
        assert {key:row['exit'] for key,row in stage_images.items()}==expected_exit
        assert all(not row['oom_killed'] and not row['error_present'] for row in terminal_states.values())
        messages=(receipt_dir/f'{stage}-qs-api.log').read_text()
        completed, diagnostic=analyzer['analyze'](messages)
        wanted={'transaction_drain':'success','container_cleanup':'success','publisher':'success',
                'mysql':'success','mongodb':'success','redis/default':'success',
                **{f'redis/profile/{name}':('failed' if stage=='fault' and name in ('static_cache','meta_cache') else 'success')
                   for name in configured_redis_profiles}}
        if stage=='candidate':
            assert completed==wanted, (stage, completed)
            order=list(completed)
            assert order.index('transaction_drain') < order.index('container_cleanup') < order.index('publisher') < order.index('mysql')
        elif stage=='fault':
            assert not completed and 'Container cleanup completed' in messages
            analyzer['verify_fault'](messages,diagnostic, legacy=True)
        else:
            assert not completed and not diagnostic and 'Container cleanup completed' in messages
        public={'items':completed,'api_exit':terminal_states['api']['exit'],
                'oom_killed':terminal_states['api']['oom_killed'],'cleanup_stdout_observed':'Container cleanup completed' in messages,
                'legacy_stage_or_resource_log_entries':len(diagnostic),
                'proof_log_sha256':hashlib.sha256(messages.encode()).hexdigest(),
                'expected_order':list(wanted) if completed else []}
        receipt.setdefault('warn_shutdown_by_stage',{})[stage]=public
        private_json(receipt_dir/f'shutdown-{stage}.json',public)
        return {'images':stage_images,'catalog':catalog_read,'owners':owners,
                'containers':dict(children),'simultaneous_ready':simultaneous,'catalogs':catalogs,'elapsed_seconds':round(time.monotonic()-started,3)}

    mysql_names=('rm_outbox',)
    mongo_names=('rm_outbox',)
    mongo=compose+['exec','-T','mongo','mongosh','--quiet','--eval']
    def mysql_layout():
        return sql(f"SELECT TABLE_NAME,TABLE_TYPE FROM information_schema.TABLES WHERE TABLE_SCHEMA='{sql_name}' "
                   "AND TABLE_NAME IN ('rm_outbox','qs_rm_outbox_history','isolated_outbox_history_rows') ORDER BY TABLE_NAME")
    def mysql_data(name):
        assert name in mysql_names
        return sql(f"USE {sql_name}; SELECT COUNT(*), SHA2(CONCAT_WS(':',id,HEX(producer),HEX(message_id),HEX(destination),"
                   "HEX(event_type),HEX(schema_version),HEX(scope),HEX(content_type),HEX(occurred_at),HEX(payload),"
                   "HEX(fingerprint),state,next_attempt_at,IFNULL(HEX(claim_token),'NULL'),IFNULL(lease_until,'NULL'),"
                   "version,attempt_count,last_error_code,transport_confirmed_at,created_at,updated_at,failure_count),256)"
                   f" FROM {name} GROUP BY id ORDER BY id")
    def mongo_layout():
        return json.loads(run(mongo+[f"print(JSON.stringify(db.getSiblingDB('{mongo_name}').getCollectionNames()"
                                    ".filter(n=>['rm_outbox','qs_rm_outbox_history'].includes(n)).sort()))"]).stdout)
    def mongo_data(name,stamp):
        assert name in mongo_names and stamp in ('before','mysql','mongo','restored')
        metadata=run(mongo+[f"const d=db.getSiblingDB('{mongo_name}');const n='{name}';"
                            "const [i]=d.getCollectionInfos({name:n});const c=d.getCollection(n);"
                            "if(!i || c.countDocuments({})!==1) quit(1);"
                            "print(EJSON.stringify({uuid:i.info.uuid,indexes:c.getIndexes()}))"]).stdout.strip()
        path='/tmp/f06-retained-'+stamp
        dump=compose+['exec','-T','mongo','mongodump','--host','127.0.0.1','--port','27017',
                      '--db',mongo_name,'--collection',name,'--out',path,'--quiet']
        run(dump,timeout=20)
        raw=run(compose+['exec','-T','mongo','sha256sum',f'{path}/{mongo_name}/{name}.bson']).stdout.split()[0]
        assert re.fullmatch('[0-9a-f]{64}',raw)
        return {'metadata':json.loads(metadata),'bson_sha256':raw}

    archive=json.loads((receipt_dir/'baseline-archives.json').read_bytes())
    map_roles={'api':'apiserver','collection':'collection','worker':'worker'}
    original={}
    for role,(_,service,_) in settings.items():
        item=archive['roles'][map_roles[role]]
        old,=json.loads(dc('image','inspect',item['archive_tag']))
        assert old['Architecture']=='amd64' and old['Os']=='linux'
        assert old['RootFS']['Layers']==item['rootfs']
        assert old['Config']['Labels']['org.opencontainers.image.revision']==archive['source']
        assert old['Id'] in (item['config'],item['production_engine_id'],item['platform_ref'].split('@')[1])
        blob=dc('run','--rm','--pull=never','--platform','linux/amd64','--network','none','--read-only',
                '--entrypoint','/bin/sh',old['Id'],'-ec',f'sha256sum /app/{service}').split()[0]
        assert re.fullmatch('[0-9a-f]{64}',blob)
        original[role]={'engine_id':old['Id'],'oci_manifest':item['production_engine_id'],
                        'local_compose_reference':item['archive_tag'],
                        'runtime_files':{f'/app/{service}':blob}}
    checker_scope = globals().copy()
    exec(compile((receipt_dir/'checker-proof.py').read_text(), 'checker-proof.py', 'exec'),checker_scope)
    setup_checker_handoff = checker_scope['setup_checker_handoff']
    handoff = setup_checker_handoff(directory, fixture, broker_id, original['api']['engine_id'],
                                    mysql_pw, mongo_name, sql_name, read_owners, project)
    def retained_state(stamp):
        mysql=f"USE {sql_name}; SELECT version,dirty FROM schema_migrations; SELECT owner,store_id,writer_epoch,schema_version FROM rm_tx_binding ORDER BY owner;"
        mongo_binding=run(mongo+[f"const d=db.getSiblingDB('{mongo_name}');"
             "print(EJSON.stringify(d.getCollection('rm_tx_binding').find().sort({_id:1}).toArray()))"]).stdout.strip()
        assert sql(mysql).splitlines()[0]=='111\t0'
        assert mysql_layout()=='rm_outbox\tBASE TABLE' and mongo_layout()==['rm_outbox']
        return {'mysql_outbox':mysql_data('rm_outbox'), 'mongo_outbox':mongo_data('rm_outbox',stamp),
                'mysql_binding_and_ledger':sql(mysql),'mongo_binding_sha256':hashlib.sha256(mongo_binding.encode()).hexdigest()}
    def status(children):
        return {role:dc('inspect','--format','{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}',cid)
                for role,cid in children.items()}
    old_children={}
    candidate_children={}
    fault_children={}
    before=retained_state('before')
    try:
        initial=run_stage('original',original,old_children,on_ready=handoff)
        assert set(status(old_children).values())=={'exited 0 false'}
        candidate=run_stage('candidate',images,candidate_children,on_ready=handoff)
        assert set(status(old_children).values())=={'exited 0 false'}
        assert set(status(candidate_children).values())=={'exited 0 false'}
        boundary=retained_state('mysql')
        recovered=run_stage('rollback',original,old_children,restart=True,on_ready=handoff)
        assert initial['containers']==recovered['containers'] and initial['containers']!=candidate['containers']
        assert set(status(candidate_children).values())=={'exited 0 false'}
        fault=run_stage('fault',original,fault_children,on_ready=handoff)
        assert status(fault_children)=={instance:('exited 1 false' if instance=='api' else 'exited 0 false') for instance in replica_roles}
        restored=run_stage('restored',original,old_children,restart=True,on_ready=handoff)
        assert initial['containers']==restored['containers']
        after=retained_state('restored')
        assert before==boundary==after
        assert all(record['catalog']['fixture_count']==1 and record['catalog']['negative_filter_count']==0
                   and len(record['owners'])==2 for record in (initial,candidate,recovered,fault,restored))
        receipt['qs_runtime_rollback']={
            'original_source':archive['source'],'candidate_source':qs_sha,
            'database_same_across_handoff':True,'original_containers_reused':True,
            'originals_exited_before_candidate':True,'candidate_exited_before_original_restart':True,
            'retained_state':before,'stages':{'original':initial,'candidate':candidate,'rollback':recovered,'fault':fault,'restored':restored},
        }
    finally:
        handoff(None,None,None)
        for container in [*fault_children.values(),*candidate_children.values(),*old_children.values()]:
            running=dc('inspect','--format','{{.State.Running}}',container)
            if running=='true':
                dc('stop','--time','25',container,timeout=35)
            dc('rm',container)
