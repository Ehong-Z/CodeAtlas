"""Disposable local UI fixture; no real provider or credential is used."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

from app.core.config import CodeAtlasConfig
from app.harness.persistence import SQLiteStore
from app.web.server import create_server
from app.web.tasks import TaskManager


class ModelListFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/single/v1/models":
            models = [{"id": "fixture-single"}]
        elif self.path == "/multi/v1/models":
            models = [{"id": "fixture-chat"}, {"id": "fixture-reasoner"}]
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = json.dumps({"data": models}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--provider-port", type=int, default=8768)
    args = parser.parse_args()
    workspace = args.directory / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    fixture = ThreadingHTTPServer(("127.0.0.1", args.provider_port), ModelListFixture)
    thread = threading.Thread(target=fixture.serve_forever, kwargs={"poll_interval": .1}, daemon=True)
    thread.start()
    store = SQLiteStore(args.directory / "state", workspace=workspace)
    manager = TaskManager(workspace, store=store, config=CodeAtlasConfig())
    manager.update_model_settings({"api_key": ""})
    server = create_server(manager, port=args.port, static_directory=Path(__file__).resolve().parents[1] / "app" / "web" / "static")
    print(f"UI http://127.0.0.1:{server.server_port} | fixture http://127.0.0.1:{fixture.server_port}", flush=True)
    try:
        server.serve_forever(poll_interval=.1)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        manager.close()
        store.close()
        fixture.shutdown()
        fixture.server_close()
        thread.join(2)


if __name__ == "__main__":
    main()
