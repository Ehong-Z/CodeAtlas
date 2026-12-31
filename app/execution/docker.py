from dataclasses import dataclass
from contextvars import ContextVar
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from uuid import uuid4

from app.execution.backend import ExecutionBackend, current_execution_context
from app.execution.process import ProcessResult, run_bounded_process
from app.core.storage_budget import temporary_write


PROBE_CHECKS = ("non_root", "root_readonly", "workspace_tmpfs", "temporary_tmpfs", "writable_workspace", "network_none", "no_docker_socket", "seccomp", "no_new_privileges", "capabilities_dropped", "memory_limit", "pids_limit", "cpu_limit", "file_limit", "core_limit", "network_egress_blocked", "dns_blocked", "host_management_blocked")
RUNTIME_PROBE = r'''
import io,json,os,pathlib,resource,socket,subprocess,sys,tarfile,tempfile,unittest

def connection_blocked(address):
    try:
        with socket.create_connection(address,timeout=0.2):
            return False
    except OSError:
        return True

def dns_blocked():
    os.environ['RES_OPTIONS']='attempts:1 timeout:1'
    try:
        socket.getaddrinfo('example.com',443)
        return False
    except OSError:
        return True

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
    'network_egress_blocked':all(connection_blocked(address) for address in (('1.1.1.1',53),('10.0.0.1',443),('169.254.169.254',80))),
    'dns_blocked':dns_blocked(),
    'host_management_blocked':all(connection_blocked(address) for address in (('172.17.0.1',2375),('192.168.65.254',2376),('127.0.0.1',2375))),
}
print(json.dumps({'python_version':'.'.join(str(part) for part in sys.version_info[:3]),'checks':checks}),flush=True)
raise SystemExit(0 if sys.version_info >= (3,12) and all(checks.values()) else 1)
'''.strip()


TEST_RESULT_PREFIX = "CODEATLAS_TEST_RESULT="
RUNTIME_RESULT_PREFIX = b"CODEATLAS_RUNTIME="
CONTROL_OUTPUT_BYTES = 2048
_DOCKER_METRICS: ContextVar[dict[str, int | float] | None] = ContextVar("codeatlas_docker_metrics", default=None)
TEST_RUNNER = r'''
import json,pathlib,sys,unittest
arguments=json.loads(sys.argv[1])
sys.path.insert(0,str(pathlib.Path.cwd()))
class ExecutedResult(unittest.TextTestResult):
    executed=0
    def startTest(self,test):
        self.current=test
        self.counted=False
        super().startTest(test)
    def stopTest(self,test):
        self.executed+=int(self.counted)
        self.current=None
        super().stopTest(test)
    def addSuccess(self,test):
        self.counted=True
        super().addSuccess(test)
    def addFailure(self,test,err):
        self.counted=True
        super().addFailure(test,err)
    def addError(self,test,err):
        if test is getattr(self,'current',None):
            self.counted=True
        super().addError(test,err)
    def addExpectedFailure(self,test,err):
        self.counted=True
        super().addExpectedFailure(test,err)
    def addUnexpectedSuccess(self,test):
        self.counted=True
        super().addUnexpectedSuccess(test)
    def addSubTest(self,test,subtest,err):
        self.counted=True
        super().addSubTest(test,subtest,err)
runner=unittest.TextTestRunner(resultclass=ExecutedResult)
program=unittest.main(module=None,argv=['unittest','discover','-s',arguments['start_directory'],'-p',arguments['pattern']],testRunner=runner,exit=False)
result=program.result
print('\nCODEATLAS_TEST_RESULT='+json.dumps({'tests_run':result.executed},separators=(',',':')),flush=True)
raise SystemExit(0 if result.wasSuccessful() else 1)
'''.strip()


BOOTSTRAP = r'''
import contextlib,io,json,os,pathlib,subprocess,sys,tarfile
probe_output=io.StringIO()
probe_exit=1
with contextlib.redirect_stdout(probe_output):
    try:
        exec(TRUSTED_RUNTIME_PROBE,{'__name__':'__main__'})
    except SystemExit as result:
        probe_exit=result.code
print('CODEATLAS_RUNTIME='+probe_output.getvalue().strip(),flush=True)
if probe_exit != 0:
    raise SystemExit(125)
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
'''.strip().replace("TRUSTED_TEST_RUNNER", repr(TEST_RUNNER)).replace("TRUSTED_RUNTIME_PROBE", repr(RUNTIME_PROBE))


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
            raise ValueError("The execution image must be a preinstalled, trusted local sha256 image ID.")
        if type(self.timeout_seconds) is not int or not 1 <= self.timeout_seconds <= 120:
            raise ValueError("Execution timeout must be from 1 to 120 seconds.")
        if type(self.max_output_bytes) is not int or not 1 <= self.max_output_bytes <= 65536:
            raise ValueError("Execution output budget must be from 1 to 65536 bytes.")
        resolved = self.executable
        if resolved is None:
            candidates = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"] if os.name == "nt" else [Path("/usr/bin/docker"), Path("/usr/local/bin/docker")]
            resolved = next((str(candidate) for candidate in candidates if candidate.is_file()), None)
        if resolved is not None and (not os.path.isabs(resolved) or not os.path.isfile(resolved)):
            raise ValueError("The Docker executable must be a trusted, existing absolute path.")
        if resolved is not None and os.name == "nt" and Path(resolved).suffix.casefold() != ".exe":
            raise ValueError("The Windows Docker launcher must be a trusted EXE.")
        if resolved is not None:
            resolved = str(Path(resolved).resolve(strict=True))
        object.__setattr__(self, "executable", resolved)

    def validate_workspace(self, workspace):
        if self.executable is not None and Path(self.executable).is_relative_to(Path(workspace).resolve(strict=True)):
            raise ValueError("The Docker launcher must be outside the untrusted workspace.")

    def identity(self):
        return {"name": "docker-linux-v1", "image": self.image, "executable": self.executable, "network": "none", "host_mounts": False, "memory_bytes": 256 * 1024 * 1024, "pids": 64, "cpus": 1, "timeout_seconds": self.timeout_seconds, "max_output_bytes": self.max_output_bytes}

    def capabilities(self):
        return {"execution": self.executable is not None, "isolation": True, "network": "none", "host_mounts": False,
                "resource_limits": {"cpu": 1, "memory_mb": 256, "pids": 64, "timeout_seconds": self.timeout_seconds,
                                    "output_bytes": self.max_output_bytes}, "credentials_injected": False,
                "fallback_allowed": False}

    @staticmethod
    def _unavailable(code):
        return {"status": "unavailable", "execution_enabled": False, "error": {"code": code, "message": "The isolation backend failed its checks; fallback to host execution is forbidden."}}

    def _command(self, config_directory, *arguments):
        host = "npipe:////./pipe/docker_engine" if os.name == "nt" or self._windows_interop() else "unix:///var/run/docker.sock"
        return [self.executable, "--config", config_directory, "--host", host, *arguments]

    def _windows_interop(self):
        return os.name != "nt" and self.executable is not None and Path(self.executable).suffix.casefold() == ".exe"

    @staticmethod
    def _environment():
        return {name: os.environ[name] for name in ("SystemRoot", "SystemDrive", "TEMP", "TMP") if name in os.environ}

    def _call(self, config_directory, *arguments, **options):
        metrics = _DOCKER_METRICS.get()
        if metrics is not None:
            metrics["docker_commands"] += 1
        if self._windows_interop():
            converted = run_bounded_process(
                ["/usr/bin/wslpath", "-w", str(Path(config_directory).resolve(strict=True))],
                environment=self._environment(), timeout_seconds=5, max_output_bytes=4096,
                cancelled=options.get("cancelled"), deadline=options.get("deadline"),
            )
            if converted.reason is not None or converted.returncode != 0:
                return converted
            try:
                config_directory = converted.output.decode("utf-8").rstrip("\r\n")
            except UnicodeDecodeError:
                return ProcessResult(1, b"Invalid WSL configuration path.")
            if not config_directory or "\n" in config_directory or "\r" in config_directory or not (config_directory.startswith("\\\\") or re.match(r"^[A-Za-z]:\\", config_directory)):
                return ProcessResult(1, b"Invalid WSL configuration path.")
        return run_bounded_process(self._command(config_directory, *arguments), environment=self._environment(), **options)

    def _check(self, config_directory, *, cancelled=None, deadline=None, runtime=True):
        server = self._call(config_directory, "info", "--format", "{{json .}}", max_output_bytes=65536, cancelled=cancelled, deadline=deadline)
        if server.reason or server.returncode != 0:
            if server.reason in {"cancelled", "timeout"}:
                return {"status": "cancelled" if server.reason == "cancelled" else "failed", "execution_enabled": False, "cleanup_confirmed": True, "error": {"code": server.reason}}
            return self._unavailable("docker_unavailable")
        image = self._call(config_directory, "image", "inspect", self.image, max_output_bytes=65536, cancelled=cancelled, deadline=deadline)
        if image.reason or image.returncode != 0:
            if image.reason in {"cancelled", "timeout"}:
                return {"status": "cancelled" if image.reason == "cancelled" else "failed", "execution_enabled": False, "cleanup_confirmed": True, "error": {"code": image.reason}}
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
        verified_runtime = self._runtime_check(config_directory, cancelled=cancelled, deadline=deadline) if runtime else self._client_check(config_directory, cancelled=cancelled, deadline=deadline)
        if verified_runtime["status"] != "ready":
            return verified_runtime
        return {"status": "ready", "execution_enabled": True, "cleanup_confirmed": True, "backend": self.identity(), "runtime": {"server_version": info["ServerVersion"], **verified_runtime["runtime"]}}

    @staticmethod
    def _valid_version(value):
        return isinstance(value, str) and re.fullmatch(r"[0-9][A-Za-z0-9.+_-]{0,63}", value) is not None

    @staticmethod
    def _resource_valid(resource):
        if not isinstance(resource, dict) or set(resource) != {"kind", "name", "container_id", "image", "labels"}:
            return False
        labels = resource["labels"]
        return (
            resource["kind"] == "docker_container"
            and isinstance(resource["name"], str) and re.fullmatch(r"codeatlas-(?:probe-)?[0-9a-f]{32}", resource["name"]) is not None
            and (resource["container_id"] is None or isinstance(resource["container_id"], str) and re.fullmatch(r"[0-9a-f]{64}", resource["container_id"]) is not None)
            and isinstance(resource["image"], str) and re.fullmatch(r"sha256:[0-9a-f]{64}", resource["image"]) is not None
            and isinstance(labels, dict) and set(labels) == {"codeatlas.managed-by", "codeatlas.owner", "codeatlas.operation", "codeatlas.session"}
            and labels["codeatlas.managed-by"] == "codeatlas"
            and isinstance(labels["codeatlas.owner"], str) and re.fullmatch(r"[0-9a-f]{64}", labels["codeatlas.owner"]) is not None
            and all(isinstance(labels[key], str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", labels[key]) is not None for key in ("codeatlas.operation", "codeatlas.session"))
        )

    def _resource(self, name, workspace=None):
        context = current_execution_context()
        labels = {
            "codeatlas.managed-by": "codeatlas",
            "codeatlas.owner": context.owner if context else hashlib.sha256(str(Path(workspace or Path.cwd()).resolve()).encode()).hexdigest(),
            "codeatlas.operation": context.operation_id if context else uuid4().hex,
            "codeatlas.session": context.session_id if context else uuid4().hex,
        }
        resource = {"kind": "docker_container", "name": name, "container_id": None, "image": self.image, "labels": labels}
        if not self._resource_valid(resource):
            raise ValueError("Invalid Docker resource ownership.")
        return resource

    @staticmethod
    def _record_resource(resource):
        context = current_execution_context()
        if context is not None:
            context.record_resource({**resource, "labels": dict(resource["labels"])})

    def _label_arguments(self, launch, resource):
        position = launch.index(self.image)
        labels = [item for pair in resource["labels"].items() for item in ("--label", "=".join(pair))]
        return [*launch[:position], *labels, *launch[position:]]

    @staticmethod
    def _state_diagnosis(state):
        if not isinstance(state, dict):
            return None
        status, code, oom, error = (state.get(key) for key in ("Status", "ExitCode", "OOMKilled", "Error"))
        if status not in {"created", "running", "paused", "restarting", "removing", "exited", "dead"} or type(code) is not int or not 0 <= code <= 255 or type(oom) is not bool or not isinstance(error, str):
            return None
        return {"container_status": status, "exit_code": code, "oom_killed": oom, "state_error": bool(error)}

    @staticmethod
    def _labels_match(actual, expected):
        return isinstance(actual, dict) and all(actual.get(key) == value for key, value in expected.items()) and not any(key.startswith("codeatlas.") and key not in expected for key in actual)

    def _inspect_resource(self, config_directory, resource, *, deadline):
        if not self._resource_valid(resource) or resource["image"] != self.image:
            return {"status": "conflict"}
        identifier = resource["container_id"] or resource["name"]
        process = self._call(config_directory, "container", "inspect", identifier, timeout_seconds=5, max_output_bytes=65536, deadline=deadline)
        if process.reason is not None:
            return {"status": "unavailable"}
        if process.returncode != 0:
            selector = f"id={identifier}" if resource["container_id"] else f"name=^/{identifier}$"
            found = self._call(config_directory, "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", selector, timeout_seconds=5, max_output_bytes=65536, deadline=deadline)
            if found.reason is None and found.returncode == 0 and not found.output.strip():
                return {"status": "absent", "resource": resource}
            return {"status": "unavailable"}
        try:
            containers = json.loads(process.output)
            if not isinstance(containers, list) or len(containers) != 1 or not isinstance(containers[0], dict):
                return {"status": "unavailable"}
            container = containers[0]
            container_id = container.get("Id")
            if not isinstance(container_id, str) or re.fullmatch(r"[0-9a-f]{64}", container_id) is None:
                return {"status": "unavailable"}
            if container.get("Name") != "/" + resource["name"] or container.get("Image") != resource["image"] or resource["container_id"] not in (None, container_id):
                return {"status": "conflict"}
            configuration = container.get("Config")
            if not isinstance(configuration, dict) or configuration.get("Image") != resource["image"] or not self._labels_match(configuration.get("Labels"), resource["labels"]):
                return {"status": "conflict"}
            verified = {**resource, "container_id": container_id, "labels": dict(resource["labels"])}
            diagnosis = self._state_diagnosis(container.get("State"))
            return {"status": "present", "resource": verified, **({"diagnosis": diagnosis} if diagnosis else {})}
        except (ValueError, TypeError, KeyError):
            return {"status": "unavailable"}

    def _cleanup_resource(self, config_directory, resource, *, deadline, inspection=None):
        inspection = inspection or self._inspect_resource(config_directory, resource, deadline=deadline)
        if inspection["status"] == "absent":
            if resource["container_id"] is None:
                return {"status": "unknown", "cleanup_confirmed": False, "error": {"code": "resource_identity_unconfirmed"}}
            return {"status": "absent", "cleanup_confirmed": True}
        if inspection["status"] != "present":
            return {"status": "conflict" if inspection["status"] == "conflict" else "unknown", "cleanup_confirmed": False}
        verified = inspection["resource"]
        repeated = self._inspect_resource(config_directory, verified, deadline=deadline)
        if repeated["status"] == "absent":
            return {"status": "absent", "cleanup_confirmed": True}
        if repeated["status"] != "present":
            return {"status": "conflict" if repeated["status"] == "conflict" else "unknown", "cleanup_confirmed": False}
        removed = self._call(config_directory, "rm", "--force", "--volumes", verified["container_id"], timeout_seconds=5, max_output_bytes=4096, deadline=deadline)
        if removed.reason is None and removed.returncode == 0:
            return {"status": "cleaned", "cleanup_confirmed": True}
        absent = self._inspect_resource(config_directory, verified, deadline=deadline)
        return {"status": "absent" if absent["status"] == "absent" else "unknown", "cleanup_confirmed": absent["status"] == "absent"}

    def inspect_resource(self, resource):
        if self.executable is None:
            return {"status": "unavailable"}
        deadline = time.monotonic() + 10
        with temporary_write(4096), tempfile.TemporaryDirectory(prefix="codeatlas-docker-config-") as config_directory:
            return self._inspect_resource(config_directory, resource, deadline=deadline)

    def cleanup_resource(self, resource):
        if self.executable is None:
            return {"status": "unknown", "cleanup_confirmed": False}
        deadline = time.monotonic() + 10
        with temporary_write(4096), tempfile.TemporaryDirectory(prefix="codeatlas-docker-config-") as config_directory:
            if not self._resource_valid(resource):
                return {"status": "conflict", "cleanup_confirmed": False}
            if resource["container_id"] is None:
                inspected = self._inspect_resource(config_directory, resource, deadline=deadline)
                return {"status": "conflict" if inspected["status"] in {"present", "conflict"} else "unknown", "cleanup_confirmed": False, "error": {"code": "resource_identity_unconfirmed"}}
            return self._cleanup_resource(config_directory, resource, deadline=deadline)

    def _finalize_resource(self, config_directory, resource):
        started = time.monotonic()
        deadline = time.monotonic() + 10
        inspected = {"status": "unavailable"}
        cleanup = {"status": "unknown", "cleanup_confirmed": False}
        try:
            inspected = self._inspect_resource(config_directory, resource, deadline=min(deadline, started + 2))
            if inspected["status"] == "present":
                resource = inspected["resource"]
                self._record_resource(resource)
        finally:
            diagnosed = time.monotonic()
            cleanup = self._cleanup_resource(config_directory, resource, deadline=deadline, inspection=inspected if inspected["status"] in {"present", "absent"} else None)
            metrics = _DOCKER_METRICS.get()
            if metrics is not None:
                metrics["diagnostic_ms"] = round((diagnosed - started) * 1000, 3)
                metrics["cleanup_ms"] = round((time.monotonic() - diagnosed) * 1000, 3)
        return inspected, cleanup

    def _client_check(self, config_directory, *, cancelled=None, deadline=None):
        client = self._call(config_directory, "version", "--format", "{{json .Client}}", cancelled=cancelled, deadline=deadline)
        if client.reason in {"cancelled", "timeout"}:
            return {"status": "cancelled" if client.reason == "cancelled" else "failed", "execution_enabled": False, "cleanup_confirmed": True, "error": {"code": client.reason}}
        try:
            version = json.loads(client.output)["Version"]
            if client.reason or client.returncode != 0 or not self._valid_version(version):
                return self._unavailable("client_version_unavailable")
        except (ValueError, TypeError, KeyError):
            return self._unavailable("client_version_unavailable")
        return {"status": "ready", "runtime": {"client_version": version}}

    @staticmethod
    def _probe_runtime(output):
        try:
            probe = json.loads(output)
            python_version = probe["python_version"]
            checks = probe["checks"]
            if not isinstance(python_version, str) or re.fullmatch(r"\d{1,3}\.\d{1,3}\.\d{1,3}", python_version) is None or tuple(int(part) for part in python_version.split(".")) < (3, 12):
                return None
            if not isinstance(checks, dict) or any(checks.get(check) is not True for check in PROBE_CHECKS):
                return None
            return {"python_version": python_version, "checks": {check: True for check in PROBE_CHECKS}}
        except (ValueError, TypeError, KeyError):
            return None

    def _runtime_check(self, config_directory, *, cancelled=None, deadline=None):
        client = self._client_check(config_directory, cancelled=cancelled, deadline=deadline)
        if client["status"] != "ready":
            return client
        name = f"codeatlas-probe-{uuid4().hex}"
        resource = self._resource(name)
        self._record_resource(resource)
        process = None
        try:
            process = self._call(config_directory, *self._label_arguments(self._isolation_arguments(name), resource), "-I", "-S", "-B", "-c", RUNTIME_PROBE, timeout_seconds=15, max_output_bytes=12000, cancelled=cancelled, deadline=deadline)
        finally:
            inspected, cleanup = self._finalize_resource(config_directory, resource)
        if not cleanup["cleanup_confirmed"]:
            return {"status": "unknown", "execution_enabled": False, "container": name, "cleanup_confirmed": False, "error": {"code": "cleanup_unconfirmed"}}
        if process.reason in {"cancelled", "timeout"}:
            return {"status": "cancelled" if process.reason == "cancelled" else "failed", "execution_enabled": False, "cleanup_confirmed": True, "error": {"code": process.reason}}
        if process.reason or process.returncode != 0:
            return self._unavailable("runtime_probe_failed")
        runtime = self._probe_runtime(process.output)
        if runtime is None:
            return self._unavailable("invalid_runtime_probe")
        return {"status": "ready", "runtime": {**client["runtime"], **runtime, "cleanup_confirmed": True}}

    def check(self):
        if self.executable is None:
            return self._unavailable("docker_not_installed")
        with temporary_write(4096), tempfile.TemporaryDirectory(prefix="codeatlas-docker-config-") as config_directory:
            return self._check(config_directory, deadline=time.monotonic() + self.timeout_seconds)

    def _isolation_arguments(self, name):
        return [
            "run", "--pull=never", "--name", name, "--interactive",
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

    def _verified_container(self, output, container_id, name, command, labels=None):
        try:
            containers = json.loads(output)
            if not isinstance(containers, list) or len(containers) != 1:
                return False
            container = containers[0]
            expected = {
                "Id": container_id, "Name": "/" + name, "Image": self.image,
                "State": {"Status": "created", "Running": False},
                "Config": {"Image": self.image, "User": "65534:65534", "WorkingDir": "/workspace", "Entrypoint": ["/usr/local/bin/python3"], "Cmd": command, "Volumes": None, "OpenStdin": True, "Tty": False, "Healthcheck": {"Test": ["NONE"]}},
                "HostConfig": {
                    "NetworkMode": "none", "Privileged": False, "CapDrop": ["ALL"], "CapAdd": None,
                    "ReadonlyRootfs": True, "SecurityOpt": ["no-new-privileges=true"],
                    "Memory": 268435456, "MemorySwap": 268435456, "NanoCpus": 1000000000,
                    "PidsLimit": 64, "IpcMode": "private", "CgroupnsMode": "private",
                    "PidMode": "", "UTSMode": "", "UsernsMode": "", "Init": True,
                    "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
                    "LogConfig": {"Type": "none", "Config": {}}, "ShmSize": 8388608,
                    "Binds": None, "Mounts": None, "VolumesFrom": None, "Devices": [],
                    "DeviceRequests": None, "PortBindings": {}, "PublishAllPorts": False,
                    "Ulimits": [{"Name": "core", "Soft": 0, "Hard": 0}, {"Name": "nofile", "Soft": 256, "Hard": 256}],
                    "Tmpfs": {"/workspace": "rw,noexec,nosuid,nodev,size=32m,mode=0700,uid=65534,gid=65534", "/tmp": "rw,noexec,nosuid,nodev,size=16m,mode=0700,uid=65534,gid=65534"},
                },
                "Mounts": [],
            }
            if labels is not None:
                expected["Config"]["Labels"] = labels
            for key, value in expected.items():
                actual = container[key]
                if key in {"Config", "HostConfig", "State"}:
                    if not isinstance(actual, dict):
                        return False
                    actual = {field: actual.get(field) if expected_value is None else actual[field] for field, expected_value in value.items()}
                if key == "HostConfig":
                    actual["Ulimits"] = sorted(actual["Ulimits"], key=lambda limit: limit["Name"])
                if key == "Config" and labels is not None:
                    if not self._labels_match(actual["Labels"], labels):
                        return False
                    actual["Labels"] = labels
                if json.dumps(actual, sort_keys=True) != json.dumps(value, sort_keys=True):
                    return False
            networks = container["NetworkSettings"]["Networks"]
            return isinstance(networks, dict) and set(networks) == {"none"}
        except (ValueError, TypeError, KeyError):
            return False

    def run_tests(self, snapshot, arguments, *, cancelled=None, deadline=None):
        self.validate_workspace(snapshot.workspace_root)
        if self.executable is None:
            return self._unavailable("docker_not_installed")
        if cancelled is not None and cancelled():
            return {"status": "cancelled", "cleanup_confirmed": True, "error": {"code": "cancelled"}}
        started = time.monotonic()
        deadline = min(deadline, started + self.timeout_seconds) if deadline is not None else started + self.timeout_seconds
        metrics: dict[str, int | float] = {"containers_created": 0, "docker_commands": 0, "duration_ms": 0, "work_ms": 0, "diagnostic_ms": 0, "cleanup_ms": 0, "snapshot_bytes": 0}
        token = _DOCKER_METRICS.set(metrics)

        def finish(result, category, state=None):
            metrics["duration_ms"] = round((time.monotonic() - started) * 1000, 3)
            if not metrics["work_ms"]:
                metrics["work_ms"] = max(0, round(metrics["duration_ms"] - metrics["diagnostic_ms"] - metrics["cleanup_ms"], 3))
            return {**result, "diagnosis": {**(state or {}), "category": category}, "metrics": dict(metrics)}

        name = f"codeatlas-{uuid4().hex}"
        try:
            with temporary_write(4096), tempfile.TemporaryDirectory(prefix="codeatlas-docker-config-") as config_directory:
                availability = self._check(config_directory, cancelled=cancelled, deadline=deadline, runtime=False)
                if availability["status"] != "ready":
                    return finish(availability, availability.get("error", {}).get("code") if availability.get("error", {}).get("code") in {"cancelled", "timeout"} else "backend_unavailable")
                resource = self._resource(name, snapshot.workspace_root)
                self._record_resource(resource)
                process = None
                verified = False
                phase = "creation"
                try:
                    launch = self._label_arguments(self._run_arguments(name, arguments), resource)
                    options = {"timeout_seconds": self.timeout_seconds, "max_output_bytes": 65536, "cancelled": cancelled, "deadline": deadline}
                    process = self._call(config_directory, "create", *launch[1:], **options)
                    container_id = process.output.decode("ascii", errors="replace").strip()
                    if process.reason is None and process.returncode == 0 and re.fullmatch(r"[0-9a-f]{64}", container_id):
                        metrics["containers_created"] = 1
                        resource = {**resource, "container_id": container_id}
                        self._record_resource(resource)
                        phase = "inspection"
                        process = self._call(config_directory, "container", "inspect", container_id, **options)
                        verified = process.reason is None and process.returncode == 0 and self._verified_container(process.output, container_id, name, launch[launch.index(self.image) + 1:], resource["labels"])
                        if verified:
                            phase = "execution"
                            payload = snapshot.as_tar()
                            metrics["snapshot_bytes"] = len(payload)
                            process = self._call(config_directory, "start", "--attach", "--interactive", container_id, input_bytes=payload, timeout_seconds=self.timeout_seconds, max_output_bytes=self.max_output_bytes + CONTROL_OUTPUT_BYTES, cancelled=cancelled, deadline=deadline)
                finally:
                    metrics["work_ms"] = round((time.monotonic() - started) * 1000, 3)
                    inspected, cleanup = self._finalize_resource(config_directory, resource)
                state = inspected.get("diagnosis")
                runtime = dict(availability["runtime"])
                content = process.output
                runtime_verified = None
                if phase == "execution" and content.startswith(RUNTIME_RESULT_PREFIX):
                    receipt, separator, remaining = content.partition(b"\n")
                    if separator and len(receipt) + 1 <= CONTROL_OUTPUT_BYTES:
                        runtime_verified = self._probe_runtime(receipt[len(RUNTIME_RESULT_PREFIX):])
                        content = remaining
                if runtime_verified is not None:
                    runtime.update(runtime_verified)
                    runtime["cleanup_confirmed"] = cleanup["cleanup_confirmed"]
                output = content[:self.max_output_bytes].decode("utf-8", errors="replace").encode("utf-8")[:self.max_output_bytes].decode("utf-8", errors="ignore") if phase == "execution" else ""
                base = {"exit_code": process.returncode, "output": output, "cleanup_confirmed": cleanup["cleanup_confirmed"], "tests_run": None, "runtime": runtime}
                if not cleanup["cleanup_confirmed"]:
                    return finish({**base, "status": "unknown", "container": name, "error": {"code": "cleanup_unconfirmed"}}, "cleanup_unconfirmed", state)
                reason = process.reason or ("output_limit" if phase == "execution" and len(content) > self.max_output_bytes else None)
                if reason in {"cancelled", "timeout", "output_limit"}:
                    return finish({**base, "status": "cancelled" if reason == "cancelled" else "failed", "error": {"code": reason}}, reason, state)
                if reason is not None:
                    category = "backend_disconnected" if phase == "execution" else "startup_failed"
                    return finish({**base, "status": "unknown" if phase == "execution" else "unavailable", "error": {"code": category}}, category, state)
                if phase == "creation":
                    return finish({**base, **self._unavailable("container_start_failed")}, "startup_failed", state)
                if not verified:
                    return finish({**base, **self._unavailable("container_isolation_unverified")}, "container_isolation_unverified", state)
                if state is None or state["container_status"] not in {"exited", "dead"} or state["exit_code"] != process.returncode:
                    category = "startup_failed" if state and state["container_status"] == "created" else "backend_disconnected"
                    return finish({**base, "status": "failed" if category == "startup_failed" else "unknown", "error": {"code": category}}, category, state)
                if state["oom_killed"]:
                    return finish({**base, "status": "failed", "error": {"code": "oom"}}, "oom", state)
                if runtime_verified is None:
                    return finish({**base, **self._unavailable("runtime_isolation_unverified")}, "runtime_isolation_unverified", state)
                succeeded = process.returncode == 0
                return finish({**base, "status": "succeeded" if succeeded else "failed", "tests_run": _tests_run(output), **({"error": {"code": "test_failed"}} if not succeeded else {})}, "succeeded" if succeeded else "test_failed", state)
        finally:
            _DOCKER_METRICS.reset(token)
