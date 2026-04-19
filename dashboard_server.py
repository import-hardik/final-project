import atexit
import html as html_lib
import json
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Optional
from urllib.parse import quote_plus

from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

try:
    from command_runner import InteractiveCommandRunner
except Exception:
    InteractiveCommandRunner = None

WORKSPACE_ROOT = Path(__file__).resolve().parent
STATE_FILE = WORKSPACE_ROOT / "dashboard_state.json"
DEFAULT_STATE = {"jobs": [], "chat": [], "updatedAt": 0}


def build_command_from_key(key: str, query: str = "") -> dict:
    key_norm = (key or "").strip().lower()
    query_norm = (query or "").strip()

    if key_norm == "weather":
        weather_mode = query_norm.lower()
        if re.match(r"^(api|json|raw)\b", weather_mode):
            return {
                "key": "weather",
                "title": "Weather API (JSON)",
                "command": 'curl -s "https://wttr.in/?format=j1"',
                "intervalSec": 0,
                "autoStart": False,
                "description": "Fetch raw weather API response as JSON.",
            }

        safe_query = re.sub(r"\s+", " ", query_norm).strip()
        if safe_query:
            location = quote_plus(safe_query)
            command = f'curl -s "https://wttr.in/{location}?format=3"'
            title = f"Weather: {safe_query}"
        else:
            command = 'curl -s "https://wttr.in/?format=3"'
            title = "Weather"
        return {
            "key": "weather",
            "title": title,
            "command": command,
            "intervalSec": 5,
            "autoStart": True,
            "description": "Fetch current weather summary every 5 seconds.",
        }

    if key_norm == "time":
        return {
            "key": "time",
            "title": "Current Time",
            "command": 'python -c "import datetime; print(datetime.datetime.now().isoformat())"',
            "intervalSec": 5,
            "autoStart": True,
            "description": "Fetch current timestamp every 5 seconds.",
        }

    if key_norm == "disk":
        return {
            "key": "disk",
            "title": "Disk Usage",
            "command": 'python -c "import shutil; t=shutil.disk_usage(\'.\'); print(f\'total={t.total} used={t.used} free={t.free}\')"',
            "intervalSec": 5,
            "autoStart": True,
            "description": "Fetch disk usage values every 5 seconds.",
        }

    if key_norm in ("network", "ip"):
        return {
            "key": "network",
            "title": "Public IP",
            "command": 'curl -s "https://api.ipify.org"',
            "intervalSec": 5,
            "autoStart": True,
            "description": "Fetch public IP every 5 seconds.",
        }

    raise ValueError(
        "Unknown key. Supported keys: weather, time, disk, network"
    )


class LLMProcessor:
    def __init__(self):
        self.model = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash").strip()
        self.base_url = os.environ.get(
            "GEMINI_BASE_URL",
            "https://generativelanguage.googleapis.com/v1beta/openai/"
        ).strip()
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()

        self.client = None
        if api_key:
            try:
                self.client = OpenAI(api_key=api_key, base_url=self.base_url)
            except Exception:
                self.client = None

    def summarise(self, raw_text: str, job_title: str = "", key_name: str = "") -> str:
        text = (raw_text or "").strip()
        if not text:
            return "No output to summarise yet."

        if not self.client:
            return self._fallback_summary(text, job_title)

        prompt = (
            "You are formatting command output for a live dashboard card. "
            "Return a concise human-readable summary in 2 to 4 short lines. "
            "Include critical values, status, and one action hint if needed."
        )
        user_payload = (
            f"Job title: {job_title or 'Job'}\n"
            f"Information key: {key_name or 'none'}\n"
            f"Raw output:\n{text[:4000]}"
        )

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": user_payload},
                ],
            )
            content = response.choices[0].message.content if response.choices else ""
            summary = (content or "").strip()
            if summary:
                return summary
        except Exception:
            pass

        return self._fallback_summary(text, job_title)

    def render(self, raw_text: str, job_title: str = "", key_name: str = "") -> dict:
        text = (raw_text or "").strip()
        if not text:
            return {
                "summary": "No output to summarise yet.",
                "html": "<div><p>No output to summarise yet.</p></div>",
            }

        if not self.client:
            return self._fallback_render(text, job_title)

        prompt = (
            "You convert CLI output to dashboard-ready HTML. "
            "Return strict JSON with exactly two keys: summary and html. "
            "summary must be plain text (1-3 short lines). "
            "html must be a small HTML fragment (no markdown fences, no script tags)."
        )
        user_payload = (
            f"Job title: {job_title or 'Job'}\n"
            f"Information key: {key_name or 'none'}\n"
            f"Raw output:\n{text[:6000]}"
        )

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": user_payload},
                ],
            )
            content = response.choices[0].message.content if response.choices else ""
            payload = self._extract_json_payload(content or "")
            if payload:
                summary = str(payload.get("summary", "")).strip() or self._fallback_summary(text, job_title)
                html_fragment = str(payload.get("html", "")).strip()
                html_fragment = self._sanitize_html_fragment(html_fragment)
                if not html_fragment:
                    html_fragment = self._fallback_render(text, job_title)["html"]
                return {"summary": summary, "html": html_fragment}
        except Exception:
            pass

        return self._fallback_render(text, job_title)

    def _fallback_summary(self, text: str, job_title: str = "") -> str:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if not lines:
            return "Command ran successfully but produced no visible output."
        preview = " | ".join(lines[-3:])
        if len(preview) > 320:
            preview = preview[:317] + "..."
        label = job_title or "Job"
        return f"{label}: {preview}"

    def _fallback_render(self, text: str, job_title: str = "") -> dict:
        summary = self._fallback_summary(text, job_title)
        safe_title = html_lib.escape(job_title or "Job Output")
        safe_text = html_lib.escape(text[:4000]).replace("\n", "<br/>")
        html_fragment = (
            f"<section style='font-family:Segoe UI, sans-serif;padding:10px;'>"
            f"<h3 style='margin:0 0 8px 0'>{safe_title}</h3>"
            f"<div style='font-size:14px;line-height:1.4'>{safe_text}</div>"
            f"</section>"
        )
        return {"summary": summary, "html": html_fragment}

    def _extract_json_payload(self, content: str) -> dict:
        stripped = content.strip()
        if stripped.startswith("```"):
            stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.IGNORECASE)
            stripped = re.sub(r"\s*```$", "", stripped)

        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            pass

        match = re.search(r"\{[\s\S]*\}", stripped)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        return {}

    def _sanitize_html_fragment(self, html_fragment: str) -> str:
        fragment = (html_fragment or "").strip()
        if not fragment:
            return ""

        fragment = re.sub(r"^```(?:html)?\s*", "", fragment, flags=re.IGNORECASE)
        fragment = re.sub(r"\s*```$", "", fragment)
        fragment = re.sub(r"(?is)<script.*?>.*?</script>", "", fragment)
        fragment = re.sub(r"\son\w+\s*=\s*\"[^\"]*\"", "", fragment, flags=re.IGNORECASE)
        fragment = re.sub(r"\son\w+\s*=\s*'[^']*'", "", fragment, flags=re.IGNORECASE)
        fragment = re.sub(r"(?i)javascript:", "", fragment)

        return fragment.strip()


class DashboardStateStore:
    def __init__(self, state_path: Path):
        self.state_path = state_path
        self._lock = threading.Lock()
        if not self.state_path.exists():
            self.save(DEFAULT_STATE)

    def _normalise(self, raw: dict) -> dict:
        jobs = raw.get("jobs") if isinstance(raw.get("jobs"), list) else []
        chat = raw.get("chat") if isinstance(raw.get("chat"), list) else []
        updated_at = raw.get("updatedAt")
        if not isinstance(updated_at, (int, float)):
            updated_at = 0
        return {"jobs": jobs, "chat": chat, "updatedAt": int(updated_at)}

    def load(self) -> dict:
        with self._lock:
            if not self.state_path.exists():
                return dict(DEFAULT_STATE)
            try:
                with open(self.state_path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                if not isinstance(data, dict):
                    return dict(DEFAULT_STATE)
                return self._normalise(data)
            except (OSError, json.JSONDecodeError):
                return dict(DEFAULT_STATE)

    def save(self, state: dict) -> dict:
        payload = self._normalise(state)
        tmp_path = self.state_path.with_suffix(".tmp")
        with self._lock:
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
            os.replace(tmp_path, self.state_path)
        return payload


class RealJobRunner:
    """
    Runs shell commands and streams output in real time.

    Preferred mode is the existing InteractiveCommandRunner for persistent shell
    sessions on Unix-like systems. If that is unavailable, falls back to a
    subprocess-based runner that still streams output line-by-line.
    """

    def __init__(self, workspace_root: Path):
        self.workspace_root = workspace_root
        self._runner = None
        self._runner_ready = False
        self._runner_disabled = False
        self._runner_lock = threading.Lock()

    def _ensure_interactive_runner(self) -> bool:
        if self._runner_disabled:
            return False
        if InteractiveCommandRunner is None:
            self._runner_disabled = True
            return False
        # pexpect is not reliable on native Windows pty sessions.
        if os.name == "nt":
            self._runner_disabled = True
            return False
        if self._runner_ready and self._runner is not None:
            return True

        try:
            shell = os.environ.get("SHELL", "/bin/bash")
            self._runner = InteractiveCommandRunner()
            self._runner.create_session(shell=shell)
            self._runner_ready = True
            return True
        except Exception:
            self._runner = None
            self._runner_ready = False
            self._runner_disabled = True
            return False

    def _run_with_interactive(
        self,
        command: str,
        on_chunk: Callable[[str], None],
        timeout: float,
    ) -> dict:
        assert self._runner is not None
        # Keep jobs in workspace by changing directory inside persistent shell.
        command_block = f"cd {json.dumps(str(self.workspace_root))} && {command}"
        return self._runner.run_stream(command_block, on_chunk=on_chunk, timeout=timeout)

    def _run_with_subprocess(
        self,
        command: str,
        on_chunk: Callable[[str], None],
        timeout: float,
    ) -> dict:
        output_lines = []
        timed_out = False

        process = subprocess.Popen(
            command,
            cwd=str(self.workspace_root),
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            universal_newlines=True,
        )

        def kill_if_needed() -> None:
            nonlocal timed_out
            timed_out = True
            if process.poll() is None:
                try:
                    process.kill()
                except OSError:
                    pass

        timer = None
        if timeout and timeout > 0:
            timer = threading.Timer(timeout, kill_if_needed)
            timer.daemon = True
            timer.start()

        try:
            if process.stdout is not None:
                for line in process.stdout:
                    clean = line.replace("\r", "")
                    output_lines.append(clean)
                    on_chunk(clean)
            process.wait()
        finally:
            if timer is not None:
                timer.cancel()

        exit_code = process.returncode if process.returncode is not None else -1
        if timed_out:
            exit_code = -1

        return {
            "stdout": "".join(output_lines).strip(),
            "stderr": "",
            "exit_code": exit_code,
        }

    def run_stream(
        self,
        command: str,
        on_chunk: Callable[[str], None],
        timeout: float = 120,
    ) -> dict:
        if self._ensure_interactive_runner():
            with self._runner_lock:
                return self._run_with_interactive(command, on_chunk, timeout)

        return self._run_with_subprocess(command, on_chunk, timeout)

    def close(self) -> None:
        if self._runner_ready and self._runner is not None:
            try:
                self._runner.delete_session()
            except Exception:
                pass
            finally:
                self._runner = None
                self._runner_ready = False


@dataclass
class JobExecution:
    execution_id: str
    job_id: str
    title: str
    command: str
    created_at: float = field(default_factory=time.time)
    event_queue: queue.Queue = field(default_factory=queue.Queue)
    done: threading.Event = field(default_factory=threading.Event)


class JobExecutionManager:
    def __init__(self, runner: RealJobRunner):
        self.runner = runner
        self._items: Dict[str, JobExecution] = {}
        self._lock = threading.Lock()

    def _emit(self, job: JobExecution, event_type: str, data: dict) -> None:
        job.event_queue.put({"type": event_type, "data": data, "ts": int(time.time() * 1000)})

    def start(self, job_id: str, title: str, command: str, timeout: float) -> JobExecution:
        execution_id = uuid.uuid4().hex
        execution = JobExecution(
            execution_id=execution_id,
            job_id=job_id,
            title=title,
            command=command,
        )

        with self._lock:
            self._items[execution.execution_id] = execution

        thread = threading.Thread(
            target=self._run_execution,
            args=(execution, timeout),
            daemon=True,
        )
        thread.start()
        return execution

    def _run_execution(self, execution: JobExecution, timeout: float) -> None:
        start_monotonic = time.monotonic()
        self._emit(
            execution,
            "start",
            {
                "jobId": execution.job_id,
                "title": execution.title,
                "command": execution.command,
            },
        )

        try:
            def on_chunk(chunk: str) -> None:
                if chunk:
                    self._emit(execution, "output", {"chunk": chunk})

            result = self.runner.run_stream(execution.command, on_chunk=on_chunk, timeout=timeout)
            duration_ms = int((time.monotonic() - start_monotonic) * 1000)
            status = "complete" if result.get("exit_code", 1) == 0 else "failed"
            self._emit(
                execution,
                "end",
                {
                    "status": status,
                    "exitCode": result.get("exit_code", -1),
                    "durationMs": duration_ms,
                },
            )
        except Exception as exc:
            self._emit(execution, "error", {"message": str(exc)})
        finally:
            execution.done.set()

    def get(self, execution_id: str) -> Optional[JobExecution]:
        with self._lock:
            return self._items.get(execution_id)

    def stream(self, execution_id: str):
        execution = self.get(execution_id)
        if execution is None:
            yield f"data: {json.dumps({'type': 'error', 'data': {'message': 'Unknown execution id'}})}\n\n"
            return

        while True:
            try:
                event = execution.event_queue.get(timeout=0.5)
                yield f"data: {json.dumps(event)}\n\n"
            except queue.Empty:
                if execution.done.is_set():
                    break
                # Keep connection alive.
                yield ": ping\n\n"

        with self._lock:
            self._items.pop(execution_id, None)


state_store = DashboardStateStore(STATE_FILE)
runner = RealJobRunner(WORKSPACE_ROOT)
job_manager = JobExecutionManager(runner)
llm_processor = LLMProcessor()

app = Flask(__name__)


@app.get("/api/health")
def health() -> Response:
    return jsonify({"status": "ok"})


@app.get("/api/state")
def get_state() -> Response:
    return jsonify(state_store.load())


@app.post("/api/state")
def save_state():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid JSON payload"}), 400

    persisted = state_store.save(payload)
    return jsonify({"status": "saved", "state": persisted})


@app.post("/api/command/by-key")
def command_by_key():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid JSON payload"}), 400

    key = str(payload.get("key", "")).strip()
    query = str(payload.get("query", "")).strip()

    if not key:
        return jsonify({"error": "Missing key"}), 400

    try:
        generated = build_command_from_key(key, query)
        return jsonify(generated)
    except ValueError as exc:
        return jsonify({
            "error": str(exc),
            "supportedKeys": ["weather", "time", "disk", "network"],
        }), 400


@app.post("/api/llm/process")
def llm_process():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid JSON payload"}), 400

    raw_text = str(payload.get("text", ""))
    job_title = str(payload.get("jobTitle", "")).strip()
    key_name = str(payload.get("key", "")).strip()

    if not raw_text.strip():
        return jsonify({
            "summary": "No output to summarise yet.",
            "html": "<div><p>No output to summarise yet.</p></div>",
        })

    result = llm_processor.render(raw_text, job_title=job_title, key_name=key_name)
    return jsonify(result)


@app.post("/api/jobs/start")
def start_job():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid JSON payload"}), 400

    command = str(payload.get("command", "")).strip()
    if not command:
        return jsonify({"error": "Command cannot be empty"}), 400

    job_id = str(payload.get("jobId", "")).strip() or uuid.uuid4().hex
    title = str(payload.get("title", "Job")).strip() or "Job"
    timeout_value = payload.get("timeout", 120)

    try:
        timeout = float(timeout_value)
    except (TypeError, ValueError):
        timeout = 120

    execution = job_manager.start(job_id=job_id, title=title, command=command, timeout=timeout)
    return jsonify({"executionId": execution.execution_id, "jobId": execution.job_id})


@app.get("/api/jobs/stream/<execution_id>")
def stream_job(execution_id: str) -> Response:
    response = Response(stream_with_context(job_manager.stream(execution_id)), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Connection"] = "keep-alive"
    response.headers["X-Accel-Buffering"] = "no"
    return response


@app.get("/")
def dashboard_home() -> Response:
    return send_from_directory(str(WORKSPACE_ROOT), "dashboard.html")


@app.get("/<path:asset_path>")
def dashboard_assets(asset_path: str):
    if asset_path.startswith("api/"):
        return jsonify({"error": "Not found"}), 404

    target = WORKSPACE_ROOT / asset_path
    if target.exists() and target.is_file():
        return send_from_directory(str(WORKSPACE_ROOT), asset_path)

    # SPA-style fallback to dashboard page.
    return send_from_directory(str(WORKSPACE_ROOT), "dashboard.html")


@atexit.register
def _cleanup_runner() -> None:
    runner.close()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8008, debug=False, threaded=True)
