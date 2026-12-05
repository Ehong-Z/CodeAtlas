"""Synthetic local read benchmarks; print seven warmed samples as JSON."""
import json
from pathlib import Path
import platform
from statistics import median
import sys
import tempfile
from time import perf_counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

def measure(action):
    action()
    samples = []
    for _ in range(7):
        started = perf_counter()
        action()
        samples.append((perf_counter() - started) * 1000)
    return {"median_ms": median(samples), "samples_ms": samples}


def main():
    from app.agent.conversation import ChatConversation
    from app.agent.persistence import SQLiteStore
    from app.core.config import CodeAtlasConfig
    from app.execution.backend import UnavailableBackend
    from app.tools.search import resolve_workspace_path, search_text
    from app.tui.controller import TuiController
    from app.tui.inspection import InspectionService, _bounded
    from app.tui.state import TerminalState
    from app.tui.views import render_view

    report = {"python": platform.python_version(), "platform": platform.platform(), "cases": []}
    for width, event_count, projection_size in ((4, 10, 10), (32, 100, 1000), (128, 1000, 100000)):
        with tempfile.TemporaryDirectory(prefix="codeatlas-read-benchmark-") as directory:
            parent = Path(directory)
            workspace = parent / "workspace"
            workspace.mkdir()
            for index in range(width):
                child = workspace / f"dir-{index}"
                child.mkdir()
                (child / "keep.txt").write_text("needle\n", encoding="utf-8")
                (child / ".pytest_cache").mkdir()
                (child / ".pytest_cache" / "hidden.txt").write_text("needle\n", encoding="utf-8")
            with SQLiteStore(parent / "state", workspace=workspace) as store:
                conversation = ChatConversation(store=store, workspace=workspace)
                with store.atomic():
                    for index in range(event_count):
                        conversation.append_event({"type": "run_finished", "turn_id": f"turn-{index}", "status": "failed", "model_calls": index})
                conversation.save(messages=conversation.messages, turns=1, status="failed")
                service = InspectionService(workspace, store=store)
                controller = TuiController(workspace, CodeAtlasConfig(), UnavailableBackend(), store=store)
                state = TerminalState()
                state.events.extend(store.read_events(conversation.session_id, limit=1000)["events"])
                payload = [{"status": "ok", "text": "plain text"}] * projection_size

                def search():
                    result = search_text(workspace, "needle", max_files=2000, max_results=200)
                    assert result["status"] == "ok" and len(result["matches"]) == width, result
                    assert all(".pytest_cache" not in item["path"] for item in result["matches"])

                def resume():
                    controller._initialize(conversation.session_id)
                    restored = controller.drain()
                    assert restored[0]["status"] == "failed" and restored[0]["turns"] == 1

                counts = {}
                with patch("app.tools.search.resolve_workspace_path", wraps=resolve_workspace_path) as resolve:
                    search()
                    counts["search_path_resolutions"] = resolve.call_count
                statements = []
                store._database.set_trace_callback(statements.append)
                resume()
                store._database.set_trace_callback(None)
                counts["resume_selects"] = sum(statement.startswith("SELECT") for statement in statements)
                timings = {
                    "search": measure(search),
                    "sessions": measure(service.sessions),
                    "session_preview": measure(lambda: service.session(conversation.session_id)),
                    "resume": measure(resume),
                    "metrics": measure(lambda: render_view("metrics", state)),
                    "bounded_projection": measure(lambda: _bounded(payload)),
                }
                report["cases"].append({"directories": width, "events": event_count, "projection_items": projection_size, "counts": counts, "timings": timings})
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
