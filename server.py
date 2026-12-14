"""Local discussion service. The browser and both client bridges share this API."""

import json
import os
import re
import select
import signal
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from local import APP_NAME, BASE, PORT, SERVICE, URL
from rooms import Problem, Rooms


ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css"), "/mark.svg": ("mark.svg", "image/svg+xml"),
          "/icons/antigravity.svg": ("icons/antigravity.svg", "image/svg+xml"),
          "/icons/codex.png": ("icons/codex.png", "image/png"),
          "/icons/claude-code.png": ("icons/claude-code.png", "image/png"),
          "/icons/cursor.png": ("icons/cursor.png", "image/png"),
          "/icons/dsh.png": ("icons/dsh.png", "image/png")}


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

    def payload(self):
        if self.headers.get_content_type() != "application/json":
            raise Problem("此接口接受 JSON 请求。", 415)
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= 256_000:
            raise Problem("请求为空或超出大小限制。", 413)
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise Problem("请求应为 JSON 对象。")
        return data

    def route(self):
        self.check_host()
        parts = urlsplit(self.path)
        path = parts.path
        query = parse_qs(parts.query)
        room_match = re.fullmatch(r"/api/rooms/([0-9a-f]{16})", path)
        turn_match = re.fullmatch(r"/api/turns/(\d+)(?:/(stop|retry))?", path)
        rooms = self.server.rooms
        if self.command == "GET":
            if path in ASSETS:
                name, kind = ASSETS[path]
                return self.respond(200, (BASE / "web" / name).read_bytes(), kind)
            if path == "/api/health":
                return self.respond(200, {"service": SERVICE})
            if path == "/api/rooms":
                return self.respond(200, {"rooms": rooms.list_rooms()})
            if path == "/api/agents":
                return self.respond(200, {"agents": rooms.list_agents()})
            if path == "/api/snapshot":
                return self.respond(200, rooms.snapshot(query.get("room", [""])[0],
                                                        query.get("since", [""])[0], 22))
            if room_match:
                return self.respond(200, rooms.room(room_match[1]))
            if turn_match and not turn_match[2]:
                wait = min(25, max(0, int(query.get("wait", ["0"])[0])))
                return self.respond(200, rooms.turn(int(turn_match[1]), wait, self.disconnected))
        elif self.command == "POST":
            data = self.payload()
            if path == "/api/turns":
                if self.headers.get("Origin") and data.get("actor", "you") != "you":
                    raise Problem("网页发言使用你的身份。", 403)
                return self.respond(200, rooms.submit(data))
            if turn_match and turn_match[2]:
                return self.respond(200, rooms.change_turn(int(turn_match[1]), turn_match[2]))
        raise Problem("找不到该资源。", 404)

    def do_GET(self):
        try:
            try:
                self.route()
            except Problem as exc:
                self.respond(exc.status, {"error": str(exc)})
            except (ValueError, UnicodeError, TypeError):
                self.respond(400, {"error": "请求格式有误。"})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # Navigation aborts outstanding long polls.

    do_POST = do_GET

    def log_message(self, *_args):
        pass


def serve():
    os.umask(0o077)
    # Bind first. A racing launcher must never recover or modify a live instance's queue.
    with ThreadingHTTPServer(("127.0.0.1", PORT), Handler) as server:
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
