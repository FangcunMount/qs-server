def setup_checker_handoff(directory, fixture, broker_id, api_image, password, mongo_db, mysql_db, app_owners, project):
    """Use the exact Linux binary retained on ServerA in isolated DB/Broker namespaces."""
    import hashlib
    import json
    import os
    import subprocess
    import time
    from pathlib import Path
    import yaml

    binary = Path(os.environ['F02_CHECKER_BINARY']).resolve()
    binary_sha = hashlib.sha256(binary.read_bytes()).hexdigest()
    assert binary_sha == os.environ['F02_CHECKER_SHA256']
    raw_config = (json.dumps(yaml.safe_load((fixture/'api.yaml').read_text()),sort_keys=True)+'\n').encode()
    config = fixture/'checker.json'
    config.write_bytes(raw_config)
    config.chmod(0o644)
    config_sha = hashlib.sha256(raw_config).hexdigest()
    bindings = directory/'checker.env'
    bindings.write_text(
        f'QS_OFFLINE_MYSQL_DSN=qs_runtime_fixture:{password}@tcp(mysql:3306)/{mysql_db}?parseTime=true\n'
        f'QS_OFFLINE_MONGO_URI=mongodb://mongo:27017/?replicaSet=m1dev&directConnection=true\n')
    bindings.chmod(0o600)
    cli = '/fixture-cli'
    network = 'container:'+broker_id
    image_arguments = ('--platform','linux/amd64','--pull=never','--network',network,'--read-only',
                       '--cap-drop','ALL','--security-opt','no-new-privileges','--no-healthcheck',
                       '--user','2000:2000','--env-file',str(bindings),
                       '--mount',f'type=bind,src={binary},dst={cli},readonly',
                       '--mount',f'type=bind,src={fixture},dst=/fixture,readonly',
                       '--tmpfs','/tmp:rw,nosuid,nodev,size=16m,uid=2000,gid=2000,mode=0700',
                       '--entrypoint',cli,api_image)
    selected = (f'--mysql-database={mysql_db}',f'--mongo-database={mongo_db}')
    snapshot = json.loads(dc('run','--rm',*image_arguments,*selected,'--timeout=30s',timeout=40))
    assert snapshot['read_only'] and snapshot['snapshot']['source_sha']=='4620d11e2cffbc4b67b43965812cff3340f0be43'
    pair = snapshot['snapshot']
    assert (pair['mysql_version'],pair['mongo_version'])==(111,44)
    record = {'tool_sha256':binary_sha,'config_sha256':config_sha,'observed_pair':snapshot,
              'production':False,'runs':{}}
    status_path = lambda op: f'/tmp/qs-owner-drain-{op}/status.json'
    live = {}

    def inspect(cid):
        item,=json.loads(dc('container','inspect',cid))
        return item['State']

    def save_status(run_id, step, sample):
        (receipt_dir/f'{run_id}-{step}.json').write_text(json.dumps(sample,indent=2)+'\n')

    def samples(cid, op, phase, budget=45):
        end=time.monotonic()+budget
        while time.monotonic()<end:
            if phase!='stopped':
                assert inspect(cid)['Running'], f'{op} exited before {phase}'
            raw=dc('exec',cid,'cat',status_path(op),check=False)
            if raw:
                status=json.loads(raw)
                assert status['operation_id']==op and status['forward_only'] and status['registered_mysql_version']==111
                assert not status['new_sends_enabled'] and not status['business_runtime_started'] and not status['database_ddl']
                if status['phase']==phase and status['available'] and status['no_observed_unresolved']:
                    assert {item['owner'] for item in status['owners']}=={'qs.mysql','qs.mongo'}
                    return status
            time.sleep(.5)
        raise RuntimeError(f'{op} did not reach {phase}')

    def open_bridge(run_id, stage, children, chosen):
        assert not live
        api=children['api']
        assert inspect(api)['Running']
        original_owners=app_owners(stage+'-before-checker')
        op=str(int(time.time()*1000))+'-'+str(len(record['runs'])+1)
        name=project+'-checker-'+run_id
        cid=dc('run','-d','--name',name,*image_arguments,*selected,
               '--owner-drain','--owner-drain-forward','--owner-drain-config=/fixture/checker.json',
               f'--owner-drain-config-sha256={config_sha}',f'--owner-drain-operation={op}',
               '--owner-drain-mysql-identity='+pair['mysql_identity_sha256'],
               '--owner-drain-mongo-identity='+pair['mongo_cluster_sha256'],'--timeout=4m')
        live.update(id=cid,operation=op,run_id=run_id,old_api=api)
        status=samples(cid,op,'checking')
        assert inspect(api)['Running']
        save_status(run_id,'ready-before-api-stop',status)
        record['runs'][run_id]={'operation_id':op,'old_api':api,'old_api_image':chosen['api']['engine_id'],
                               'old_api_and_checker_overlap':True,'old_api_owners':original_owners}

    def close_bridge(stage, children, chosen):
        cid, op, run_id, old_api = (live[key] for key in ('id','operation','run_id','old_api'))
        old=inspect(old_api)
        assert old['Status']=='exited' and old['ExitCode']==int(run_id=='restored')
        assert children['api']!=old_api and inspect(children['api'])['Running']
        status=samples(cid,op,'checking')
        save_status(run_id,'ready-after-api-exit',status)
        replacement = app_owners(stage+'-before-checker-close')
        binding={'operation_id':op,'replacement_api':children['api'],'replacement_image':chosen['api']['engine_id'],
                 'replacement_owners':replacement,'old_api':old_api}
        digest=hashlib.sha256(json.dumps(binding,sort_keys=True).encode()).hexdigest()
        request=json.dumps({'operation_id':op,'replacement_owner_ready':True,
                            'writers_stopped':False,'receipt_sha256':digest})+'\n'
        argv=docker+['exec','-i',cid,'sh','-ec',f'umask 077; set -C; cat > /tmp/qs-owner-drain-{op}/stop.json']
        subprocess.run(argv,input=request,text=True,capture_output=True,check=True,timeout=8)
        wait = dc('wait',cid,timeout=45)
        assert wait=='0' and inspect(cid)['Status']=='exited' and inspect(children['api'])['Running']
        logs=run(docker+['logs',cid],check=False,timeout=10)
        (receipt_dir/f'{run_id}-checker.stdout').write_text(logs.stdout)
        (receipt_dir/f'{run_id}-checker.stderr').write_text(logs.stderr)
        stopped=json.loads(logs.stdout.splitlines()[-1])
        assert stopped['phase']=='stopped' and stopped['forward_only'] and stopped['operation_id']==op
        assert all(item['sdk']['Stopped'] for item in stopped['owners'])
        save_status(run_id,'stop-request',json.loads(request))
        record['runs'][run_id].update(replacement=binding,bridge_ready_after_old_exit=True,
                                      checker_exit=0,receipt_sha256=digest)
        dc('rm',cid)
        live.clear()

    def handoff(stage, children, chosen):
        if stage is None:
            if live:
                # Only tear down the isolated fixture after failure, preserving stderr.
                result=run(docker+['logs',live['id']],timeout=10,check=False)
                (receipt_dir/'incomplete-checker.stdout').write_text(result.stdout)
                (receipt_dir/'incomplete-checker.stderr').write_text(result.stderr)
                dc('rm','-f',live['id'])
            return
        transitions={'original':'candidate','candidate':'rollback','rollback':'fault','fault':'restored'}
        if stage!='original':
            close_bridge(stage,children,chosen)
        if stage in transitions:
            open_bridge(transitions[stage],stage,children,chosen)
        else:
            assert stage=='restored' and set(record['runs'])==set(transitions.values())
            (receipt_dir/'checker-receipt.json').write_text(json.dumps(record,indent=2)+'\n')

    return handoff
