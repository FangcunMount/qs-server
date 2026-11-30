#!/usr/bin/env bash
# Dedicated Linux runner only, with no shared or production daemon lifecycle actions.
set -euo pipefail
umask 077
test "${GITHUB_ACTIONS:-}" = true
test "${RUNNER_ENVIRONMENT:-}" = github-hosted
test "${RUNNER_OS:-}" = Linux
test "${RUNNER_ARCH:-}" = X64
test "${GITHUB_REF:-}" = refs/heads/codex/qs-capacity-three-images-20261130
test -z "${DOCKER_HOST:-}${DOCKER_CONTEXT:-}"
test -n "${RUNNER_TEMP:-}"
test "$(uname -m)" = x86_64

root="$(mktemp -d "$RUNNER_TEMP/qs-capacity-engine.XXXXXXXX")"
socket="$root/docker.sock"
pidfile="$root/dockerd.pid"
system() { docker --host unix:///var/run/docker.sock "$@"; }
owned() { docker --host "unix://$socket" "$@"; }
system_inventory() {
    system ps -aq | sort
    system images -q --no-trunc | sort
    system network ls -q | sort
    system volume ls -q | sort
}
QS_SYSTEM_ENGINE_ID="$(system info --format '{{.ID}}')"
export QS_SYSTEM_ENGINE_ID
system_inventory > "$root/system-before.txt"
config="$root/daemon.json"
printf '%s\n' '{"features":{"containerd-snapshotter":true}}' > "$config"

cleanup() {
    local result="$?" daemon_pid
    trap - EXIT
    if test -f "$pidfile"; then
        daemon_pid="$(cat "$pidfile")"
        if [[ "$daemon_pid" =~ ^[0-9]+$ ]] &&
           sudo -n ps -p "$daemon_pid" -o command= | grep -Fq -- "--pidfile $pidfile"; then
            sudo -n kill -TERM "$daemon_pid"
            for _ in {1..30}; do
                if ! sudo -n kill -0 "$daemon_pid" 2>/dev/null; then
                    break
                fi
                sleep 1
            done
            if sudo -n kill -0 "$daemon_pid" 2>/dev/null; then
                result=1
            fi
        else
            result=1
        fi
    fi
    if test -S "$socket" && owned info >/dev/null 2>&1; then
        result=1
    fi
    system_inventory > "$root/system-after.txt"
    if ! cmp -s "$root/system-before.txt" "$root/system-after.txt" ||
        test "$(system info --format '{{.ID}}')" != "$QS_SYSTEM_ENGINE_ID"; then
        result=1
    fi
    if test "$result" = 0; then
        printf '%s\n' '{"owned_daemon_stopped":true,"system_daemon_inventory_unchanged":true}' > cleanup.json
    fi
    exit "$result"
}
trap cleanup EXIT

sudo -n dockerd --config-file "$config" --host "unix://$socket" --group "$(id -gn)" \
    --pidfile "$pidfile" --data-root "$root/data" --exec-root "$root/exec" \
    --bridge none --iptables=false --ip6tables=false --ip-forward=false --ip-masq=false \
    > "$root/dockerd.log" 2>&1 &
for _ in {1..45}; do
    if owned info >/dev/null 2>&1; then
        break
    fi
    sleep 1
done
if ! test -S "$socket" || ! owned info >/dev/null 2>&1; then
    tail -n 35 "$root/dockerd.log" > startup.stderr
    exit 1
fi
QS_OWNED_DOCKER_ROOT="$root/data"
QS_CAPACITY_HOST_BINDING="$root/binding.json"
export QS_OWNED_DOCKER_ROOT QS_CAPACITY_HOST_BINDING
python3 - "$socket" "$(owned info --format '{{.ID}}')" "$QS_CAPACITY_HOST_BINDING" <<'PY'
import json
from pathlib import Path
import subprocess
import sys

socket, identity, target = sys.argv[1:]
expected = {
    'infra': '728a6008fbd06690dd467a0a77fe24d70a27468d',
    'iam': '1b84100967b8241804193d5c4f9586542c2cecd8',
    'qs': '7014c24db0c6b57c130112752857b2bec0b9bc7d',
}
sources = {name: str(Path('.host-inputs', name).resolve()) for name in expected}
for name, path in sources.items():
    assert subprocess.check_output(['git','-C',path,'rev-parse','HEAD'],text=True).strip() == expected[name]
    assert not subprocess.check_output(['git','-C',path,'status','--porcelain'])
Path(target).write_text(json.dumps(dict(mode='linux-isolated-amd64',socket=socket,engine_id=identity,sources=sources)))
Path('source-revisions.json').write_text(json.dumps(expected))
PY
python3 -B scripts/testing/capacity-diagnostics/qualify.py > startup.json 2> startup.stderr
