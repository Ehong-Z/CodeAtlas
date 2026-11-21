from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mimetypes
from pathlib import Path
import re
import secrets
import socket
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit

from app.harness.persistence import PersistenceError
from app.web.model_discovery import ModelDiscoveryError


MAX_BODY_BYTES = 128 * 1024
MAX_STATIC_BYTES = 8 * 1024 * 1024
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z", re.ASCII)
_ASSET_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*\Z", re.ASCII)


class RequestError(ValueError):
    def __init__(self, code, message, status_code=400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def _development_origin(value):
    if value is None:
        return None
    try:
        parsed = urlsplit(value)
        valid = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"} and parsed.port is not None and not parsed.username and not parsed.password and not parsed.path and not parsed.query and not parsed.fragment
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("开发来源必须是包含端口的本机HTTP来源。")
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("non-finite JSON value")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON value")
    return number


class LocalHTTPServer(ThreadingHTTPServer):
    server_address: tuple[str, int]
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False

    def __init__(self, address, manager, *, static_directory=None, dev_origin=None):
        self.manager = manager
        self.static_directory = Path(static_directory).resolve() if static_directory is not None else None
        self.dev_origin = _development_origin(dev_origin)
        self.csrf_token = secrets.token_urlsafe(32)
        self.stopping = threading.Event()
        self._connections = threading.BoundedSemaphore(32)
        super().__init__(address, ConsoleHandler)

    def process_request(self, request, client_address):
        if not self._connections.acquire(blocking=False):
            try:
                request.settimeout(1)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nContent-Length: 0\r\n\r\n")
                request.shutdown(socket.SHUT_WR)
                deadline = time.monotonic() + 0.1
                remaining = MAX_BODY_BYTES
                while remaining > 0:
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        break
                    request.settimeout(timeout)
                    received = request.recv(min(4096, remaining))
                    if not received:
                        break
                    remaining -= len(received)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def server_close(self):
        self.stopping.set()
        super().server_close()

    def handle_error(self, request, client_address):
        return


class ConsoleHandler(BaseHTTPRequestHandler):
    server: LocalHTTPServer
    protocol_version = "HTTP/1.1"
    server_version = "CodeAtlas"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(15)
        self._response_started = False

    def log_message(self, format, *arguments):
        return

    def send_error(self, code, message=None, explain=None):
        if self._response_started:
            return
        self._json({"error": {"code": "http_error", "message": "请求格式或方法不受支持。"}}, code)

    def _headers(self, status, content_type, length=None):
        self._response_started = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.send_header("Connection", "close")
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.end_headers()
        self.close_connection = True

    def _json(self, value, status=200):
        content = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self._headers(status, "application/json; charset=utf-8", len(content))
        if self.command != "HEAD":
            self.wfile.write(content)

    def _guard(self, *, mutation=False):
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host_values = self.headers.get_all("Host", [])
        if len(host_values) != 1 or host_values[0] not in hosts:
            raise RequestError("invalid_host", "请求主机不受支持。", 403)
        origin_values = self.headers.get_all("Origin", [])
        origins = {f"http://{host}" for host in hosts}
        if self.server.dev_origin:
            origins.add(self.server.dev_origin)
        if len(origin_values) > 1 or (origin_values and origin_values[0] not in origins):
            raise RequestError("invalid_origin", "请求来源不受支持。", 403)
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise RequestError("invalid_origin", "请求来源不受支持。", 403)
        if mutation:
            if len(origin_values) != 1:
                raise RequestError("invalid_origin", "变更请求需要明确的本机来源。", 403)
            tokens = self.headers.get_all("X-CodeAtlas-CSRF", [])
            if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode("utf-8"), self.server.csrf_token.encode("ascii")):
                raise RequestError("invalid_csrf", "本机页面校验已失效，请刷新后重试。", 403)

    def _body(self):
        if self.headers.get_all("Transfer-Encoding"):
            raise RequestError("invalid_body", "不支持分块请求正文。")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise RequestError("invalid_body", "请求需要唯一有效的正文长度。", 411)
        length = int(lengths[0])
        if length > MAX_BODY_BYTES:
            raise RequestError("body_too_large", "请求正文超过预算。", 413)
        content_types = self.headers.get_all("Content-Type", [])
        if len(content_types) != 1 or content_types[0].split(";", 1)[0].strip().lower() != "application/json":
            raise RequestError("invalid_content_type", "请求必须是JSON。", 415)
        try:
            content = self.rfile.read(length)
            if len(content) != length:
                raise ValueError("incomplete body")
            value = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant, parse_float=_finite_float)
        except (ValueError, UnicodeError, RecursionError):
            raise RequestError("invalid_json", "JSON正文无效。") from None
        if not isinstance(value, dict):
            raise RequestError("invalid_json", "请求正文必须是JSON对象。")
        return value

    def _path(self):
        try:
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=8)
        except ValueError:
            raise RequestError("invalid_path", "请求路径无效。") from None
        if parsed.scheme or parsed.netloc or parsed.fragment:
            raise RequestError("invalid_path", "请求路径无效。")
        try:
            path = unquote(parsed.path, errors="strict")
        except UnicodeError:
            raise RequestError("invalid_path", "请求路径无效。") from None
        if "\\" in path or "%" in path or "\x00" in path or any(part in {".", ".."} for part in path.split("/")):
            raise RequestError("invalid_path", "请求路径无效。")
        return path, query

    def _static(self, path):
        directory = self.server.static_directory
        if directory is None:
            raise RequestError("frontend_not_built", "请先构建console前端，或使用Vite开发页面。", 404)
        relative = "index.html" if path == "/" else path.lstrip("/")
        components = relative.split("/")
        if relative != "index.html" and (len(components) < 2 or components[0] != "assets"):
            raise RequestError("not_found", "资源不存在。", 404)
        if any(not _ASSET_COMPONENT.fullmatch(component) for component in components):
            raise RequestError("not_found", "资源不存在。", 404)
        candidate = directory
        for component in components:
            candidate = candidate / component
            if candidate.is_symlink() or candidate.is_junction():
                raise RequestError("not_found", "资源不存在。", 404)
        resolved = candidate.resolve()
        if not resolved.is_relative_to(directory) or not candidate.is_file() or candidate.stat().st_size > MAX_STATIC_BYTES:
            raise RequestError("not_found", "资源不存在。", 404)
        try:
            content = candidate.read_bytes()
        except OSError:
            raise RequestError("not_found", "资源不存在。", 404) from None
        content_type = {".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}.get(candidate.suffix.lower(), mimetypes.guess_type(candidate.name)[0] or "application/octet-stream")
        self._headers(200, content_type, len(content))
        if self.command != "HEAD":
            self.wfile.write(content)

    def _events(self, task_id, query):
        if self.command == "HEAD":
            raise RequestError("method_not_allowed", "事件流需要GET。", 405)
        if set(query) - {"after"} or len(query.get("after", [])) > 1:
            raise RequestError("invalid_cursor", "事件游标无效。")
        cursors = [query.get("after", ["-1"])[0]]
        last_event_ids = self.headers.get_all("Last-Event-ID", [])
        if len(last_event_ids) > 1:
            raise RequestError("invalid_cursor", "事件游标无效。")
        cursors.extend(last_event_ids)
        if any(not re.fullmatch(r"-1|[0-9]{1,19}", cursor) or int(cursor) > 2**63 - 1 for cursor in cursors):
            raise RequestError("invalid_cursor", "事件游标无效。")
        cursor = max(int(value) for value in cursors)
        self.server.manager.get_task(task_id)
        self._headers(200, "text/event-stream; charset=utf-8")
        self.wfile.write(b"retry: 1000\n\n")
        self.wfile.flush()
        heartbeat = time.monotonic()
        while not self.server.stopping.is_set():
            events = self.server.manager.events(task_id, after=cursor)
            for event in sorted(events, key=lambda item: item["sequence"]):
                sequence = event["sequence"]
                if sequence <= cursor:
                    continue
                content = json.dumps(event, ensure_ascii=False, allow_nan=False).encode("utf-8")
                if len(content) > MAX_BODY_BYTES:
                    return
                self.wfile.write(f"id: {sequence}\ndata: ".encode("ascii") + content + b"\n\n")
                self.wfile.flush()
                cursor = sequence
            if not self.server.manager.get_task(task_id).get("active"):
                final_events = self.server.manager.events(task_id, after=cursor)
                if not final_events:
                    return
                continue
            if time.monotonic() - heartbeat >= 5:
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
                heartbeat = time.monotonic()
            self.server.stopping.wait(0.1)

    def _get(self, path, query):
        manager = self.server.manager
        if path == "/api/bootstrap":
            return self._json({**manager.bootstrap(), "csrf_token": self.server.csrf_token})
        if path == "/api/model-settings":
            if query:
                raise RequestError("invalid_arguments", "模型配置接口不接受查询参数。")
            return self._json(manager.get_model_settings())
        if path == "/api/tasks":
            return self._json({"tasks": manager.list_tasks()})
        if path == "/api/sessions":
            return self._json({"sessions": manager.list_sessions()})
        components = path.strip("/").split("/")
        if len(components) >= 3 and components[0] == "api" and _IDENTIFIER.fullmatch(components[2]):
            if components[1] == "sessions" and len(components) == 3:
                return self._json(manager.inspect_session(components[2]))
            if components[1] == "tasks":
                if len(components) == 3:
                    return self._json(manager.get_task(components[2]))
                if len(components) == 4 and components[3] == "events":
                    return self._events(components[2], query)
        raise RequestError("not_found", "接口不存在。", 404)

    def _post(self, path, body):
        manager = self.server.manager
        if path == "/api/model-settings/models":
            return self._json(manager.list_models(body))
        if path == "/api/model-settings":
            return self._json(manager.update_model_settings(body))
        if path == "/api/tasks":
            if set(body) - {"request_id", "prompt", "mode", "tool_name", "arguments"}:
                raise RequestError("invalid_arguments", "请求包含未知字段。")
            return self._json(manager.create_task(body), 202)
        components = path.strip("/").split("/")
        if len(components) != 4 or components[:2] != ["api", "tasks"] or not _IDENTIFIER.fullmatch(components[2]):
            raise RequestError("not_found", "接口不存在。", 404)
        task_id, action = components[2:]
        allowed = {"messages": {"request_id", "prompt", "mode"}, "approval": {"operation_id", "snapshot_sha256", "decision"}, "cancel": set(), "recover": set(), "reconcile": {"session_id", "operation_id"}}
        if action not in allowed:
            raise RequestError("not_found", "接口不存在。", 404)
        if set(body) - allowed[action]:
            raise RequestError("invalid_arguments", "请求包含未知字段。")
        if action == "messages":
            return self._json(manager.continue_task(task_id, body), 202)
        if action == "approval":
            return self._json(manager.approve(task_id, body), 202)
        if action == "cancel":
            return self._json(manager.cancel(task_id))
        if action == "recover":
            return self._json(manager.recover(task_id))
        return self._json(manager.reconcile(task_id, body))

    def _dispatch(self):
        try:
            self._guard(mutation=self.command == "POST")
            path, query = self._path()
            if self.command == "POST":
                if not path.startswith("/api/") or query:
                    raise RequestError("not_found", "接口不存在。", 404)
                return self._post(path, self._body())
            if path.startswith("/api/"):
                return self._get(path, query)
            if query and not (path in {"/", "/index.html"} and query == {"preview": ["1"]}):
                raise RequestError("not_found", "资源不存在。", 404)
            return self._static(path)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except RequestError as error:
            if not self._response_started:
                self._json({"error": {"code": error.code, "message": str(error)}}, error.status_code)
        except PersistenceError:
            if not self._response_started:
                self._json({"error": {"code": "persistence_error", "message": "持久化核对失败，请检查会话审计。"}}, 409)
        except ModelDiscoveryError as error:
            if not self._response_started:
                self._json({"error": {"code": error.code, "message": str(error)}}, error.status_code)
        except Exception as error:
            if self._response_started:
                return
            status = getattr(error, "status_code", 500)
            code = getattr(error, "code", "internal_error")
            if type(status) is not int or not 400 <= status < 500 or not isinstance(code, str) or not re.fullmatch(r"[a-z_]{1,64}", code):
                self._json({"error": {"code": "internal_error", "message": "请求未完成，请检查任务状态。"}}, 500)
            else:
                self._json({"error": {"code": code, "message": "请求未完成，请检查任务状态或重新提议。"}}, status)

    def do_GET(self):
        self._dispatch()

    def do_HEAD(self):
        self._dispatch()

    def do_POST(self):
        self._dispatch()

    def do_OPTIONS(self):
        self._json({"error": {"code": "method_not_allowed", "message": "接口不支持该方法。"}}, 405)


def create_server(manager, *, host="127.0.0.1", port=0, static_directory=None, dev_origin=None):
    if host != "127.0.0.1":
        raise ValueError("控制台仅允许绑定127.0.0.1。")
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("端口无效。")
    return LocalHTTPServer((host, port), manager, static_directory=static_directory, dev_origin=dev_origin)
