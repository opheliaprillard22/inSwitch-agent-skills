"""Carbon footprint of agent runs.

Two responsibilities:

  - ``measure_emissions`` wraps one user request in a CodeCarbon tracker
    and reports the energy used and CO2-equivalent emitted by *this
    machine* while serving it. The LLM calls run on OpenAI's servers and
    are not included.
  - ``record_run`` stores the result on the request's root trace span
    (so the dashboard can show it next to the cost) and appends one row
    per run to an Excel workbook (``RUNS_XLSX_PATH``) with run time,
    emissions, tokens, cost and the context needed to compare runs.

Both degrade gracefully: if CodeCarbon or openpyxl is missing, or
measuring fails, the request still completes and the gap is logged once.

Configuration (environment):
  AGENT_EMISSIONS          "off" to disable measuring (default on).
  CODECARBON_COUNTRY       ISO-3 country code (e.g. "NOR"). When set, the
                           tracker runs offline with that country's grid
                           carbon intensity instead of geolocating the
                           server's IP address over the internet.
  AGENT_RUNS_XLSX          Path of the Excel log (default /logs/agent_runs.xlsx).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional

from core.config import LOGS_DIR, MODEL

_log = logging.getLogger(__name__)

EMISSIONS_ENABLED: bool = os.getenv("AGENT_EMISSIONS", "on").strip().lower() not in {
    "0",
    "off",
    "false",
    "no",
}
COUNTRY_ISO_CODE: str = os.getenv("CODECARBON_COUNTRY", "").strip().upper()
RUNS_XLSX_PATH: str = os.getenv(
    "AGENT_RUNS_XLSX", os.path.join(LOGS_DIR, "agent_runs.xlsx")
)

# Root span attribute names (read by trace_api and the dashboard).
ATTR_EMISSIONS_KG = "energy.emissions_kg"
ATTR_ENERGY_KWH = "energy.energy_kwh"

_warned: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    if key not in _warned:
        _warned.add(key)
        _log.warning(message)
        print(f"[emissions] {message}")


# ---------------------------------------------------------------------------
# Measuring
# ---------------------------------------------------------------------------

def _new_tracker() -> Any:
    from codecarbon import EmissionsTracker, OfflineEmissionsTracker

    # Otherwise it warns about allow_multiple_runs on every request.
    logging.getLogger("codecarbon").setLevel(logging.ERROR)

    common: Dict[str, Any] = {
        "project_name": "inswitch-agent",
        "measure_power_secs": 1,
        "log_level": "error",
        # Count only this process's share of the CPU/RAM, not everything
        # else running on the machine.
        "tracking_mode": "process",
        # Requests are served in parallel threads: one tracker each.
        "allow_multiple_runs": True,
        # We store the results ourselves; no emissions.csv / API upload.
        "output_methods": [],
    }
    country = COUNTRY_ISO_CODE or _detected_country
    if country:
        return OfflineEmissionsTracker(country_iso_code=country, **common)
    return EmissionsTracker(**common)


# Country found by the first online tracker. CodeCarbon geolocates the
# server's IP over the internet on every tracker it creates (about a second
# per request); once we know the country, later trackers run offline.
_detected_country: Optional[str] = None


@contextmanager
def measure_emissions() -> Iterator[Dict[str, Any]]:
    """Measure the block; fills the yielded dict with CodeCarbon's results
    on exit. The dict stays empty when measuring is off or unavailable."""
    result: Dict[str, Any] = {}
    tracker = None
    if EMISSIONS_ENABLED:
        try:
            tracker = _new_tracker()
            tracker.start()
        except ImportError:
            _warn_once("import", "codecarbon is not installed; emissions are not measured.")
            tracker = None
        except Exception as exc:  # hardware probing can fail in odd containers
            _warn_once("start", f"could not start CodeCarbon: {exc}")
            tracker = None
    try:
        yield result
    finally:
        if tracker is not None:
            try:
                tracker.stop()
                data = tracker.final_emissions_data
                if data is not None:
                    result.update(_emissions_fields(data))
                    _remember_country(data)
            except Exception as exc:
                _warn_once("stop", f"could not read CodeCarbon results: {exc}")


def _remember_country(data: Any) -> None:
    global _detected_country
    code = getattr(data, "country_iso_code", None)
    if not COUNTRY_ISO_CODE and not _detected_country and isinstance(code, str) and code:
        _detected_country = code.upper()


def _emissions_fields(data: Any) -> Dict[str, Any]:
    def get(name: str) -> Any:
        return getattr(data, name, None)

    return {
        "emissions_kg": get("emissions"),
        "energy_kwh": get("energy_consumed"),
        "cpu_energy_kwh": get("cpu_energy"),
        "gpu_energy_kwh": get("gpu_energy"),
        "ram_energy_kwh": get("ram_energy"),
        "cpu_power_w": get("cpu_power"),
        "gpu_power_w": get("gpu_power"),
        "ram_power_w": get("ram_power"),
        "cpu_utilization_percent": get("cpu_utilization_percent"),
        "ram_used_gb": get("ram_used_gb"),
        "country": get("country_name"),
        "region": get("region"),
        "cloud_provider": get("cloud_provider"),
        "cpu_model": get("cpu_model"),
        "cpu_count": get("cpu_count"),
        "gpu_model": get("gpu_model"),
        "ram_total_gb": get("ram_total_size"),
        "tracking_mode": get("tracking_mode"),
        "pue": get("pue"),
        "codecarbon_version": get("codecarbon_version"),
    }


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

# Excel columns, in order: (header, key in the row dict).
RUN_COLUMNS: List[tuple[str, str]] = [
    ("Timestamp (UTC)", "timestamp"),
    ("Trace ID", "trace_id"),
    ("Source", "source"),
    ("Status", "status"),
    ("Request", "request"),
    ("Response length (chars)", "response_chars"),
    ("Run time (s)", "duration_s"),
    ("LLM time (s)", "llm_time_s"),
    ("Tool time (s)", "tool_time_s"),
    ("Model", "model"),
    ("LLM calls", "llm_calls"),
    ("Tool calls", "tool_calls"),
    ("Tools used", "tools_used"),
    ("Agents involved", "agents"),
    ("Input tokens", "input_tokens"),
    ("Output tokens", "output_tokens"),
    ("Cost (USD)", "cost_usd"),
    ("Emissions (g CO2eq)", "emissions_g"),
    ("Energy (Wh)", "energy_wh"),
    ("CPU energy (Wh)", "cpu_energy_wh"),
    ("GPU energy (Wh)", "gpu_energy_wh"),
    ("RAM energy (Wh)", "ram_energy_wh"),
    ("Carbon intensity (g/kWh)", "carbon_intensity"),
    ("CPU power (W)", "cpu_power_w"),
    ("RAM power (W)", "ram_power_w"),
    ("CPU utilization (%)", "cpu_utilization_percent"),
    ("RAM used (GB)", "ram_used_gb"),
    ("Country", "country"),
    ("Region", "region"),
    ("Cloud provider", "cloud_provider"),
    ("CPU model", "cpu_model"),
    ("CPU count", "cpu_count"),
    ("GPU model", "gpu_model"),
    ("RAM total (GB)", "ram_total_gb"),
    ("Tracking mode", "tracking_mode"),
    ("PUE", "pue"),
    ("CodeCarbon version", "codecarbon_version"),
]

_xlsx_lock = threading.Lock()


def _kwh_to_wh(value: Any) -> Optional[float]:
    return None if value is None else float(value) * 1000


def _trace_stats(trace_id: str) -> Dict[str, Any]:
    """Tokens, cost, call counts and time split from the stored spans."""
    from trace_api import get_trace  # local import: avoids an import cycle

    stats: Dict[str, Any] = {
        "llm_calls": 0,
        "tool_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "llm_time_s": 0.0,
        "tool_time_s": 0.0,
    }
    tools: List[str] = []
    agents: List[str] = []
    try:
        trace = get_trace(trace_id) or {"spans": []}
    except Exception:
        return stats
    for span in trace["spans"]:
        attrs = span.get("attributes") or {}
        seconds = (span.get("duration_ms") or 0) / 1000
        agent = attrs.get("agent.name")
        if agent and agent not in agents:
            agents.append(agent)
        if span["name"] == "gen_ai.chat":
            stats["llm_calls"] += 1
            stats["llm_time_s"] += seconds
            stats["input_tokens"] += int(attrs.get("gen_ai.usage.input_tokens") or 0)
            stats["output_tokens"] += int(attrs.get("gen_ai.usage.output_tokens") or 0)
            stats["cost_usd"] += float(attrs.get("gen_ai.usage.cost_usd") or 0)
        elif span["name"] == "tool.call":
            stats["tool_calls"] += 1
            # delegate_task spans contain the sub-agent's whole turn;
            # count only leaf tools so time is not counted twice.
            if attrs.get("tool.name") != "delegate_task":
                stats["tool_time_s"] += seconds
            name = attrs.get("tool.name")
            if name and name not in tools:
                tools.append(name)
    stats["tools_used"] = ", ".join(tools)
    stats["agents"] = ", ".join(agents)
    for key in ("llm_time_s", "tool_time_s"):
        stats[key] = round(stats[key], 3)
    stats["cost_usd"] = round(stats["cost_usd"], 6)
    return stats


def annotate_span(handle: Any, measurement: Dict[str, Any]) -> None:
    """Put the emissions on the request's root span, for the dashboard."""
    if measurement.get("emissions_kg") is not None:
        handle.set(ATTR_EMISSIONS_KG, measurement["emissions_kg"])
    if measurement.get("energy_kwh") is not None:
        handle.set(ATTR_ENERGY_KWH, measurement["energy_kwh"])


def record_run(
    *,
    trace_id: str,
    source: str,
    request: str,
    response: str,
    status: str,
    duration_s: float,
    measurement: Dict[str, Any],
) -> None:
    """Append one row for this run to the Excel log. Call after the trace
    has closed, so its spans are stored. Never raises."""
    try:
        emissions_kg = measurement.get("emissions_kg")
        energy_kwh = measurement.get("energy_kwh")
        row: Dict[str, Any] = {
            **measurement,
            **_trace_stats(trace_id),
            "timestamp": datetime.now(timezone.utc).replace(microsecond=0, tzinfo=None),
            "trace_id": trace_id,
            "source": source,
            "status": status,
            "request": request[:1000],
            "response_chars": len(response or ""),
            "duration_s": round(duration_s, 3),
            "model": MODEL,
            "emissions_g": None if emissions_kg is None else emissions_kg * 1000,
            "energy_wh": _kwh_to_wh(energy_kwh),
            "cpu_energy_wh": _kwh_to_wh(measurement.get("cpu_energy_kwh")),
            "gpu_energy_wh": _kwh_to_wh(measurement.get("gpu_energy_kwh")),
            "ram_energy_wh": _kwh_to_wh(measurement.get("ram_energy_kwh")),
            "carbon_intensity": (
                emissions_kg * 1000 / energy_kwh
                if emissions_kg is not None and energy_kwh
                else None
            ),
        }
        _append_xlsx_row(row)
    except Exception as exc:
        _warn_once("record", f"could not write {RUNS_XLSX_PATH}: {exc}")


def _cell(value: Any) -> Any:
    if value is None or isinstance(value, (int, float, str, datetime)):
        return value
    return json.dumps(value, default=str)


def _append_xlsx_row(row: Dict[str, Any]) -> None:
    try:
        from openpyxl import Workbook, load_workbook
        from openpyxl.styles import Font
    except ImportError:
        _warn_once("openpyxl", "openpyxl is not installed; runs are not written to Excel.")
        return

    with _xlsx_lock:
        os.makedirs(os.path.dirname(RUNS_XLSX_PATH) or ".", exist_ok=True)
        if os.path.exists(RUNS_XLSX_PATH):
            workbook = load_workbook(RUNS_XLSX_PATH)
            sheet = workbook.active
        else:
            workbook = Workbook()
            sheet = workbook.active
            sheet.title = "Runs"
            sheet.append([header for header, _ in RUN_COLUMNS])
            for cell in sheet[1]:
                cell.font = Font(bold=True)
            sheet.freeze_panes = "A2"
            for column, (header, _) in zip(sheet.columns, RUN_COLUMNS):
                sheet.column_dimensions[column[0].column_letter].width = max(
                    12, min(len(header) + 2, 40)
                )
        sheet.append([_cell(row.get(key)) for _, key in RUN_COLUMNS])
        sheet.cell(row=sheet.max_row, column=1).number_format = "yyyy-mm-dd hh:mm:ss"
        # Write to a temp file first so a crash never leaves a corrupt workbook.
        tmp_path = RUNS_XLSX_PATH + ".tmp"
        workbook.save(tmp_path)
        os.replace(tmp_path, RUNS_XLSX_PATH)
