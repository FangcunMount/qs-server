#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
TEST_ROOT=$(mktemp -d)
trap 'rm -rf "$TEST_ROOT"' EXIT

cat >"$TEST_ROOT/mock.sh" <<'EOF'
sudo() {
  case "$*" in
    'docker info'|'docker exec c1 wget '*|'docker exec c2 wget '*) return 0 ;;
    'docker ps --no-trunc '*) printf '%s\n' "$INVENTORY" ;;
    'docker exec nginx nginx -v') echo 'nginx version: nginx/1.27.5' ;;
    'docker exec nginx nginx -T')
      printf '%s\n' 'upstream collect-api {' '  resolver 127.0.0.11 valid=10s ipv6=off;' \
        '  resolver_timeout 5s;' '  server qs-collection-server:8080 resolve;' '}'
      ;;
    'docker inspect c1 '*) echo '10.0.0.1' ;;
    'docker inspect c2 '*) echo '10.0.0.2' ;;
    'docker exec nginx getent ahostsv4 qs-collection-server')
      printf '%s STREAM\n' 10.0.0.1 10.0.0.2
      ;;
    *) echo "Unexpected sudo call: $*" >&2; return 99 ;;
  esac
}

curl() {
  case "${!#}" in
    http://localhost:8081/healthz|https://collect.fangcunmount.cn/health) printf '200' ;;
    *) echo "Unexpected curl call: $*" >&2; return 99 ;;
  esac
}
EOF

inventory() {
  local api_generation=$1 collection_generation=$2
  printf 'api|%s-apiserver-1|%s-apiserver|apiserver-1|False\n' "$api_generation" "$api_generation"
  printf 'c1|%s-collection-1|%s-collection|collection-1|False\n' "$collection_generation" "$collection_generation"
  printf 'c2|%s-collection-2|%s-collection|collection-2|False\n' "$collection_generation" "$collection_generation"
}

check_layout() {
  local expected_status=$1 expected_output=$2 snapshot=$3 status=0
  BASH_ENV="$TEST_ROOT/mock.sh" INVENTORY="$snapshot" EXPECTED_COLLECTION_REPLICAS=2 \
    bash "$SCRIPT_DIR/verify-servera-qs-health.sh" >"$TEST_ROOT/result" 2>&1 || status=$?
  if [ "$status" -ne "$expected_status" ] || ! grep -Fq "$expected_output" "$TEST_ROOT/result" ||
    grep -Fq 'Unexpected ' "$TEST_ROOT/result"; then
    cat "$TEST_ROOT/result" >&2
    exit 1
  fi
}

release=qs-m5-6f6f41a12cdc-r20261126t024915z
numeric_retry=qs-m5-7014c24db0c6-r075829
invalid_retry=qs-m5-6f6f41a12cdc-r20261126t02491z
check_layout 0 "QS running layout $release: API 1, Collection 2" "$(inventory "$release" "$release")"
check_layout 0 "QS running layout $numeric_retry: API 1, Collection 2" "$(inventory "$numeric_retry" "$numeric_retry")"
check_layout 1 'Expected one running QS API instance, found 0' "$(inventory "$invalid_retry" "$release")"
check_layout 1 'QS API and Collection instances use different layouts' \
  "$(inventory "$release" qs-m5-6f6f41a12cdc-r20261126t024916z)"

echo '[OK] ServerA QS health check selects matching timestamped release replicas'
