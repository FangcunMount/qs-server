def source_build(path, target):
    cmd = ['go', 'build', '-C', str(iam), '-trimpath', '-o', str(path), target]
    build_env = {k:v for k,v in os.environ.items() if not k.startswith(('MYSQL_', 'IAM_', 'RM_IAM_', 'REDIS_'))}
    result = run(cmd, timeout=420, env={**build_env, 'GOWORK':'off'}, check=False)
    if result.returncode:
        (receipt_dir/'build.log').write_text(result.stdout+result.stderr)
        raise RuntimeError('source build failed')
    return hashlib.file_digest(path.open('rb'), 'sha256').hexdigest()

def process_proof(directory, compose, broker_name, route, creds_path, ca, mysql_tls, mysql_port, redis_port, mysql_password, redis_password, grpc):
    import re
    import yaml
    import urllib.request
    import urllib.error
    migrate_pw, runtime_pw = secrets.token_hex(24), secrets.token_hex(24)
    sql_command = compose+['exec','-T','mysql','sh','-c','MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql --protocol=TCP -h127.0.0.1 -uroot -N -B --ssl-mode=REQUIRED iam_test']
    def sql(query):
        result = subprocess.run(sql_command, input=query, text=True, capture_output=True, timeout=12)
        if result.returncode:
            raise RuntimeError('fixture database SQL failed')
        return result.stdout.strip()
    receipt['mysql_version'] = sql('SELECT VERSION()')
    server = sql('SELECT @@server_uuid')
    assert sql("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA='iam_test'")=='0'
    sql(f"CREATE USER 'bootstrap_fixture'@'%' IDENTIFIED BY '{migrate_pw}' REQUIRE SSL; "
        "GRANT SELECT,INSERT,UPDATE,DELETE,CREATE,ALTER,DROP,INDEX,REFERENCES,TRIGGER,EXECUTE,EVENT,"
        "CREATE TEMPORARY TABLES,SHOW VIEW ON iam_test.* TO 'bootstrap_fixture'@'%'; "
        f"CREATE USER 'runtime_fixture'@'%' IDENTIFIED BY '{runtime_pw}' REQUIRE SSL; "
        "GRANT SELECT,INSERT,UPDATE,DELETE ON iam_test.* TO 'runtime_fixture'@'%';")
    migrate_grants = sql("SHOW GRANTS FOR 'bootstrap_fixture'@'%'").splitlines()
    runtime_grants = sql("SHOW GRANTS FOR 'runtime_fixture'@'%'").splitlines()
    assert len(migrate_grants)==len(runtime_grants)==2
    assert all('GRANT USAGE ON *.*' in row[0] and ' ON `iam_test`.* ' in row[1] for row in (migrate_grants,runtime_grants))
    assert runtime_grants[1].startswith('GRANT SELECT, INSERT, UPDATE, DELETE ON ')
    process_dir = directory/'app'
    process_dir.mkdir()
    (process_dir/'configs').symlink_to(iam/'configs')
    (process_dir/'keys').mkdir()
    command = [str(directory/'iam-maintenance'),'fresh-transaction-bootstrap','--database','iam_test',
               '--server-uuid',server,'--confirm','CLAIM_FRESH_IAM_DATABASE']
    service_env = fixture_env()
    migrate_env = dict(service_env, MYSQL_HOST='127.0.0.1', MYSQL_PORT=str(mysql_port), MYSQL_USER='bootstrap_fixture',
                       MYSQL_PASSWORD=migrate_pw, MYSQL_DATABASE='iam_test', MYSQL_TLS_MODE='VERIFY_IDENTITY',
                       MYSQL_TLS_CA_FILE=str(mysql_tls/'server.crt'))
    init = subprocess.run(command, cwd=process_dir, env=migrate_env, timeout=130, text=True, capture_output=True)
    (receipt_dir/'maintenance.json').write_text(json.dumps({'exit':init.returncode,'stdout':init.stdout,'stderr':init.stderr},indent=2)+'\n')
    assert init.returncode == 0 and json.loads(init.stdout)==dict(database='iam_test',server_uuid=server,version=45,changed=True)
    assert sql("SELECT version,dirty FROM schema_migrations; SELECT completed,delivery FROM iam_fresh_bootstrap_journal; "
               "SELECT COUNT(*) FROM iam_bootstrap_policy_notification WHERE delivery_committed=0; "
               "SELECT COUNT(*) FROM rm_tx_binding; SELECT COUNT(*) FROM rm_tx_request; SELECT COUNT(*) FROM domain_event_outbox; SELECT COUNT(*) FROM rm_outbox;") == '45\t0\n35\ttransaction-v1\n2\n0\n0\n0\n0'
    original = sql("SELECT GROUP_CONCAT(CONCAT(phase,':',HEX(event_id),':',SHA2(input_bytes,256),':',HEX(fingerprint)) ORDER BY phase) FROM iam_bootstrap_policy_notification")
    assert original.startswith('33:') and ',35:' in original
    assert sql("START TRANSACTION; INSERT INTO rm_tx_binding(owner,store_id,writer_epoch,schema_version) VALUES('iam.mysql','iam-f05-full','proof-1',1); "
               "UPDATE iam_authz_message_protocol SET protocol_type='transaction',store_id='iam-f05-full',writer_epoch='proof-1',route_revision='m3-1',generation=2 "
               "WHERE owner='iam.mysql' AND protocol_type='outbox' AND generation=1; SELECT ROW_COUNT(); COMMIT;")=='1'
    assert sql("SELECT owner,store_id,writer_epoch,schema_version FROM rm_tx_binding; "
               "SELECT owner,protocol_type,store_id,writer_epoch,route_revision,generation FROM iam_authz_message_protocol;") ==            'iam.mysql\tiam-f05-full\tproof-1\t1\niam.mysql\ttransaction\tiam-f05-full\tproof-1\tm3-1\t2'
    receipt['binding_readback'] = True
    ports=[]
    while len(ports)<4:
        candidate=socket_port()
        if candidate not in ports and candidate not in (grpc,mysql_port,redis_port):
            ports.append(candidate)
    http, https, grpc_service, grpc_health = ports
    cfg=yaml.safe_load((iam/'configs/apiserver.dev.yaml').read_text())
    cfg['insecure'].update({'bind-address':'127.0.0.1','bind-port':http})
    cfg['secure'].update({'bind-address':'127.0.0.1','bind-port':https,
                         'tls':{'cert-file':str(mysql_tls/'server.crt'),'private-key-file':str(mysql_tls/'server.key')}})
    cfg['grpc'].update({'bind-address':'127.0.0.1','bind-port':grpc_service,'healthz-port':grpc_health})
    cfg['grpc']['mtls'].update({'cert-file':str(mysql_tls/'server.crt'),'key-file':str(mysql_tls/'server.key'),
                              'ca-file':str(mysql_tls/'server.crt'),'enable-auto-reload':False})
    cfg['tls'].update(cert=str(mysql_tls/'server.crt'),key=str(mysql_tls/'server.key'))
    cfg['mysql'].update(host=f'127.0.0.1:{mysql_port}',username='runtime_fixture',password=runtime_pw,
                        database='iam_test',**{'tls-mode':'VERIFY_IDENTITY','tls-ca-file':str(mysql_tls/'server.crt'),'log-level':1})
    cfg['migration'].update(enabled=False,database='iam_test')
    cfg['redis']['cache'].update(host='127.0.0.1',port=redis_port,username='default',password=redis_password,
                                **{'enable-logging':False})
    cfg['idp']['encryption-key']=secrets.token_hex(32)
    cfg['jwks'].update(keys_dir=str(process_dir/'keys'),auto_init=True)
    cfg['suggest']['enable']=False
    cfg['debug']['cache_governance']['enabled']=False
    cfg['log'].update({'enable-color':False,'enable-level-output':False,'output-paths':['stdout']})
    route_path=process_dir/'route.json'
    route_fields={'topic','subscription','message_type','owner','route_revision','physical_topic','consumer_group','naming_scheme'}
    route_path.write_text(json.dumps({'version':3,'routes':[{k:row[k] for k in route_fields} for row in manifest['routes'] if row['id'] in ('iam-authz-iam','iam-sms')]}))
    cfg['messaging'].update(endpoint=f'127.0.0.1:{grpc}',credentials_file=str(creds_path),ca_file=str(ca),
                            routes_file=str(route_path),instance_id='iam-primary-1',publish_enabled=True,require_fresh_bootstrap=True,
                            transactions={'iam.mysql':{'store_id':'iam-f05-full','writer_epoch':'proof-1','route_revision':'m3-1'}})
    cfgpath=process_dir/'apiserver.yaml'
    cfgpath.write_text(yaml.safe_dump(cfg))
    cfgpath.chmod(0o600)
    api_command=[str(directory/'iam-apiserver'),'--config',str(cfgpath)]
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def ready(child):
        last = None
        for _ in range(110):
            if child.poll() is not None:
                raise RuntimeError('apiserver exited before readiness')
            try:
                with opener.open(f'http://127.0.0.1:{http}/readyz',timeout=1.5) as response:
                    if response.status==200:
                        return json.loads(response.read(65536))
            except (OSError, urllib.error.URLError, ValueError) as err:
                last=type(err).__name__
            time.sleep(0.35)
        raise RuntimeError('apiserver readiness deadline: '+str(last))
    def offset_progress():
        cmd=docker+['exec',broker_name,'java','-Xms32m','-Xmx128m','-cp','/opt/rocketmq/conf:/opt/rocketmq/lib/*',
             'org.apache.rocketmq.tools.command.MQAdminStartup','consumerProgress','-n','nameserver:9876',
             '-g',route['consumer_group'],'-t',route['physical_topic']]
        result=run(cmd,timeout=35,check=False)
        (receipt_dir/'consumer-progress.log').write_text(result.stdout+result.stderr)
        rows=[]
        for line in result.stdout.splitlines():
            fields=line.split()
            if len(fields)>=7 and fields[0]==route['physical_topic'] and all(re.fullmatch(r'-?[0-9]{1,12}',v) for v in fields[2:7]):
                rows.append(list(map(int,fields[2:7])))
        return rows
    receipts=[]
    app_tls = issue_service_tls(directory)
    cfg['grpc']['mtls'].update({'cert-file':str(app_tls['iam'][0]),'key-file':str(app_tls['iam'][1]),'ca-file':str(app_tls['ca'])})
    cfgpath.write_text(yaml.safe_dump(cfg))
    for cycle in (1,2):
        with (receipt_dir/f'apiserver-{cycle}.log').open('xb') as log:
            child=subprocess.Popen(api_command,cwd=process_dir,env=service_env,stdout=log,stderr=subprocess.STDOUT)
            try:
                ready_result=ready(child)
                assert sql("SELECT COUNT(*) FROM iam_bootstrap_policy_notification WHERE delivery_committed=1; SELECT COUNT(*) FROM rm_tx_request; "
                           "SELECT COUNT(*) FROM rm_tx_execution; SELECT COUNT(*) FROM rm_tx_witness WHERE state='committed' AND final_outcome='commit_confirmed';")=='2\n2\n2\n2'
                assert sql("SELECT GROUP_CONCAT(CONCAT(phase,':',HEX(event_id),':',SHA2(input_bytes,256),':',HEX(fingerprint)) ORDER BY phase) FROM iam_bootstrap_policy_notification")==original
                if cycle == 1:
                    progress=[]
                    for _ in range(8):
                        progress=offset_progress()
                        if progress and sum(row[1] for row in progress)==2 and sum(row[2] for row in progress)==2 and all(row[3]==0 for row in progress):
                            break
                        time.sleep(1)
                    else:
                        raise RuntimeError('actual Broker consumer offsets did not converge')
                    receipt['broker_progress']=dict(queues=len(progress),broker_offset=sum(row[1] for row in progress),
                                                    consumer_offset=sum(row[2] for row in progress),diff=0)
                receipts.append({'cycle':cycle,'ready_http':200,'ready':ready_result})
                if cycle == 2:
                    args=(directory, mysql_port, mongo_port, redis_port, mysql_password, redis_password, http, grpc_service, grpc, ca, qs_routes, qs_credentials)
                    try:
                        qs_proof(*args)
                    except (RuntimeError, AssertionError, KeyError, urllib.error.URLError) as first_error:
                        (receipt_dir/'first-start-error.txt').write_text(type(first_error).__name__+': '+str(first_error)+'\n')
                        saved=receipt_dir/'first-start'
                        saved.mkdir(mode=0o700)
                        for path in receipt_dir.glob('qs-*.log'):
                            shutil.copyfile(path,saved/path.name)
                        initial_hash=hashlib.sha256((receipt_dir/'qs-proof.py').read_bytes()).hexdigest()
                        until=time.monotonic()+135
                        while time.monotonic()<until:
                            revision=(receipt_dir/'qs-proof.py').read_bytes()
                            if (receipt_dir/'retry-reviewed.sha256').is_file():
                                digest=hashlib.sha256(revision).hexdigest()
                                if digest!=initial_hash and (receipt_dir/'retry-reviewed.sha256').read_text().strip()==digest:
                                    scope=dict(globals())
                                    exec(compile(revision,'qs-proof-retry.py','exec'),scope)
                                    receipt['qs_replay_driver_sha256']=digest
                                    scope['qs_proof'](*args,attempt=2)
                                    break
                            time.sleep(1)
                        else:
                            raise
            finally:
                if child.poll() is None:
                    child.terminate()
                try:
                    exit_code=child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=10)
                    raise RuntimeError('apiserver drain timed out')
                receipt['exit_'+str(cycle)]=exit_code
            assert exit_code==0
    receipt['readiness']=receipts
    receipt['runtime_dml_only']=True
    receipt['two_bootstrap_notifications']=True
    receipt['actual_business_verified']=True
