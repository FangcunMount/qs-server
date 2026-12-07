"""Replay the workflow's Outbox selectors against an owned CI MySQL service."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
from secrets import token_hex
import subprocess


parser = argparse.ArgumentParser(description=__doc__)
target = parser.add_mutually_exclusive_group(required=True)
target.add_argument("--container", help="Disposable MySQL CI service container ID")
target.add_argument("--socket", type=Path, help="Unix socket of a disposable local fixture")
options = parser.parse_args()
if options.container:
    if not re.fullmatch(r"[0-9a-f]{64}", options.container) or os.environ.get("GITHUB_ACTIONS") != "true":
        parser.error("--container requires the CI service container ID")
    client_prefix = ["docker", "exec"]
    client_flags = ["mysql", "--no-defaults", "--protocol=socket", "--batch", "--raw"]
else:
    if not options.socket.is_socket():
        parser.error("--socket must point to a running disposable MySQL fixture socket")
    client_prefix = []
    client_flags = ["mysql", "--no-defaults", "--protocol=socket", f"--socket={options.socket}", "--batch", "--raw"]

workflow = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "db-ops.yml").read_text()
job = workflow.split("\n  mysql-status:\n", 1)[1].split("\n  mysql-outcome-template-route-governance:", 1)[0]
envelope = re.search(r'mysql_status\(\) \{.*?\n            \}', job, re.S).group()
assert '--ssl-mode="${MYSQL_TLS_MODE}"' in envelope and '--ssl-ca="${MYSQL_TLS_CA_FILE}"' in envelope
assert ' --force' not in envelope
assert len(re.findall(r"FROM \$\{outbox_source\}", job)) == 3
selection = job.split("            outbox_source=rm_outbox\n", 1)[1].split('            mysql_status --execute="', 1)[0]
selection = "outbox_source=rm_outbox\n" + selection
sql = "START TRANSACTION READ ONLY;" + job.split("START TRANSACTION READ ONLY;", 1)[1].split("COMMIT;", 1)[0] + "COMMIT;"
live_only = sql.split("                  SELECT CAST(producer", 1)[1].split("                  COMMIT;", 1)[0]
old_sql = ("SELECT CAST(producer" + live_only).replace("${outbox_source}", "rm_outbox").replace("${event_audit_clause}", "")

scope = f"f06_status_{token_hex(4)}"
reader, restricted, view_only = (f"{scope}_{role}" for role in ("reader", "limited", "view"))
databases = []


def command(user, database):
    client = client_prefix.copy()
    if options.container:
        if user == "root":
            client += ["--env", "MYSQL_PWD"]
        client.append(options.container)
    client.extend([*client_flags, "-u", user])
    if database:
        client.append(database)
    return client


def mysql(sql, user="root", db=None, check=True):
    env = os.environ.copy()
    env.pop("MYSQL_PWD", None)
    if options.container and user == "root":
        env["MYSQL_PWD"] = os.environ["MYSQL_PASSWORD"]
    return subprocess.run([*command(user, db), "-e", sql], text=True, capture_output=True, check=check, env=env)


def fixture(case, ddl, *, user=reader, expect_code=None, original=False):
    name = f"{scope}_{case}"
    mysql(f"CREATE DATABASE {name};")
    databases.append(name)
    mysql(f"GRANT SELECT ON {name}.* TO '{reader}'@'localhost';")
    mysql(ddl, db=name)
    if user == restricted:
        mysql(f"GRANT SELECT ON {name}.fixture_anchor TO '{restricted}'@'localhost';")
    if user == view_only:
        mysql(
            f"GRANT SELECT ON {name}.rm_outbox TO '{view_only}'@'localhost';"
            f"RENAME TABLE {name}.rm_outbox TO {name}.qs_f06_retained_outbox;"
            f"CREATE ALGORITHM=TEMPTABLE SQL SECURITY INVOKER VIEW {name}.qs_rm_outbox_history AS "
            f"SELECT * FROM {name}.qs_f06_retained_outbox;"
            f"GRANT SELECT ON {name}.qs_rm_outbox_history TO '{view_only}'@'localhost';"
        )
    mysql_command = shlex.join(command(user, name))
    script = (
        "set -Eeuo pipefail\n"
        f"mysql_status() {{ {mysql_command} \"$@\"; }}\n"
        'event_audit_clause=""\n'
        + selection
        + '\nmysql_status --execute="'
        + sql
        + '"\n'
    )
    assert all(sensitive not in script for sensitive in ("MYSQL_PWD", "infra-network", "docker run"))
    env = os.environ.copy()
    env.pop("MYSQL_PWD", None)
    result = subprocess.run(["bash", "-c", script], text=True, capture_output=True, env=env)
    if expect_code is None:
        assert result.returncode == 0, (name, result.stderr)
        assert "event_type\tstate\trecords" in result.stdout and "unexpected_active_event_type" in result.stdout
        if original:
            exact = mysql(old_sql, db=name).stdout
            assert exact == result.stdout
        return {"status": "passed", "queries_match_legacy": original, "result_sha256": sha256(result.stdout.encode()).hexdigest()}

    assert result.returncode != 0 and not result.stdout, (name, result.returncode, result.stdout)
    assert expect_code in result.stderr, (name, result.stderr)
    return {"status": "refused", "diagnostic": expect_code}


create = """
CREATE TABLE rm_outbox (
  id INT PRIMARY KEY,
  producer VARBINARY(32),
  destination VARBINARY(32),
  event_type VARBINARY(64),
  state VARCHAR(16),
  created_at DATETIME,
  updated_at DATETIME,
  attempt_count INT
) ENGINE=InnoDB;
INSERT INTO rm_outbox VALUES
  (1,'qs','ai','evaluation.requested','pending','2026-01-01','2026-01-01',0),
  (2,'qs','ai','custom.fixture.event','held','2026-01-02','2026-01-02',0),
  (3,'qs','ai','evaluation.outcome.committed','published','2026-01-03','2026-01-03',1);
"""
rename = "RENAME TABLE rm_outbox TO qs_f06_retained_outbox;"
view = "CREATE ALGORITHM=TEMPTABLE SQL SECURITY INVOKER VIEW qs_rm_outbox_history AS SELECT * FROM qs_f06_retained_outbox;"
accounts = ", ".join(f"'{user}'@'localhost'" for user in (reader, restricted, view_only))
mysql(f"CREATE USER {accounts};")
try:
    cases = {
        "original_base_table": fixture("legacy", create, original=True),
        "complete_archive": fixture("retained", create + rename + view),
        "retained_base_only": fixture("partial", create + rename, expect_code="ERROR 1146"),
        "history_name_is_table": fixture("wrong_archive_kind", create + rename +
                                         "CREATE TABLE qs_rm_outbox_history LIKE qs_f06_retained_outbox;", expect_code="ERROR 3141"),
        "original_name_is_view": fixture("wrong_original_kind", create + rename +
                                         "CREATE VIEW rm_outbox AS SELECT * FROM qs_f06_retained_outbox;", expect_code="ERROR 3141"),
        "legacy_select_denied": fixture("denied_original", create + "CREATE TABLE fixture_anchor (id INT);",
                                        user=restricted, expect_code="could not verify access to the original Outbox"),
        "invoker_bottom_denied": fixture("denied_bottom", create, user=view_only, expect_code="ERROR 1356"),
    }
    assert cases["original_base_table"]["result_sha256"] == cases["complete_archive"]["result_sha256"]
    assert mysql(old_sql, db=f"{scope}_retained", check=False).stderr.startswith("ERROR 1146 (42S02)")
finally:
    mysql("".join(f"DROP DATABASE {name};" for name in databases) + f"DROP USER {accounts};")

print(json.dumps({"server_version": mysql("SELECT VERSION();").stdout.splitlines()[-1],
                  "workflow_sha256": sha256(workflow.encode()).hexdigest(),
                  "original_regression_reproduced": True, "cases": cases}, indent=2))
