"""Render the reviewed role counts from verified archives without starting Compose."""
from hashlib import file_digest
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

root = Path(__file__).resolve().parent
read = lambda name: json.loads((root/name).read_bytes())
loaded = read("images-verified-and-loaded.json")
baseline = read("baseline-archives.json")
source = "4872f74c51dda1630f9a8256cd0da709f8da5eb0"
old = "6f6f41a12cdc67e885dd75be5306856ac8146550"
assert loaded["source"] == source and baseline["source"] == old
binary = {"schema":"qs492-image-identity/v2","source":source,"images":{}}
plan = {"schema":"qs492-six-instance-offline-plan/v2","source":source,"rollback_source":old,
        "fixture_only":True,"production_approved":False,"hosts":{"servera":{},"serverd":{}}}
roles = {
    "apiserver":("servera","qs-apiserver","qs-apiserver",["apiserver-1"]),
    "collection":("servera","collection-server","qs-collection-server",["collection-1","collection-2"]),
    "worker":("serverd","qs-worker","qs-worker-governance",["worker-1","worker-2","worker-3"]),
}
with TemporaryDirectory(prefix="f02-offline-render-") as temporary:
    work=Path(temporary)
    for role,(host,service,alias,slots) in roles.items():
        row=loaded["images"][service]
        assert row["source"] == source and row["target_host"] == host
        assert row["entrypoint"] == [f"/app/{service}"] and row["user"] == "www"
        original=baseline["roles"][role]["archive_tag"]
        old_ref=row["local_compose_reference"]
        assert old_ref == f"m5-qualification/{service}:{source}"
        archive=root/"qs-images"/service/"artifact.zip"
        with archive.open("rb") as stream:
            archive_digest=file_digest(stream,"sha256").hexdigest()
        assert row["original_zip_sha256"]=="sha256:"+archive_digest and archive.stat().st_size==row["original_zip_bytes"]
        binary["images"][service]={
            "target_host":host,"local_compose_reference":old_ref,"registry_ref":row["registry_ref"],
            "archive_manifest":row["oci_manifest"],"image_config_digest":row["config_digest"],"registry_platform_digest":row["registry_platform_digest"],
            "rootfs_diff_ids":row["rootfs_diff_ids"],"archive_sha256":row["archive_sha256"],"archive_bytes":row["archive_bytes"],
            "original_zip_sha256":archive_digest,"original_zip_bytes":row["original_zip_bytes"],
            "runtime_files":row["runtime_files"],"entrypoint":row["entrypoint"],"user":row["user"],
            "original_zip":f"../qs-images/{service}/artifact.zip"
        }
        base={"services":{slot:{"image":original,"networks":{"fixture":{"aliases":[alias]}},
                                "read_only":True,"pull_policy":"never"} for slot in slots},
              "networks":{"fixture":{"external":True,"name":f"f02-render-proof-{host}"}}}
        project=f"qs-m5-{source[:12]}-rfixture-{role}"
        override={"services":{slot:{"image":old_ref,"container_name":project+"-"+slot} for slot in slots}}
        main_file,extra=work/f"{role}.json",work/f"{role}-overlay.json"
        main_file.write_text(json.dumps(base))
        extra.write_text(json.dumps(override))
        command=["docker","compose","--project-directory",str(work),"-p",project,"-f",str(main_file),"-f",str(extra)]
        rendered=json.loads(subprocess.check_output(command+["config","--format","json"],timeout=20))
        assert set(rendered["services"])==set(slots)
        for slot in slots:
            definition=rendered["services"][slot]
            assert definition["image"]==old_ref and definition["container_name"]==project+"-"+slot
            assert definition["read_only"] and definition["pull_policy"]=="never" and "build" not in definition
        plan["hosts"][host][role]={
            "slots":slots,"offline_start_arguments":["up","-d","--no-deps","--no-build","--pull","never"],
            "image":old_ref,"rollback":original,"network_alias":alias,"source":source,
        }
package=root/"execution-package"
package.mkdir(mode=0o700)
for name,value in (("archive-identity",binary),("offline-plan",plan)):
    (package/(name+".json")).write_text(json.dumps(value,indent=2)+"\n")
print("Verified fixture render of six offline slots")
