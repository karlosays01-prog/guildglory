"""Web control panel for starting, stopping, controlling, and monitoring _patch.py."""

import codecs
from collections import deque
from datetime import datetime, timezone
import hmac
import os
import re
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from flask import Flask, jsonify, redirect, render_template, request, session, url_for

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TARGET_SCRIPT = os.path.join(BASE_DIR, "_patch.py")
ACCOUNTS_PATH = os.path.join(BASE_DIR, "accounts.json")

MAX_LOG_LINES = 2000
STOP_TIMEOUT_SECONDS = 3.0

# Keep SGR color sequences (\x1b[...m) so the frontend can style them safely.
_ANSI_NON_SGR_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-ln-z]|\x1b\][^\x07]*\x07")


def _ensure_accounts_file() -> bool:
    """Create accounts.json from ACCOUNTS_JSON env var if missing on disk."""
    if os.path.isfile(ACCOUNTS_PATH):
        return True
    raw = os.environ.get("ACCOUNTS_JSON", "").strip()
    if not raw:
        return False
    with open(ACCOUNTS_PATH, "w", encoding="utf-8") as fh:
        fh.write(raw)
    return True


def _clean_line(raw_line: str) -> str:
    """Normalize carriage returns and strip terminal cursor-control escapes."""
    line = raw_line.rstrip("\r\n")
    if "\r" in line:
        line = line.rsplit("\r", 1)[-1]
    return _ANSI_NON_SGR_RE.sub("", line)


class ProcessManager:
    """Thread-safe controller for running _patch.py and streaming its logs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._started_at: float | None = None
        self._last_exit_code: int | None = None
        self._logs: deque[dict[str, Any]] = deque(maxlen=MAX_LOG_LINES)
        self._pending_line = ""
        self._next_log_id = 1

    def _append_log(self, text: str, level: str = "stdout") -> None:
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        with self._lock:
            self._logs.append(
                {
                    "id": self._next_log_id,
                    "ts": ts,
                    "level": level,
                    "text": text,
                }
            )
            self._next_log_id += 1

    def _sync_proc_state_locked(self) -> None:
        if self._proc is None:
            return
        rc = self._proc.poll()
        if rc is not None:
            self._last_exit_code = rc
            self._proc = None
            self._started_at = None

    def _reader_loop(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        fd = proc.stdout.fileno()
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        buf = ""

        try:
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                buf += decoder.decode(chunk, final=False)
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    cleaned = _clean_line(line)
                    self._append_log(cleaned, level="stdout")
                with self._lock:
                    self._pending_line = _clean_line(buf)

            buf += decoder.decode(b"", final=True)
            if buf:
                cleaned = _clean_line(buf)
                if cleaned:
                    self._append_log(cleaned, level="stdout")
        except Exception as exc:
            self._append_log(f"[UI] Log reader error: {exc}", level="system")
        finally:
            with self._lock:
                self._pending_line = ""
            try:
                proc.stdout.close()
            except Exception:
                pass
            rc = proc.wait()
            with self._lock:
                if self._proc is proc:
                    self._last_exit_code = rc
                    self._proc = None
                    self._started_at = None
            self._append_log(f"[UI] Process exited with code {rc}.", level="system")

    def start(self) -> tuple[bool, str]:
        """Start _patch.py if it is not already running."""
        if not os.path.isfile(TARGET_SCRIPT):
            return False, "_patch.py not found in project directory."

        _ensure_accounts_file()

        with self._lock:
            self._sync_proc_state_locked()
            if self._proc is not None:
                return False, f"Already running (PID {self._proc.pid})."

            child_env = os.environ.copy()
            child_env["PYTHONUNBUFFERED"] = "1"
            child_env["PYTHONIOENCODING"] = "utf-8"
            child_env.setdefault("TERM", "xterm-256color")
            # Avoid colliding with the web UI's own Render $PORT if the child opens a socket.
            if "PORT" in child_env:
                try:
                    child_env["PORT"] = str(int(child_env["PORT"]) + 1)
                except ValueError:
                    child_env.pop("PORT", None)

            popen_kwargs: dict[str, Any] = {
                "cwd": BASE_DIR,
                "env": child_env,
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "bufsize": 0,
            }
            if os.name == "posix":
                popen_kwargs["start_new_session"] = True

            proc = subprocess.Popen([sys.executable, "-u", TARGET_SCRIPT], **popen_kwargs)
            self._proc = proc
            self._started_at = time.time()
            self._last_exit_code = None
            self._pending_line = ""

        self._append_log(f"[UI] Started _patch.py (PID {proc.pid}).", level="system")
        thread = threading.Thread(target=self._reader_loop, args=(proc,), daemon=True)
        thread.start()
        return True, f"Started (PID {proc.pid})."

    def stop(self) -> tuple[bool, str]:
        """Stop the running _patch.py process."""
        with self._lock:
            self._sync_proc_state_locked()
            proc = self._proc
            if proc is None:
                return False, "Process is not running."

        self._append_log(f"[UI] Stopping process (PID {proc.pid})...", level="system")
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
            proc.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
                proc.wait(timeout=2.0)
            except Exception as exc:
                return False, f"Failed to kill process: {exc}"
        except ProcessLookupError:
            pass
        except Exception as exc:
            return False, f"Error stopping process: {exc}"

        return True, "Stopped."

    def send_input(self, text: str) -> tuple[bool, str]:
        """Write a line to the running process's stdin."""
        with self._lock:
            self._sync_proc_state_locked()
            proc = self._proc
            if proc is None or proc.stdin is None:
                return False, "Process is not running."
            try:
                payload = (text + "\n").encode("utf-8")
                proc.stdin.write(payload)
                proc.stdin.flush()
            except Exception as exc:
                return False, f"Failed to send input: {exc}"

        self._append_log(f"» {text}" if text else "» <Enter>", level="input")
        return True, "Sent."

    def clear_logs(self) -> None:
        with self._lock:
            self._logs.clear()

    def get_status(self) -> dict[str, Any]:
        _ensure_accounts_file()
        with self._lock:
            self._sync_proc_state_locked()
            running = self._proc is not None
            pid = self._proc.pid if self._proc is not None else None
            uptime = int(time.time() - self._started_at) if self._started_at else 0
            exit_code = self._last_exit_code
            total_logs = len(self._logs)

        return {
            "running": running,
            "pid": pid,
            "uptime_seconds": uptime,
            "exit_code": exit_code,
            "accounts_present": os.path.isfile(ACCOUNTS_PATH),
            "total_logs": total_logs,
        }

    def get_logs(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            items = [entry for entry in self._logs if entry["id"] >= since]
            next_id = self._next_log_id
            pending_line = self._pending_line
        return {"logs": items, "next_id": next_id, "pending_line": pending_line}


app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or os.urandom(24)
manager = ProcessManager()


def _auth_enabled() -> bool:
    return bool(os.environ.get("UI_PASSWORD", "").strip())


def _is_authenticated() -> bool:
    if not _auth_enabled():
        return True
    return bool(session.get("authed"))


@app.before_request
def _require_auth_if_configured():
    if request.path in ("/health", "/login", "/logout"):
        return None
    if _is_authenticated():
        return None
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    return redirect(url_for("login"))


@app.route("/health")
def health():
    return jsonify({"status": "ok"}), 200


@app.route("/login", methods=["GET", "POST"])
def login():
    if not _auth_enabled():
        return redirect(url_for("index"))
    error = ""
    if request.method == "POST":
        candidate = request.form.get("password", "")
        expected = os.environ.get("UI_PASSWORD", "")
        if hmac.compare_digest(candidate, expected):
            session["authed"] = True
            return redirect(url_for("index"))
        error = "Invalid password."
    return render_template("login.html", error=error)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def index():
    return render_template("index.html", auth_enabled=_auth_enabled())


@app.route("/api/status")
def api_status():
    return jsonify({"ok": True, **manager.get_status()})


@app.route("/api/logs")
def api_logs():
    since_raw = request.args.get("since", "0")
    try:
        since = max(0, int(since_raw))
    except ValueError:
        since = 0
    return jsonify({"ok": True, **manager.get_logs(since=since)})


@app.route("/api/start", methods=["POST"])
def api_start():
    ok, msg = manager.start()
    status_code = 200 if ok else 409
    return jsonify({"ok": ok, "message": msg, **manager.get_status()}), status_code


@app.route("/api/stop", methods=["POST"])
def api_stop():
    ok, msg = manager.stop()
    status_code = 200 if ok else 409
    return jsonify({"ok": ok, "message": msg, **manager.get_status()}), status_code


@app.route("/api/input", methods=["POST"])
def api_input():
    data = request.get_json(silent=True) or {}
    text = str(data.get("text", ""))
    ok, msg = manager.send_input(text)
    status_code = 200 if ok else 409
    return jsonify({"ok": ok, "message": msg}), status_code


@app.route("/api/logs/clear", methods=["POST"])
def api_clear_logs():
    manager.clear_logs()
    return jsonify({"ok": True})


if __name__ == "__main__":
    _ensure_accounts_file()
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)
