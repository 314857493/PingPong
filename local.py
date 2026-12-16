"""Shared paths and the loopback client used by the MCP bridge and launcher."""

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import CancelledError
from pathlib import Path


BASE = Path(__file__).resolve().parent
APP_NAME = "PingPong"
DATA = Path(os.environ.get("TONGXI_DATA_DIR", BASE / ".local")).resolve()
PORT = int(os.environ.get("TONGXI_PORT", "43117"))
URL = f"http://127.0.0.1:{PORT}"
SERVICE = "tongxi-local-v1"
LEGACY_API = "/api"
API = LEGACY_API + "/v1"


class LocalError(Exception):
    pass


class ServiceError(LocalError):
    """The service answered the request with an explicit HTTP error."""

    def __init__(self, status, message, code=None, request_id=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.request_id = request_id


class WaitHandle:
    """Cancels the observer's loopback GET without altering the shared turn."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cancelled = False
        self.sock = None

    def attach(self, sock):
        with self.lock:
            if self.cancelled:
                raise CancelledError()
            self.sock = sock

    def detach(self):
        with self.lock:
            self.sock = None

    def cancel(self):
        with self.lock:
            self.cancelled = True
            if self.sock is not None:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # The HTTP response may already have closed this socket.


def executable(agent):
    path = shutil.which(agent)
    if path:
        return path
    candidate = Path.home() / ".local" / "bin" / agent
    return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None


def private_dir():
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    return DATA


def request(method, path, payload=None, timeout=35, watch=None):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
    raw = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
    try:
        conn.request(method, path, raw, {"Content-Type": "application/json"} if raw else {})
        if watch is not None:
            watch.attach(conn.sock)
        response = conn.getresponse()
        value = json.loads(response.read())
        if response.status >= 400:
            error = value.get("error", f"HTTP {response.status}")
            if isinstance(error, dict):
                raise ServiceError(response.status, error["message"], error["code"], value.get("request_id"))
            raise ServiceError(response.status, error)
        return value
    finally:
        if watch is not None:
            watch.detach()
        conn.close()


def server_api():
    """Older daemons ignore include_version. Never probe by replaying a write."""
    try:
        health = request("GET", LEGACY_API + "/health?include_version=1", timeout=1)
        if not isinstance(health, dict) or health.get("service") != SERVICE:
            raise LocalError(f"端口 {PORT} 正由另一个服务使用。")
        if "api_version" not in health:
            return LEGACY_API
        if health["api_version"] != "v1":
            raise LocalError(f"{APP_NAME} 返回的接口版本不兼容。")
        return API
    except (ConnectionRefusedError, ConnectionResetError):
        return None
    except (ValueError, http.client.HTTPException) as exc:
        raise LocalError(f"端口 {PORT} 没有返回 {APP_NAME} 的服务信息。") from exc


def ready():
    return server_api() is not None


def ensure_server():
    root = server_api()
    if root:
        return root
    log_path = private_dir() / "service.log"
    with log_path.open("ab") as log:
        proc = subprocess.Popen(
            [sys.executable, str(BASE / "server.py")], cwd=BASE,
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )
    for _ in range(60):
        root = server_api()
        if root:
            return root
        if proc.poll() is not None:
            break
        time.sleep(0.1)
    raise LocalError(f"{APP_NAME} 未能启动，请查看 {log_path}。")
