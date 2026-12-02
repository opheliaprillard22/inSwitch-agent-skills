"""HTTP server.

Exposes the agent over a small JSON-over-HTTP API:

  POST /intent           Run one user request through the captain.
  GET  /skills           Return the workspace skill overview string.
  GET  /agents           Return the agent roster.
  GET  /logs/stream      Server-Sent Events feed of agent.log lines.
  GET  /traces/...       Trace inspection (delegated to trace_api).
  GET  /metrics/...      Aggregated metrics (delegated to trace_api).
  GET  /metrics/runs.xlsx Excel log of runs (time, emissions, tokens, cost).

The handler class is produced by ``make_handler_class``: a factory that
captures the AgentManager, AgentTurnRunner, and LogStreamHub in a closure
so handler instances created by ``ThreadingHTTPServer`` can reach them
without relying on class-level globals. This replaces the original
``AgentHTTPRequestHandler.manager = manager`` pattern from app.py.
"""

from __future__ import annotations

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Empty
from typing import Any, Dict, Type, TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

from tracing import start_trace
from trace_api import handle_trace_request

from core.agent import list_agents
from core import emissions
from core.fs import list_folder_overview
from core.logging_hub import request_context
from core.tools import supervision

if TYPE_CHECKING:
    from core.agent import AgentManager
    from core.logging_hub import LogStreamHub
    from core.runner import AgentTurnRunner


# ---------------------------------------------------------------------------
# Handler factory
# ---------------------------------------------------------------------------

def make_handler_class(
    manager: "AgentManager",
    runner: "AgentTurnRunner",
    hub: "LogStreamHub",
) -> Type[BaseHTTPRequestHandler]:
    """Build a handler class with its dependencies captured by closure.

    ``ThreadingHTTPServer`` instantiates a fresh handler per request, so
    we cannot pass instance state — but we can hand it a class whose
    methods reach the manager/runner/hub through enclosing scope.
    """

    class AgentHTTPRequestHandler(BaseHTTPRequestHandler):
        """HTTP handler for the agent.

        All persistent state (manager, runner, hub) is captured by the
        enclosing closure; this class itself is pure logic.
        """

        # --- response helpers --------------------------------------

        def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        # --- HTTP verbs --------------------------------------------

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_POST(self) -> None:
            if self.path == "/skills/restore":
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                except json.JSONDecodeError:
                    self._send_json(400, {"error": "Invalid JSON body."})
                    return

                folder = data.get("folder")
                backup = data.get("backup")
                if not isinstance(folder, str) or not isinstance(backup, str):
                    self._send_json(
                        400,
                        {"error": "Missing 'folder' or 'backup' string."},
                    )
                    return

                result = supervision.restore_revision(
                    folder, backup, manager.agents
                )
                self._send_json(400 if "error" in result else 200, result)
                return

            if self.path != "/intent":
                self._send_json(404, {"error": "Not found."})
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b""
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except json.JSONDecodeError:
                self._send_json(400, {"error": "Invalid JSON body."})
                return
            user_input = data.get("input")
            if not isinstance(user_input, str) or not user_input.strip():
                self._send_json(400, {"error": "Missing 'input' string."})
                return

            # Optional client-chosen id; every log event emitted while
            # serving this request carries it, so the client can show
            # live progress from /logs/stream.
            request_id = data.get("request_id")
            if not isinstance(request_id, str) or not request_id.strip():
                request_id = None
            else:
                request_id = request_id.strip()[:100]

            started = time.perf_counter()
            with request_context(request_id), start_trace(
                "agent.request",
                {"intent.text": user_input.strip()[:200]},
            ) as handle:
                with emissions.measure_emissions() as measurement:
                    response_text = runner.process_user_input(
                        manager, user_input.strip()
                    )
                handle.set("response.length", len(response_text))
                emissions.annotate_span(handle, measurement)
                revisions = supervision.pop_revisions(handle.trace_id)
            emissions.record_run(
                trace_id=handle.trace_id,
                source="api",
                request=user_input.strip(),
                response=response_text,
                status=handle.status,
                duration_s=time.perf_counter() - started,
                measurement=measurement,
            )

            self._send_json(
                200,
                {
                    "response": response_text,
                    "trace_id": handle.trace_id,
                    "skill_revisions": revisions,
                    "emissions_kg": measurement.get("emissions_kg"),
                    "energy_kwh": measurement.get("energy_kwh"),
                },
            )

        def do_GET(self) -> None:
            parsed_url = urlparse(self.path)
            if parsed_url.path == "/skills":
                self._send_json(200, {"skills": list_folder_overview(".")})
                return
            if parsed_url.path == "/skills/revision":
                params = parse_qs(parsed_url.query)
                result = supervision.read_revision(
                    params.get("folder", [""])[0],
                    params.get("backup", [""])[0],
                )
                self._send_json(400 if "error" in result else 200, result)
                return
            if self.path == "/agents":
                self._send_json(200, list_agents(manager.agents))
                return
            if self.path == "/logs/stream":
                self._handle_log_stream()
                return
            if parsed_url.path == "/metrics/runs.xlsx":
                self._send_runs_workbook()
                return

            # /traces, /traces/{id}, /metrics/summary, /metrics/timeseries
            if handle_trace_request(
                self.path,
                lambda code, body: self._send_json(code, body),
            ):
                return

            self._send_json(404, {"error": "Not found."})

        def _send_runs_workbook(self) -> None:
            path = emissions.RUNS_XLSX_PATH
            if not os.path.exists(path):
                self._send_json(404, {"error": "No runs recorded yet."})
                return
            with open(path, "rb") as handle:
                body = handle.read()
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
            self.send_header(
                "Content-Disposition", 'attachment; filename="agent_runs.xlsx"'
            )
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        # --- SSE ---------------------------------------------------

        def _handle_log_stream(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            queue = hub.subscribe()
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    try:
                        message = queue.get(timeout=15)
                        safe_message = message.replace("\n", "\\n")
                        payload = f"data: {safe_message}\n\n".encode("utf-8")
                        self.wfile.write(payload)
                        self.wfile.flush()
                    except Empty:
                        self.wfile.write(b": keep-alive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                hub.unsubscribe(queue)

        # --- silence default access logging ------------------------

        def log_message(self, format: str, *args: Any) -> None:
            return

    return AgentHTTPRequestHandler


# ---------------------------------------------------------------------------
# Server bootstrap
# ---------------------------------------------------------------------------

def serve(
    host: str,
    port: int,
    manager: "AgentManager",
    runner: "AgentTurnRunner",
    hub: "LogStreamHub",
) -> None:
    """Run the threaded HTTP server until interrupted.

    Catches ``KeyboardInterrupt`` for a clean shutdown message in the CLI
    case where the operator hits Ctrl-C in the container's foreground.
    """
    handler_cls = make_handler_class(manager, runner, hub)
    server = ThreadingHTTPServer((host, port), handler_cls)
    print(f"Agent HTTP server on http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")