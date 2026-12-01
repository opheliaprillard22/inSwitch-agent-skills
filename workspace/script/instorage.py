"""inStorage client: POST alternative deployment plans, return the response.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import util  
from util import ApiError

DEFAULT_ENDPOINT = os.getenv("INSTORAGE_URL", "http://10.13.14.16:30501")
DEFAULT_TIMEOUT_SECONDS = int(os.getenv("INSTORAGE_TIMEOUT", "30"))
RECOMMENDATIONS_PATH = "api/v1/recommendations"

MAX_PLANS_PER_REQUEST = 10

# The API rejects anything else, and one bad entry 400s the whole batch.
ALLOWED_ACTIONS = ("new_instance", "use_existing", "update_existing")

LOG_PREFIX = "instorage"
_DEBUG = True


def _debug(message: str) -> None:
    if _DEBUG:
        print(f"[{LOG_PREFIX}] {message}", file=sys.stderr, flush=True)


def _post(endpoint: str | None, relative_path: str, body: dict[str, Any]) -> Any:
    """One POST to inStorage. Sends no credentials."""
    url = util._build_url(endpoint or DEFAULT_ENDPOINT, relative_path)
    request = Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    started = util._debug_request_start("POST", url, LOG_PREFIX)
    try:
        with urlopen(request, timeout=DEFAULT_TIMEOUT_SECONDS) as response:
            raw = response.read().decode("utf-8")
            util._debug_request_end(
                started, f"{response.status} {len(raw)}B", LOG_PREFIX
            )
    except HTTPError as exc:
        util._debug_request_end(started, f"HTTP {exc.code}", LOG_PREFIX)
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        _debug(f"error: HTTP {exc.code} {detail[:200]}")
        raise ApiError(exc.code, detail, url) from exc
    except URLError as exc:
        util._debug_request_end(started, f"failed: {exc.reason}", LOG_PREFIX)
        raise ApiError(0, f"connection failed: {exc.reason}", url) from exc

    return json.loads(raw) if raw.strip() else None


def resolve_dest_topics(
    service_names: list[str], *, service_endpoint: str | None = None
) -> dict[str, str]:
    """{service_name: KAFKA_DEST_TOPIC} from the k8s-manager catalogue."""
    topics: dict[str, str] = {}
    for name in sorted(set(service_names)):
        schema = util.get_service_env_schema(name, service_endpoint=service_endpoint)
        for entry in schema.get("frozen_env_vars") or []:
            if entry.get("name") == "KAFKA_DEST_TOPIC" and entry.get("value"):
                topics[name] = str(entry["value"])
    return topics


def to_instorage_request(
    plans: list[dict[str, Any]], intent: str, dest_topics: dict[str, str]
) -> dict[str, Any]:
    """Build the PLAN_DEPLOYMENT payload."""
    if len(plans) > MAX_PLANS_PER_REQUEST:
        raise ValueError(
            f"{len(plans)} plans exceeds MAX_PLANS_PER_REQUEST="
            f"{MAX_PLANS_PER_REQUEST}; shortlist before calling inStorage"
        )

    payload_plans = []
    for index, plan in enumerate(plans, start=1):
        services = []
        for entry in plan.get("services") or []:
            name = entry.get("service_name")
            if name not in dest_topics:
                raise ValueError(f"no dest_topic resolved for {name}")
            action = entry.get("action") or "new_instance"
            if action not in ALLOWED_ACTIONS:
                raise ValueError(
                    f"action {action} on {name} is not one of {ALLOWED_ACTIONS}"
                )
            service = {
                "service_name": name,
                "action": action,
                "dest_topic": dest_topics[name],
            }
            if entry.get("instance_name"):
                service["instance_name"] = entry["instance_name"]
            elif action != "new_instance":
                raise ValueError(f"action {action} on {name} needs an instance_name")
            services.append(service)
        if not services:
            raise ValueError(f"plan {index} has no services; the API requires at least one")
        payload_plans.append(
            {
                "plan_id": plan.get("plan_id") or f"alternative-{index}",
                "services": services,
            }
        )

    return {
        "objective": "PLAN_DEPLOYMENT",
        "params": {"intent": intent, "plans": payload_plans},
    }


def evaluate_plans(
    plans: list[dict[str, Any]],
    intent: str,
    *,
    endpoint: str | None = None,
    service_endpoint: str | None = None,
) -> Any:
    """Send plans to inStorage and return its response unchanged.

    Plan entries come from the agent with `action` and, where the instance
    already exists, `instance_name` already set.
    """
    if not plans:
        return None

    names = [
        entry.get("service_name")
        for plan in plans
        for entry in plan.get("services") or []
        if entry.get("service_name")
    ]
    payload = to_instorage_request(
        plans, intent, resolve_dest_topics(names, service_endpoint=service_endpoint)
    )

    counts = ", ".join(
        f"{plan['plan_id']}={len(plan['services'])}"
        for plan in payload["params"]["plans"]
    )
    _debug(
        f"{len(payload['params']['plans'])} plans, services({counts}), "
        f"body={len(json.dumps(payload))}B"
    )
    response = _post(endpoint, RECOMMENDATIONS_PATH, payload)
    _debug(f"response: {json.dumps(response)[:400]}")
    return response
