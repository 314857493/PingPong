"""Local discussion service. The browser and both client bridges share this API."""

import json
import os
import select
import signal
import socket
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from adapters import ADAPTERS
from api import Subscription, dispatch
from handoff import MAX_INPUT_BYTES
from local import API, APP_NAME, BASE, PORT, URL
from rooms import Problem, Rooms


ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/drafts.js": ("drafts.js", "text/javascript"),
          "/review.js": ("review.js", "text/javascript"), "/diff.js": ("diff.js", "text/javascript"),
          "/review.css": ("review.css", "text/css"),
          "/style.css": ("style.css", "text/css"), "/mark.svg": ("mark.svg", "image/svg+xml")}
for adapter in ADAPTERS.values():
    if adapter.icon:
        kind = "image/svg+xml" if adapter.icon.endswith(".svg") else "image/png"
        ASSETS["/icons/" + adapter.icon] = ("icons/" + adapter.icon, kind)


class DiscussionServer(ThreadingHTTPServer):
    # Browsers can open six parallel asset connections on a fresh navigation.
    # The default backlog of five drops requests during reloads on macOS.
    request_queue_size = 32


class Handler(BaseHTTPRequestHandler):
    def disconnected(self):
        if not select.select([self.connection], [], [], 0)[0]:
            return False
        try:
            return not self.connection.recv(1, socket.MSG_PEEK)
        except ConnectionError:
            return True

    def respond(self, status, body, kind="application/json"):
        if kind == "application/json":
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind if kind.startswith("image/") else kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self'; style-src 'self'; "
                         "img-src 'self'; connect-src 'self'; object-src 'none'; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def check_host(self):
        hosts = (f"127.0.0.1:{PORT}", f"localhost:{PORT}")
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        if host not in hosts or (origin and origin != f"http://{host}"):
            raise Problem(f"请通过本机的 {APP_NAME} 地址访问。", 403)
        if self.headers.get("Sec-Fetch-Site") == "cross-site" and self.command == "POST":
            raise Problem(f"发言请求必须来自本机的 {APP_NAME} 页面。", 403)

    def payload(self, path):
        if self.headers.get_content_type() != "application/json":
            raise Problem("此接口接受 JSON 请求。", 415)
        size = int(self.headers.get("Content-Length", "0"))
        # JSON escaping can use six bytes for one control character. Only file
        # contents on v1 turn submissions have a separate decoded byte budget.
        limit = 256_000
        with_files = self.versioned and path.endswith("/turns")
        if not 0 < size <= limit + (6 * MAX_INPUT_BYTES if with_files else 0):
            raise Problem("请求为空或超出大小限制。", 413)
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise Problem("请求应为 JSON 对象。")
        if size > limit:
            envelope = dict(data)
            for key in ("files", "add_files"):
                if isinstance(data.get(key), list):
                    envelope[key] = [{k: v for k, v in item.items() if k != "content"}
                                     if isinstance(item, dict) else item for item in data[key]]
            if envelope == data or len(json.dumps(envelope, ensure_ascii=False).encode()) > limit:
                raise Problem("请求中的非文件内容过大。", 413)
        return data

    def stream(self, subscription):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(b"retry: 1200\n\n")
        try:
            for kind, data in self.server.rooms.events(subscription.room_id, limit=subscription.limit):
                if self.disconnected():
                    return
                if kind == "heartbeat":
                    self.wfile.write(b": keepalive\n\n")
                    continue
                payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                self.wfile.write(f"event: {kind}\ndata: {payload}\n\n".encode())
                if kind == "delta":
                    # Coalesce bursts per subscriber without delaying the CLI or the room.
                    time.sleep(.04)
        except Problem:
            self.wfile.write(b"event: missing\ndata: {}\n\n")

    def route(self):
        parts = urlsplit(self.path)
        path = parts.path
        self.versioned = path.startswith(API + "/")
        self.check_host()
        if self.command == "GET" and path in ASSETS:
            name, kind = ASSETS[path]
            return self.respond(200, (BASE / "web" / name).read_bytes(), kind)
        if not path.startswith("/api/"):
            raise Problem("找不到该资源。", 404)
        query = {key: values[0] for key, values in parse_qs(parts.query, keep_blank_values=self.versioned).items()}
        data = {}
        if self.command == "POST":
            if not self.versioned or self.headers.get("Content-Length", "0") != "0":
                data = self.payload(path)
            token = data.get("request_id")
            if isinstance(token, str) and token.strip() and len(token) <= 100:
                self.request_id = token
        status, result = dispatch(self.server.rooms, self.command, path, query, data,
                                  bool(self.headers.get("Origin")), self.disconnected)
        if isinstance(result, Subscription):
            return self.stream(result)
        return self.respond(status, result)

    def problem(self, exc):
        if self.versioned:
            return self.respond(exc.status, {"error": {"code": exc.code, "message": str(exc)},
                                             "request_id": self.request_id or uuid.uuid4().hex})
        return self.respond(exc.status, {"error": str(exc)})

    def do_GET(self):
        self.versioned, self.request_id = False, None
        try:
            try:
                self.route()
            except Problem as exc:
                self.problem(exc)
            except (ValueError, UnicodeError, TypeError):
                self.problem(Problem("请求格式有误。"))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # Navigation aborts outstanding long polls.

    do_POST = do_GET

    def log_message(self, *_args):
        pass


def serve():
    os.umask(0o077)
    # Bind first. A racing launcher must never recover or modify a live instance's queue.
    with DiscussionServer(("127.0.0.1", PORT), Handler) as server:
        server.rooms = Rooms()
        def stop(_signum, _frame):
            threading.Thread(target=server.shutdown, daemon=True).start()
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        server.rooms.resume_queues()
        print(f"{APP_NAME} 正在 {URL} 运行。", flush=True)
        try:
            server.serve_forever()
        finally:
            server.rooms.shutdown()


if __name__ == "__main__":
    serve()
