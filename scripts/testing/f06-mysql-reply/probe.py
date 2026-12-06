"""Verify receipt coverage and historical reads during isolated MySQL layout transitions."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time

ROOT_PASSWORD = "synthetic-f06-root-only"
ACTOR_PASSWORD = "synthetic-f06-rename-only"
CLIENT_QUERY_ATTRIBUTES = 1 << 27
SOURCES = (
    "000084_standard_reliable_outbox.up.sql",
    "000091_ai_messaging.up.sql",
    "000092_ai_messaging_failures.up.sql",
    "000095_ai_messaging_observations.up.sql",
    "000097_ai_command_retirement.up.sql",
    "000106_transaction_messaging.up.sql",
    "000107_business_retry_schedule.up.sql",
)


def checked(argv, *, raw=None, timeout=30):
    result=subprocess.run(argv,input=raw,capture_output=True,timeout=timeout,check=False)
    if result.returncode:
        raise RuntimeError(f"{argv[0]} isolated fixture returned {result.returncode}: {result.stderr.decode(errors='replace')[-250:]}")
    return result.stdout


def docker(*args, **kwargs):
    return checked(["docker","--host","unix:///var/run/docker.sock",*args],**kwargs)


def inventory():
    return {group:sorted(docker(*args).splitlines()) for group,args in
            (("containers",("ps","-aq","--no-trunc")),("networks",("network","ls","-q","--no-trunc")),
             ("volumes",("volume","ls","-q")))}


def load_packet(stream):
    def exact(n):
        data=b""
        while len(data)<n:
            chunk=stream.recv(n-len(data))
            if not chunk:
                return None
            data+=chunk
        return data
    head=exact(4)
    if head is None:
        return None
    body=exact(int.from_bytes(head[:3],"little"))
    if body is None:
        return None
    return head,body


def exact_query(body, uses_attributes, sql):
    if not body.startswith(b"\x03"):
        return False
    text = body[1:]
    if uses_attributes:
        # This fixture supplies zero attributes and exactly one parameter set.
        if not text.startswith(b"\x00\x01"):
            return False
        text = text[2:]
    return text.strip().removesuffix(b";") == sql.encode()


def rejected_call(port, sql, stage):
    listener=socket.create_server(("127.0.0.1",0))
    listener.settimeout(15)
    listen_port=listener.getsockname()[1]
    mark=threading.Event()
    dropped=threading.Event()
    result={"ddl_client_packets":0,"ddl_forwarded":False,"ok_discarded":False}
    faults=[]

    def observe():
        try:
            downstream,_=listener.accept()
            with downstream, socket.create_connection(("127.0.0.1",port),timeout=12) as upstream:
                downstream.settimeout(12)

                def close_pair():
                    for item in (downstream,upstream):
                        try:
                            item.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

                def send_reply():
                    try:
                        while (reply:=load_packet(upstream)) is not None:
                            header,body=reply
                            if mark.is_set():
                                assert stage=="after-commit" and body[:1]==b"\x00", "expected an actual MySQL DDL OK"
                                result["ok_discarded"]=True
                                dropped.set()
                                close_pair()
                                return
                            downstream.sendall(header+body)
                    except (OSError,AssertionError) as error:
                        if not dropped.is_set():
                            faults.append(type(error).__name__)
                        close_pair()

                reply_thread=threading.Thread(target=send_reply)
                reply_thread.start()
                try:
                    login=load_packet(downstream)
                    assert login is not None and login[0][3]==1 and len(login[1])>=32
                    login_header,login_body=login
                    uses_attributes=bool(int.from_bytes(login_body[:4],"little") & CLIENT_QUERY_ATTRIBUTES)
                    upstream.sendall(login_header+login_body)
                    while (query:=load_packet(downstream)) is not None:
                        header,body=query
                        if exact_query(body,uses_attributes,sql):
                            result["query_attribute_prefix_observed"]=uses_attributes
                            result["ddl_client_packets"]+=1
                            assert result["ddl_client_packets"]==1
                            if stage=="before-dispatch":
                                dropped.set()
                                close_pair()
                                break
                            result["ddl_forwarded"]=True
                            mark.set()
                        upstream.sendall(header+body)
                finally:
                    close_pair()
                    reply_thread.join(timeout=3)
                    assert not reply_thread.is_alive()
        except (OSError, AssertionError) as error:
            if not dropped.is_set():
                faults.append(type(error).__name__)
        finally:
            listener.close()

    observer=threading.Thread(target=observe)
    observer.start()
    actor=subprocess.run(["mysql","--no-defaults","--protocol=TCP","--host=127.0.0.1",f"--port={listen_port}",
                          "--user=executor","--skip-reconnect","--ssl-mode=DISABLED","--get-server-public-key",
                          "--database=qs_f06_fixture","--connect-timeout=5","--execute",sql],
                         env={**os.environ,"MYSQL_PWD":ACTOR_PASSWORD},capture_output=True,timeout=18)
    observer.join(timeout=5)
    assert not observer.is_alive() and not faults, f"isolated proxy did not close cleanly: {faults}"
    codes=[int(match) for match in re.findall(rb"ERROR (\d+)\b",actor.stderr)]
    assert not actor.stdout and dropped.is_set() and result["ddl_client_packets"]==1, (
        f"{stage}: target SQL was not interrupted; mysql result {actor.returncode}, error numbers {codes}")
    assert result["ddl_forwarded"]==result["ok_discarded"]==(stage=="after-commit")
    assert actor.returncode!=0 and len(codes)==1 and codes[0] in (2006,2013), (
        f"{stage}: mysql result {actor.returncode}, error numbers {codes}")
    return result | {"client_exit":actor.returncode,"mysql_client_error":codes[0]}


def root_client(cid,sql,database=True):
    argv=["exec","-i","-e",f"MYSQL_PWD={ROOT_PASSWORD}",cid,"mysql","-uroot","--batch",
          "--skip-column-names","--binary-as-hex","--raw"]
    if database:
        argv.append("qs_f06_fixture")
    return docker(*argv,raw=sql.encode() if isinstance(sql,str) else sql)

ORIGINAL="rm_outbox"
BACKING="rm_outbox_retained_fixture"
VIEW="qs_rm_outbox_history"
REVISION="0dc6c3c05ee5204866daf79e80262b6b91544edf"
READ_PASSWORD="synthetic-f06-read-only"

def snapshot(cid):
    rows=root_client(cid,"SELECT TABLE_NAME,TABLE_TYPE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() ORDER BY TABLE_NAME;").decode().splitlines()
    objects=dict(row.split("\t") for row in rows)
    active,=[name for name in (ORIGINAL,BACKING) if objects.get(name)=="BASE TABLE"]
    assert objects.get(VIEW) in (None,"VIEW")
    if VIEW in objects:
        definition=root_client(cid,f"SHOW CREATE VIEW `{VIEW}`;")
        assert b"ALGORITHM=TEMPTABLE" in definition and b"SQL SECURITY INVOKER" in definition and BACKING.encode() in definition
    raw=root_client(cid,f"SHOW CREATE TABLE `{active}`;").split(b"\t",1)[1]
    assert raw.startswith(f"CREATE TABLE `{active}`".encode())
    raw=raw.replace(f"CREATE TABLE `{active}`".encode(),f"CREATE TABLE `{ORIGINAL}`".encode(),1)
    content=root_client(cid,f"SELECT * FROM `{active}` ORDER BY id;")
    assert len(content.splitlines())==2 and b"0xff00137f" in content.lower()
    schedule=root_client(cid,"SELECT * FROM qs_retry_schedule ORDER BY schedule_key;")
    assert schedule and root_client(cid,"SELECT version,dirty FROM schema_migrations;").strip()==b"111\t0"
    assert root_client(cid,"SELECT COUNT(*) FROM qs_rm_replay_requests;").strip()==b"0"
    assert root_client(cid,"SELECT COUNT(*) FROM qs_rm_replay_items;").strip()==b"0"
    protected_rows = {
        table: sha256(root_client(cid, f"SELECT * FROM {table} ORDER BY {keys};")).hexdigest()
        for table, keys in (
            ("ai_messaging_operations", "command_id"),
            ("ai_messaging_archive", "producer,destination,message_id"),
            ("rm_tx_execution", "execution_key"),
            ("rm_tx_witness", "execution_key,branch_key"),
            ("ai_messaging_inbox", "producer,message_id"),
        )
    }
    return {"physical":active,"history_view":VIEW in objects,"ddl":sha256(raw).hexdigest(),
            "rows":sha256(content).hexdigest(),"schedule":sha256(schedule).hexdigest(),
            "f02_protected_rows": protected_rows}


def setup(cid,migrations):
    root_client(cid,"CREATE DATABASE qs_f06_fixture;",database=False)
    for name in SOURCES:
        root_client(cid,(migrations/name).read_bytes())
    root_client(cid,"""
CREATE TABLE schema_migrations(version INT NOT NULL,dirty BOOLEAN NOT NULL);
INSERT INTO schema_migrations VALUES(111,FALSE);
INSERT INTO qs_retry_schedule(schedule_key,key_identity,input_hash,plan_hash,owner,scope,kind,subject_id,run_id,message_id,due_index_at,frozen_plan,state)
VALUES(UNHEX(REPEAT('01',32)),'fixture-identity',UNHEX(REPEAT('02',32)),UNHEX(REPEAT('ab',32)),
       'qs.mysql','fixture-scope','evaluation','fixture-subject','fixture-run','held','2026-11-30','fixture-only','scheduled');
INSERT INTO rm_outbox(producer,message_id,destination,event_type,schema_version,scope,content_type,occurred_at,payload,fingerprint,state,next_attempt_at,transport_confirmed_at,version,last_error_code)
VALUES('fixture','published','fixture-topic','fixture-event','1','fixture-scope','application/octet-stream','2026-11-30',
        X'FF00137F',UNHEX(REPEAT('CD',32)),'published','2026-11-30','2026-11-30',1,''),
       ('fixture','held','fixture-topic','fixture-event','1','fixture-scope','application/octet-stream','2026-11-30',
        X'007BFF7D',UNHEX(REPEAT('EF',32)),'held','2026-11-30',NULL,1,CONCAT('m3_future_owner:',REPEAT('ab',32)));
INSERT INTO ai_messaging_operations(command_id,kind,body_sha256,organization_id,subject_id,resource_id,aggregate_key,aggregate_sequence,decision,created_at)
VALUES ('fixture-pending',1,REPEAT('a',64),1,'test','fixture-pending','fixture-pending',1,'','2026-12-01'),
       ('fixture-accepted',1,REPEAT('a',64),1,'test','fixture-accepted','fixture-accepted',1,'accepted','2026-12-01'),
       ('fixture-unverified',1,REPEAT('a',64),1,'test','fixture-unverified','fixture-unverified',1,'accepted','2026-12-01');
INSERT INTO rm_tx_execution(execution_key,request_key,owner,operation_id,writer_epoch,fence,token,plan,state,lease_until)
SELECT UNHEX(SHA2(command_id,256)),UNHEX(SHA2(command_id,256)),'qs.mysql',command_id,'fixture',1,UNHEX(SHA2(command_id,256)),'fixture','committed','2026-12-01'
FROM ai_messaging_operations WHERE command_id IN ('fixture-pending','fixture-accepted');
INSERT INTO rm_tx_witness(execution_key,branch_key,reference,state)
SELECT execution_key,execution_key,'fixture-reference','committed' FROM rm_tx_execution;
INSERT INTO ai_messaging_archive(producer,destination,message_id,organization_id,frozen_payload,first_wire,execution_key,branch_key,reference)
SELECT 'qs-server','qs-ai',operation_id,1,X'FF00137F',X'007BFF7D',execution_key,execution_key,'fixture-reference' FROM rm_tx_execution;
INSERT INTO ai_messaging_inbox(producer,message_id,body_sha256,body,wire_sha256,kind,aggregate_key,ack_id,received_at)
VALUES ('qs-ai','fixture-ack',REPEAT('b',64),X'007BFF7D',REPEAT('c',64),1,'fixture-accepted','fixture-ack','2026-12-01');
CREATE USER 'executor'@'%' IDENTIFIED BY 'synthetic-f06-rename-only';
CREATE USER 'fixture_read'@'%' IDENTIFIED BY 'synthetic-f06-read-only';
GRANT SELECT ON qs_f06_fixture.* TO 'fixture_read'@'%';
""")
    for name in (ORIGINAL,BACKING):
        root_client(cid,f"GRANT ALTER,DROP,CREATE,INSERT,SELECT ON qs_f06_fixture.`{name}` TO 'executor'@'%';")
    root_client(cid,f"GRANT CREATE,CREATE VIEW,DROP,SELECT ON qs_f06_fixture.`{VIEW}` TO 'executor'@'%';")


def operational(binary,port,uuid,expected):
    completed=subprocess.run([str(binary),"-test.run","^TestF06TransportOutcome$","-test.v"],
                        env={**os.environ,"F06_OWNED":"yes","F06_PORT":str(port),"F06_UUID":uuid,
                             "F06_READER_PASSWORD":READ_PASSWORD,"F06_EXPECTED":expected},
                        capture_output=True,timeout=18)
    if completed.returncode:
        raise RuntimeError("exact QS ReadOperational probe failed: "+completed.stdout.decode(errors="replace")[-800:])
    assert f"F06_SOURCE={expected}".encode() in completed.stdout
    assert b"F02_COVERAGE=2,1,1" in completed.stdout


def run(version,qs,binary):
    migrations=qs/"internal/pkg/migration/migrations/mysql"
    revision=checked(["git","-C",str(qs),"rev-parse","HEAD"]).decode().strip()
    assert revision==REVISION
    image=f"mysql:{version}"
    before=inventory()
    cid=docker("run","-d","--publish","127.0.0.1::3306","--tmpfs","/var/lib/mysql:rw,size=512m",
               "--memory","1024m","--cpus","2","--env",f"MYSQL_ROOT_PASSWORD={ROOT_PASSWORD}",image).decode().strip()
    try:
        for _ in range(70):
            ready=subprocess.run(["docker","--host","unix:///var/run/docker.sock","exec","-e",f"MYSQL_PWD={ROOT_PASSWORD}",
                                  cid,"mysql","-uroot","-N","-e","SELECT VERSION()"],capture_output=True,timeout=4)
            if ready.returncode==0 and ready.stdout.startswith(version.encode()):
                exposure=docker("port",cid,"3306/tcp").decode().strip()
                if exposure.startswith("127.0.0.1:") and exposure.count(":")==1:
                    port=int(exposure.split(":")[1])
                    try:
                        with socket.create_connection(("127.0.0.1",port),timeout=0.5):
                            break
                    except OSError:
                        pass
            time.sleep(1)
        else:
            raise RuntimeError("disposable MySQL did not start on the expected loopback listener")
        exact=ready.stdout.decode().strip()
        setup(cid,migrations)
        uuid=root_client(cid,"SELECT @@server_uuid;").decode().strip()
        baseline=snapshot(cid)
        records=[]
        cases=(
            ("rename-to-backing",f"RENAME TABLE `{ORIGINAL}` TO `{BACKING}`","active","incomplete"),
            ("create-history-view",f"CREATE ALGORITHM=TEMPTABLE SQL SECURITY INVOKER VIEW `{VIEW}` AS SELECT * FROM `{BACKING}`","incomplete","history"),
            ("drop-history-view",f"DROP VIEW `{VIEW}`","history","incomplete"),
            ("rename-back-to-original",f"RENAME TABLE `{BACKING}` TO `{ORIGINAL}`","incomplete","active"),
        )
        for step,sql,before_state,after_state in cases:
            for cut,state in (("before-dispatch",before_state),("after-commit",after_state)):
                response=rejected_call(port,sql,cut)
                observed=snapshot(cid)
                assert observed==baseline|{"physical":ORIGINAL if state=="active" else BACKING,"history_view":state=="history"}
                operational(binary,port,uuid,state)
                records.append({"step":step,"cut":cut,"layout":state,"raw_rows_and_schedule_preserved":True,
                                "native_operational_reader_verified":True,
                                "receipt_coverage":{"verified":2,"awaiting":1,"unverified":1},
                                "native_f02_rows_preserved":True,**response})
            if step=="create-history-view":
                root_client(cid,"UPDATE qs_retry_schedule SET plan_hash=UNHEX(REPEAT('aa',32));")
                operational(binary,port,uuid,"unresolved")
                root_client(cid,"UPDATE qs_retry_schedule SET plan_hash=UNHEX(REPEAT('ab',32));")
                operational(binary,port,uuid,"history")
        assert snapshot(cid)==baseline
        image_id=docker("inspect","-f","{{.Image}}",cid).decode().strip()
    finally:
        docker("rm","-fv",cid)
        assert inventory()==before, "fixture objects remain"
    return {"fixture":True,"mysql_version":exact,"image_id":image_id,"qs_source":revision,
            "probe_binary_sha256":sha256(binary.read_bytes()).hexdigest(),
            "ddl_source_sha256":{name:sha256((migrations/name).read_bytes()).hexdigest() for name in SOURCES},
            "loopback_only":True,"production_tls_used":False,"fixtures_removed":True,
            "mismatched_held_schedule_refused_in_history":True,"scenarios":records}

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version",choices=("8.0.36","8.4.13"))
    parser.add_argument("qs",type=Path)
    parser.add_argument("binary",type=Path)
    opts=parser.parse_args()
    print(json.dumps(run(opts.version,opts.qs,opts.binary),indent=2))
