"""Local operator dashboard for the AgentBox CLI."""

import json
import os
from pathlib import Path
import pty
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
import uuid


ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "dashboard"
RUNS = ROOT / ".agentbox" / "runs"
MAX_DOCUMENT = 2 * 1024 * 1024
MAX_TERMINAL = 64 * 1024
RUN_PATH = re.compile(r"/api/runs/([a-f0-9]{32})(?:/(input|stop|task|policy|trace))?")
SOURCE_NAME = re.compile(r"[A-Za-z0-9_-]+\.(?:json|ya?ml)")
RUN_FILES = {"task": "task.json", "policy": "policy.yaml", "trace": "trace.json"}
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
}


def read_document(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Choose a regular file.")
        data = stream.read(MAX_DOCUMENT + 1)
    if len(data) > MAX_DOCUMENT:
        raise ValueError("This file is too large to open in the dashboard.")
    return data.decode("utf-8")


def source_file(name):
    if not SOURCE_NAME.fullmatch(name):
        raise ValueError("Choose a JSON or YAML file from the project folder.")
    return ROOT / name


def docker_containers():
    try:
        output = subprocess.check_output(
            ["docker", "ps", "--filter", "label=io.agentbox.managed=true", "--format", "{{json .}}"],
            stderr=subprocess.PIPE, text=True, encoding="utf-8", timeout=4,
        )
        return [json.loads(line) for line in output.splitlines()], None
    except subprocess.CalledProcessError as error:
        return [], error.stderr.strip() or "Docker could not list containers."
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        return [], str(error)


class TerminalRun:
    def __init__(self, directory):
        self.output = bytearray()
        self.received = 0
        self.replied = None
        self.lock = threading.Lock()
        self.finished = False
        self.master, terminal = pty.openpty()
        try:
            self.process = subprocess.Popen(
                [sys.executable, str(ROOT / "agentbox_runtime.py"), "run",
                 "--task", str(directory / "task.json"),
                 "--policy", str(directory / "policy.yaml"),
                 "--out", str(directory / "trace.json")],
                stdin=terminal, stdout=terminal, stderr=terminal, start_new_session=True,
            )
        except BaseException:
            os.close(self.master)
            raise
        finally:
            os.close(terminal)
        threading.Thread(target=self.collect, daemon=True).start()

    def collect(self):
        try:
            while chunk := os.read(self.master, 8192):
                with self.lock:
                    self.received += len(chunk)
                    self.output.extend(chunk)
                    del self.output[:-MAX_TERMINAL]
        except OSError:
            # Closing the other end of a PTY may be reported as EIO.
            pass
        finally:
            self.process.wait()
            with self.lock:
                self.finished = True
                os.close(self.master)

    def current_approval(self):
        ending = self.output.rstrip()
        if self.finished or not ending.endswith(b"[y/N]"):
            return None
        offset = self.received - (len(self.output) - len(ending))
        return offset if offset != self.replied else None

    def reply(self, value, approval):
        if value not in ("y", "n"):
            raise ValueError("Use y to approve or n to decline.")
        with self.lock:
            if self.finished or self.process.poll() is not None:
                raise ValueError("This run has already ended.")
            if type(approval) is not int or approval != self.current_approval():
                raise ValueError("That approval prompt is no longer active.")
            os.write(self.master, (value + "\n").encode("ascii"))
            self.replied = approval

    def stop(self):
        self.process.send_signal(signal.SIGINT)

    def snapshot(self):
        with self.lock:
            output = self.output.decode("utf-8", errors="replace")
            return {
                "output": output,
                "active": not self.finished,
                "approval": self.current_approval(),
                "exit_code": self.process.poll(),
            }


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, port):
        super().__init__(("127.0.0.1", port), DashboardHandler)
        self.address = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.address}"
        self.sessions = {}
        self.lock = threading.Lock()

    def start_run(self, request):
        if not isinstance(request, dict) or request.keys() != {"task", "policy"}:
            raise ValueError("Provide one task and one policy.")
        if any(not isinstance(value, str) or not value.strip() for value in request.values()):
            raise ValueError("Both the task and policy need content.")
        directory = RUNS / uuid.uuid4().hex
        directory.mkdir(mode=0o700, parents=True)
        for field in ("task", "policy"):
            (directory / RUN_FILES[field]).write_text(request[field], encoding="utf-8")
        with self.lock:
            self.sessions[directory.name] = TerminalRun(directory)
        return directory.name

    def recent_runs(self):
        if not RUNS.is_dir():
            return []
        with self.lock:
            sessions = dict(self.sessions)
        directories = [
            path for path in RUNS.iterdir()
            if re.fullmatch("[a-f0-9]{32}", path.name) and not path.is_symlink() and path.is_dir()
        ]
        recent = sorted(directories, key=lambda path: path.stat().st_mtime, reverse=True)[:20]
        return [{
            "id": path.name,
            "created": path.stat().st_mtime,
            "active": path.name in sessions and not sessions[path.name].finished,
            "has_trace": (path / "trace.json").is_file(),
        } for path in recent]

    def stop_runs(self):
        deadline = time.monotonic() + 10
        for session in self.sessions.values():
            session.stop()
        for session in self.sessions.values():
            try:
                session.process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                continue


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_data(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, value):
        self.send_data(status, json.dumps(value).encode("utf-8"), "application/json")

    def do_GET(self):
        if self.headers.get("Host") != self.server.address:
            self.send_json(403, {"error": "Use the loopback address printed by AgentBox."})
            return
        target = urlsplit(self.path)
        match = RUN_PATH.fullmatch(target.path)
        try:
            if target.path in ASSETS:
                name, content_type = ASSETS[target.path]
                self.send_data(200, (STATIC / name).read_bytes(), content_type)
            elif target.path == "/api/state":
                containers, error = docker_containers()
                files = [path.name for path in ROOT.iterdir()
                         if SOURCE_NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink()]
                self.send_json(200, {"containers": containers, "docker_error": error,
                                     "files": sorted(files), "runs": self.server.recent_runs()})
            elif target.path == "/api/file":
                name = parse_qs(target.query).get("name", [""])[0]
                self.send_json(200, {"text": read_document(source_file(name))})
            elif match and match[2] in RUN_FILES:
                self.send_json(200, {"text": read_document(RUNS / match[1] / RUN_FILES[match[2]])})
            elif match and match[2] is None:
                session = self.server.sessions.get(match[1])
                self.send_json(200, session.snapshot() if session else {
                    "active": False, "approval": False, "output": "Terminal session ended.",
                })
            else:
                self.send_json(404, {"error": "Not found."})
        except FileNotFoundError:
            self.send_json(404, {"error": "File not found."})
        except (OSError, ValueError) as error:
            self.send_json(400, {"error": str(error)})

    def do_POST(self):
        if (self.headers.get("Host") != self.server.address
                or self.headers.get("Origin") != self.server.origin
                or self.headers.get_content_type() != "application/json"):
            self.send_json(403, {"error": "This action must come from the local dashboard."})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 2 * MAX_DOCUMENT:
                raise ValueError("The request is empty or exceeds the dashboard size limit.")
            request = json.loads(self.rfile.read(size))
            match = RUN_PATH.fullmatch(self.path)
            if self.path == "/api/runs":
                self.send_json(201, {"id": self.server.start_run(request)})
            elif match and match[2] in ("input", "stop"):
                session = self.server.sessions.get(match[1])
                if session is None:
                    self.send_json(404, {"error": "This run is not controlled by the dashboard."})
                    return
                if match[2] == "input":
                    if not isinstance(request, dict):
                        raise ValueError("Provide an approval response.")
                    session.reply(request.get("reply"), request.get("approval"))
                else:
                    session.stop()
                self.send_json(200, {})
            else:
                self.send_json(404, {"error": "Not found."})
        except (OSError, ValueError, RecursionError) as error:
            self.send_json(400, {"error": str(error)})


def serve(port):
    desktop = Path("/Applications/Docker.app/Contents/Resources/bin")
    if shutil.which("docker") is None and (desktop / "docker").is_file():
        os.environ["PATH"] = str(desktop) + os.pathsep + os.environ.get("PATH", "")
    with DashboardServer(port) as server:
        print(f"AgentBox dashboard · {server.origin}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.stop_runs()
    return 0
