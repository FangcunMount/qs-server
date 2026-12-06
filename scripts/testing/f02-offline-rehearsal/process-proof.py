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


def process_proof(directory, compose, broker_name, route, creds_path, ca, mysql_tls, mysql_port, redis_port, mysql_password, redis_password, grpc, image_http, image_grpc):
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
    process_dir=directory
    service_env={key:value for key,value in os.environ.items() if key in ('PATH','HOME','TMPDIR','LANG','LC_ALL')}
    cfg=yaml.safe_load((iam/'configs/apiserver.dev.yaml').read_text())
    cfg['insecure'].update({'bind-address':'0.0.0.0','bind-port':9080})
    cfg['secure'].update({'bind-address':'127.0.0.1','bind-port':9444,
                         'tls':{'cert-file':str(mysql_tls/'server.crt'),'private-key-file':str(mysql_tls/'server.key')}})
    cfg['grpc'].update({'bind-address':'127.0.0.1','bind-port':9090,'healthz-port':9091})
    cfg['grpc']['mtls'].update({'cert-file':str(mysql_tls/'server.crt'),'key-file':str(mysql_tls/'server.key'),
                              'ca-file':str(mysql_tls/'server.crt'),'enable-auto-reload':False})
    cfg['tls'].update(cert=str(mysql_tls/'server.crt'),key=str(mysql_tls/'server.key'))
    cfg['mysql'].update(host=f'127.0.0.1:{mysql_port}',username='runtime_fixture',password=runtime_pw,
                        database='iam_test',**{'tls-mode':'VERIFY_IDENTITY','tls-ca-file':str(mysql_tls/'server.crt'),'log-level':1})
    cfg['migration'].update(enabled=False,database='iam_test')
    cfg['redis']['cache'].update(host='127.0.0.1',port=redis_port,username='default',password=redis_password,
                                **{'enable-logging':False})
    cfg['idp']['encryption-key']=secrets.token_hex(32)
    cfg['jwks'].update(keys_dir='/app/data/keys',auto_init=True)
    cfg['suggest']['enable']=False
    cfg['debug']['cache_governance']['enabled']=False
    cfg['log'].update({'enable-color':False,'enable-level-output':False,'output-paths':['stdout']})
    route_path=process_dir/'route.json'
    route_fields={'topic','subscription','message_type','owner','route_revision','physical_topic','consumer_group','naming_scheme'}
    route_path.write_text(json.dumps({'version':3,'routes':[{k:route[k] for k in route_fields}]}))
    cfg['messaging'].update(endpoint=f'127.0.0.1:{grpc}',credentials_file=str(creds_path),ca_file=str(ca),
                            routes_file=str(route_path),instance_id='iam-primary-1',publish_enabled=True,require_fresh_bootstrap=True,
                            transactions={'iam.mysql':{'store_id':'iam-f05-full','writer_epoch':'proof-1','route_revision':'m3-1'}})
    app_tls=issue_service_tls(directory)
    cfg['grpc']['mtls'].update({'cert-file':str(app_tls['iam'][0]),'key-file':str(app_tls['iam'][1]),'ca-file':str(app_tls['ca'])})
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def ready(child, http_port=image_http):
        last = None
        for _ in range(110):
            if child.poll() is not None:
                raise RuntimeError('apiserver exited before readiness')
            try:
                with opener.open(f'http://127.0.0.1:{http_port}/readyz',timeout=1.5) as response:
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
    call_policy=['grpcurl','-cacert',str(app_tls['ca']),'-cert',str(app_tls['api'][0]),'-key',str(app_tls['api'][1]),
                  '-import-path',str(iam/'api/grpc'),'-proto','iam/authz/v4/authz.proto',
                  '-d','{}',f'127.0.0.1:{image_grpc}','iam.authz.v4.AuthorizationService/GetCommittedPolicyVersion']

    fixture=directory/'iam-oci-input'
    fixture.mkdir(mode=0o755)
    fixture.chmod(0o755)
    files={
        'mysql-ca.crt': mysql_tls/'server.crt', 'rocketmq-ca.crt': ca,
        'iam.crt': app_tls['iam'][0], 'iam.key': app_tls['iam'][1], 'service-ca.crt': app_tls['ca'],
        'https.key': mysql_tls/'server.key', 'credentials.json': creds_path, 'route.json': route_path,
    }
    for name,source in files.items():
        shutil.copyfile(source,fixture/name)
        (fixture/name).chmod(0o644)
    image_cfg=yaml.safe_load(yaml.safe_dump(cfg))
    image_cfg['seed_mock_auth']={'enabled':True,'shared_secret':secrets.token_hex(32)}
    image_cfg['insecure'].update({'bind-address':'0.0.0.0','bind-port':9080})
    image_cfg['secure'].update({'bind-address':'0.0.0.0','bind-port':9444,
        'tls':{'cert-file':'/fixture/mysql-ca.crt','private-key-file':'/fixture/https.key'}})
    image_cfg['grpc'].update({'bind-address':'0.0.0.0','bind-port':9090,'healthz-port':9091})
    image_cfg['grpc']['mtls'].update({'cert-file':'/fixture/iam.crt','key-file':'/fixture/iam.key',
                                    'ca-file':'/fixture/service-ca.crt'})
    image_cfg['tls'].update(cert='/fixture/mysql-ca.crt',key='/fixture/https.key')
    image_cfg['mysql'].update(host='mysql:3306',**{'tls-ca-file':'/fixture/mysql-ca.crt'})
    image_cfg['redis']['cache'].update(host='redis',port=6379)
    image_cfg['messaging'].update(endpoint=f'127.0.0.1:{grpc}',credentials_file='/fixture/credentials.json',
        ca_file='/fixture/rocketmq-ca.crt',routes_file='/fixture/route.json')
    image_cfg['jwks']['keys_dir']='/app/data/keys'
    image_cfgpath=fixture/'apiserver.yaml'
    image_cfgpath.write_text(yaml.safe_dump(image_cfg))
    image_cfgpath.chmod(0o644)
    broker_state=json.loads(dc('container','inspect',broker_name))[0]
    assert broker_state['Config']['Labels']['com.docker.compose.project']==project
    (network_name,)=broker_state['NetworkSettings']['Networks']
    network,=json.loads(dc('network','inspect',network_name))
    assert network_name==project+'_rocketmq'
    assert network['Labels']['com.docker.compose.project']==project
    assert network['Labels']['com.docker.compose.network']=='rocketmq'
    network_id=network['Id']
    assert broker_state['NetworkSettings']['Networks'][network_name]['NetworkID']==network_id
    bindings=broker_state['HostConfig']['PortBindings']
    for port, expected in ((9080,image_http),(9090,image_grpc)):
        assert bindings[f'{port}/tcp']==[{'HostIp':'127.0.0.1','HostPort':str(expected)}]
    assert all(binding['HostIp']=='127.0.0.1' for values in bindings.values() for binding in values)
    broker_id=broker_state['Id']
    receipt['iam_oci_fixture_network_owned']=True
    receipt['iam_oci_shared_only_fixture_broker_namespace']=True

    def jwks_sha256(http_port=image_http):
        with opener.open(f'http://127.0.0.1:{http_port}/.well-known/jwks.json',timeout=3) as response:
            keys=json.loads(response.read(65536))['keys']
        assert len(keys)==1 and keys[0]['kty']=='RSA' and 'd' not in keys[0]
        return hashlib.sha256(json.dumps(keys,sort_keys=True,separators=(',',':')).encode()).hexdigest()

    bootstrap_env=directory/'maintenance.env'
    bootstrap_env.write_text(
        f'MYSQL_HOST=mysql\nMYSQL_PORT=3306\nMYSQL_USER=bootstrap_fixture\nMYSQL_PASSWORD={migrate_pw}\n'
        'MYSQL_DATABASE=iam_test\nMYSQL_TLS_MODE=VERIFY_IDENTITY\nMYSQL_TLS_CA_FILE=/fixture/mysql-ca.crt\n')
    bootstrap_env.chmod(0o600)
    maintenance=docker+['run','--rm','--pull=never','--platform','linux/amd64','--network',network_id,
        '--read-only','--cap-drop','ALL','--security-opt','no-new-privileges','--env-file',str(bootstrap_env),
        '--mount',f'type=bind,src={fixture},dst=/fixture,readonly','--entrypoint','/app/iam-maintenance',
        oci_image,'fresh-transaction-bootstrap','--database','iam_test','--server-uuid',server,
        '--confirm','CLAIM_FRESH_IAM_DATABASE']
    def init_fixture(stage, changed):
        init=run(maintenance,timeout=140,check=False)
        (receipt_dir/f'{stage}.json').write_text(json.dumps({
            'exit':init.returncode,'stdout':init.stdout.replace(migrate_pw,'[fixture credential]'),
            'stderr':init.stderr.replace(migrate_pw,'[fixture credential]')},indent=2)+'\n')
        assert init.returncode==0
        assert json.loads(init.stdout)==dict(database='iam_test',server_uuid=server,version=45,changed=changed)
    init_fixture('maintenance-first',True)
    init_fixture('maintenance-resume',False)
    assert sql("SELECT version,dirty FROM schema_migrations; SELECT completed,delivery FROM iam_fresh_bootstrap_journal; "
               "SELECT COUNT(*) FROM iam_bootstrap_policy_notification WHERE delivery_committed=0; "
               "SELECT COUNT(*) FROM rm_tx_binding; SELECT COUNT(*) FROM rm_tx_request; "
               "SELECT COUNT(*) FROM domain_event_outbox; SELECT COUNT(*) FROM rm_outbox;") == '45\t0\n35\ttransaction-v1\n2\n0\n0\n0\n0'
    notifications_sql=("SELECT phase,SHA2(CONCAT_WS(':',HEX(event_id),SHA2(input_bytes,256),HEX(fingerprint)),256) "
                       "FROM iam_bootstrap_policy_notification ORDER BY phase")
    notifications=sql(notifications_sql)
    assert [row.split('\t')[0] for row in notifications.splitlines()]==['33','35']
    assert sql("START TRANSACTION; INSERT INTO rm_tx_binding(owner,store_id,writer_epoch,schema_version) "
               "VALUES('iam.mysql','iam-f05-full','proof-1',1); UPDATE iam_authz_message_protocol SET "
               "protocol_type='transaction',store_id='iam-f05-full',writer_epoch='proof-1',route_revision='m3-1',generation=2 "
               "WHERE owner='iam.mysql' AND protocol_type='outbox' AND generation=1; SELECT ROW_COUNT(); COMMIT;")=='1'
    receipt['bootstrap_phases']=[33,35]
    receipt['bootstrap_ledger_version']=45
    receipt['bootstrap_resumed_without_change']=True
    receipt['phase_input_sha256']=[row.split('\t')[1] for row in notifications.splitlines()]
    witness_sql=("SELECT SHA2(CONCAT_WS(':',HEX(r.request_key),HEX(r.input_hash),HEX(e.execution_key),"
                 "HEX(w.branch_key),HEX(w.reference),HEX(w.broker_message_id),HEX(w.broker_transaction_id)),256) "
                 "FROM rm_tx_request r JOIN rm_tx_execution e ON e.execution_key=r.active_execution AND e.request_key=r.request_key "
                 "JOIN rm_tx_witness w ON w.execution_key=e.execution_key WHERE r.owner='iam.mysql' AND e.owner=r.owner "
                 "AND w.state='committed' AND w.final_outcome='commit_confirmed' AND LENGTH(w.broker_message_id)>0 "
                 "AND LENGTH(w.broker_transaction_id)>0 ORDER BY r.request_key")
    def verify_runtime(stage,result):
        assert result['components']['domain_event_outbox']['status']=='ok'
        assert result['components']['message_transaction']['status']=='ok'
        policy=subprocess.run(call_policy,cwd=process_dir,env=service_env,timeout=10,text=True,capture_output=True)
        (receipt_dir/f'{stage}-policy.json').write_text(policy.stdout)
        assert policy.returncode==0 and int(json.loads(policy.stdout)['policyVersion'])==4
        assert sql(notifications_sql)==notifications
        assert sql("SELECT COUNT(*) FROM iam_bootstrap_policy_notification WHERE delivery_committed=1; "
                   "SELECT COUNT(*) FROM rm_tx_request; SELECT COUNT(*) FROM rm_tx_execution; "
                   "SELECT COUNT(*) FROM rm_tx_witness; SELECT COUNT(*) FROM domain_event_outbox; "
                   "SELECT COUNT(*) FROM rm_outbox;")=='2\n2\n2\n2\n0\n0'
        witness=sql(witness_sql).splitlines()
        assert len(set(witness))==2 and all(len(digest)==64 for digest in witness)
        for _ in range(8):
            progress=offset_progress()
            if len(progress)==1 and progress[0][1:4]==[2,2,0]:
                break
            time.sleep(1)
        else:
            raise RuntimeError('fixture broker and consumer offsets did not converge')
        jwks=jwks_sha256()
        if stage=='restart':
            assert witness==receipt['stages']['cold-start']['witness_sha256']
            assert jwks==receipt['stages']['cold-start']['fixture_public_jwks_sha256']
        return dict(ready_http=200,policy_version=4,mtls=True,broker_offset=2,consumer_offset=2,lag=0,
                    fixture_public_jwks_sha256=jwks,witness_sha256=witness)

    def observe_image(stage):
        name=project+'-'+stage
        label='org.fangcunmount.f05.fixture'
        command=('run','-d','--pull=never','--platform','linux/amd64','--name',name,'--label',f'{label}={project}',
                 '--network',f'container:{broker_id}','--read-only','--cap-drop','ALL','--security-opt','no-new-privileges',
                 '--no-healthcheck','--mount',f'type=volume,src={key_volume},dst=/app/data/keys,volume-nocopy',
                 '--tmpfs','/home/www/.cache:rw,nosuid,nodev,size=16m,uid=2000,gid=2000,mode=0700',
                 '--tmpfs','/home/www/logs:rw,nosuid,nodev,size=16m,uid=2000,gid=2000,mode=0700',
                 '--tmpfs','/tmp:rw,nosuid,nodev,size=16m,uid=2000,gid=2000,mode=0700',
                 '--mount',f'type=bind,src={fixture},dst=/fixture,readonly',
                 oci_image,'--config','/fixture/apiserver.yaml')
        cid=dc(*command,timeout=25)
        def state():
            item,=json.loads(dc('container','inspect',cid))
            assert item['Id']==cid and item['Config']['Labels'][label]==project and item['Image']==oci_image
            return item
        class Process:
            def poll(self):
                info=state()['State']
                return None if info['Running'] else info['ExitCode']
        try:
            item=state()
            assert item['Config']['User']=='www' and item['HostConfig']['ReadonlyRootfs']
            keys,=[mount for mount in item['Mounts'] if mount['Destination']=='/app/data/keys']
            assert keys['Type']=='volume' and keys['Name']==key_volume and keys['RW']
            assert item['HostConfig']['NetworkMode']==f'container:{broker_id}'
            assert not item['HostConfig']['PortBindings']
            raw=dc('exec',cid,'/bin/sh','-ec','id -u; id -g; sha256sum /app/apiserver /app/iam-maintenance')
            uid,gid,digest,maintenance_digest=raw.splitlines()
            assert uid==gid=='2000' and digest.split()[0]==receipt['apiserver_sha256']
            assert maintenance_digest.split()[0]==receipt['maintenance_sha256']
            facts=verify_runtime(stage,ready(Process()))
            receipt.setdefault('stages',{})[stage]=dict(facts,oci_image=oci_image,uid=2000,gid=2000)
            qs_image_proof(directory,compose,broker_id,broker_state,qs_ports,redis_password,
                           grpc,ca,qs_routes,qs_credentials,app_tls, image_http, image_grpc)
        finally:
            if state()['State']['Running']:
                dc('stop','--time','25',cid,timeout=32)
            terminal=state()['State']
            assert not terminal['Running']
            logs=run(docker+['logs','--tail','180',cid],timeout=12,check=False)
            (receipt_dir/f'{stage}.log').write_text(logs.stdout+logs.stderr)
            dc('rm',cid)
        assert terminal['ExitCode']==0
        receipt['stages'][stage]['exit']=terminal['ExitCode']

    key_volume=project+'-jwks'
    fixture_label='org.fangcunmount.f05.fixture'
    assert dc('volume','create','--label',f'{fixture_label}={project}',key_volume)==key_volume
    try:
        dc('run','--rm','--pull=never','--platform','linux/amd64','--network','none',
           '--read-only','--user','0','--entrypoint','/bin/sh','--label',f'{fixture_label}={project}',
           '--mount',f'type=volume,src={key_volume},dst=/keys,volume-nocopy',oci_image,
           '-ec','chmod 700 /keys; chown 2000:2000 /keys')
        observe_image('cold-start')
    finally:
        volume,=json.loads(dc('volume','inspect',key_volume))
        assert volume['Name']==key_volume and volume['Labels'][fixture_label]==project
        assert dc('volume','rm',key_volume)==key_volume
        receipt['owned_fixture_jwks_volume_removed']=True
    receipt.update(actual_business_verified=True,two_bootstrap_notifications=True,runtime_dml_only=True)
