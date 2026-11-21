from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4

from app.execution.backend import ExecutionBackend
from app.execution.process import run_bounded_process


PROBE_CHECKS = ("non_root", "root_readonly", "workspace_tmpfs", "temporary_tmpfs", "writable_workspace", "network_none", "no_docker_socket", "seccomp", "no_new_privileges", "capabilities_dropped", "memory_limit", "pids_limit", "cpu_limit", "file_limit", "core_limit")
RUNTIME_PROBE = r'''
import io,json,os,pathlib,resource,socket,subprocess,sys,tarfile,tempfile,unittest

def limited(paths, maximum):
    for path in paths:
        try:
            value=int(pathlib.Path(path).read_text().strip())
            return 0 < value <= maximum
        except (OSError,ValueError):
            continue
    return False

def cpu_limited():
    try:
        quota,period=pathlib.Path('/sys/fs/cgroup/cpu.max').read_text().split()
    except OSError:
        try:
            quota=pathlib.Path('/sys/fs/cgroup/cpu/cpu.cfs_quota_us').read_text()
            period=pathlib.Path('/sys/fs/cgroup/cpu/cpu.cfs_period_us').read_text()
        except OSError:
            return False
    try:
        return 0 < int(quota) <= int(period)
    except ValueError:
        return False

def temporary_mount(path, maximum):
    for line in pathlib.Path('/proc/self/mountinfo').read_text().splitlines():
        before,after=line.split(' - ',1)
        fields=before.split()
        if fields[4]==path:
            usage=os.statvfs(path)
            return after.split()[0]=='tmpfs' and {'rw','nosuid','nodev','noexec'}.issubset(fields[5].split(',')) and usage.f_frsize*usage.f_blocks <= maximum
    return False

status=dict(line.split(':',1) for line in pathlib.Path('/proc/self/status').read_text().splitlines() if ':' in line)
writable=False
with tempfile.TemporaryFile(dir='/workspace') as stream:
    stream.write(b'probe')
    stream.flush()
    writable=True
with tempfile.TemporaryFile(dir='/tmp') as stream:
    stream.write(b'probe')
checks={
    'non_root':os.getuid()==65534 and os.getgid()==65534,
    'root_readonly':bool(os.statvfs('/').f_flag & os.ST_RDONLY),
    'workspace_tmpfs':temporary_mount('/workspace',32*1024*1024),
    'temporary_tmpfs':temporary_mount('/tmp',16*1024*1024),
    'writable_workspace':writable,
    'network_none':sorted(name for number,name in socket.if_nameindex())==['lo'],
    'no_docker_socket':not pathlib.Path('/var/run/docker.sock').exists(),
    'seccomp':status.get('Seccomp','').strip()=='2',
    'no_new_privileges':status.get('NoNewPrivs','').strip()=='1',
    'capabilities_dropped':all(int(status.get(name,'1').strip(),16)==0 for name in ('CapEff','CapPrm','CapBnd')),
    'memory_limit':limited(('/sys/fs/cgroup/memory.max','/sys/fs/cgroup/memory/memory.limit_in_bytes'),256*1024*1024),
    'pids_limit':limited(('/sys/fs/cgroup/pids.max','/sys/fs/cgroup/pids/pids.max'),64),
    'cpu_limit':cpu_limited(),
    'file_limit':0 < resource.getrlimit(resource.RLIMIT_NOFILE)[0] <= 256,
    'core_limit':resource.getrlimit(resource.RLIMIT_CORE)[0]==0,
}
print(json.dumps({'python_version':'.'.join(str(part) for part in sys.version_info[:3]),'checks':checks}),flush=True)
raise SystemExit(0 if sys.version_info >= (3,12) and all(checks.values()) else 1)
'''.strip()


TEST_RESULT_PREFIX = "CODEATLAS_TEST_RESULT="
TEST_RUNNER = r'''
import json,pathlib,sys,unittest
arguments=json.loads(sys.argv[1])
sys.path.insert(0,str(pathlib.Path.cwd()))
program=unittest.main(module=None,argv=['unittest','discover','-s',arguments['start_directory'],'-p',arguments['pattern']],exit=False)
result=program.result
print('\nCODEATLAS_TEST_RESULT='+json.dumps({'tests_run':result.testsRun},separators=(',',':')),flush=True)
raise SystemExit(0 if result.wasSuccessful() else 1)
'''.strip()


BOOTSTRAP = r'''
import io,json,os,pathlib,subprocess,sys,tarfile
payload=sys.stdin.buffer.read(20*1024*1024+1)
if len(payload)>20*1024*1024:
    raise SystemExit(124)
root=pathlib.Path('/workspace')
with tarfile.open(fileobj=io.BytesIO(payload),mode='r:') as archive:
    members=archive.getmembers()
    if len(members)>12000:
        raise SystemExit(124)
    for member in members:
        path=pathlib.PurePosixPath(member.name)
        if path.is_absolute() or '..' in path.parts or not path.parts or path.parts[0]!='workspace' or not (member.isfile() or member.isdir()):
            raise SystemExit(124)
        target=pathlib.Path('/').joinpath(*path.parts)
        if member.isdir():
            target.mkdir(parents=True,exist_ok=True)
        else:
            target.parent.mkdir(parents=True,exist_ok=True)
            with archive.extractfile(member) as source, target.open('xb') as destination:
                destination.write(source.read())
os.chdir(root)
arguments=json.loads(sys.argv[1])
environment={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/tmp','TMPDIR':'/tmp','LANG':'C.UTF-8','PYTHONDONTWRITEBYTECODE':'1','PYTHONIOENCODING':'utf-8'}
command=[sys.executable,'-I','-S','-B','-c',TRUSTED_TEST_RUNNER,json.dumps(arguments)]
raise SystemExit(subprocess.call(command,stdin=subprocess.DEVNULL,stderr=subprocess.STDOUT,env=environment))
'''.strip().replace("TRUSTED_TEST_RUNNER", repr(TEST_RUNNER))


def _tests_run(output):
    lines = output.splitlines()
    markers = [line for line in lines if line.startswith(TEST_RESULT_PREFIX)]
    if len(markers) != 1 or not lines or lines[-1] != markers[0]:
        return None
    try:
        result = json.loads(markers[0][len(TEST_RESULT_PREFIX):])
    except (ValueError, TypeError):
        return None
    if not isinstance(result, dict) or set(result) != {"tests_run"}:
        return None
    count = result["tests_run"]
    return count if type(count) is int and count >= 0 else None


@dataclass(frozen=True)
class DockerBackend(ExecutionBackend):
    image: str
    executable: str | None = None
    timeout_seconds: int = 30
    max_output_bytes: int = 12000

    def __post_init__(self):
        if not isinstance(self.image, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", self.image) is None:
            raise ValueError("执行镜像必须是预先安装并信任的本地 sha256 镜像ID。")
        if type(self.timeout_seconds) is not int or not 1 <= self.timeout_seconds <= 120:
            raise ValueError("执行超时必须在1到120秒。")
        if type(self.max_output_bytes) is not int or not 1 <= self.max_output_bytes <= 65536:
            raise ValueError("执行输出预算必须在1到65536字节。")
        resolved = self.executable
        if resolved is None:
            candidates = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"] if os.name == "nt" else [Path("/usr/bin/docker"), Path("/usr/local/bin/docker")]
            resolved = next((str(candidate) for candidate in candidates if candidate.is_file()), None)
        if resolved is not None and (not os.path.isabs(resolved) or not os.path.isfile(resolved)):
            raise ValueError("Docker可执行文件必须是可信的现存绝对路径。")
        if resolved is not None and os.name == "nt" and Path(resolved).suffix.casefold() != ".exe":
            raise ValueError("Windows Docker启动器必须是可信EXE。")
        if resolved is not None:
            resolved = str(Path(resolved).resolve(strict=True))
        object.__setattr__(self, "executable", resolved)

    def validate_workspace(self, workspace):
        if self.executable is not None and Path(self.executable).is_relative_to(Path(workspace).resolve(strict=True)):
            raise ValueError("Docker启动器不能位于不受信任的工作区。")

    def identity(self):
        return {"name": "docker-linux-v1", "image": self.image, "executable": self.executable, "network": "none", "host_mounts": False, "memory_bytes": 256 * 1024 * 1024, "pids": 64, "cpus": 1, "timeout_seconds": self.timeout_seconds, "max_output_bytes": self.max_output_bytes}

    @staticmethod
    def _unavailable(code):
        return {"status": "unavailable", "execution_enabled": False, "error": {"code": code, "message": "隔离后端未通过检查，禁止退回宿主执行。"}}

    def _command(self, config_directory, *arguments):
        host = "npipe:////./pipe/docker_engine" if os.name == "nt" else "unix:///var/run/docker.sock"
        return [self.executable, "--config", config_directory, "--host", host, *arguments]

    @staticmethod
    def _environment():
        return {name: os.environ[name] for name in ("SystemRoot", "SystemDrive", "TEMP", "TMP") if name in os.environ}

    def _call(self, config_directory, *arguments, **options):
        return run_bounded_process(self._command(config_directory, *arguments), environment=self._environment(), **options)

    def _check(self, config_directory, *, cancelled=None, deadline=None):
        server = self._call(config_directory, "info", "--format", "{{json .}}", max_output_bytes=65536, cancelled=cancelled, deadline=deadline)
        if server.reason or server.returncode != 0:
            if server.reason in {"cancelled", "timeout"}:
                return {"status": "cancelled" if server.reason == "cancelled" else "failed", "execution_enabled": False, "error": {"code": server.reason}}
            return self._unavailable("docker_unavailable")
        image = self._call(config_directory, "image", "inspect", self.image, max_output_bytes=65536, cancelled=cancelled, deadline=deadline)
        if image.reason or image.returncode != 0:
            if image.reason in {"cancelled", "timeout"}:
                return {"status": "cancelled" if image.reason == "cancelled" else "failed", "execution_enabled": False, "error": {"code": image.reason}}
            return self._unavailable("local_image_unavailable")
        try:
            info = json.loads(server.output)
            images = json.loads(image.output)
            if not isinstance(info, dict) or not isinstance(images, list) or len(images) != 1 or not isinstance(images[0], dict):
                return self._unavailable("invalid_backend_response")
            metadata = images[0]
            configuration = metadata["Config"]
            if not isinstance(configuration, dict):
                return self._unavailable("invalid_backend_response")
            if info.get("OSType") != "linux" or info.get("Warnings") or any(info.get(field) is not True for field in ("MemoryLimit", "SwapLimit", "PidsLimit", "CpuCfsQuota")):
                return self._unavailable("isolation_requirements_unmet")
            if not self._valid_version(info.get("ServerVersion")):
                return self._unavailable("invalid_backend_response")
            options = info.get("SecurityOptions") or []
            if not isinstance(options, list) or not any(isinstance(item, str) and item.startswith("name=seccomp,") and "unconfined" not in item for item in options):
                return self._unavailable("seccomp_unavailable")
            if metadata.get("Id") != self.image or metadata.get("Os") != "linux" or configuration.get("Volumes") or configuration.get("OnBuild"):
                return self._unavailable("unsafe_image_configuration")
        except (ValueError, TypeError, KeyError, IndexError):
            return self._unavailable("invalid_backend_response")
        runtime = self._runtime_check(config_directory, cancelled=cancelled, deadline=deadline)
        if runtime["status"] != "ready":
            return runtime
        return {"status": "ready", "execution_enabled": True, "backend": self.identity(), "runtime": {"server_version": info["ServerVersion"], **runtime["runtime"]}}

    @staticmethod
    def _valid_version(value):
        return isinstance(value, str) and re.fullmatch(r"[0-9][A-Za-z0-9.+_-]{0,63}", value) is not None

    def _cleanup_container(self, config_directory, name, process):
        removed = self._call(config_directory, "rm", "--force", "--volumes", name, timeout_seconds=5)
        if removed.reason is None and removed.returncode == 0:
            return True
        if process is not None and process.reason is None:
            found = self._call(config_directory, "container", "ls", "--all", "--quiet", "--filter", f"name=^/{name}$", timeout_seconds=5)
            return found.reason is None and found.returncode == 0 and not found.output.strip()
        return False

    def _runtime_check(self, config_directory, *, cancelled=None, deadline=None):
        client = self._call(config_directory, "version", "--format", "{{json .Client}}", cancelled=cancelled, deadline=deadline)
        if client.reason in {"cancelled", "timeout"}:
            return {"status": "cancelled" if client.reason == "cancelled" else "failed", "execution_enabled": False, "error": {"code": client.reason}}
        try:
            version = json.loads(client.output)["Version"]
            if client.reason or client.returncode != 0 or not self._valid_version(version):
                return self._unavailable("client_version_unavailable")
        except (ValueError, TypeError, KeyError):
            return self._unavailable("client_version_unavailable")
        name = f"codeatlas-probe-{uuid4().hex}"
        process = None
        try:
            process = self._call(config_directory, *self._isolation_arguments(name), "-I", "-S", "-B", "-c", RUNTIME_PROBE, timeout_seconds=15, max_output_bytes=12000, cancelled=cancelled, deadline=deadline)
        finally:
            cleanup = self._cleanup_container(config_directory, name, process)
        if not cleanup:
            return {"status": "unknown", "execution_enabled": False, "container": name, "cleanup_confirmed": False, "error": {"code": "cleanup_unconfirmed"}}
        if process.reason in {"cancelled", "timeout"}:
            return {"status": "cancelled" if process.reason == "cancelled" else "failed", "execution_enabled": False, "cleanup_confirmed": True, "error": {"code": process.reason}}
        if process.reason or process.returncode != 0:
            return self._unavailable("runtime_probe_failed")
        try:
            probe = json.loads(process.output)
            python_version = probe["python_version"]
            checks = probe["checks"]
            if not isinstance(python_version, str) or re.fullmatch(r"\d{1,3}\.\d{1,3}\.\d{1,3}", python_version) is None or tuple(int(part) for part in python_version.split(".")) < (3, 12):
                return self._unavailable("python_runtime_unsupported")
            if not isinstance(checks, dict) or any(checks.get(check) is not True for check in PROBE_CHECKS):
                return self._unavailable("runtime_isolation_unverified")
        except (ValueError, TypeError, KeyError):
            return self._unavailable("invalid_runtime_probe")
        return {"status": "ready", "runtime": {"client_version": version, "python_version": python_version, "checks": {check: True for check in PROBE_CHECKS}, "cleanup_confirmed": True}}

    def check(self):
        if self.executable is None:
            return self._unavailable("docker_not_installed")
        with tempfile.TemporaryDirectory(prefix="codeatlas-docker-config-") as config_directory:
            return self._check(config_directory)

    def _isolation_arguments(self, name):
        return [
            "run", "--pull=never", "--name", name, "--label", "codeatlas.phase=6B", "--interactive",
            "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges=true",
            "--pids-limit=64", "--memory=256m", "--memory-swap=256m", "--cpus=1", "--user=65534:65534",
            "--init", "--restart=no", "--no-healthcheck", "--log-driver=none", "--ipc=private",
            "--cgroupns=private", "--ulimit", "nofile=256:256", "--ulimit", "core=0:0", "--shm-size=8m",
            "--tmpfs", "/workspace:rw,noexec,nosuid,nodev,size=32m,mode=0700,uid=65534,gid=65534",
            "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=16m,mode=0700,uid=65534,gid=65534",
            "--workdir=/workspace", "--entrypoint=/usr/local/bin/python3", self.image,
        ]

    def _run_arguments(self, name, arguments):
        return [*self._isolation_arguments(name), "-I", "-S", "-B", "-c", BOOTSTRAP, json.dumps(arguments, ensure_ascii=False, sort_keys=True, allow_nan=False)]

    def run_tests(self, snapshot, arguments, *, cancelled=None, deadline=None):
        self.validate_workspace(snapshot.workspace_root)
        if self.executable is None:
            return self._unavailable("docker_not_installed")
        if cancelled is not None and cancelled():
            return {"status": "cancelled", "error": {"code": "cancelled"}}
        name = f"codeatlas-{uuid4().hex}"
        with tempfile.TemporaryDirectory(prefix="codeatlas-docker-config-") as config_directory:
            availability = self._check(config_directory, cancelled=cancelled, deadline=deadline)
            if availability["status"] != "ready":
                return availability
            cleanup = False
            process = None
            try:
                process = self._call(config_directory, *self._run_arguments(name, arguments), input_bytes=snapshot.as_tar(), timeout_seconds=self.timeout_seconds, max_output_bytes=self.max_output_bytes, cancelled=cancelled, deadline=deadline)
            finally:
                cleanup = self._cleanup_container(config_directory, name, process)
            if not cleanup:
                return {"status": "unknown", "container": name, "cleanup_confirmed": False, "tests_run": None, "runtime": availability["runtime"], "error": {"code": "cleanup_unconfirmed"}}
            output = process.output.decode("utf-8", errors="replace")
            if process.reason:
                status = "cancelled" if process.reason == "cancelled" else "failed"
                return {"status": status, "exit_code": process.returncode, "output": output, "cleanup_confirmed": True, "tests_run": None, "runtime": availability["runtime"], "error": {"code": process.reason}}
            return {"status": "succeeded" if process.returncode == 0 else "failed", "exit_code": process.returncode, "output": output, "cleanup_confirmed": True, "tests_run": _tests_run(output), "runtime": availability["runtime"]}
