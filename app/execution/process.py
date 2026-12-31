from dataclasses import dataclass
from collections.abc import Callable
import codecs
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import math
from io import BufferedReader, BufferedWriter
import queue
import subprocess
import threading
import time
from typing import cast
from uuid import uuid4

from app.models.redaction import StreamingRedactor
from app.execution.process_tree import ProcessTree


_PROCESS_OBSERVER: ContextVar[tuple[Callable[[dict[str, object]], object] | None, dict[str, str]]] = ContextVar("codeatlas_process_observer", default=(None, {}))
_CONTEXT_KEYS = frozenset({"turn_id", "span_id", "parent_span_id", "call_id", "tool_name"})


@contextmanager
def observe_processes(observer, *, context=None):
    """Bind an in-memory observer to managed children in the current task."""
    if observer is not None and not callable(observer):
        raise TypeError("The process observer must be callable.")
    safe_context = {key: value for key, value in (context or {}).items() if key in _CONTEXT_KEYS and isinstance(value, str) and len(value) <= 128}
    token = _PROCESS_OBSERVER.set((observer, safe_context))
    try:
        yield
    finally:
        _PROCESS_OBSERVER.reset(token)


@dataclass(frozen=True)
class ProcessResult:
    returncode: int | None
    output: bytes
    reason: str | None = None
    cleanup_confirmed: bool = True


def run_bounded_process(command, *, environment, input_bytes=b"", timeout_seconds=5, max_output_bytes=65536, cancelled=None, deadline=None, observer=None, context=None, cwd=None, managed_tree=False):
    if type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("Invalid process timeout.")
    if type(max_output_bytes) is not int or not 1 <= max_output_bytes <= 1024 * 1024:
        raise ValueError("Invalid process output budget.")
    if not isinstance(input_bytes, bytes) or len(input_bytes) > 20 * 1024 * 1024:
        raise ValueError("Invalid process input budget.")
    if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline)):
        raise ValueError("Invalid process deadline.")
    inherited_observer, inherited_context = _PROCESS_OBSERVER.get()
    observer = observer if observer is not None else inherited_observer
    if observer is not None and not callable(observer):
        raise TypeError("The process observer must be callable.")
    process_context = {key: value for key, value in {**inherited_context, **(context or {})}.items() if key in _CONTEXT_KEYS and isinstance(value, str) and len(value) <= 128}
    if "span_id" in process_context:
        process_context["parent_span_id"] = process_context["span_id"]
    process_context["span_id"] = f"process-{uuid4()}"
    process_started_at = time.monotonic()

    def emit(event):
        if observer is None:
            return
        event = {**process_context, **event, "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"), "duration_ms": round((time.monotonic() - process_started_at) * 1000, 3)}
        try:
            observer(event)
        except BaseException:
            # Diagnostics must never interrupt a child owner's cleanup path.
            pass

    expires = min(time.monotonic() + timeout_seconds, deadline) if deadline is not None else time.monotonic() + timeout_seconds
    if cancelled is not None and cancelled():
        return ProcessResult(None, b"", "cancelled")
    if time.monotonic() >= expires:
        return ProcessResult(None, b"", "timeout")
    tree = None
    try:
        options = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, shell=False, env=environment)
        if cwd is not None:
            options["cwd"] = cwd
        if managed_tree:
            tree = ProcessTree()
            process = tree.start(command, **options)
        else:
            process = subprocess.Popen(command, **options)
    except OSError:
        if tree is not None:
            tree.close()
        return ProcessResult(None, b"", "spawn_failed")
    process_stdout = cast(BufferedReader, process.stdout)
    process_stdin = cast(BufferedWriter, process.stdin)
    emit({"type": "process_started", "pid": process.pid, "status": "running", "output_bytes": 0})
    output_redactor = StreamingRedactor()
    output_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    detail_remaining = 8192

    def emit_output(text, output_bytes):
        nonlocal detail_remaining
        visible = text[:detail_remaining]
        detail_remaining -= len(visible)
        for offset in range(0, len(visible), 1024):
            emit({"type": "process_output", "pid": process.pid, "text": visible[offset:offset + 1024], "output_bytes": output_bytes, "truncated": len(text) > len(visible)})
    chunks: queue.Queue[bytes | None] = queue.Queue(maxsize=2)
    stopped = threading.Event()
    failed = threading.Event()

    def enqueue(chunk):
        while not stopped.is_set():
            try:
                chunks.put(chunk, timeout=0.05)
                return
            except queue.Full:
                continue

    def receive():
        try:
            while not stopped.is_set():
                chunk = process_stdout.read1(4096)
                if not chunk:
                    break
                enqueue(chunk)
        except OSError:
            failed.set()
        finally:
            enqueue(None)

    def send():
        try:
            for offset in range(0, len(input_bytes), 65536):
                if stopped.is_set():
                    break
                process_stdin.write(input_bytes[offset:offset + 65536])
            process_stdin.close()
        except (OSError, ValueError):
            pass

    reader = threading.Thread(target=receive, daemon=True)
    writer = threading.Thread(target=send, daemon=True)
    reader.start()
    writer.start()
    output = bytearray()
    reason = None
    eof = False
    try:
        while True:
            if cancelled is not None and cancelled():
                reason = "cancelled"
                break
            remaining = expires - time.monotonic()
            if remaining <= 0:
                reason = "timeout"
                break
            if eof:
                try:
                    process.wait(timeout=min(0.05, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
            try:
                chunk = chunks.get(timeout=min(0.05, remaining))
            except queue.Empty:
                continue
            if chunk is None:
                eof = True
                if failed.is_set():
                    reason = "read_failed"
                    break
                continue
            capacity = max_output_bytes - len(output)
            output.extend(chunk[:capacity])
            if observer is not None:
                emit_output(output_redactor.feed(output_decoder.decode(chunk[:capacity])), len(output))
            if len(chunk) > capacity:
                reason = "output_limit"
                break
    finally:
        stopped.set()
        cleanup = tree.close() if tree is not None else True
        if process.poll() is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        process.wait()
        reader.join(timeout=1)
        writer.join(timeout=1)
        process_stdout.close()
        if not writer.is_alive():
            try:
                process_stdin.close()
            except (OSError, ValueError):
                pass
        if observer is not None:
            emit_output(output_redactor.feed(output_decoder.decode(b"", final=True)) + output_redactor.finish(), len(output))
            emit({"type": "process_finished", "pid": process.pid, "status": "cancelled" if reason == "cancelled" else "timeout" if reason == "timeout" else "error" if reason is not None else "success" if process.returncode == 0 else "failed", "exit_code": process.returncode, "reason": reason, "output_bytes": len(output), "cleanup_confirmed": cleanup and process.poll() is not None, "truncated": reason == "output_limit" or detail_remaining == 0})
    return ProcessResult(process.returncode, bytes(output), reason, cleanup and process.poll() is not None)
