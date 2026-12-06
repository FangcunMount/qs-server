"""Format and validate the bounded, read-only F06 Outbox catalog receipt."""
from hashlib import sha256
import importlib.util
from pathlib import Path
import re


def load_profile():
    path = Path(__file__).with_name("mysql-metadata-profile.py")
    spec = importlib.util.spec_from_file_location("f06_metadata_profile", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


profile = load_profile()
F06_CATALOG = True
RETAINED_KEY = "PROFILE_F06_RETAINED_NAME"
SHA, RUN, HASH = profile.SHA, profile.RUN, profile.HASH
PROFILE_KEYS = (*profile.PROFILE_KEYS, RETAINED_KEY)
runtime_module = profile.runtime_module
receipt_transport_module = profile.receipt_transport_module
capture_private = profile.capture_private
CATALOGS = (
    "objects", "view_options", "owned_view_dependencies", "foreign_keys",
    "dependent_views", "triggers", "routines", "events", "definition_visibility",
    "mdl_instrument", "mdl_losses", "mdl",
)
QUERY_COUNT = len(CATALOGS) + 5
STAGES = frozenset(("input", "connect", "identity_before", "identity_after", "global_grants",
                    "ledger", "catalog", "sample_time", "none", "connection_release",
                    "database_release", "transport", *CATALOGS))
ERRORS = frozenset(profile.ERRORS | {
    "query_failed", "query_server_timeout", "query_server_interrupted", "query_permission_denied",
    "query_deadline_exceeded", "query_canceled", "query_mysql_error", "query_network_timeout",
    "query_network_error", "query_invalid_connection", "query_bad_connection", "query_unexpected_eof",
    "query_eof", "metadata_invalid", "metadata_truncated", "metadata_release_failed",
    "grants_unverified",
})
OBJECT_KINDS = frozenset(("absent", "innodb_table", "other_table", "view", "other"))
CATALOG_SUMMARY = {"count": "uint", "digest": "hash64"}
MEASUREMENTS = {
    "current_grants_sha256": "hash64", "sampled_at_epoch_microseconds": "uint",
    "mysql_version": "uint", "mysql_dirty": "bool", "mdl_instrument_enabled": "bool",
    "mdl_losses": "uint", "mdl_status_counts": {key: "uint" for key in ("granted", "pending", "other")},
    "unreadable_visible_routines": "uint", "unreadable_visible_events": "uint",
    "catalogs": {key: CATALOG_SUMMARY for key in CATALOGS},
    "original_kind": OBJECT_KINDS, "retained_kind": OBJECT_KINDS, "history_kind": OBJECT_KINDS,
    "expected_history_view_shape": "bool",
}
RECEIPT_SCHEMA = {
    "format_version": "uint", "source_sha": "sha40", "run_id": "run_id",
    "expected_target_hash": "hash64", "source_target_hash": "hash64", "mysql_identity_sha256": "hash64",
    "retained_name_sha256": "hash64",
    "read_only": "bool", "f06_catalog_only": "bool", "freeze_verified": "bool",
    "observations_atomic": "bool", "complete": "bool", "query_count": "uint",
    "connection_released": "nullable_bool", "database_released": "nullable_bool",
    "error_category": ERRORS, "failure_stage": STAGES, "query_mysql_error_number": "uint",
    "measurements": MEASUREMENTS,
}
FAILURE_RECEIPT = dict(format_version=1, read_only=True, f06_catalog_only=True, freeze_verified=False,
                       observations_atomic=False, complete=False, query_count=0, connection_released=None,
                       database_released=None, error_category="profile_transport_or_receipt_failed",
                       failure_stage="transport")


def valid_retained(name):
    return re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name) is not None and name not in {
        "rm_outbox", "qs_rm_outbox_history",
    }


def retained_digest(name):
    return sha256(name.encode("ascii")).hexdigest()


def stage_failure(env, category):
    result = dict(FAILURE_RECEIPT)
    if category in ERRORS:
        result["error_category"] = category
    for name, key, expression in (("source_sha", "PROFILE_SOURCE_SHA", SHA), ("run_id", "PROFILE_RUN_ID", RUN),
                                  ("expected_target_hash", "PROFILE_EXPECTED_TARGET_HASH", HASH)):
        if expression.fullmatch(env.get(key, "")):
            result[name] = env[key]
    retained = env.get(RETAINED_KEY, "")
    if valid_retained(retained):
        result["retained_name_sha256"] = retained_digest(retained)
    return result


def safe_receipt(module, raw, code, source, run, target, retained):
    result = module.load_json_bytes(raw)
    receipt_transport_module().encode_armored_receipt(result, schema=RECEIPT_SCHEMA)
    optional = {"source_target_hash", "mysql_identity_sha256", "measurements", "query_mysql_error_number"}
    if not valid_retained(retained) or not (set(RECEIPT_SCHEMA) - optional <= result.keys()):
        raise ValueError("f06_catalog_binding")
    if (result["format_version"], result["source_sha"], result["run_id"], result["expected_target_hash"],
            result["retained_name_sha256"]) != (1, source, run, target, retained_digest(retained)):
        raise ValueError("f06_catalog_binding")
    if (result["read_only"], result["f06_catalog_only"], result["freeze_verified"],
            result["observations_atomic"]) != (True, True, False, False) or result["query_count"] > QUERY_COUNT:
        raise ValueError("f06_catalog_scope")
    if not result["complete"]:
        if (code == 0 or result["error_category"] == "none" or result["failure_stage"] == "none"
                or "measurements" in result or result.get("query_mysql_error_number", 0) > 65535):
            raise ValueError("f06_catalog_failure_retains_measurements")
        return result
    if (code != 0 or result["error_category"] != "none" or result["failure_stage"] != "none"
            or result.get("source_target_hash") != target or "mysql_identity_sha256" not in result
            or result["query_count"] != QUERY_COUNT or result["connection_released"] is not True
            or result["database_released"] is not True or "query_mysql_error_number" in result):
        raise ValueError("f06_catalog_incomplete")
    observed = result.get("measurements", {})
    if (observed.keys() != MEASUREMENTS.keys() or observed["catalogs"].keys() != set(CATALOGS)
            or observed["sampled_at_epoch_microseconds"] == 0
            or observed["mdl_status_counts"].keys() != MEASUREMENTS["mdl_status_counts"].keys()):
        raise ValueError("f06_catalog_invalid")
    for row in observed["catalogs"].values():
        if row.keys() != CATALOG_SUMMARY.keys() or row["count"] > 1000:
            raise ValueError("f06_catalog_section_invalid")
    if sum(observed["mdl_status_counts"].values()) != observed["catalogs"]["mdl"]["count"]:
        raise ValueError("f06_catalog_mdl_count_mismatch")
    if observed["expected_history_view_shape"] and (
        observed["original_kind"], observed["retained_kind"], observed["history_kind"],
        observed["catalogs"]["view_options"]["count"], observed["catalogs"]["owned_view_dependencies"]["count"],
    ) != ("absent", "innodb_table", "view", 1, 1):
        raise ValueError("f06_catalog_view_inconsistent")
    return result


def execute_native(binary, env, module):
    module.validate_source(env)
    source, run, target = (env.get(key, "") for key in ("PROFILE_SOURCE_SHA", "PROFILE_RUN_ID", "PROFILE_EXPECTED_TARGET_HASH"))
    retained = env.get(RETAINED_KEY, "")
    if not SHA.fullmatch(source) or not RUN.fullmatch(run) or not HASH.fullmatch(target) or not valid_retained(retained):
        raise ValueError("input_invalid")
    path = Path(binary)
    if (not path.is_absolute() or path.is_symlink() or not path.is_file() or env.get("MYSQL_DATABASE") != "qs"
            or env.get("MYSQL_TLS_MODE") != "VERIFY_IDENTITY"):
        raise ValueError("f06_catalog_binary_or_database")
    private = {key: env.get(key, "") for key in profile.PROFILE_KEYS}
    private["MYSQL_PORT"] = private["MYSQL_PORT"] or "3306"
    code, raw = capture_private([str(path), "--f06-outbox-catalog", retained], env=private)
    return code, safe_receipt(module, raw, code, source, run, target, retained)
