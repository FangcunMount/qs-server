"""Bind the staged capacity harness to a reviewed local daemon and source trees."""
from dataclasses import dataclass
from pathlib import Path
import json
import os
import platform
import re
import stat
import subprocess

CONFIG_ENV = "QS_CAPACITY_HOST_BINDING"
NATIVE_AMD64_MODE = "linux-isolated-amd64"
ARM64 = {"arm64","aarch64"}
AMD64 = {"amd64","x86_64"}

def require(value, error):
    if not value:
        raise ValueError(error)

def architecture(value):
    if value in ARM64:
        return "arm64"
    if value in AMD64:
        return "amd64"
    raise ValueError("unsupported Docker architecture")

@dataclass(frozen=True)
class Binding:
    mode: str
    socket: Path
    engine_id: str
    sources: dict

    @classmethod
    def load(cls, filename):
        filename = Path(filename).resolve(strict=True)
        config = json.loads(filename.read_bytes())
        require(set(config) == {"mode","socket","engine_id","sources"},"unexpected host binding fields")
        require(config["mode"] in {"macos-desktop","linux-isolated",NATIVE_AMD64_MODE},"unknown isolated host mode")
        original = Path(config["socket"])
        require(original.is_absolute(),"host binding must use an absolute Unix socket path")
        unix_socket = original.resolve(strict=True)
        require(stat.S_ISSOCK(unix_socket.stat().st_mode),"Docker input must be a local Unix socket")
        require(re.fullmatch(r'[A-Za-z0-9:-]{12,100}',config["engine_id"]),"invalid Docker daemon ID")
        require(set(config["sources"]) == {"infra","iam","qs"},"expected three fixture source paths")
        roots = {name:(filename.parent / path).resolve(strict=True) for name, path in config["sources"].items()}
        require(all(path.is_dir() for path in roots.values()),"fixture source directory absent")
        return cls(config["mode"],unix_socket,config["engine_id"],roots)

    def command(self):
        return ["env","-u","DOCKER_CONTEXT","-u","DOCKER_HOST",
                "docker","--host",self.socket.as_uri().replace("file:", "unix:", 1)]

    def validate(self, info, operating_system, machine, binfmt):
        require(info.get("ID")==self.engine_id and info.get("OSType")=="linux",
                "Docker daemon differs from reviewed binding")
        native = architecture(info["Architecture"])
        if self.mode == "macos-desktop":
            require(operating_system=="Darwin" and info.get("Name")=="docker-desktop",
                    "Desktop compatibility path needs the local macOS Docker Desktop VM")
        else:
            require(operating_system=="Linux" and architecture(machine)==native,
                    "Linux isolation requires a local matching-kernel daemon")
            require(info.get("Swarm",{}).get("LocalNodeState")=="inactive",
                    "Linux capacity fixture requires a standalone daemon")
            if self.mode == NATIVE_AMD64_MODE:
                require(native=="amd64", "the native amd64 fixture requires a Linux amd64 daemon")
                return native
            opposite = "qemu-aarch64" if native=="amd64" else "qemu-x86_64"
            status = binfmt / "status"
            require(status.is_file() and status.read_text().strip()=="enabled",
                    "kernel binary format emulation is disabled")
            handler = binfmt / opposite
            require(handler.is_file(),"the original inputs require emulation of the other architecture")
            entry = handler.read_text().splitlines()
            require(entry and entry[0]=="enabled" and any(line.startswith("flags:") and "F" in line for line in entry),
                    "other architecture is unavailable in Docker container namespaces")
        return native

    def verified(self):
        info = json.loads(subprocess.check_output([*self.command(),"info","--format","{{json .}}"],timeout=8))
        return self.validate(info,platform.system(),platform.machine(),Path("/proc/sys/fs/binfmt_misc"))

def checked_binding():
    name = os.environ.get(CONFIG_ENV)
    require(name, "reviewed fixture host binding is required")
    binding = Binding.load(name)
    binding.verified()
    return binding

def docker_command():
    return checked_binding().command()
