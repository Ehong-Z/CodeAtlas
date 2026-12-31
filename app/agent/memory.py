"""User-confirmed Markdown memory outside the source workspace."""

from datetime import date
from hashlib import sha256
import os
from pathlib import Path
import stat
import tempfile

from app.core.paths import default_state_directory
from app.core.workspace_lock import workspace_write_scope
from app.models.redaction import redact_serialized_text
from app.policy.paths import _check_existing_components, resolve_workspace_root


def _entry_id(line):
    return "#" + sha256(line.encode("utf-8")).hexdigest()[:12]


class MemoryStore:
    def __init__(self, workspace, *, root=None):
        self.workspace = resolve_workspace_root(workspace)
        state = default_state_directory(self.workspace)
        self.root = Path(root).expanduser().absolute() if root is not None else state.parent.parent
        _check_existing_components(self.root)
        self.root = self.root.resolve()
        if self.root.is_relative_to(self.workspace) or self.workspace.is_relative_to(self.root):
            raise ValueError("The memory directory must be outside the workspace and must not contain it.")
        self.project = self.root / "workspaces" / state.name / "memory"

    def directory(self, scope):
        if scope not in {"project", "global"}:
            raise ValueError("Memory scope must be project or global.")
        return self.root / "memory" if scope == "global" else self.project

    def _read(self, path):
        _check_existing_components(path)
        if not path.exists():
            return ""
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 65536:
            raise ValueError("Memory files must be standalone regular files of at most 64 KiB.")
        return redact_serialized_text(path.read_text("utf-8"))

    def read(self, scope="project", *, query="", listing=False):
        directory = self.directory(scope)
        _check_existing_components(directory)
        if not directory.exists():
            return ""
        paths = [directory / "MEMORY.md"]
        if query:
            paths += sorted(path for path in directory.glob("*.md") if path.name != "MEMORY.md")[:32]
        parts = []
        remaining = 4000
        for path in paths:
            text = self._read(path)
            if query or listing:
                lines = [line for line in text.splitlines() if line.strip() and (not query or query.casefold() in line.casefold())]
                text = "\n".join(f"{_entry_id(line)} {line}" if listing and path.name == "MEMORY.md" else line for line in lines)
            if text:
                part = f"[{scope}/{path.name}]\n{text}"[:remaining]
                parts.append(part)
                remaining -= len(part)
                if remaining <= 0:
                    break
        return "\n".join(parts)

    def context(self):
        return "\n".join(filter(None, (self.read("global"), self.read("project"))))

    def update(self, text, *, forget=False, scope="project"):
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ValueError("Memory content must contain 1-2000 characters.")
        text = " ".join(text.split())
        if redact_serialized_text(text) != text:
            raise ValueError("Memory must not contain credentials; remove secrets and try again.")
        directory = self.directory(scope)
        _check_existing_components(directory)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / "MEMORY.md"
        with workspace_write_scope(self.root) as lease, lease._mutex:
            original = self._read(path)
            lines = original.splitlines()
            if forget:
                matching = [line for line in lines if line == text or line.endswith("] " + text)]
                if not matching and text.startswith("#"):
                    matching = [line for line in lines if _entry_id(line) == text]
                    if len(matching) > 1:
                        raise ValueError("The memory ID is ambiguous; use the full content to delete it.")
                if not matching:
                    raise ValueError("Memory entry not found; use /memory to check current IDs or enter the full content.")
                lines = [line for line in lines if line not in matching]
                feedback = "Deleted memory: " + "; ".join(matching)
            elif any(line == text or line.endswith("] " + text) for line in lines):
                return "Memory already exists: " + text
            else:
                lines.append(f"- [{date.today().isoformat()}] {text}")
                feedback = "Remembered: " + text
            content = "\n".join(lines).rstrip() + "\n"
            if len(content.encode("utf-8")) > 65536:
                raise ValueError("The memory file is full; consolidate or delete old entries first.")
            descriptor, temporary = tempfile.mkstemp(prefix=".memory-", dir=directory)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                _check_existing_components(path)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        return feedback


def memory_command(workspace, prompt):
    command, _, text = prompt.strip().partition(" ")
    if command not in {"/memory", "/remember", "/forget", "/remember-global", "/forget-global"}:
        return None
    store = MemoryStore(workspace)
    if command == "/memory":
        return "\n".join(filter(None, (store.read("global", query=text, listing=True), store.read("project", query=text, listing=True)))) or "No matching long-term memory."
    return store.update(text, forget=command.startswith("/forget"), scope="global" if command.endswith("-global") else "project")
