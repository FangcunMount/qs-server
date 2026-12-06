#!/usr/bin/env python3
"""Exercise the isolated F06 wire contract and its read-only receiver integration."""
from hashlib import sha256
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

DIRECTORY = Path(__file__).resolve().parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, DIRECTORY / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ssh = load("mysql-metadata-profile-ssh")
catalog = ssh.load_f06_catalog(DIRECTORY)
transport = catalog.receipt_transport_module()
SOURCE = "a" * 40
TARGET = "b" * 64
RUN = "123-1"
RETAINED = "qs_fixture_f06_retained"
SECRET = "fixture_secret_only"


def fixture_env():
    return {
        "MYSQL_HOST": "fixture.example", "MYSQL_PORT": "3306",
        "MYSQL_USERNAME": "fixture_account", "MYSQL_PASSWORD": SECRET, "MYSQL_DATABASE": "qs",
        "MYSQL_TLS_MODE": "VERIFY_IDENTITY", "MYSQL_TLS_CA_FILE": "/fixture/ca.pem",
        "MYSQL_TLS_CA_REF": "fixture-ca", "PROFILE_SOURCE_SHA": SOURCE, "PROFILE_RUN_ID": RUN,
        "PROFILE_EXPECTED_TARGET_HASH": TARGET, catalog.RETAINED_KEY: RETAINED,
    }


def receipt():
    sections = {name: {"count": 0, "digest": "e" * 64} for name in catalog.CATALOGS}
    sections["objects"]["count"] = 2
    sections["view_options"]["count"] = 1
    sections["owned_view_dependencies"]["count"] = 1
    sections["mdl"]["count"] = 2
    return dict(catalog.FAILURE_RECEIPT, source_sha=SOURCE, run_id=RUN, expected_target_hash=TARGET,
                retained_name_sha256=catalog.retained_digest(RETAINED), source_target_hash=TARGET,
                mysql_identity_sha256="d" * 64, complete=True, query_count=catalog.QUERY_COUNT,
                error_category="none", failure_stage="none", connection_released=True, database_released=True,
                measurements=dict(current_grants_sha256="f" * 64, sampled_at_epoch_microseconds=1796400000000000,
                                  mysql_version=111, mysql_dirty=False, mdl_instrument_enabled=True, mdl_losses=0,
                                  mdl_status_counts={"granted": 1, "pending": 1, "other": 0},
                                  unreadable_visible_routines=0, unreadable_visible_events=0,
                                  catalogs=sections, original_kind="absent", retained_kind="innodb_table",
                                  history_kind="view", expected_history_view_shape=True))


def package(members):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as archive:
        for name in sorted(members):
            body = b"synthetic fixture member"
            entry = tarfile.TarInfo(name)
            entry.size = len(body)
            archive.addfile(entry, io.BytesIO(body))
    return raw.getvalue()


def header(raw, env):
    return dict(env=env, package_sha256=sha256(raw).hexdigest(), package_size=len(raw))


class F06CatalogTests(unittest.TestCase):
    def validate(self, result, code=0, retained=RETAINED):
        return catalog.safe_receipt(catalog.runtime_module(), json.dumps(result), code, SOURCE, RUN, TARGET, retained)

    def test_bounds_and_wrong_object_refused(self):
        self.assertEqual(self.validate(receipt()), receipt())
        for retained in ("other_retained", "rm_outbox", "qs_rm_outbox_history", "; SELECT 1"):
            with self.subTest(retained=retained), self.assertRaises(ValueError):
                self.validate(receipt(), retained=retained)
        mutations = (
            lambda v: v.update(query_count=14),
            lambda v: v.update(freeze_verified=True),
            lambda v: v.update(observations_atomic=True),
            lambda v: v.update(connection_released=False),
            lambda v: v["measurements"]["catalogs"].pop("foreign_keys"),
            lambda v: v["measurements"]["catalogs"]["mdl"].update(count=1001),
            lambda v: v["measurements"]["mdl_status_counts"].update(pending=0),
            lambda v: v["measurements"].update(history_kind="absent"),
            lambda v: v["measurements"].update(raw_definition=SECRET),
        )
        for edit in mutations:
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                value = receipt()
                edit(value)
                self.validate(value)

    def test_failed_read_cannot_publish_a_partial_catalog(self):
        failed = catalog.stage_failure(fixture_env(), "profile_input_preflight_failed")
        self.assertEqual(self.validate(failed, 1), failed)
        failed["measurements"] = receipt()["measurements"]
        with self.assertRaises(ValueError):
            self.validate(failed, 1)

    def test_envelope_scope_requires_strict_tls_and_the_f06_mode(self):
        raw = package(ssh.F06_CATALOG_MEMBERS)
        env = fixture_env()
        self.assertEqual(ssh.validate_envelope(header(raw, env), f06_catalog=True), env)
        with self.assertRaises(ValueError):
            ssh.validate_envelope(header(raw, env))
        for field, wrong in (("MYSQL_DATABASE", "other"), ("MYSQL_TLS_MODE", "DISABLED"),
                             (catalog.RETAINED_KEY, "rm_outbox"), (catalog.RETAINED_KEY, "bad; SELECT")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                ssh.validate_envelope(header(raw, dict(env, **{field: wrong})), f06_catalog=True)

    def test_receiver_uses_exact_members_and_cleans_up_before_return(self):
        raw = package(ssh.F06_CATALOG_MEMBERS)
        payload = json.dumps(header(raw, fixture_env())).encode() + b"\n" + raw
        paths = []

        def native(path, private, runtime):
            owned = Path(path).parent
            paths.append(owned)
            self.assertFalse((owned / "profile.env.json").exists())
            self.assertEqual({item.name for item in owned.iterdir()}, ssh.F06_CATALOG_MEMBERS)
            self.assertEqual(private[catalog.RETAINED_KEY], RETAINED)
            return 0, receipt()

        with patch.object(ssh, "receiver_arch", return_value="amd64"),             patch.object(ssh, "load_f06_catalog", return_value=catalog),             patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)),             patch.object(catalog, "execute_native", side_effect=native):
            code, sealed = ssh.receive(io.BytesIO(payload), f06_catalog=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(transport.decode_armored_receipt(sealed)), receipt())
        self.assertFalse(paths[0].exists())
        self.assertNotIn(SECRET, sealed)
        for members in (ssh.ACTIVITY_MEMBERS, ssh.F06_CATALOG_MEMBERS | {"unreviewed.py"}):
            with tempfile.TemporaryDirectory() as directory, self.assertRaises(ValueError):
                ssh.extract_archive(package(members), Path(directory), f06_catalog=True)
        with self.assertRaises(ValueError):
            ssh.mode_members(activity=True, f06_catalog=True)

    def test_dispatch_binds_mode_and_bottom_table_and_hides_credentials(self):
        raw = package(ssh.F06_CATALOG_MEMBERS)
        env = dict(fixture_env(), PROFILE_OPERATION="f06-catalog-admin",
                   PROFILE_DATABASE="mysql", PROFILE_PACKAGE_SHA256=sha256(raw).hexdigest())

        def delivery(argv, **kwargs):
            self.assertTrue(argv[-1].endswith("--receive-f06-catalog"))
            self.assertNotIn(SECRET, str(argv))
            self.assertNotIn(SECRET, str(kwargs["env"]))
            header_raw, archive_raw = kwargs["payload"].split(b"\n", 1)
            self.assertEqual(archive_raw, raw)
            self.assertEqual(json.loads(header_raw)["env"], fixture_env())
            return 0, transport.encode_armored_receipt(receipt(), schema=catalog.RECEIPT_SCHEMA).encode()

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            file = home / "profile.tar.gz"
            file.write_bytes(raw)
            file.chmod(0o600)
            with patch.object(ssh, "trusted_ssh", return_value=(["ssh"], {})),                 patch.object(catalog, "capture_private", side_effect=delivery):
                code, sealed = ssh.dispatch(file, env, catalog, home, f06_catalog=True)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(transport.decode_armored_receipt(sealed)), receipt())
            for wrong_env, kwargs in ((dict(env, PROFILE_OPERATION="m5-activity-admin"), {"f06_catalog": True}),
                                     (env, {"activity": True}), (dict(env, MYSQL_DATABASE="ai"), {"f06_catalog": True})):
                with patch.object(ssh, "trusted_ssh") as trusted, self.assertRaises(ssh.ProfileStageFailure):
                    ssh.dispatch(file, wrong_env, catalog, home, **kwargs)
                trusted.assert_not_called()

    def test_native_child_uses_fixed_flag_and_validated_name(self):
        def execute(argv, *, env):
            self.assertEqual(argv[1:], ["--f06-outbox-catalog", RETAINED])
            self.assertNotIn(SECRET, str(argv))
            self.assertNotIn(catalog.RETAINED_KEY, env)
            self.assertEqual(env["MYSQL_PASSWORD"], SECRET)
            return 0, json.dumps(receipt())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile"
            path.touch()
            with patch.object(catalog, "capture_private", side_effect=execute) as child:
                self.assertEqual(catalog.execute_native(str(path), fixture_env(), catalog.runtime_module()), (0, receipt()))
                with self.assertRaises(ValueError):
                    catalog.execute_native(str(path), dict(fixture_env(), MYSQL_TLS_MODE="DISABLED"), catalog.runtime_module())
                self.assertEqual(child.call_count, 1)


if __name__ == "__main__":
    unittest.main()
