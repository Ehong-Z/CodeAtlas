import configparser
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from app.execution.process import run_bounded_process
from app.policy.paths import PathPolicyError, _check_existing_components, _is_reparse_point, _relative_path, is_sensitive_path
from app.tools.git import discover_repository


MAX_CAPTURE_BYTES = 64 * 1024
MAX_CHANGED_FILES = 200
MAX_INDEX_BYTES = 16 * 1024 * 1024
MAX_DIFF_FILE_BYTES = 1024 * 1024


class GitObservationError(RuntimeError):
    def __init__(self, result):
        super().__init__(result["error"]["code"])
        self.result = result


def _failure(code, *, status="denied"):
    return {"status": status, "error": {"code": code}}


def _read_metadata(marker, relative, maximum, *, optional=False):
    target = marker / relative
    if not target.is_relative_to(marker):
        raise ValueError("Invalid Git metadata path.")
    _check_existing_components(target)
    try:
        before = target.lstat()
    except FileNotFoundError:
        if optional:
            return None
        raise
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > maximum:
        raise ValueError("Unsupported Git metadata type or size.")
    with target.open("rb") as stream:
        content = stream.read(maximum + 1)
        after = os.fstat(stream.fileno())
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns")
    if len(content) > maximum or any(getattr(before, field) != getattr(after, field) for field in fields):
        raise ValueError("Git metadata changed.")
    return content


def _head(marker, value=None):
    value = _read_metadata(marker, "HEAD", 4096).decode("utf-8").strip() if value is None else value
    for _ in range(5):
        if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
            return value
        if not value.startswith("ref: refs/"):
            raise ValueError("Unsupported Git HEAD.")
        reference = value[5:]
        if "\\" in reference or ":" in reference or any(part in {"", ".", ".."} for part in reference.split("/")):
            raise ValueError("Invalid Git reference path.")
        content = _read_metadata(marker, reference, 4096, optional=True)
        if content is not None:
            value = content.decode("ascii").strip()
            continue
        packed = _read_metadata(marker, "packed-refs", 1024 * 1024, optional=True)
        if packed:
            for line in packed.decode("utf-8").splitlines():
                if line.startswith(("#", "^")):
                    continue
                pieces = line.split(" ", 1)
                if len(pieces) == 2 and pieces[1] == reference:
                    value = pieces[0]
                    break
            else:
                return None
        else:
            return None
    raise ValueError("Git reference depth limit exceeded.")


def _copy_index(marker, target, *, optional=False):
    source = marker / "index"
    try:
        before = source.lstat()
    except FileNotFoundError:
        if optional:
            return
        raise
    content = _read_metadata(marker, "index", MAX_INDEX_BYTES)
    after = source.lstat()
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns")
    if any(getattr(before, field) != getattr(after, field) for field in fields):
        raise ValueError("Git index metadata changed.")
    target.write_bytes(content)
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))


def _prepare_metadata(root, directory):
    marker = root / ".git"
    object_directory = marker / "objects"
    _check_existing_components(object_directory)
    if not object_directory.is_dir():
        raise ValueError("Git object directory unavailable.")
    for relative in ("objects/info/alternates", "objects/info/http-alternates"):
        alternate = marker / relative
        if alternate.exists() or alternate.is_symlink():
            raise ValueError("Git alternate object paths are denied by default.")
    pending = [object_directory]
    entries = 0
    while pending:
        current = pending.pop()
        for target in current.iterdir():
            entries += 1
            if entries > 10000 or _is_reparse_point(target):
                raise ValueError("Unsupported Git object directory links or size.")
            metadata = target.lstat()
            if stat.S_ISDIR(metadata.st_mode):
                pending.append(target)
            elif not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise ValueError("Unsupported Git object file type.")
    configuration = configparser.ConfigParser(interpolation=None, strict=False)
    content = _read_metadata(marker, "config", 256 * 1024, optional=True)
    if content:
        configuration.read_string(content.decode("utf-8"))
    object_format = configuration.get("extensions", "objectformat", fallback="sha1")
    if object_format not in {"sha1", "sha256"}:
        raise ValueError("Unsupported Git object format.")
    head = _head(marker)
    safe = Path(directory)
    (safe / "objects").mkdir()
    (safe / "refs").mkdir()
    (safe / "HEAD").write_text((head or "ref: refs/heads/unborn") + "\n", encoding="ascii")
    settings = "[core]\nrepositoryformatversion = 0\nbare = false\n"
    if object_format == "sha256":
        settings = "[core]\nrepositoryformatversion = 1\nbare = false\n"
    for name in ("autocrlf", "eol", "filemode"):
        if configuration.has_option("core", name):
            value = configuration.get("core", name).strip().lower()
            allowed = {"autocrlf": {"true", "false", "input"}, "eol": {"lf", "crlf", "native"},
                       "filemode": {"true", "false"}}
            if value not in allowed[name]:
                raise ValueError("Invalid Git core configuration value.")
            settings += f"{name} = {value}\n"
    if object_format == "sha256":
        settings += "[extensions]\nobjectformat = sha256\n"
    (safe / "config").write_text(settings, encoding="ascii")
    _copy_index(marker, safe / "index", optional=True)
    return safe, object_directory


def _parse_nul_paths(raw):
    if not raw:
        return []
    if not raw.endswith(b"\0"):
        raise ValueError("Invalid Git path output format.")
    paths = []
    for record in raw[:-1].split(b"\0"):
        if not record:
            raise ValueError("Git path output contains empty records.")
        path = record.decode("utf-8")
        relative = _relative_path(path)
        paths.append(relative.as_posix())
    return paths


def _parse_index_paths(root, raw, *, tree=False):
    if not raw:
        return [], set()
    if not raw.endswith(b"\0"):
        raise ValueError("Invalid Git index path output format.")
    paths = []
    objects = set()
    for record in raw[:-1].split(b"\0"):
        if b"\t" not in record:
            raise ValueError("Invalid Git index path output format.")
        metadata, encoded_path = record.split(b"\t", 1)
        pattern = rb"([0-9]{6}) blob ([0-9a-f]{40}|[0-9a-f]{64})" if tree else rb"([0-9]{6}) ([0-9a-f]{40}|[0-9a-f]{64}) [0-3]"
        matched = re.fullmatch(pattern, metadata)
        if matched is None or matched.group(1) not in {b"100644", b"100755"}:
            raise ValueError("Invalid Git index record.")
        path = encoded_path.decode("utf-8")
        relative = _relative_path(path)
        if is_sensitive_path(relative):
            raise PermissionError("sensitive_tracked_path")
        target = root / relative
        if target.exists() and (_is_reparse_point(target) or target.is_dir()):
            raise ValueError("The Git worktree path is not a regular file.")
        _check_existing_components(target)
        if target.exists() and target.stat().st_size > MAX_DIFF_FILE_BYTES:
            raise PermissionError("tracked_file_budget_exhausted")
        paths.append(relative.as_posix())
        objects.add(matched.group(2).decode("ascii"))
    return paths, objects


def _parse_metadata(parser, *arguments, **options):
    try:
        return parser(*arguments, **options)
    except (ValueError, UnicodeError, PathPolicyError) as error:
        raise GitObservationError(_failure("invalid_git_metadata_output", status="error")) from error


def _valid_diff_output(output):
    if "\x00" in output or not output.startswith("diff --git "):
        return False
    prefixes = ("index ", "old mode ", "new mode ", "new file mode ", "deleted file mode ", "--- ", "+++ ", "@@ ", "Binary files ", "\\ No newline at end of file")
    for line in output.split("\n")[1:]:
        if line and not line.startswith((" ", "+", "-", *prefixes)):
            return False
    return True


def _executable():
    candidates = [Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "cmd" / "git.exe"] if os.name == "nt" else [Path("/usr/bin/git"), Path("/usr/local/bin/git")]
    return next((str(candidate) for candidate in candidates if candidate.is_file()), None)


def git_diff(workspace_root, *, max_output_chars=12000, timeout_seconds=5, cancelled=None, deadline=None):
    discovered = discover_repository(workspace_root)
    if discovered["status"] != "ok":
        return discovered
    if type(max_output_chars) is not int or not 1 <= max_output_chars <= 1000000:
        return _failure("invalid_output_budget")
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        return _failure("invalid_timeout")
    if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
        return _failure("invalid_timeout")
    if cancelled is not None and cancelled():
        return _failure("cancelled", status="cancelled")
    expires = min(time.monotonic() + timeout_seconds, deadline) if deadline is not None else time.monotonic() + timeout_seconds
    if time.monotonic() >= expires:
        return _failure("timeout", status="timeout")
    executable = _executable()
    if executable is None:
        return _failure("git_unavailable", status="unavailable")
    root = Path(discovered["root"])
    if Path(executable).resolve().is_relative_to(root):
        return _failure("untrusted_git_executable")
    try:
        with tempfile.TemporaryDirectory(prefix="codeatlas-git-diff-") as directory:
            safe, objects = _prepare_metadata(root, directory)
            command = [executable, "--no-pager", "--no-optional-locks", "--literal-pathspecs", "-c", "core.fsmonitor=false", "-c", "core.attributesFile=" + os.devnull, "-c", "core.hooksPath=" + directory, "-c", "core.untrackedCache=false", "-c", "submodule.recurse=false", "-c", "diff.renames=false", f"--git-dir={safe}", f"--work-tree={root}", "-C", str(root)]
            environment = {name: os.environ[name] for name in ("SystemRoot", "SystemDrive", "TEMP", "TMP") if name in os.environ}
            environment.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1", "GIT_OBJECT_DIRECTORY": str(objects), "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "", "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"})

            def execute(arguments, maximum, input_bytes=b""):
                return run_bounded_process([*command, *arguments], environment=environment, input_bytes=input_bytes, timeout_seconds=timeout_seconds, max_output_bytes=maximum, cancelled=cancelled, deadline=expires)

            def metadata(arguments, maximum=MAX_CAPTURE_BYTES):
                observed = execute(arguments, maximum)
                if observed.reason or observed.returncode != 0:
                    reason = observed.reason or "git_failed"
                    raise GitObservationError(_failure(reason if reason != "output_limit" else "output_budget_exhausted", status="budget_exhausted" if reason == "output_limit" else reason if reason in {"cancelled", "timeout"} else "error"))
                return observed.output

            index_output = metadata(["ls-files", "--stage", "-z"])
            index_paths, object_ids = _parse_metadata(_parse_index_paths, root, index_output)
            head_paths = []
            head = _head(root / ".git")
            if head:
                tree_output = metadata(["ls-tree", "-r", "-z", head])
                head_paths, head_objects = _parse_metadata(_parse_index_paths, root, tree_output, tree=True)
                object_ids.update(head_objects)
            untracked_output = metadata(["ls-files", "--others", "--exclude-standard", "-z"])
            untracked_paths = [path for path in _parse_metadata(_parse_nul_paths, untracked_output) if not is_sensitive_path(path)]
            all_paths = sorted(set(index_paths) | set(head_paths) | set(untracked_paths))
            if len(all_paths) > MAX_CHANGED_FILES:
                return _failure("changed_file_budget_exhausted", status="budget_exhausted")
            if object_ids:
                checked = execute(["cat-file", "--batch-check"], MAX_CAPTURE_BYTES, ("\n".join(sorted(object_ids)) + "\n").encode("ascii"))
                if checked.reason or checked.returncode != 0:
                    reason = checked.reason or "git_failed"
                    return _failure(reason, status=reason if reason in {"cancelled", "timeout"} else "error")
                records = checked.output.splitlines()
                if len(records) != len(object_ids):
                    return _failure("invalid_git_object_metadata", status="error")
                for record in records:
                    matched = re.fullmatch(rb"([0-9a-f]{40}|[0-9a-f]{64}) blob ([0-9]+)", record)
                    if matched is None or matched.group(1).decode("ascii") not in object_ids:
                        return _failure("invalid_git_object_metadata", status="error")
                    if int(matched.group(2)) > MAX_DIFF_FILE_BYTES:
                        return _failure("tracked_file_budget_exhausted", status="budget_exhausted")
            files = []
            fragments = []
            total_chars = 0
            for path in all_paths:
                if path in untracked_paths and path not in index_paths and path not in head_paths:
                    continue
                sources = [("staged", ["--cached"]), ("unstaged", [])]
                path_fragments = []
                for source, options in sources:
                    observed = execute(["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--ignore-submodules=all", *options, "--", path], min(MAX_CAPTURE_BYTES, max_output_chars * 4))
                    if observed.reason or observed.returncode != 0:
                        reason = observed.reason or "git_failed"
                        return _failure(reason if reason != "output_limit" else "output_budget_exhausted", status="budget_exhausted" if reason == "output_limit" else reason if reason in {"cancelled", "timeout"} else "error")
                    try:
                        fragment_body = observed.output.decode("utf-8")
                    except UnicodeDecodeError:
                        return _failure("invalid_diff_output", status="error")
                    if not fragment_body:
                        continue
                    if not _valid_diff_output(fragment_body):
                        return _failure("invalid_diff_output", status="error")
                    fragment = f"[{source}] {json.dumps(path, ensure_ascii=False)}\n" + fragment_body
                    total_chars += len(fragment)
                    if total_chars > max_output_chars:
                        return _failure("output_budget_exhausted", status="budget_exhausted")
                    fragments.append(fragment)
                    path_fragments.append(source)
                if path_fragments:
                    files.append({"path": path, "staged": "staged" in path_fragments, "unstaged": "unstaged" in path_fragments})
            result = {"status": "ok", "root": str(root), "repository": True, "source": "repository_staged_and_unstaged", "files": files, "untracked_paths": sorted(path for path in untracked_paths if path not in index_paths and path not in head_paths), "diff": "".join(fragments), "truncated": False}
            if len(json.dumps(result, ensure_ascii=False)) > max_output_chars:
                return _failure("output_budget_exhausted", status="budget_exhausted")
            return result
    except GitObservationError as error:
        return error.result
    except PermissionError as error:
        return _failure(str(error) or "sensitive_tracked_path")
    except (OSError, ValueError, configparser.Error, UnicodeError, PathPolicyError):
        return _failure("git_metadata_unavailable", status="unavailable")
