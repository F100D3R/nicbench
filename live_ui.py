"""Локальный live-дашборд для nicbench: HTTP + SSE."""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


class LiveHub:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.state: dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "progress_pct": 0,
            "run": 0,
            "runs": 0,
            "label": "",
            "nic": "",
            "link": "",
            "context": "",
            "dpc_text": "",
            "host": "",
            "port": 0,
            "send_size": 0,
            "reply_size": 0,
            "median_ms": None,
            "p99_ms": None,
            "jitter_ms": None,
            "loss_pct": None,
            "loss_count": None,
            "late_pct": None,
            "pps_actual": None,
            "pps_target": None,
            "samples": [],
            "compare": [],
            "run_list": [],
            "score": None,
            "score_label": "",
            "score_notes": [],
            "shutdown": False,
            "event": None,
            "event_class": None,
            "ts": time.time(),
        }
        self.subscribers: list[queue.Queue] = []
        self._sample_buf: list[dict[str, float]] = []
        self._last_push = 0.0

    def update(self, **fields: Any) -> None:
        with self.lock:
            event = fields.pop("event", None)
            event_class = fields.pop("event_class", None)
            samples = fields.pop("samples", None)
            if samples:
                self._sample_buf.extend(samples)
            self.state.update(fields)
            if event is not None:
                self.state["event"] = event
                self.state["event_class"] = event_class
            self.state["ts"] = time.time()
            payload = self._snapshot_locked(include_samples=True)
        self._broadcast(payload)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return self._snapshot_locked(include_samples=False)

    def _snapshot_locked(self, include_samples: bool) -> dict[str, Any]:
        data = dict(self.state)
        if include_samples:
            data["samples"] = list(self._sample_buf)
            self._sample_buf.clear()
        else:
            data["samples"] = []
        return data

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=64)
        with self.lock:
            self.subscribers.append(q)
            q.put(self._snapshot_locked(include_samples=False))
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def _broadcast(self, payload: dict[str, Any]) -> None:
        dead: list[queue.Queue] = []
        with self.lock:
            subs = list(self.subscribers)
        for q in subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
        for q in dead:
            self.unsubscribe(q)

    def maybe_push(self, min_interval: float = 0.2) -> None:
        now = time.time()
        if now - self._last_push < min_interval:
            return
        self._last_push = now
        with self.lock:
            payload = self._snapshot_locked(include_samples=True)
        self._broadcast(payload)


def start_ui(hub: LiveHub, html_path: Path, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True):
    try:
        html_bytes = html_path.read_bytes()
    except OSError as exc:
        raise OSError(f"нет дашборда {html_path}: {exc}") from exc

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
                return
            if self.path.startswith("/api/state"):
                body = json.dumps(hub.snapshot(), ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/events"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = hub.subscribe()
                try:
                    while True:
                        try:
                            payload = q.get(timeout=15.0)
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                            continue
                        data = json.dumps(payload, ensure_ascii=False)
                        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return
                finally:
                    hub.unsubscribe(q)
                return
            self.send_response(404)
            self.end_headers()

    server = None
    bound_port = port
    last_error: OSError | None = None
    for candidate in range(port, port + 10):
        try:
            server = ThreadingHTTPServer((host, candidate), Handler)
            bound_port = candidate
            break
        except OSError as exc:
            last_error = exc
    if server is None:
        raise OSError(f"не удалось занять порт дашборда {port}: {last_error}")
    thread = threading.Thread(target=server.serve_forever, name="nicbench-ui", daemon=True)
    thread.start()
    url = f"http://{host}:{bound_port}/"
    browser = open_app_window(url) if open_browser else None
    return server, url, browser


def _browser_candidates() -> list[Path]:
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
    local = os.environ.get("LOCALAPPDATA", "")
    return [
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(local) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
    ]


def open_app_window(url: str) -> subprocess.Popen | None:
    """Отдельное окно браузера, которое потом можно закрыть вместе с клиентом."""
    if sys.platform == "win32":
        for candidate in _browser_candidates():
            if not candidate.is_file():
                continue
            try:
                profile = Path(tempfile.mkdtemp(prefix="nicbench-ui-"))
            except OSError:
                break
            try:
                proc = subprocess.Popen(
                    [
                        str(candidate),
                        f"--app={url}",
                        f"--user-data-dir={profile}",
                        "--no-first-run",
                        "--disable-sync",
                        "--disable-extensions",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                shutil.rmtree(profile, ignore_errors=True)
                continue
            proc.nicbench_profile = profile  # type: ignore[attr-defined]
            return proc
    try:
        webbrowser.open(url)
    except OSError:
        pass
    return None


def close_app_window(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    profile = getattr(proc, "nicbench_profile", None)
    if proc.poll() is None:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
            )
        else:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
    if profile is not None:
        shutil.rmtree(profile, ignore_errors=True)


def finish_ui(server, browser, hub: LiveHub | None = None) -> None:
    if hub is not None:
        try:
            hub.update(shutdown=True, running=False, event="закрываю дашборд", event_class="ok")
        except Exception:
            pass
        time.sleep(0.45)
    if server is not None:
        try:
            server.shutdown()
        except Exception:
            pass
    try:
        close_app_window(browser)
    except Exception:
        pass
