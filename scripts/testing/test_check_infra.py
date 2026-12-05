"""Exercise the Makefile preflight and the explicit legacy checks."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
DATA_CLIENTS = ("mysql", "redis-cli", "mongosh")


class InfrastructureCheck(unittest.TestCase):
    def run_check(self, args, failing_client, redis_reply="PONG", redis_error=""):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            calls = directory / "calls"
            for client in (*DATA_CLIENTS, "curl"):
                stub = directory / client
                stub.write_text(
                    "#!/bin/sh\n"
                    'client=${0##*/}\n'
                    'printf "%s\\n" "$client" >> "$CHECK_CALLS"\n'
                    '[ "$client" != "$CHECK_FAILING_CLIENT" ] || exit 1\n'
                    'if [ "$client" = redis-cli ]; then\n'
                    '    printf "%s\\n" "$CHECK_REDIS_REPLY"\n'
                    '    if [ -n "$CHECK_REDIS_ERROR" ]; then printf "%s\\n" "$CHECK_REDIS_ERROR" >&2; fi\n'
                    'fi\n'
                )
                stub.chmod(0o700)
            result = subprocess.run(
                args,
                cwd=ROOT,
                env={
                    **os.environ,
                    "PATH": str(directory) + os.pathsep + os.environ["PATH"],
                    "CHECK_CALLS": str(calls),
                    "CHECK_FAILING_CLIENT": failing_client,
                    "CHECK_REDIS_REPLY": redis_reply,
                    "CHECK_REDIS_ERROR": redis_error,
                },
                capture_output=True,
                text=True,
                timeout=10,
            )
            return result, calls.read_text().splitlines()

    def test_runtime_preflight_omits_legacy_transport(self):
        result, calls = self.run_check(["make", "check-infra"], "curl")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls, list(DATA_CLIENTS))

    def test_runtime_preflight_rejects_unreachable_data_services(self):
        for client in DATA_CLIENTS:
            with self.subTest(client=client):
                result, calls = self.run_check(["make", "check-infra"], client)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls, list(DATA_CLIENTS))

    def test_explicit_legacy_checks_still_probe_nsq(self):
        for args, expected in (
            (["make", "check-nsq"], ["curl"]),
            (["bash", "scripts/check-infra.sh", "all"], [*DATA_CLIENTS, "curl"]),
        ):
            with self.subTest(args=args):
                result, calls = self.run_check(args, "curl")
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(calls, expected)

    def test_redis_server_error_with_zero_exit_does_not_pass(self):
        result, calls = self.run_check(["make", "check-infra"], "", "NOAUTH Authentication required.")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls, list(DATA_CLIENTS))


    def test_redis_auth_error_with_pong_does_not_pass(self):
        error = "AUTH failed: WRONGPASS invalid username-password pair or user is disabled."
        result, calls = self.run_check(["make", "check-infra"], "", redis_error=error)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn(error, result.stdout + result.stderr)
        self.assertEqual(calls, list(DATA_CLIENTS))

    def test_make_health_requires_http_endpoints_and_running_worker(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            curl = directory / "curl"
            worker_pid = directory / "worker.pid"
            curl.write_text(
                "#!/bin/sh\n"
                'for arg; do url=$arg; done\n'
                'case "$url" in\n'
                '  http://localhost:18082/healthz|http://localhost:18082/readyz) printf 200;;\n'
                '  http://localhost:18083/healthz|http://localhost:18083/readyz) printf "%s" "$COLLECTION_STATUS";;\n'
                '  http://localhost:19092/readyz) printf "%s" "$WORKER_STATUS";;\n'
                '  *) exit 1;;\n'
                'esac\n'
            )
            curl.chmod(0o700)
            for collection, worker, expected in (
                ("200", "yes", 0),
                ("503", "yes", 2),
                ("301", "yes", 2),
                ("200", "no", 2),
            ):
                with self.subTest(collection=collection, worker=worker):
                    if worker == "yes":
                        worker_pid.write_text(f"{os.getpid()}\n")
                    else:
                        worker_pid.unlink(missing_ok=True)
                    result = subprocess.run(
                        ["make", "ENV=dev", "health", f"PID_DIR={directory}"],
                        cwd=ROOT,
                        env={
                            **os.environ,
                            "PATH": raw + os.pathsep + os.environ["PATH"],
                            "COLLECTION_STATUS": collection,
                        },
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                    output = result.stdout + result.stderr
                    self.assertIn("qs-apiserver: HTTP 200", output)
                    self.assertIn(f"collection-server: HTTP {collection}", output)
                    self.assertIn(f"qs-worker: {'运行中' if worker == 'yes' else '未运行'}", output)

            worker_pid.write_text(f"{os.getpid()}\n")
            for worker_status, expected in (("200", 0), ("503", 2)):
                with self.subTest(worker_readiness=worker_status):
                    result = subprocess.run(
                        ["make", "ENV=dev", "health-check", "HEALTH_CHECK_PATH=readyz",
                         "WORKER_PORT=19092", f"PID_DIR={directory}"],
                        cwd=ROOT,
                        env={
                            **os.environ,
                            "PATH": raw + os.pathsep + os.environ["PATH"],
                            "COLLECTION_STATUS": "200",
                            "WORKER_STATUS": worker_status,
                        },
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    output = result.stdout + result.stderr
                    self.assertEqual(result.returncode, expected, output)
                    self.assertIn(f"qs-worker: HTTP {worker_status}", output)



if __name__ == "__main__":
    unittest.main()
