#!/usr/bin/env python3
"""One bounded metadata diagnostic over the approved ubuntu@154.8.167.1 target."""
import argparse
import base64
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import platform
import re
import shlex
import signal
import socket
import stat
import sys
import tarfile
import tempfile

MEMBERS = frozenset(("profile-linux-amd64", "mysql-metadata-profile.py",
                     "cbpt-cleanup.py", "receipt-transport.py"))
READINESS_MEMBERS = MEMBERS | {"mysql-metadata-readiness.py"}
INVENTORY_MEMBERS = MEMBERS | {"mysql-retirement-inventory.py"}
ACTIVITY_MEMBERS = MEMBERS | {"mysql-m5-activity.py"}
AI_ACTIVITY_MEMBERS = MEMBERS | {"mysql-ai-activity.py"}
F06_CATALOG_MEMBERS = MEMBERS | {"mysql-f06-catalog.py"}
F06_RETAINED_KEY = "PROFILE_F06_RETAINED_NAME"
ARCHIVE_LIMIT = 32 * 1024 * 1024
HEADER_LIMIT = 32768
SSH_HOST = "154.8.167.1"


def load_profile(directory):
    spec = importlib.util.spec_from_file_location("owned_mysql_metadata_profile", directory / "mysql-metadata-profile.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_readiness(directory):
    spec = importlib.util.spec_from_file_location("owned_mysql_metadata_readiness", directory / "mysql-metadata-readiness.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_inventory(directory):
    spec = importlib.util.spec_from_file_location("owned_mysql_retirement_inventory", directory / "mysql-retirement-inventory.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_activity(directory):
    spec = importlib.util.spec_from_file_location("owned_m5_activity", directory / "mysql-m5-activity.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_ai_activity(directory):
    spec = importlib.util.spec_from_file_location("owned_ai_activity", directory / "mysql-ai-activity.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_f06_catalog(directory):
    spec = importlib.util.spec_from_file_location("owned_f06_catalog", directory / "mysql-f06-catalog.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def mode_members(*, readiness=False, inventory=False, activity=False, ai_activity=False, f06_catalog=False):
    if sum((readiness, inventory, activity, ai_activity, f06_catalog)) > 1:
        raise ValueError("mode_conflict")
    if f06_catalog:
        return F06_CATALOG_MEMBERS
    return AI_ACTIVITY_MEMBERS if ai_activity else ACTIVITY_MEMBERS if activity else INVENTORY_MEMBERS if inventory else READINESS_MEMBERS if readiness else MEMBERS


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate_input_key")
        value[key] = item
    return value


def validate_envelope(value, *, f06_catalog=False):
    if not isinstance(value, dict) or set(value) != {"env", "package_sha256", "package_size"}:
        raise ValueError("envelope_fields")
    env = value["env"]
    keys = {"MYSQL_HOST", "MYSQL_PORT", "MYSQL_USERNAME", "MYSQL_PASSWORD", "MYSQL_DATABASE", "MYSQL_TLS_MODE", "MYSQL_TLS_CA_FILE", "MYSQL_TLS_CA_REF",
            "PROFILE_SOURCE_SHA", "PROFILE_RUN_ID", "PROFILE_EXPECTED_TARGET_HASH"}
    allowed = (keys | {F06_RETAINED_KEY},) if f06_catalog else (keys, keys - {"MYSQL_TLS_MODE", "MYSQL_TLS_CA_FILE", "MYSQL_TLS_CA_REF"})
    if not isinstance(env, dict) or set(env) not in allowed or any(not isinstance(v, str) or len(v) > 4096 for v in env.values()):
        raise ValueError("environment_fields")
    if f06_catalog:
        retained = env[F06_RETAINED_KEY]
        if (not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", retained) or retained in {"rm_outbox", "qs_rm_outbox_history"}
                or env["MYSQL_DATABASE"] != "qs" or env["MYSQL_TLS_MODE"] != "VERIFY_IDENTITY"):
            raise ValueError("f06_catalog_target")
    if not isinstance(value["package_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", value["package_sha256"]) or type(value["package_size"]) is not int or not 0 < value["package_size"] <= ARCHIVE_LIMIT:
        raise ValueError("package_binding")
    for key, expression in (("PROFILE_SOURCE_SHA", r"[0-9a-f]{40}"), ("PROFILE_RUN_ID", r"[0-9]{1,20}-[0-9]{1,4}"),
                            ("PROFILE_EXPECTED_TARGET_HASH", r"[0-9a-f]{64}")):
        if not re.fullmatch(expression, env[key]):
            raise ValueError("source_binding")
    if any(any(c in v for c in ("\x00", "\r", "\n")) for v in env.values()):
        raise ValueError("environment_control_character")
    return env


def extract_archive(raw, directory, *, readiness=False, inventory=False, activity=False, ai_activity=False, f06_catalog=False):
    members = mode_members(readiness=readiness, inventory=inventory, activity=activity, ai_activity=ai_activity, f06_catalog=f06_catalog)
    # Do not call tar.extract: only exact, unique plain files can enter this owned directory.
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        seen, total = set(), 0
        for member in archive:
            if member.name not in members or member.name in seen or not member.isfile() or member.size < 1:
                raise ValueError("package_member")
            total += member.size
            if total > ARCHIVE_LIMIT:
                raise ValueError("package_expanded_limit")
            seen.add(member.name)
            mode = 0o700 if member.name.startswith("profile-linux-") else 0o600
            fd = os.open(directory / member.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
            with os.fdopen(fd, "wb") as target, archive.extractfile(member) as source:
                remaining = member.size
                while remaining:
                    block = source.read(min(65536, remaining))
                    if not block:
                        raise ValueError("package_truncated")
                    target.write(block)
                    remaining -= len(block)
                target.flush()
                os.fsync(target.fileno())
        if seen != members:
            raise ValueError("package_missing_member")


def remove_owned(directory, *, readiness=False, inventory=False, activity=False, ai_activity=False, f06_catalog=False):
    members = mode_members(readiness=readiness, inventory=inventory, activity=activity, ai_activity=ai_activity, f06_catalog=f06_catalog)
    # A symlink created by an unexpected child is unlinked, never traversed.
    for name in (*sorted(members), "profile.env.json"):
        path = directory / name
        if path.exists() or path.is_symlink():
            path.unlink()
    directory.rmdir()


def receiver_arch():
    if os.getuid() != 0 or platform.system() != "Linux" or socket.gethostname().lower() != "servera":
        raise ValueError("receiver_host")
    arch = {"x86_64": "amd64"}.get(platform.machine())
    if not arch:
        raise ValueError("receiver_arch")
    return arch


def receive(stream, *, readiness=False, inventory=False, activity=False, ai_activity=False, f06_catalog=False):
    mode_members(readiness=readiness, inventory=inventory, activity=activity, ai_activity=ai_activity, f06_catalog=f06_catalog)
    arch = receiver_arch()
    line = stream.readline(HEADER_LIMIT + 1)
    if len(line) > HEADER_LIMIT or not line.endswith(b"\n"):
        raise ValueError("envelope_limit")
    envelope = json.loads(line, object_pairs_hook=unique_object)
    env = validate_envelope(envelope, f06_catalog=f06_catalog)
    if env.get("MYSQL_TLS_MODE") == "VERIFY_IDENTITY":
        import subprocess
        subprocess.run(["python3", "/opt/infra/scripts/mysql/ca.py", "verify", "--ref", env["MYSQL_TLS_CA_REF"]], check=True, stdout=subprocess.DEVNULL)
    raw = stream.read(envelope["package_size"] + 1)
    if len(raw) != envelope["package_size"] or hashlib.sha256(raw).hexdigest() != envelope["package_sha256"]:
        raise ValueError("package_checksum")
    directory = Path(tempfile.mkdtemp(prefix="qs-mysql-metadata-profile-", dir="/tmp"))
    os.chmod(directory, 0o700)
    def interrupted(_signum, _frame):
        raise RuntimeError("receiver_interrupted")
    previous = {number: signal.getsignal(number) for number in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
    for number in previous:
        signal.signal(number, interrupted)
    try:
        if f06_catalog:
            extract_archive(raw, directory, f06_catalog=True)
            profile = load_f06_catalog(directory)
        elif ai_activity:
            extract_archive(raw,directory,ai_activity=True)
            profile=load_ai_activity(directory)
        elif activity:
            extract_archive(raw,directory,activity=True)
            profile=load_activity(directory)
        elif inventory:
            extract_archive(raw, directory, inventory=True)
            profile = load_inventory(directory)
        elif readiness:
            extract_archive(raw, directory, readiness=True)
            profile = load_readiness(directory)
        else:
            extract_archive(raw, directory)
            profile = load_profile(directory)
        runtime = profile.runtime_module()
        runtime.validate_source(env)
        env_file = directory / "profile.env.json"
        runtime.json_private(env_file, env)
        # Re-read only our owned 0600 file. No shell source/eval and no credential argv.
        private = runtime.load_json_bytes(runtime.private_file(env_file, limit=HEADER_LIMIT))
        env_file.unlink()  # Credentials are RAM-only before any database connection.
        code, value = profile.execute_native(str(directory / ("profile-linux-" + arch)), private, runtime)
        output = profile.receipt_transport_module().encode_armored_receipt(
            value, schema=profile.RECEIPT_SCHEMA, secrets=(env["MYSQL_USERNAME"], env["MYSQL_PASSWORD"]))
    finally:
        # No positive output before all task-owned files have been released.
        try:
            if f06_catalog:
                remove_owned(directory, f06_catalog=True)
            elif ai_activity:
                remove_owned(directory,ai_activity=True)
            elif activity:
                remove_owned(directory,activity=True)
            elif inventory:
                remove_owned(directory, inventory=True)
            elif readiness:
                remove_owned(directory, readiness=True)
            else:
                remove_owned(directory)
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
    return code, output


def trusted_ssh(profile, home):
    known = home / ".ssh" / "known_hosts"
    if known.is_symlink() or not known.is_file() or known.stat().st_uid != os.getuid() or stat.S_IMODE(known.stat().st_mode) & 0o022:
        raise ValueError("known_hosts_unavailable")
    options = ["-i", str(home / ".ssh" / "deploy_key"), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "IdentitiesOnly=yes",
               "-o", "UserKnownHostsFile=" + str(known), "-o", "GlobalKnownHostsFile=/dev/null",
               "-o", "ConnectTimeout=10", "-o", "ConnectionAttempts=1", "-o", "PasswordAuthentication=no",
               "-o", "KbdInteractiveAuthentication=no", "-o", "ControlMaster=no", "-o", "ControlPath=none",
               "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
               "-o", "ForwardX11Trusted=no", "-o", "PermitLocalCommand=no", "-o", "LogLevel=ERROR"]
    local = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    agent = os.environ.get("SSH_AUTH_SOCK", "")
    if agent:
        info = Path(agent).stat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("ssh_agent_binding")
        local["SSH_AUTH_SOCK"] = agent
    code, raw = profile.capture_private(["/usr/bin/ssh", "-G", *options, "-l", "ubuntu", "-p", "22", SSH_HOST], env=local, timeout=10)
    if code != 0:
        raise ValueError("ssh_alias_unavailable")
    config = {}
    for line in raw.decode().splitlines():
        key, _, value = line.partition(" ")
        config.setdefault(key, []).append(value)
    if config.get("user") != ["ubuntu"] or config.get("hostname") != [SSH_HOST] or config.get("port") != ["22"] or config.get("proxycommand", ["none"]) != ["none"] or config.get("proxyjump", ["none"]) != ["none"] or config.get("hostkeyalias", ["none"]) != ["none"]:
        raise ValueError("ssh_alias_binding")
    code, raw = profile.capture_private(["/usr/bin/ssh-keygen", "-F", SSH_HOST, "-f", str(known)], env=local, timeout=10)
    if code != 0 or not any(line and not line.startswith(b"#") for line in raw.splitlines()):
        raise ValueError("ssh_host_key_unavailable")
    return ["/usr/bin/ssh", "-T", *options, "-l", "ubuntu", "-p", "22", SSH_HOST], local


TRANSPORT_ERRORS = frozenset(("profile_input_preflight_failed", "profile_package_preflight_failed",
                              "profile_trusted_ssh_preflight_failed", "profile_remote_or_receipt_failed"))


class ProfileStageFailure(Exception):
    """Carries a fixed stage token only; raw exceptions are never published."""


def stage_receipt(profile, env, category):
    if getattr(profile, "READINESS", False) or getattr(profile, "INVENTORY", False) or getattr(profile,"ACTIVITY",False) or getattr(profile,"AI_ACTIVITY",False) or getattr(profile, "F06_CATALOG", False):
        return profile.stage_failure(env, category)
    value = dict(profile.FAILURE_RECEIPT)
    value["error_category"] = category if category in TRANSPORT_ERRORS else "profile_transport_or_receipt_failed"
    value["current_unrestricted_metadata_grants"] = False
    for key in (*profile.FACT_KEYS, "rds_role_grants_available", "rds_role_unrestricted_metadata_grants",
                "assigned_roles_present", "mandatory_roles_present"):
        value[key] = None
    for name, key, expression in (("source_sha", "PROFILE_SOURCE_SHA", profile.SHA),
                                  ("run_id", "PROFILE_RUN_ID", profile.RUN),
                                  ("expected_target_hash", "PROFILE_EXPECTED_TARGET_HASH", profile.HASH)):
        if expression.fullmatch(env.get(key, "")):
            value[name] = env[key]
    return value


def dispatch(archive, env, profile, home, *, readiness=False, inventory=False, activity=False, ai_activity=False, f06_catalog=False):
    try:
        mode_members(readiness=readiness, inventory=inventory, activity=activity, ai_activity=ai_activity, f06_catalog=f06_catalog)
        active = (readiness, inventory, activity, ai_activity, f06_catalog)
        bound = tuple(bool(getattr(profile, key, False)) for key in
                      ("READINESS", "INVENTORY", "ACTIVITY", "AI_ACTIVITY", "F06_CATALOG"))
        if active != bound:
            raise ValueError("mode_binding")
        operations = ("f06-catalog-admin",) if f06_catalog else ("ai-activity-admin",) if ai_activity else ("m5-activity-admin",) if activity else ("retirement-inventory-admin",) if inventory else ("metadata-readiness-admin",) if readiness else ("metadata-visibility-profile", "metadata-visibility-admin-profile")
        if env.get("PROFILE_OPERATION") not in operations or env.get("PROFILE_DATABASE") != "mysql" or env.get("PROFILE_ARCHIVE_INPUT", ""):
            raise ValueError("operation_binding")
        private = {key: env.get(key, "") for key in profile.PROFILE_KEYS}
        private["MYSQL_PORT"] = private["MYSQL_PORT"] or "3306"
        profile.runtime_module().validate_source(private)
        if not profile.SHA.fullmatch(private["PROFILE_SOURCE_SHA"]) or not profile.RUN.fullmatch(private["PROFILE_RUN_ID"]) or not profile.HASH.fullmatch(private["PROFILE_EXPECTED_TARGET_HASH"]):
            raise ValueError("source_binding")
    except Exception:
        raise ProfileStageFailure("profile_input_preflight_failed") from None
    try:
        path = Path(archive)
        if path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid() or stat.S_IMODE(path.stat().st_mode) != 0o600 or path.stat().st_size > ARCHIVE_LIMIT:
            raise ValueError("local_package_private")
        raw = path.read_bytes()
        envelope = {"env": private, "package_sha256": env.get("PROFILE_PACKAGE_SHA256", ""), "package_size": len(raw)}
        validate_envelope(envelope, f06_catalog=f06_catalog)
        if hashlib.sha256(raw).hexdigest() != envelope["package_sha256"]:
            raise ValueError("local_package_checksum")
        # Public receiver code only enters argv; package and secrets travel solely over stdin.
        receiver = base64.b64encode(Path(__file__).read_bytes()).decode("ascii")
        command = "sudo -n /usr/bin/python3 -B -c " + shlex.quote("import base64;exec(compile(base64.b64decode('" + receiver + "'),'<metadata-receiver>','exec'))") + (" --receive-f06-catalog" if f06_catalog else " --receive-ai-activity" if ai_activity else " --receive-activity" if activity else " --receive-inventory" if inventory else " --receive-readiness" if readiness else " --receive")
        payload = json.dumps(envelope, separators=(",", ":"), ensure_ascii=True).encode() + b"\n" + raw
        if len(payload) - len(raw) > HEADER_LIMIT:
            raise ValueError("envelope_limit")
    except Exception:
        raise ProfileStageFailure("profile_package_preflight_failed") from None
    try:
        ssh, local = trusted_ssh(profile, home)
    except Exception:
        raise ProfileStageFailure("profile_trusted_ssh_preflight_failed") from None
    try:
        code, sealed = profile.capture_private([*ssh, command], env=local, payload=payload, timeout=90, limit=262144)
        binding = (private["PROFILE_SOURCE_SHA"], private["PROFILE_RUN_ID"], private["PROFILE_EXPECTED_TARGET_HASH"])
        if f06_catalog:
            binding = (*binding, private[F06_RETAINED_KEY])
        value = profile.safe_receipt(profile.runtime_module(), profile.receipt_transport_module().decode_armored_receipt(sealed.decode()),
                                     code, *binding)
        return code, profile.receipt_transport_module().encode_armored_receipt(value, schema=profile.RECEIPT_SCHEMA,
                                                                            secrets=(private["MYSQL_USERNAME"], private["MYSQL_PASSWORD"]))
    except Exception:
        raise ProfileStageFailure("profile_remote_or_receipt_failed") from None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--receive", action="store_true")
    mode.add_argument("--receive-readiness", action="store_true")
    mode.add_argument("--readiness", action="store_true")
    mode.add_argument("--receive-inventory", action="store_true")
    mode.add_argument("--inventory", action="store_true")
    mode.add_argument("--receive-activity",action="store_true")
    mode.add_argument("--activity",action="store_true")
    mode.add_argument("--receive-ai-activity",action="store_true")
    mode.add_argument("--ai-activity",action="store_true")
    mode.add_argument("--receive-f06-catalog", action="store_true")
    mode.add_argument("--f06-catalog", action="store_true")
    args = parser.parse_args()
    if args.receive or args.receive_readiness or args.receive_inventory or args.receive_activity or args.receive_ai_activity or args.receive_f06_catalog:
        try:
            code, output = receive(sys.stdin.buffer, readiness=args.receive_readiness, inventory=args.receive_inventory,activity=args.receive_activity,ai_activity=args.receive_ai_activity, f06_catalog=args.receive_f06_catalog)
        except Exception:
            # Public failure is generated by the local caller; no exception/raw child output.
            return 1
    else:
        try:
            profile = load_f06_catalog(Path(__file__).parent) if args.f06_catalog else load_ai_activity(Path(__file__).parent) if args.ai_activity else load_activity(Path(__file__).parent) if args.activity else load_inventory(Path(__file__).parent) if args.inventory else load_readiness(Path(__file__).parent) if args.readiness else load_profile(Path(__file__).parent)
        except Exception:
            return 1
        try:
            code, output = dispatch(args.archive, os.environ, profile, Path.home(), readiness=args.readiness, inventory=args.inventory,activity=args.activity,ai_activity=args.ai_activity, f06_catalog=args.f06_catalog)
        except Exception as failure:
            try:
                category = failure.args[0] if isinstance(failure, ProfileStageFailure) and failure.args else "profile_transport_or_receipt_failed"
                output = profile.receipt_transport_module().encode_armored_receipt(stage_receipt(profile, os.environ, category),
                    schema=profile.RECEIPT_SCHEMA, secrets=(os.environ.get("MYSQL_USERNAME", ""), os.environ.get("MYSQL_PASSWORD", "")))
            except Exception:
                return 1
            code = 1
    print(output)
    return code


if __name__ == "__main__":
    sys.exit(main())
