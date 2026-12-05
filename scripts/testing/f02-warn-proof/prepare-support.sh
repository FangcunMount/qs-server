#!/usr/bin/env bash
# Prepare only disposable dependencies for the Linux hosted handoff.
set -euo pipefail
umask 077
test "$GITHUB_ACTIONS" = true
test "$RUNNER_ENVIRONMENT" = github-hosted
test "$(docker context show)" = default
test "$(docker context inspect default --format '{{.Endpoints.docker.Host}}')" = unix:///var/run/docker.sock
unset DOCKER_HOST DOCKER_CONTEXT
work=$1
test -d "$work"
candidate=0dc6c3c05ee5204866daf79e80262b6b91544edf
infra_revision=728a6008fbd06690dd467a0a77fe24d70a27468d
iam_revision=1b84100967b8241804193d5c4f9586542c2cecd8
checker_revision=4620d11e2cffbc4b67b43965812cff3340f0be43

git worktree add --detach "$work/source" "$candidate"
git worktree add --detach "$work/checker-source" "$checker_revision"
support_checkout() {
  local repo_name=$1 dest=$2 rev=$3
  git init --quiet "$dest"
  git -C "$dest" remote add origin "https://github.com/FangcunMount/$repo_name.git"
  git -C "$dest" fetch --quiet --no-tags --depth=1 origin "$rev"
  git -C "$dest" checkout --quiet --detach FETCH_HEAD
  test "$(git -C "$dest" rev-parse HEAD)" = "$rev"
}
support_checkout infra "$work/infra" "$infra_revision"
support_checkout iam "$work/iam" "$iam_revision"

mkdir -p "$work/hosted-iam" "$work/bin"
export GOMAXPROCS=2 GOFLAGS=-p=2 GOTOOLCHAIN=local
(
  cd "$work/checker-source"
  CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -buildvcs=false     -ldflags "-X github.com/FangcunMount/qs-server/pkg/version.GitCommit=$checker_revision"     -o "$work/bin/qs-migrate-offline" ./scripts/maintenance/qs-migrate-offline
)
# The fixture checker is mounted read-only into a container running as uid 2000.
chmod 0755 "$work/bin/qs-migrate-offline"
GOBIN="$work/bin" go install github.com/fullstorydev/grpcurl/cmd/grpcurl@v1.9.1

docker build --platform linux/amd64 --build-arg "GIT_COMMIT=$iam_revision"   -f "$work/iam/build/docker/Dockerfile" -t f02-hosted-iam:fixture "$work/iam"
bash "$work/infra/scripts/rocketmq/fetch-release.sh"
docker build --platform linux/amd64 --label org.fangcunmount.m1.fixture=f02-hosted   -t f02-hosted-broker:fixture "$work/infra/components/rocketmq"
docker pull --platform linux/amd64 mysql:8.4
docker pull --platform linux/amd64 mongo:7.0.31
docker pull --platform linux/amd64 redis:7-alpine
docker pull --platform linux/amd64 python:3.12-alpine
docker image inspect -f '{{.Id}}' f02-hosted-broker:fixture > "$work/broker-image.id"
export F02_FIXTURE_WORK="$work"
python3 -B - <<'PY'
from hashlib import file_digest
import json
import os
from pathlib import Path
import subprocess
import tarfile

root=Path(os.environ["F02_FIXTURE_WORK"])
def docker(*args):
    return subprocess.check_output(["docker",*args],text=True,timeout=90).strip()
roles=json.loads((root/"baseline-archives.json").read_bytes())["roles"]
for role, row in roles.items():
    reference=row["platform_ref"]
    subprocess.run(["docker","pull","--platform","linux/amd64",reference],check=True,timeout=150)
    docker("tag",reference,row["archive_tag"])
    old,=json.loads(docker("image","inspect",row["archive_tag"]))
    assert old["Id"] in (row["config"],row["production_engine_id"],reference.split("@")[1])
    assert old["RootFS"]["Layers"]==row["rootfs"]
    assert old["Config"]["Labels"]["org.opencontainers.image.revision"]=="6f6f41a12cdc67e885dd75be5306856ac8146550"

image,=json.loads(docker("image","inspect","f02-hosted-iam:fixture"))
raw=docker("run","--rm","--network","none","--read-only","--entrypoint","/bin/sh",image["Id"],"-ec",
           "sha256sum /app/apiserver /app/iam-maintenance")
files={name:sha for sha,name in (line.split() for line in raw.splitlines())}
path=root/"iam-fixture.tar"
with path.open("xb") as stream:
    subprocess.run(["docker","image","save","f02-hosted-iam:fixture"],stdout=stream,check=True,timeout=90)
with path.open("rb") as stream:
    digest=file_digest(stream,"sha256").hexdigest()
with tarfile.open(path) as archive:
    manifest,=json.load(archive.extractfile("index.json"))["manifests"]
path.unlink()
report={"source":"1b84100967b8241804193d5c4f9586542c2cecd8","engine_id":image["Id"],
        "runtime_files":files,"archive_sha256":digest,"oci_manifest":manifest["digest"],
        "hosted_run":int(os.environ["GITHUB_RUN_ID"])}
(root/"hosted-iam/verification.json").write_text(json.dumps(report,indent=2)+"\n")
dependencies={}
for var,tag in (("MYSQL","mysql:8.4"),("MONGO","mongo:7.0.31"),("REDIS","redis:7-alpine"),("RELAY","python:3.12-alpine")):
    item,=json.loads(docker("image","inspect",tag))
    assert item["Architecture"]=="amd64" and item["Os"]=="linux"
    dependencies[var]={"image_id":item["Id"],"repo_digests":item["RepoDigests"]}
(root/"support-image-identities.json").write_text(json.dumps(dependencies,indent=2)+"\n")
PY
# Check the exact fixture binary with the same effective user and read-only mount.
docker run --rm --pull=never --platform linux/amd64 --network none --read-only \
  --cap-drop ALL --security-opt no-new-privileges --user 2000:2000 \
  --mount "type=bind,src=$work/bin/qs-migrate-offline,dst=/fixture-cli,readonly" \
  --entrypoint /bin/sh m5-qualification/qs-apiserver:6f6f41a12cdc67e885dd75be5306856ac8146550 \
  -ec 'test -x /fixture-cli; sha256sum /fixture-cli'
{
  printf 'F02_MYSQL_IMAGE=%s\n' "$(docker image inspect -f '{{.Id}}' mysql:8.4)"
  printf 'F02_MONGO_IMAGE=%s\n' "$(docker image inspect -f '{{.Id}}' mongo:7.0.31)"
  printf 'F02_REDIS_IMAGE=%s\n' "$(docker image inspect -f '{{.Id}}' redis:7-alpine)"
  printf 'F02_RELAY_IMAGE=%s\n' "$(docker image inspect -f '{{.Id}}' python:3.12-alpine)"
  printf 'F02_INFRA_SOURCE=%s/infra\n' "$work"
  printf 'F02_IAM_SOURCE=%s/iam\n' "$work"
  printf 'F02_CHECKER_BINARY=%s/bin/qs-migrate-offline\n' "$work"
  printf 'F02_CHECKER_SHA256=%s\n' "$(sha256sum "$work/bin/qs-migrate-offline" | cut -d ' ' -f 1)"
} >> "$GITHUB_ENV"
printf '%s/bin\n' "$work" >> "$GITHUB_PATH"
