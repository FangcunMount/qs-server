import re
import signal
import urllib.request
import urllib.error
import yaml

qs = Path(os.environ['M1_QS_SOURCE']).resolve()
qs_sha = '0f77aa05e1202279dc8d0a00576c112fec222411'
sql_name = 'qs_runtime_closure_20261110'
mongo_name = 'qs_m1_test'

def panic_fingerprint(raw):
    fault = re.search(r'^(?:panic: |fatal error: ).*$', raw, re.MULTILINE)
    if fault is None:
        return None
    runtime_faults = (
        'invalid memory address or nil pointer dereference',
        'assignment to entry in nil map',
        'index out of range',
        'slice bounds out of range',
        'concurrent map writes',
        'interface conversion',
    )
    stack = raw[fault.end():]
    function_re = r'^((?:github\.com/|runtime\.|net/|sync\.|main\.)[A-Za-z0-9_./*()<>-]+)\('
    location_re = r'^\s*\S*?(/(?:internal|pkg|cmd|src)/[A-Za-z0-9_./-]+\.go:\d+)(?:\s|$)'
    return {
        'kind':next((kind for kind in runtime_faults if kind in fault[0]), 'other'),
        'frames':re.findall(function_re, stack, re.MULTILINE)[:16],
        'locations':re.findall(location_re, stack, re.MULTILINE)[:16],
    }

def shutdown_events(raw):
    events = []
    for line in raw.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get('event') != 'qs_apiserver_shutdown/v1':
            continue
        assert set(record) in ({'event','result','stage'}, {'event','result','resource'})
        field = 'stage' if 'stage' in record else 'resource'
        key, result = record.get(field), record.get('result')
        assert isinstance(key,str) and re.fullmatch('[A-Za-z0-9_/-]+',key)
        assert result in ('success','failed')
        events.append({'kind':field,'key':key,'result':result})
    return events

def shutdown_results(events, kind):
    results = {}
    for item in events:
        if item['kind'] != kind:
            continue
        key = item['key']
        assert key not in results, 'duplicated shutdown result for '+key
        results[key] = item['result']
    return results

def fixture_env():
    allowed = {'PATH','HOME','GOPATH','GOMODCACHE','GOCACHE','TMPDIR','USER','LOGNAME','SHELL','LANG','LC_ALL','GOMAXPROCS'}
    return {**{k:v for k,v in os.environ.items() if k in allowed},'GOWORK':'off','GOFLAGS':'-mod=readonly -p=4'}

def private_json(path, value):
    path.write_text(json.dumps(value)+'\n')
    path.chmod(0o600)
    return path

def issue_service_tls(directory):
    p = directory/'services-tls'
    p.mkdir(mode=0o700)
    key, ca = p/'ca.key', p/'ca.crt'
    run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1','-subj','/CN=owned-m1-development-ca',
         '-keyout',str(key),'-out',str(ca),'-addext','basicConstraints=critical,CA:TRUE'])
    names = {'iam':'iam-apiserver.svc','api':'qs-apiserver.svc','collection':'qs-collection-server.svc','worker':'qs-worker.svc'}
    result = {'ca':ca}
    for i,(role,name) in enumerate(names.items(),1):
        cert, priv, csr, ext = (p/f'{role}.{suffix}' for suffix in ('crt','key','csr','ext'))
        run(['openssl','req','-newkey','rsa:2048','-nodes','-subj',f'/OU=QS/CN={name}','-keyout',str(priv),'-out',str(csr)])
        ext.write_text(f'basicConstraints=CA:FALSE\nsubjectAltName=IP:127.0.0.1,DNS:{name},DNS:localhost\nextendedKeyUsage=serverAuth,clientAuth\n')
        run(['openssl','x509','-req','-in',str(csr),'-CA',str(ca),'-CAkey',str(key),'-set_serial',str(i),
             '-days','1','-extfile',str(ext),'-out',str(cert)])
        result[role] = cert, priv
    return result

def log_run(name, argv, cwd, env, timeout=90):
    started = time.monotonic()
    try:
        child = subprocess.run(argv,cwd=cwd,env=env,text=True,capture_output=True,timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'{name} did not return within {timeout}s') from None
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
            '^TestM1OwnedDeveloperBootstrap$','-count=1','-v','./internal/apiserver/integration/runtimeclosure'],qs,env,timeout=500)
    receipt['qs_schema_pair']={'mysql':111,'mongo':44,'initial_bindings':['qs.mysql','qs.mongo']}

def qs_proof(directory, mysql_port, mongo_port, redis_port, mysql_password, redis_password,
             iam_http, iam_grpc, broker_port, broker_ca, routes, credentials, attempt=1):
    tls = {role:(directory/'services-tls'/f'{role}.crt',directory/'services-tls'/f'{role}.key')
           for role in ('api','collection','worker')}
    tls_ca = str(directory/'services-tls/ca.crt')
    # Clone only the exact tracked source, so Make's relative binary and config
    # paths resolve normally and the original worktree stays untouched.
    checkout = directory/f'qs-{attempt}'
    run(['git','clone','--quiet','--shared','--no-checkout',str(qs),str(checkout)],timeout=45)
    run(['git','-C',str(checkout),'checkout','--quiet','--detach',qs_sha],timeout=45)
    ports = [socket_port() for _ in range(7)]
    assert len(set(ports+[mysql_port,mongo_port,redis_port,iam_http,iam_grpc,broker_port]))==13
    api_http, api_https, api_grpc, api_grpc_health, collection_http, collection_https, worker_http = ports
    role_specs = {
        'api':('apiserver',api_http,api_https),
        'collection':('collection-server',collection_http,collection_https),
        'worker':('worker',worker_http,None),
    }
    configs = {}
    delegation = secrets.token_hex(40)
    for role,(template,http,https) in role_specs.items():
        c = yaml.safe_load((checkout/f'configs/{template}.dev.yaml').read_text())
        cert,key = map(str,tls[role])
        if role != 'worker':
            c['insecure'].update({'bind-address':'127.0.0.1','bind-port':http})
            c['secure'].update({'bind-address':'127.0.0.1','bind-port':https,
                                'tls':{'cert-file':cert,'private-key-file':key}})
            endpoint = f'127.0.0.1:{iam_grpc}'
            c['iam']['grpc'].update(address=endpoint,tls={'enabled':True,'ca-file':tls_ca,'cert-file':cert,'key-file':key})
            c['iam']['jwks'].update(url=f'http://127.0.0.1:{iam_http}/.well-known/jwks.json',**{'grpc-endpoint':endpoint})
            c['delegated-subject']={'enabled':True,'current-key':delegation,'ttl':'60s'}
        else:
            c['metrics'].update(bind_address='127.0.0.1',bind_port=http)
        if role in ('api','worker'):
            c['mysql'].update(host=f'127.0.0.1:{mysql_port}',username='root',password=mysql_password,database=sql_name,
                              **{'log-level':1})
            c['mongodb'].update(database=mongo_name, url=f'mongodb://127.0.0.1:{mongo_port}/?replicaSet=m1dev&directConnection=true',
                                **{'enable-logger':False,'max-pool-size':8})
            broker_role = 'm3-qs-apiserver' if role=='api' else 'm3-qs-worker'
            c['messaging']['rocketmq'].update(endpoint=f'127.0.0.1:{broker_port}',routes_file=str(routes),
                                              ca_file=str(broker_ca),credentials_file=str(credentials[broker_role]))
            if role == 'api':
                c['messaging']['rocketmq']['transactions']['qs.mysql']['credentials_file']=str(credentials[broker_role])
                c['messaging']['rocketmq']['transactions']['qs.mongo']['credentials_file']=str(credentials['m3-qs-mongo'])
                c['migration']['database']=''
                c['grpc'].update({'bind-address':'127.0.0.1','bind-port':api_grpc,'healthz-port':api_grpc_health,
                                  'tls-cert-file':cert,'tls-key-file':key})
                c['grpc']['mtls']['ca-file']=tls_ca
                c['grpc']['auth']['enabled']=False
                c['grpc']['acl'].update(enabled=True,**{'config-file':'configs/grpc-acl.prod.yaml'})
            else:
                c['grpc']['apiserver-addr']=f'127.0.0.1:{api_grpc}'
        else:
            c['grpc_client']['endpoint']=f'127.0.0.1:{api_grpc}'
        if role != 'api':
            client = c['grpc'] if role=='worker' else c['grpc_client']
            client.update({'tls-ca-file':tls_ca,'tls-cert-file':cert,'tls-key-file':key})
        for profile in [c['redis'],*c['redis_profiles'].values()]:
            profile.update(host='127.0.0.1',port=redis_port,username='default',password=redis_password)
        if role == 'collection':
            assert c['log']['output-paths'] == ['stdout']
            assert c['log']['error-output-paths'] == ['stderr']
            receipt['collection_log_sinks_from_source'] = True
        elif role == 'api':
            c['log'].update({'level':'warn','format':'json','enable-color':False,'enable-level-output':False,
                             'enable-time-rotation':False,'output-paths':['stdout'],'error-output-paths':['stderr']})
            receipt['qs_api_fixture_log_level'] = c['log']['level']
            receipt['qs_api_expected_database_resources'] = [
                'mysql','mongodb','redis/default',
                *['redis/profile/'+name for name in sorted(c['redis_profiles'])],
            ]
        else:
            c['log']['output-paths']=['stdout']
        path=checkout/'configs'/f'm1-owned-{role}.yaml'
        path.write_text(yaml.safe_dump(c))
        path.chmod(0o600)
        configs[role]=path
    env=dict(fixture_env(),MYSQL_HOST='127.0.0.1',MYSQL_PORT=str(mysql_port),MYSQL_USER='root',MYSQL_PASSWORD=mysql_password,
             MONGO_HOST='127.0.0.1',MONGO_PORT=str(mongo_port),REDIS_HOST='127.0.0.1',REDIS_PORT=str(redis_port),
             REDIS_USERNAME='default',REDIS_PASSWORD=redis_password,CHECK_TIMEOUT='5')
    args=['make','ENV=dev','APISERVER_CONFIG='+str(configs['api']),'COLLECTION_CONFIG='+str(configs['collection']),
          'WORKER_CONFIG='+str(configs['worker']),f'APISERVER_PORT={api_http}',f'COLLECTION_PORT={collection_http}',f'WORKER_PORT={worker_http}']
    roles={'api':('apiserver','qs-apiserver',api_http,'/readyz'),
           'collection':('collection','collection-server',collection_http,'/readyz'),
           'worker':('worker','qs-worker',worker_http,'/readyz')}
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def fetch(port,path):
        with opener.open(f'http://127.0.0.1:{port}{path}',timeout=2) as response:
            return response.status,response.read(65536)
    process_observations = {}
    receipt['qs_process_observations'] = process_observations

    def owned_pid(role):
        filename,binary,_,_=roles[role]
        path=checkout/'tmp/pids'/f'{filename}.pid'
        if not path.is_file():
            process_observations[role] = {'state':'missing_pid_file'}
            return None
        pid=int(path.read_text().strip())
        proc = Path('/proc') / str(pid)
        try:
            argv = (proc/'cmdline').read_bytes()
            stat = (proc/'stat').read_text().rsplit(')',1)[1].split()
            parent_matches = int(stat[1]) == os.getpid()
            if stat[0] == 'Z':
                process_observations[role] = {'state':'zombie','owned_parent':parent_matches}
                if parent_matches:
                    finished,status = os.waitpid(pid,os.WNOHANG)
                    if finished:
                        process_observations[role]['early_exit'] = os.waitstatus_to_exitcode(status)
                return None
            executable_matches = (proc/'exe').resolve(strict=True) == (checkout/'bin'/binary).resolve(strict=True)
            cwd_matches = (proc/'cwd').resolve(strict=True) == checkout.resolve(strict=True)
        except (FileNotFoundError, ProcessLookupError):
            process_observations[role] = {'state':'missing_process'}
            return None
        argv_matches = argv == b'\0'.join((os.fsencode('./bin/'+binary),os.fsencode('--config='+str(configs[role])),b''))
        process_observations[role] = {'state':stat[0], 'owned_parent':parent_matches,
                                      'argv_matches':argv_matches,'executable_matches':executable_matches,
                                      'working_directory_matches':cwd_matches}
        return pid if all((argv_matches,executable_matches,cwd_matches,parent_matches)) else None
    original_pids = {}
    exits = {}
    try:
        rejected = 'm1-fixture-invalid-redis-credential'
        start_check = time.monotonic()
        error = subprocess.run(args+['-j4','quick-start'],cwd=checkout, env={**env,'REDIS_PASSWORD':rejected},
                               text=True,capture_output=True, timeout=30)
        out = error.stdout + error.stderr
        assert error.returncode != 0 and 'Redis Cache' in out and '连接失败' in out
        assert rejected not in out and redis_password not in out
        assert '构建所有服务' not in out and '启动 qs-apiserver' not in out
        assert not any((checkout/'bin'/item[1]).exists() for item in roles.values())
        assert not any((checkout/'tmp/pids'/f'{item[0]}.pid').exists() for item in roles.values())
        (receipt_dir/'qs-invalid-redis-quick-start.log').write_text(out)
        receipt['invalid_redis_rejected'] = dict(make_jobs=4,exit=error.returncode, seconds=round(time.monotonic()-start_check,2),
                                                  no_binaries_produced=True, no_process_started=True,
                                                  no_secret_in_output=True)
        startup = os.environ['M1_STARTUP_MODE']
        assert startup in ('quick', 'individual')
        receipt['startup_mode'] = startup
        if startup == 'quick':
            log_run('qs-quick-start',args+['-j4','quick-start'],checkout,env,timeout=700)
        else:
            log_run('qs-manual-check-infra',args+['check-infra'],checkout,env)
            log_run('qs-manual-build-all',args+['build-all'],checkout,env,timeout=700)
            assert not any((checkout/'tmp/pids'/f'{item[0]}.pid').exists() for item in roles.values())
        receipt['binary_sha256']={role:hashlib.file_digest((checkout/'bin'/item[1]).open('rb'),'sha256').hexdigest() for role,item in roles.items()}
        sdk_versions = {}
        for role, (_, binary, _, _) in roles.items():
            result = run(['go','version','-m',str(checkout/'bin'/binary)], env=fixture_env())
            sdk, = [
                parts[2] for line in result.stdout.splitlines()
                if len(parts := line.split()) >= 3 and parts[:2] == ['dep','github.com/FangcunMount/reliable-messaging']
            ]
            assert sdk == 'v0.6.2', (role, sdk)
            sdk_versions[role] = sdk
        receipt['qs_sdk_build_versions'] = sdk_versions
        receipt['qs_ready'] = ready = {}
        if startup == 'individual':
            receipt['qs_manual_launch_order'] = []
        for role,(target,_,port,path) in roles.items():
            if startup == 'individual':
                log_run('qs-manual-run-'+target,args+['-j4','run-'+target],checkout,env)
                for later_role, item in roles.items():
                    if later_role != role and later_role not in ready:
                        assert not (checkout/'tmp/pids'/f'{item[0]}.pid').exists(), later_role
            # Reading procfs across nohup's exec can briefly mix the two process images.
            ownership_deadline = time.monotonic() + 2
            while not owned_pid(role):
                if process_observations[role].get('state') in ('zombie', 'missing_process') or time.monotonic() >= ownership_deadline:
                    receipt['qs_readiness_failure'] = {'role':role, **process_observations[role]}
                    raise RuntimeError(f'owned {role} process identity did not settle: {process_observations[role]}')
                time.sleep(.05)
            for _ in range(100):
                if not owned_pid(role):
                    receipt['qs_readiness_failure'] = {'role':role, **process_observations[role]}
                    raise RuntimeError(f'owned {role} process invalid before readiness: {process_observations[role]}')
                try:
                    status,body=fetch(port,path)
                    if role=='worker':
                        worker_state=json.loads(body)
                        assert worker_state['redis']['summary']['ready'] is True
                        if 'Worker started, waiting for events' not in (checkout/'logs/worker.log').read_text():
                            time.sleep(.25)
                            continue
                    assert status==200
                    ready[role]={'path':path,'http':status,'body_sha256':hashlib.sha256(body).hexdigest()}
                    break
                except (OSError,ValueError,AssertionError,KeyError):
                    time.sleep(.25)
            else:
                raise RuntimeError(f'owned {role} readiness deadline')
            if startup == 'individual':
                receipt['qs_manual_launch_order'].append(role)
        assert all(owned_pid(role) for role in roles)
        log_run('qs-make-health',args+['health'],checkout,env)
        jwks_status,jwks=fetch(iam_http,'/.well-known/jwks.json')
        keys=json.loads(jwks)['keys']
        assert jwks_status==200 and keys and any(row['kty']=='RSA' for row in keys)
        iam_call=['grpcurl','-cacert',tls_ca,'-cert',str(tls['api'][0]),'-key',str(tls['api'][1]),
                  '-import-path',str(iam/'api/grpc'),'-proto','iam/authz/v4/authz.proto',
                  '-d','{}',f'127.0.0.1:{iam_grpc}','iam.authz.v4.AuthorizationService/GetCommittedPolicyVersion']
        policy=run(iam_call,timeout=15,env=fixture_env())
        version=int(json.loads(policy.stdout)['policyVersion'])
        assert version>0
        receipt['actual_iam_connection']={'jwks_http':jwks_status,'public_keys':len(keys),'committed_policy_version':version,
                                          'principal':'qs-apiserver.svc','mtls':True}
        catalog_path='/api/v1/assessment-models?keyword=M1%20isolated%20catalog%20fixture'
        status,body=fetch(collection_http,catalog_path)
        response=json.loads(body)
        assert status==200 and response['code']==0 and response['data']['total']==1
        models=response['data']['models']
        assert len(models)==1 and models[0]['code']=='M1-OWNED-CATALOG'
        status_miss,missing=fetch(collection_http,'/api/v1/assessment-models?keyword=M1%20absent%20fixture')
        assert status_miss==200 and json.loads(missing)['data']['total']==0
        receipt['qs_public_catalog_read']={'http':status,'body_sha256':hashlib.sha256(body).hexdigest(),
                                          'record_code':models[0]['code'],'total':1,'negative_filter_total':0}
        original_pids = {role: owned_pid(role) for role in roles}
        assert all(original_pids.values())
        log_run('qs-make-stop-all',args+['stop-all'],checkout,env)
        deadline = time.monotonic()+60
        pending = dict(original_pids)
        while pending and time.monotonic()<deadline:
            for role,pid in list(pending.items()):
                finished,status=os.waitpid(pid,os.WNOHANG)
                if finished:
                    exits[role]=os.waitstatus_to_exitcode(status)
                    del pending[role]
            if pending:
                time.sleep(.16)
        receipt['qs_actual_exit_codes']=exits
        assert not pending and set(exits.values())=={0}, f'owned shutdown pending={list(pending)} exits={exits}'
        assert not any((checkout/'tmp/pids'/f'{item[0]}.pid').exists() for item in roles.values())
        for _,_,port,_ in roles.values():
            with socket.socket() as client:
                client.settimeout(1)
                assert client.connect_ex(('127.0.0.1',port)) != 0
        receipt['qs_listener_and_pid_files_released']=True

        events = shutdown_events((checkout/'logs/apiserver.log').read_text())
        receipt['qs_api_shutdown_events'] = events
        stages = shutdown_results(events,'stage')
        resources = shutdown_results(events,'resource')
        receipt['qs_api_shutdown_stages']=stages
        receipt['qs_api_database_shutdown']=resources
        assert set(stages)=={'transaction_drain','container_cleanup','publisher'} and set(stages.values())=={'success'}, stages
        assert events[:3] == [
            {'kind':'stage','key':key,'result':'success'}
            for key in ('transaction_drain','container_cleanup','publisher')
        ], events
        assert set(resources)==set(receipt['qs_api_expected_database_resources']), resources
        assert set(resources.values())=={'success'}, resources
    finally:
        receipt['qs_process_logs'] = {}
        signatures = {
            'address_in_use':'address already in use',
            'permission_denied':'permission denied',
            'config_error':'failed to load config',
            'redis_error':'failed to connect to redis',
            'tls_error':'tls handshake',
            'grpc_error':'failed to connect to qs-apiserver',
            'panic':'panic:',
        }
        for role in reversed(roles):
            if role in exits:
                continue
            pid=original_pids.get(role) or owned_pid(role)
            if pid:
                try:
                    before,_=os.waitpid(pid,os.WNOHANG)
                    if not before:
                        os.kill(pid,signal.SIGKILL)
                        os.waitpid(pid,0)
                except (ChildProcessError, ProcessLookupError):
                    pass
        for log in (checkout/'logs').glob('*.log'):
            raw = log.read_text(errors='replace')
            body = raw.lower()
            receipt['qs_process_logs'][log.name] = {
                'lines':len(body.splitlines()),
                'signatures':[key for key,phrase in signatures.items() if phrase in body],
            }
            fault = panic_fingerprint(raw)
            if fault:
                receipt['qs_process_logs'][log.name]['panic'] = fault
            shutil.copyfile(log,receipt_dir/('qs-service-'+log.name))
