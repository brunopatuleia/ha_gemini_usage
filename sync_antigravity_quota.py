#!/usr/bin/env python3
"""
Antigravity Quota to Home Assistant Real-Time Sync Service.

Queries the local Antigravity CLI/daemon for active compute quotas
(Gemini Models and Claude & GPT models: Weekly & 5-Hour limits) and publishes
live sensors to Home Assistant via its REST API.

Hardened for 24/7 daemon reliability with HTTP connection pooling,
circuit-breaker fail-fast on HA restarts, systemd watchdog support,
and graceful signal handling.
"""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

try:
    import requests
except ImportError:
    requests = None
import urllib.error
import urllib.request

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
_LOGGER = logging.getLogger("antigravity_ha_sync")

DEFAULT_INTERVAL = 60  # seconds
DEFAULT_JSON_PORT = 8787
DEFAULT_SESSION_IDLE_TIMEOUT = 300  # seconds (5 min gap splits work sessions)
VERSION = "1.3.0"
AGY_CLI_TIMEOUT = 25  # seconds
OFFLINE_CONFIRM_POLLS = 2
CREDITS_POLL_INTERVAL = 900  # seconds (15 minutes)
SHUTDOWN_EVENT = threading.Event()
_DISCOVERED_DYNAMIC_BUCKETS: set[str] = set()
_LAST_GOOD_BUCKETS: dict[str, dict[str, Any]] = {}
_PENDING_ZERO_COUNTS: dict[str, int] = {}
TRANSIENT_ZERO_CONFIRM_POLLS = 2
_CONSECUTIVE_FETCH_FAILURES = 0
_LAST_CREDITS_FETCH_MONO = 0.0
_LAST_CREDITS_DATA: dict[str, Any] | None = None
EARLY_RESET_LOG_PATH = Path(__file__).parent / "early_resets.jsonl"
TIME_LOGS_PATH = Path(__file__).parent / "time_logs.jsonl"
_LAST_EARLY_RESET: dict[str, Any] | None = None
_TRANSCRIPT_CACHE: dict[str, dict[str, Any]] = {}
_LAST_TIMELOG_SIGNATURE: tuple[int, str] | None = None
_QUOTA_SNAPSHOT_LOCK = threading.Lock()
_QUOTA_SNAPSHOT: dict[str, Any] = {
    "status": "Starting",
    "last_synced": None,
    "buckets": {},
}
_USAGE_SNAPSHOT: dict[str, Any] = {}
_TIMELOGS_SNAPSHOT: list[dict[str, Any]] = []

ENV_PATHS = [
    Path(__file__).parent / ".env",
    Path.home() / ".config" / "antigravity-ha-sync" / ".env",
]

# Static bucket configuration mappings
BUCKET_DEFINITIONS: dict[str, dict[str, str]] = {
    "gemini-weekly": {
        "base_id": "sensor.antigravity_gemini_weekly",
        "name_used": "Gemini Models — Weekly Quota Used",
        "name_remaining": "Gemini Models — Weekly Limit Remaining",
        "icon": "mdi:google",
        "group": "Gemini Models",
    },
    "gemini-5h": {
        "base_id": "sensor.antigravity_gemini_5h",
        "name_used": "Gemini Models — Five Hour Quota Used",
        "name_remaining": "Gemini Models — Five Hour Limit Remaining",
        "icon": "mdi:clock-fast",
        "group": "Gemini Models",
    },
    "3p-weekly": {
        "base_id": "sensor.antigravity_claude_gpt_weekly",
        "name_used": "Claude & GPT — Weekly Quota Used",
        "name_remaining": "Claude & GPT — Weekly Limit Remaining",
        "icon": "mdi:creation-outline",
        "group": "Claude and GPT models",
    },
    "3p-5h": {
        "base_id": "sensor.antigravity_claude_gpt_5h",
        "name_used": "Claude & GPT — Five Hour Quota Used",
        "name_remaining": "Claude & GPT — Five Hour Limit Remaining",
        "icon": "mdi:clock-fast",
        "group": "Claude and GPT models",
    },
}


def build_bucket_slug(bucket_id: str) -> str:
    """Convert any Antigravity bucket ID into a clean HA-safe entity key.

    Matches custom_components/gemini_usage/const.py::build_antigravity_bucket_slug.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", bucket_id.lower()).strip("_")
    slug = re.sub(r"_wtu_", "_", slug)
    slug = re.sub(r"_+", "_", slug).strip("_")
    if not slug:
        slug = "unknown_bucket"
    if not slug.startswith("antigravity_"):
        slug = f"antigravity_{slug}"
    return slug


def resolve_bucket_definition(
    bucket_id: str,
    group_name: str = "",
    bucket_name: str = "",
    window: str = "",
) -> dict[str, str]:
    """Return static bucket config if known, or auto-generate one for new buckets."""
    if bucket_id in BUCKET_DEFINITIONS:
        return BUCKET_DEFINITIONS[bucket_id]

    w_lower = (window or "").lower().strip()
    b_lower = (bucket_id or "").lower().strip()
    g_clean = (group_name or "").strip()
    n_clean = (bucket_name or "").strip()

    if "5h" in w_lower or b_lower.endswith("-5h") or "_5h" in b_lower:
        window_long = "Five Hour"
    elif "weekly" in w_lower or "week" in w_lower or "weekly" in b_lower:
        window_long = "Weekly"
    elif "daily" in w_lower or "24h" in w_lower or "daily" in b_lower:
        window_long = "Daily"
    elif "monthly" in w_lower or "30d" in w_lower or "monthly" in b_lower:
        window_long = "Monthly"
    elif w_lower:
        window_long = window.strip().title()
    else:
        window_long = ""

    display_group = g_clean or n_clean or re.sub(r"[-_]+", " ", bucket_id).strip().title()

    if window_long == "Five Hour":
        icon = "mdi:clock-fast"
    elif "claude" in display_group.lower() or "gpt" in display_group.lower() or b_lower.startswith("3p-"):
        icon = "mdi:creation-outline"
    elif "gemini" in display_group.lower() or "gemini" in b_lower:
        icon = "mdi:atom-variant"
    else:
        icon = "mdi:gauge"

    prefix_long = f"{display_group} — {window_long}" if window_long else display_group
    base_key = build_bucket_slug(bucket_id)

    if bucket_id not in _DISCOVERED_DYNAMIC_BUCKETS:
        _DISCOVERED_DYNAMIC_BUCKETS.add(bucket_id)
        _LOGGER.info(
            "Auto-discovered new Antigravity quota bucket '%s' (%s) -> sensor.%s",
            bucket_id,
            display_group,
            base_key,
        )

    return {
        "base_id": f"sensor.{base_key}",
        "name_used": f"{prefix_long} Quota Used",
        "name_remaining": f"{prefix_long} Limit Remaining",
        "icon": icon,
        "group": display_group,
    }


def _resolve_window_seconds(window_str: str, bucket_id: str) -> int:
    """Infer quota window duration in seconds from window string or bucket ID."""
    combined = f"{(window_str or '').lower().strip()} {(bucket_id or '').lower().strip()}"
    if "5h" in combined:
        return 5 * 3600
    if "daily" in combined or "24h" in combined or "1d" in combined:
        return 86400
    if "monthly" in combined or "30d" in combined:
        return 30 * 86400
    m_h = re.search(r"(?:^|[\s_-])(\d+)h(?:$|[\s_-])", combined)
    if m_h:
        return max(3600, int(m_h.group(1)) * 3600)
    m_d = re.search(r"(?:^|[\s_-])(\d+)d(?:$|[\s_-])", combined)
    if m_d:
        return max(86400, int(m_d.group(1)) * 86400)
    return 7 * 86400  # Default: weekly (7 days)


# ---------------------------------------------------------------------------
# Systemd Watchdog Notification Helper
# ---------------------------------------------------------------------------

def sd_notify(state: str) -> bool:
    """Send state notification (e.g. READY=1, WATCHDOG=1) to systemd notify socket."""
    notify_socket = os.environ.get("NOTIFY_SOCKET")
    if not notify_socket:
        return False
    try:
        if notify_socket.startswith("@"):
            notify_socket = "\0" + notify_socket[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(notify_socket)
            sock.sendall(state.encode("utf-8"))
        return True
    except Exception as exc:
        _LOGGER.debug("sd_notify failed: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Configuration & Binary Resolution
# ---------------------------------------------------------------------------

def load_env_file() -> dict[str, str]:
    """Parse key=value pairs from standard .env locations if present."""
    env_vars = {}
    for p in ENV_PATHS:
        if p.is_file():
            try:
                with open(p, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if line and not line.startswith("#") and "=" in line:
                            k, v = line.split("=", 1)
                            env_vars[k.strip()] = v.strip().strip("'\"")
            except Exception as exc:
                _LOGGER.debug("Could not read %s: %s", p, exc)
    return env_vars


def get_config() -> tuple[str, str, int]:
    """Resolve Home Assistant URL, Long-Lived Token, and sync interval."""
    env_file_vars = load_env_file()

    ha_url = (
        os.environ.get("HA_URL")
        or env_file_vars.get("HA_URL")
        or "http://homeassistant.local:8123"
    ).rstrip("/")

    ha_token = (
        os.environ.get("HA_TOKEN")
        or env_file_vars.get("HA_TOKEN")
        or ""
    )

    interval = int(
        os.environ.get("SYNC_INTERVAL")
        or env_file_vars.get("SYNC_INTERVAL")
        or DEFAULT_INTERVAL
    )

    return ha_url, ha_token, interval


def get_json_server_config() -> tuple[int, str]:
    """Resolve optional local JSON server port and read token."""
    env_file_vars = load_env_file()
    raw_port = (
        os.environ.get("QUOTA_JSON_PORT")
        or env_file_vars.get("QUOTA_JSON_PORT")
        or str(DEFAULT_JSON_PORT)
    )
    try:
        port = int(raw_port)
    except ValueError:
        port = DEFAULT_JSON_PORT
    token = (
        os.environ.get("QUOTA_JSON_TOKEN")
        or env_file_vars.get("QUOTA_JSON_TOKEN")
        or ""
    )
    return port, token


def _update_quota_snapshot(
    status: str,
    last_synced: str,
    buckets: dict[str, Any] | None = None,
    ai_credits: int | None = None,
    usage_stats: dict[str, Any] | None = None,
    all_sessions: list[dict[str, Any]] | None = None,
) -> None:
    """Update thread-safe in-memory quota, usage, and time-log snapshots."""
    global _USAGE_SNAPSHOT, _TIMELOGS_SNAPSHOT
    with _QUOTA_SNAPSHOT_LOCK:
        _QUOTA_SNAPSHOT["status"] = status
        _QUOTA_SNAPSHOT["last_synced"] = last_synced
        if buckets is not None:
            _QUOTA_SNAPSHOT["buckets"] = buckets
        if ai_credits is not None:
            _QUOTA_SNAPSHOT["ai_credits"] = ai_credits
        if usage_stats is not None:
            _USAGE_SNAPSHOT = usage_stats
            _QUOTA_SNAPSHOT["usage"] = {
                "tokens_today": usage_stats.get("today", {}).get("tokens_total", 0),
                "tokens_7d": usage_stats.get("7d", {}).get("tokens_total", 0),
                "tokens_month": usage_stats.get("month", {}).get("tokens_total", 0),
                "tokens_total": usage_stats.get("total", {}).get("tokens_total", 0),
                "usage_minutes_today": usage_stats.get("today", {}).get("usage_minutes", 0.0),
                "usage_formatted_today": usage_stats.get("today", {}).get("usage_formatted", "0m"),
                "usage_minutes_7d": usage_stats.get("7d", {}).get("usage_minutes", 0.0),
                "usage_formatted_7d": usage_stats.get("7d", {}).get("usage_formatted", "0m"),
                "sessions_today": usage_stats.get("today", {}).get("sessions", 0),
            }
        if all_sessions is not None:
            _TIMELOGS_SNAPSHOT = all_sessions


def start_quota_http_server(port: int, token: str = "") -> ThreadingHTTPServer:
    """Start a lightweight read-only HTTP server exposing /quota.json, /usage.json, and /timelogs.json."""

    class _QuotaHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path not in ("/", "/quota.json", "/usage.json", "/timelogs.json"):
                self.send_error(404, "Not Found")
                return

            qs = parse_qs(parsed.query)
            if token:
                qs_token = (qs.get("token") or [""])[0]
                hdr_token = self.headers.get("X-Quota-Token", "")
                provided = qs_token or hdr_token
                if not hmac.compare_digest(provided, token):
                    self.send_error(401, "Unauthorized")
                    return

            with _QUOTA_SNAPSHOT_LOCK:
                if parsed.path == "/usage.json":
                    data_obj: Any = dict(_USAGE_SNAPSHOT)
                elif parsed.path == "/timelogs.json":
                    raw_limit = (qs.get("limit") or ["100"])[0]
                    try:
                        limit = max(1, min(2000, int(raw_limit)))
                    except ValueError:
                        limit = 100
                    data_obj = {
                        "count": len(_TIMELOGS_SNAPSHOT),
                        "returned": min(limit, len(_TIMELOGS_SNAPSHOT)),
                        "sessions": _TIMELOGS_SNAPSHOT[:limit],
                    }
                else:
                    data_obj = dict(_QUOTA_SNAPSHOT)
                body = json.dumps(data_obj, ensure_ascii=False).encode("utf-8")

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            _LOGGER.debug("Quota JSON HTTP: " + format, *args)

    server = ThreadingHTTPServer(("0.0.0.0", port), _QuotaHandler)
    thread = threading.Thread(target=server.serve_forever, name="quota-json-http", daemon=True)
    thread.start()
    _LOGGER.info(
        "Serving read-only JSON feeds at http://0.0.0.0:%d/quota.json (/usage.json, /timelogs.json)",
        port,
    )
    return server


def find_agy_binary() -> str:
    """Resolve the agy binary path across standard user and system paths."""
    env_path = os.environ.get("AGY_PATH")
    if env_path and os.path.isfile(env_path) and os.access(env_path, os.X_OK):
        return env_path

    which_path = shutil.which("agy")
    if which_path:
        return which_path

    for candidate in [
        Path.home() / ".local" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
        Path("/usr/bin/agy"),
    ]:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    return "agy"


def format_resets_in(reset_time_iso: str) -> str:
    """Compute human-friendly relative reset duration like '2d 19h' or '3h 22m'."""
    try:
        target = datetime.fromisoformat(reset_time_iso.replace("Z", "+00:00"))
        if target.tzinfo is None:
            target = target.replace(tzinfo=timezone.utc)
        if target.timestamp() <= 0:
            return "Not started"
        now = datetime.now(timezone.utc)
        diff = target - now
        total_seconds = int(diff.total_seconds())

        if total_seconds <= 0:
            return "Now"

        days = total_seconds // 86400
        hours = (total_seconds % 86400) // 3600
        minutes = (total_seconds % 3600) // 60

        if days > 0:
            return f"{days}d {hours}h"
        if hours > 0:
            return f"{hours}h {minutes}m"
        return f"{minutes}m"
    except Exception:
        return "Unknown"


# ---------------------------------------------------------------------------
# CLI Execution & Robust JSON Extraction
# ---------------------------------------------------------------------------

def fetch_quota_from_agy() -> dict[str, Any] | None:
    """Execute agy CLI and parse quota JSON safely."""
    agy_bin = find_agy_binary()
    cmd = [agy_bin, "--log-file", os.devnull, "--print", "/quota", "--output-format", "json"]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=AGY_CLI_TIMEOUT,
            check=True,
        )
        raw_output = result.stdout.strip()
        start_idx = raw_output.find("{")
        end_idx = raw_output.rfind("}")
        if start_idx != -1 and end_idx != -1:
            raw_output = raw_output[start_idx : end_idx + 1]

        data = json.loads(raw_output)
        if data.get("status") and data.get("status") != "SUCCESS":
            _LOGGER.error("agy returned non-success status '%s': %s", data.get("status"), data.get("response"))
            return None
        return data

    except FileNotFoundError:
        _LOGGER.error("Executable '%s' not found. Set AGY_PATH or ensure agy is in PATH.", agy_bin)
    except subprocess.CalledProcessError as err:
        err_msg = (err.stderr or err.stdout or "No error output").strip()
        if err.returncode == 2:
            _LOGGER.error(
                "agy exited with code 2 (account quota unavailable — e.g. GEMINI_API_KEY active without Antigravity OAuth): %s",
                err_msg,
            )
        else:
            _LOGGER.error("agy exited with error (code %d): %s", err.returncode, err_msg)
    except subprocess.TimeoutExpired:
        _LOGGER.error("Timeout fetching quota from agy CLI (>%ds)", AGY_CLI_TIMEOUT)
    except json.JSONDecodeError as err:
        _LOGGER.error("Failed to decode JSON from agy output: %s", err)
    except Exception as exc:
        _LOGGER.error("Unexpected error querying agy: %s", exc)
    return None


def fetch_credits_from_agy(force: bool = False) -> dict[str, Any] | None:
    """Execute agy CLI /credits on a slower cadence and cache remaining G1 AI credits."""
    global _LAST_CREDITS_FETCH_MONO, _LAST_CREDITS_DATA
    now_mono = time.monotonic()
    if (
        not force
        and _LAST_CREDITS_FETCH_MONO > 0
        and (now_mono - _LAST_CREDITS_FETCH_MONO) < CREDITS_POLL_INTERVAL
    ):
        return _LAST_CREDITS_DATA

    _LAST_CREDITS_FETCH_MONO = now_mono
    agy_bin = find_agy_binary()
    cmd = [agy_bin, "--log-file", os.devnull, "--print", "/credits", "--output-format", "json"]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=AGY_CLI_TIMEOUT,
            check=True,
        )
        raw_output = result.stdout.strip()
        start_idx = raw_output.find("{")
        end_idx = raw_output.rfind("}")
        if start_idx != -1 and end_idx != -1:
            raw_output = raw_output[start_idx : end_idx + 1]

        data = json.loads(raw_output)
        if data.get("status") not in (None, "SUCCESS"):
            _LOGGER.debug("agy /credits returned non-success status '%s'", data.get("status"))
            return _LAST_CREDITS_DATA

        cmd_data = data.get("command", {}).get("data", {})
        if not isinstance(cmd_data, dict):
            return _LAST_CREDITS_DATA

        rem_raw = cmd_data.get("remaining_credits")
        if rem_raw is None or isinstance(rem_raw, bool):
            return _LAST_CREDITS_DATA
        rem_int = int(rem_raw)
        _LAST_CREDITS_DATA = {
            "remaining_credits": rem_int,
            "upgrade_uri": str(cmd_data.get("upgrade_uri", "")),
        }
    except Exception as exc:
        _LOGGER.debug("Optional agy /credits query skipped/failed: %s", exc)

    return _LAST_CREDITS_DATA


# ---------------------------------------------------------------------------
# Resilient Home Assistant HTTP Client with Connection Pooling & Circuit Breaker
# ---------------------------------------------------------------------------

class HomeAssistantUnreachableError(Exception):
    """Raised when Home Assistant connection fails (host down or network timeout)."""


class HomeAssistantAuthError(Exception):
    """Raised when Home Assistant returns HTTP 401 or 403."""


class HomeAssistantClient:
    """Resilient HTTP client for Home Assistant with Keep-Alive connection pooling."""

    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        if not self.base_url.startswith(("http://", "https://")):
            self.base_url = f"http://{self.base_url}"
        self.token = token
        self._session = None

        if requests is not None:
            self._session = requests.Session()
            self._session.headers.update({
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            })

    def post_state(self, entity_id: str, state: str | int | float, attributes: dict[str, Any]) -> bool:
        """POST entity state update to Home Assistant."""
        url = f"{self.base_url}/api/states/{entity_id}"
        payload = {"state": str(state), "attributes": attributes}

        if self._session is not None:
            try:
                resp = self._session.post(url, json=payload, timeout=6)
                if resp.status_code in (200, 201):
                    return True
                if resp.status_code in (401, 403):
                    raise HomeAssistantAuthError(f"HTTP {resp.status_code} Unauthorized")
                _LOGGER.error("HTTP error %d posting to %s: %s", resp.status_code, entity_id, resp.text[:200])
                return False
            except (requests.ConnectionError, requests.Timeout) as exc:
                raise HomeAssistantUnreachableError(str(exc)) from exc
            except requests.RequestException as exc:
                _LOGGER.error("Failed to post to HA %s: %s", entity_id, exc)
                return False
        else:
            data = json.dumps(payload).encode("utf-8")
            headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=6) as resp:
                    return resp.status in (200, 201)
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    raise HomeAssistantAuthError(f"HTTP {exc.code} Unauthorized") from exc
                body = exc.read().decode("utf-8", errors="replace")
                _LOGGER.error("HTTP error %d posting to %s: %s", exc.code, entity_id, body[:200])
                return False
            except urllib.error.URLError as exc:
                raise HomeAssistantUnreachableError(str(exc.reason)) from exc
            except Exception as exc:
                _LOGGER.error("Failed to post to HA %s: %s", entity_id, exc)
                return False

    def post_webhook(self, payload: dict[str, Any]) -> bool:
        """POST full quota payload to the custom component's webhook endpoint."""
        url = f"{self.base_url}/api/webhook/gemini_usage_antigravity_quota"
        if self._session is not None:
            try:
                resp = self._session.post(url, json=payload, timeout=6)
                return resp.status_code in (200, 204)
            except (requests.ConnectionError, requests.Timeout) as exc:
                raise HomeAssistantUnreachableError(str(exc)) from exc
            except Exception as exc:
                _LOGGER.debug("Webhook post failed: %s", exc)
                return False
        else:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=6) as resp:
                    return resp.status in (200, 204)
            except urllib.error.URLError as exc:
                raise HomeAssistantUnreachableError(str(exc.reason)) from exc
            except Exception as exc:
                _LOGGER.debug("Webhook post failed: %s", exc)
                return False

    def delete_entity(self, entity_id: str) -> bool:
        """Delete an entity from Home Assistant states."""
        url = f"{self.base_url}/api/states/{entity_id}"
        if self._session is not None:
            try:
                resp = self._session.delete(url, timeout=6)
                return resp.status_code in (200, 201, 204)
            except Exception:
                return False
        else:
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"}, method="DELETE")
            try:
                with urllib.request.urlopen(req, timeout=6) as resp:
                    return resp.status in (200, 201, 204)
            except Exception:
                return False


def cleanup_vibe_coded_ghost_sensors(client: HomeAssistantClient) -> int:
    """Find and clean up unavailable ghost sensors from old vibe-coded sessions."""
    url = f"{client.base_url}/api/states"
    states = []
    if client._session is not None:
        try:
            resp = client._session.get(url, timeout=10)
            if resp.status_code == 200:
                states = resp.json()
        except Exception as exc:
            _LOGGER.error("Failed to fetch states from HA for cleanup: %s", exc)
            return 0
    else:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {client.token}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                states = json.loads(resp.read().decode())
        except Exception as exc:
            _LOGGER.error("Failed to fetch states from HA for cleanup: %s", exc)
            return 0

    to_delete = [
        s["entity_id"]
        for s in states
        if (
            s["entity_id"].startswith("sensor.gemini_usage_monitor_")
            or s["entity_id"].startswith("sensor.server_room_gemini_usage_monitor_")
        )
        and s.get("state") in ("unavailable", "unknown")
    ]

    count = 0
    for entity_id in to_delete:
        if client.delete_entity(entity_id):
            count += 1
            _LOGGER.info("Deleted stale ghost entity: %s", entity_id)

    return count


# ---------------------------------------------------------------------------
# Core Synchronization Logic with Circuit Breaker
# ---------------------------------------------------------------------------

def _parse_iso_utc(ts: str) -> datetime | None:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime, or None if invalid/epoch-0."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt.timestamp() <= 0:
            return None
        return dt
    except Exception:
        return None


def _format_duration_short(total_seconds: int) -> str:
    """Format a duration in seconds as '2d 11h', '4h 12m', or '15m'."""
    total_seconds = max(0, int(total_seconds))
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    minutes = (total_seconds % 3600) // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _get_discord_webhook_url() -> str:
    """Resolve optional Discord webhook URL from environment or .env."""
    env_vars = load_env_file()
    return (
        os.environ.get("DISCORD_WEBHOOK_URL")
        or env_vars.get("DISCORD_WEBHOOK_URL")
        or ""
    ).strip()


def record_early_reset(
    bucket_id: str,
    previous_used_pct: float,
    scheduled_reset_time: str,
    new_reset_time: str,
    now_dt: datetime,
) -> dict[str, Any]:
    """Log a confirmed early quota reset to early_resets.jsonl and notify Discord if configured."""
    global _LAST_EARLY_RESET
    sched_dt = _parse_iso_utc(scheduled_reset_time)
    early_sec = max(0, int((sched_dt - now_dt).total_seconds())) if sched_dt else 0
    early_str = _format_duration_short(early_sec)

    # Compute gap since previous early reset for this bucket
    gap_str: str | None = None
    if EARLY_RESET_LOG_PATH.is_file():
        try:
            with open(EARLY_RESET_LOG_PATH, "r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        if entry.get("bucket_id") == bucket_id and entry.get("detected_at"):
                            prev_dt = _parse_iso_utc(entry["detected_at"])
                            if prev_dt is not None and now_dt > prev_dt:
                                gap_str = _format_duration_short(int((now_dt - prev_dt).total_seconds()))
                    except Exception:
                        continue
        except Exception as exc:
            _LOGGER.debug("Could not read %s: %s", EARLY_RESET_LOG_PATH, exc)

    record: dict[str, Any] = {
        "detected_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bucket_id": bucket_id,
        "previous_used_pct": previous_used_pct,
        "scheduled_reset_time": scheduled_reset_time,
        "early_by_seconds": early_sec,
        "early_by": early_str,
        "new_reset_time": new_reset_time,
        "gap_since_previous": gap_str,
    }
    _LAST_EARLY_RESET = record

    try:
        with open(EARLY_RESET_LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as exc:
        _LOGGER.warning("Failed to append early reset log: %s", exc)

    webhook_url = _get_discord_webhook_url()
    if webhook_url:
        gap_line = f"\n• **Gap since last early reset:** `{gap_str}`" if gap_str else ""
        msg = (
            f"🔄 **Early Antigravity Quota Reset Detected**\n"
            f"• **Pool:** `{bucket_id}`\n"
            f"• **Drop:** `{previous_used_pct}% → 0%`\n"
            f"• **Was due:** `{scheduled_reset_time}` (**{early_str} early**)"
            f"{gap_line}\n"
            f"• **Detected (UTC):** `{record['detected_at']}`"
        )
        try:
            req = urllib.request.Request(
                webhook_url,
                data=json.dumps({"content": msg}).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": f"AntigravityQuotaTracker/{VERSION}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5):
                pass
            _LOGGER.info("Sent early-reset Discord alert for '%s'", bucket_id)
        except Exception as exc:
            _LOGGER.warning("Discord early-reset alert failed: %s", exc)

    return record


def filter_transient_zero_glitches(payload: dict[str, Any]) -> dict[str, Any]:
    """Suppress single-poll transient 0% readings before a bucket's scheduled reset.

    Google's quota backend occasionally returns a transient 100%-remaining (0% used)
    response for a single poll during shard propagation. Requiring consecutive
    confirmations before accepting a premature drop to 0% prevents false dips in
    Home Assistant history graphs while still accepting real early resets promptly.
    """
    groups = payload.get("command", {}).get("data", {}).get("groups", [])
    if not groups:
        return payload

    now_dt = datetime.now(timezone.utc)
    for group in groups:
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for idx, bucket in enumerate(buckets):
            bucket_id = bucket.get("id", "")
            if not bucket_id:
                continue
            rem_val = bucket.get("remaining_fraction")
            try:
                rem_frac = max(0.0, min(1.0, float(rem_val))) if rem_val is not None else 0.0
            except (ValueError, TypeError):
                rem_frac = 0.0
            used_pct = round((1.0 - rem_frac) * 100.0, 1)

            if used_pct <= 0.1 and bucket_id in _LAST_GOOD_BUCKETS:
                prev_bucket = _LAST_GOOD_BUCKETS[bucket_id]
                prev_reset_dt = _parse_iso_utc(prev_bucket.get("reset_time", ""))
                if prev_reset_dt is not None and prev_reset_dt > now_dt:
                    count = _PENDING_ZERO_COUNTS.get(bucket_id, 0) + 1
                    _PENDING_ZERO_COUNTS[bucket_id] = count
                    if count < TRANSIENT_ZERO_CONFIRM_POLLS:
                        prev_used = round((1.0 - float(prev_bucket.get("remaining_fraction", 1.0))) * 100.0, 1)
                        _LOGGER.info(
                            "Transient 0%% reading for '%s' before scheduled reset (%s) — "
                            "holding previous value (%.1f%%) pending confirmation (%d/%d)",
                            bucket_id,
                            prev_bucket.get("reset_time", ""),
                            prev_used,
                            count,
                            TRANSIENT_ZERO_CONFIRM_POLLS,
                        )
                        buckets[idx] = dict(prev_bucket)
                        continue
                    prev_used = round((1.0 - float(prev_bucket.get("remaining_fraction", 1.0))) * 100.0, 1)
                    _LOGGER.info(
                        "Confirmed early reset for '%s' after %d consecutive 0%% polls (was %.1f%%, due %s)",
                        bucket_id,
                        count,
                        prev_used,
                        prev_bucket.get("reset_time", ""),
                    )
                    # Log & notify if reset happened >5 minutes before scheduled reset_time
                    if (prev_reset_dt - now_dt).total_seconds() > 300:
                        record_early_reset(
                            bucket_id=bucket_id,
                            previous_used_pct=prev_used,
                            scheduled_reset_time=prev_bucket.get("reset_time", ""),
                            new_reset_time=bucket.get("reset_time", ""),
                            now_dt=now_dt,
                        )
                _LAST_GOOD_BUCKETS.pop(bucket_id, None)
                _PENDING_ZERO_COUNTS.pop(bucket_id, None)
            else:
                _PENDING_ZERO_COUNTS.pop(bucket_id, None)
                if used_pct >= 5.0:
                    cur_reset_dt = _parse_iso_utc(bucket.get("reset_time", ""))
                    if cur_reset_dt is not None and cur_reset_dt > now_dt:
                        _LAST_GOOD_BUCKETS[bucket_id] = dict(bucket)

    return payload


# ---------------------------------------------------------------------------
# Local Transcript Usage, Active Time & Session Time-Log Scanner
# ---------------------------------------------------------------------------

def find_brain_dir() -> Path | None:
    """Locate the Antigravity local brain directory containing conversation transcripts."""
    env_vars = load_env_file()
    configured = (
        os.environ.get("ANTIGRAVITY_BRAIN_DIR")
        or env_vars.get("ANTIGRAVITY_BRAIN_DIR")
        or ""
    ).strip()
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(os.path.expanduser(configured)))
    candidates.extend([
        Path.home() / ".gemini" / "antigravity-cli" / "brain",
        Path.home() / ".gemini" / "antigravity" / "brain",
    ])
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def get_session_idle_timeout() -> int:
    """Return idle gap threshold (seconds) used to split work sessions."""
    env_vars = load_env_file()
    raw = (
        os.environ.get("SESSION_IDLE_TIMEOUT")
        or env_vars.get("SESSION_IDLE_TIMEOUT")
        or str(DEFAULT_SESSION_IDLE_TIMEOUT)
    ).strip()
    try:
        return max(30, int(raw))
    except ValueError:
        return DEFAULT_SESSION_IDLE_TIMEOUT


def _parse_transcript_sessions(
    transcript_path: Path,
    conversation_id: str,
    idle_timeout: int,
) -> list[dict[str, Any]]:
    """Parse a single transcript.jsonl into discrete active work sessions."""
    sessions: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    def _finalize(sess: dict[str, Any]) -> None:
        if sess["turns"] == 0 and sess["prompts"] == 0 and sess["tokens_total"] == 0:
            return
        start_dt: datetime = sess["start_dt"]
        end_dt: datetime = sess["end_dt"]
        dur_sec = max(0, int((end_dt - start_dt).total_seconds()))
        sessions.append({
            "conversation_id": conversation_id,
            "start": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "start_ts": start_dt.timestamp(),
            "end_ts": end_dt.timestamp(),
            "duration_seconds": dur_sec,
            "duration": _format_duration_short(dur_sec) if dur_sec >= 60 else f"{dur_sec}s",
            "turns": sess["turns"],
            "prompts": sess["prompts"],
            "tokens_input": sess["tokens_input"],
            "tokens_output": sess["tokens_output"],
            "tokens_cache_read": sess["tokens_cache_read"],
            "tokens_thinking": sess["tokens_thinking"],
            "tokens_total": sess["tokens_total"],
            "models": sorted(sess["model_tokens"].keys()),
            "model_tokens": dict(sess["model_tokens"]),
        })

    try:
        with open(transcript_path, "r", encoding="utf-8", errors="ignore") as fh:
            for raw_line in fh:
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue

                dt = _parse_iso_utc(str(obj.get("created_at", "")))
                if dt is None:
                    continue

                if cur is None:
                    cur = {
                        "start_dt": dt,
                        "end_dt": dt,
                        "turns": 0,
                        "prompts": 0,
                        "tokens_input": 0,
                        "tokens_output": 0,
                        "tokens_cache_read": 0,
                        "tokens_thinking": 0,
                        "tokens_total": 0,
                        "model_tokens": {},
                    }
                else:
                    gap = (dt - cur["end_dt"]).total_seconds()
                    if gap > idle_timeout:
                        _finalize(cur)
                        cur = {
                            "start_dt": dt,
                            "end_dt": dt,
                            "turns": 0,
                            "prompts": 0,
                            "tokens_input": 0,
                            "tokens_output": 0,
                            "tokens_cache_read": 0,
                            "tokens_thinking": 0,
                            "tokens_total": 0,
                            "model_tokens": {},
                        }
                    elif dt > cur["end_dt"]:
                        cur["end_dt"] = dt

                step_type = str(obj.get("type", ""))
                if step_type == "USER_INPUT":
                    cur["prompts"] += 1
                elif step_type == "PLANNER_RESPONSE":
                    cur["turns"] += 1

                def _tok(key: str) -> int:
                    v = obj.get(key)
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                        return int(v)
                    return 0

                t_in = _tok("input_tokens")
                t_out = _tok("output_tokens")
                t_cache = _tok("cache_read_tokens")
                t_think = _tok("thinking_tokens")
                t_sum = t_in + t_out + t_cache + t_think

                if t_sum > 0:
                    cur["tokens_input"] += t_in
                    cur["tokens_output"] += t_out
                    cur["tokens_cache_read"] += t_cache
                    cur["tokens_thinking"] += t_think
                    cur["tokens_total"] += t_sum
                    model_name = str(obj.get("model") or "unknown").strip().lower()
                    cur["model_tokens"][model_name] = cur["model_tokens"].get(model_name, 0) + t_sum
    except Exception as exc:
        _LOGGER.debug("Failed to parse transcript %s: %s", transcript_path, exc)

    if cur is not None:
        _finalize(cur)
    return sessions


def _empty_window_agg() -> dict[str, Any]:
    return {
        "usage_seconds": 0,
        "tokens_input": 0,
        "tokens_output": 0,
        "tokens_cache_read": 0,
        "tokens_thinking": 0,
        "tokens_total": 0,
        "sessions": 0,
        "turns": 0,
        "prompts": 0,
        "by_model": {},
    }


def _add_session_to_agg(agg: dict[str, Any], sess: dict[str, Any]) -> None:
    agg["usage_seconds"] += sess["duration_seconds"]
    agg["tokens_input"] += sess["tokens_input"]
    agg["tokens_output"] += sess["tokens_output"]
    agg["tokens_cache_read"] += sess["tokens_cache_read"]
    agg["tokens_thinking"] += sess["tokens_thinking"]
    agg["tokens_total"] += sess["tokens_total"]
    agg["sessions"] += 1
    agg["turns"] += sess["turns"]
    agg["prompts"] += sess["prompts"]
    for m_name, m_tok in sess.get("model_tokens", {}).items():
        agg["by_model"][m_name] = agg["by_model"].get(m_name, 0) + m_tok


def _finalize_window_agg(agg: dict[str, Any]) -> dict[str, Any]:
    sec = agg["usage_seconds"]
    top_models = dict(
        sorted(agg["by_model"].items(), key=lambda kv: kv[1], reverse=True)[:15]
    )
    return {
        "usage_seconds": sec,
        "usage_minutes": round(sec / 60.0, 1),
        "usage_hours": round(sec / 3600.0, 2),
        "usage_formatted": _format_duration_short(sec),
        "tokens_input": agg["tokens_input"],
        "tokens_output": agg["tokens_output"],
        "tokens_cache_read": agg["tokens_cache_read"],
        "tokens_thinking": agg["tokens_thinking"],
        "tokens_total": agg["tokens_total"],
        "sessions": agg["sessions"],
        "turns": agg["turns"],
        "prompts": agg["prompts"],
        "by_model": top_models,
    }


def collect_local_usage_and_timelogs() -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Scan local Antigravity transcripts (mtime-cached) for tokens, usage time, and time logs."""
    global _LAST_TIMELOG_SIGNATURE
    brain_dir = find_brain_dir()
    if brain_dir is None:
        return None, []

    idle_timeout = get_session_idle_timeout()
    seen_paths: set[str] = set()
    all_sessions_raw: list[dict[str, Any]] = []

    try:
        entries = list(os.scandir(brain_dir))
    except OSError as exc:
        _LOGGER.debug("Could not scan brain dir %s: %s", brain_dir, exc)
        return None, []

    for conv_entry in entries:
        if not conv_entry.is_dir():
            continue
        transcript_path = Path(conv_entry.path) / ".system_generated" / "logs" / "transcript.jsonl"
        if not transcript_path.is_file():
            continue
        key = str(transcript_path)
        seen_paths.add(key)
        try:
            st = transcript_path.stat()
        except OSError:
            continue

        cached = _TRANSCRIPT_CACHE.get(key)
        if (
            cached is not None
            and cached.get("mtime_ns") == st.st_mtime_ns
            and cached.get("size") == st.st_size
            and cached.get("idle_timeout") == idle_timeout
        ):
            all_sessions_raw.extend(cached["sessions"])
        else:
            parsed = _parse_transcript_sessions(transcript_path, conv_entry.name, idle_timeout)
            _TRANSCRIPT_CACHE[key] = {
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "idle_timeout": idle_timeout,
                "sessions": parsed,
            }
            all_sessions_raw.extend(parsed)

    # Prune deleted transcript files from cache
    for stale_key in list(_TRANSCRIPT_CACHE.keys()):
        if stale_key not in seen_paths:
            _TRANSCRIPT_CACHE.pop(stale_key, None)

    # Sort newest first
    all_sessions_raw.sort(key=lambda s: s["end_ts"], reverse=True)

    now_local = datetime.now().astimezone()
    today_str = now_local.strftime("%Y-%m-%d")
    month_str = now_local.strftime("%Y-%m")
    cutoff_7d_ts = (now_local - timedelta(days=7)).timestamp()

    agg_today = _empty_window_agg()
    agg_7d = _empty_window_agg()
    agg_month = _empty_window_agg()
    agg_total = _empty_window_agg()
    daily_map: dict[str, dict[str, Any]] = {}

    for sess in all_sessions_raw:
        _add_session_to_agg(agg_total, sess)
        start_local = datetime.fromtimestamp(sess["start_ts"], tz=timezone.utc).astimezone(now_local.tzinfo)
        day_key = start_local.strftime("%Y-%m-%d")
        month_key = start_local.strftime("%Y-%m")

        if day_key == today_str:
            _add_session_to_agg(agg_today, sess)
        if sess["end_ts"] >= cutoff_7d_ts:
            _add_session_to_agg(agg_7d, sess)
        if month_key == month_str:
            _add_session_to_agg(agg_month, sess)

        d_entry = daily_map.setdefault(
            day_key,
            {"date": day_key, "usage_seconds": 0, "tokens_total": 0, "sessions": 0, "turns": 0},
        )
        d_entry["usage_seconds"] += sess["duration_seconds"]
        d_entry["tokens_total"] += sess["tokens_total"]
        d_entry["sessions"] += 1
        d_entry["turns"] += sess["turns"]

    daily_logs = []
    for day_key in sorted(daily_map.keys(), reverse=True)[:14]:
        d_e = daily_map[day_key]
        daily_logs.append({
            "date": d_e["date"],
            "usage_minutes": round(d_e["usage_seconds"] / 60.0, 1),
            "usage_formatted": _format_duration_short(d_e["usage_seconds"]),
            "tokens_total": d_e["tokens_total"],
            "sessions": d_e["sessions"],
            "turns": d_e["turns"],
        })

    def _public_session(s: dict[str, Any]) -> dict[str, Any]:
        return {
            "conversation_id": s["conversation_id"],
            "start": s["start"],
            "end": s["end"],
            "duration_seconds": s["duration_seconds"],
            "duration": s["duration"],
            "turns": s["turns"],
            "prompts": s["prompts"],
            "tokens_input": s["tokens_input"],
            "tokens_output": s["tokens_output"],
            "tokens_cache_read": s["tokens_cache_read"],
            "tokens_total": s["tokens_total"],
            "models": s["models"],
        }

    all_sessions_public = [_public_session(s) for s in all_sessions_raw]
    recent_sessions = all_sessions_public[:20]
    last_session = all_sessions_public[0] if all_sessions_public else None

    # Persist time_logs.jsonl atomically when sessions change
    sig = (
        len(all_sessions_public),
        f"{last_session['end']}:{last_session['tokens_total']}" if last_session else "",
    )
    if sig != _LAST_TIMELOG_SIGNATURE:
        try:
            tmp_path = TIME_LOGS_PATH.with_suffix(".jsonl.tmp")
            with open(tmp_path, "w", encoding="utf-8") as fh:
                for item in all_sessions_public:
                    fh.write(json.dumps(item, ensure_ascii=False) + "\n")
            os.replace(tmp_path, TIME_LOGS_PATH)
            _LAST_TIMELOG_SIGNATURE = sig
        except Exception as exc:
            _LOGGER.warning("Failed to write %s: %s", TIME_LOGS_PATH, exc)

    usage_stats = {
        "idle_timeout_seconds": idle_timeout,
        "today": _finalize_window_agg(agg_today),
        "7d": _finalize_window_agg(agg_7d),
        "month": _finalize_window_agg(agg_month),
        "total": _finalize_window_agg(agg_total),
        "last_session": last_session,
        "recent_sessions": recent_sessions,
        "daily_logs": daily_logs,
        "total_sessions_logged": len(all_sessions_public),
    }
    return usage_stats, all_sessions_public


def sync_once(client: HomeAssistantClient) -> bool:
    """Fetch current quota and publish all sensors with fail-fast circuit breaker."""
    global _CONSECUTIVE_FETCH_FAILURES
    payload = fetch_quota_from_agy()
    now_iso = datetime.now(timezone.utc).isoformat()

    if not payload:
        _CONSECUTIVE_FETCH_FAILURES += 1
        with _QUOTA_SNAPSHOT_LOCK:
            current_status = _QUOTA_SNAPSHOT.get("status")
        if current_status == "Online" and _CONSECUTIVE_FETCH_FAILURES < OFFLINE_CONFIRM_POLLS:
            _LOGGER.warning(
                "Transient agy CLI failure (%d/%d) — holding Online status pending retry",
                _CONSECUTIVE_FETCH_FAILURES,
                OFFLINE_CONFIRM_POLLS,
            )
            return False

        _update_quota_snapshot("Offline", now_iso)
        try:
            client.post_state(
                "sensor.antigravity_quota_status",
                "Offline",
                {
                    "friendly_name": "Antigravity Quota Status",
                    "icon": "mdi:cloud-alert",
                    "last_error": "Failed to query agy CLI",
                    "timestamp": now_iso,
                },
            )
        except HomeAssistantUnreachableError:
            pass
        return False

    _CONSECUTIVE_FETCH_FAILURES = 0

    # Filter out single-poll transient 0% backend shard glitches before publishing
    payload = filter_transient_zero_glitches(payload)

    credits_data = fetch_credits_from_agy()
    if credits_data is not None:
        payload["credits"] = credits_data

    usage_stats, all_sessions = collect_local_usage_and_timelogs()
    if usage_stats is not None:
        payload["usage_stats"] = usage_stats

    # 1. Push payload to Home Assistant Custom Component webhook
    try:
        client.post_webhook(payload)
    except HomeAssistantUnreachableError as exc:
        _LOGGER.warning("Home Assistant is unreachable (%s). Circuit breaker activated.", exc)
        return False

    groups = payload.get("command", {}).get("data", {}).get("groups", [])
    if not groups:
        _LOGGER.warning("No quota groups found in agy response")
        return False

    synced_count = 0
    json_buckets: dict[str, Any] = {}
    try:
        for group in groups:
            group_name = group.get("name", "")
            group_desc = group.get("description", "")
            for bucket in group.get("buckets", []):
                bucket_id = bucket.get("id", "")
                if not bucket_id:
                    continue
                cfg = resolve_bucket_definition(
                    bucket_id=bucket_id,
                    group_name=group_name,
                    bucket_name=bucket.get("name", ""),
                    window=bucket.get("window", ""),
                )

                # Null-safe extraction and bounds clamping
                rem_val = bucket.get("remaining_fraction")
                try:
                    rem_frac = max(0.0, min(1.0, float(rem_val))) if rem_val is not None else 0.0
                except (ValueError, TypeError):
                    rem_frac = 0.0

                used_frac = max(0.0, min(1.0, 1.0 - rem_frac))
                rem_pct = round(rem_frac * 100.0, 1)
                used_pct = round(used_frac * 100.0, 1)
                int_rem_pct = round(rem_frac * 100.0)
                int_used_pct = round(used_frac * 100.0)

                reset_time = bucket.get("reset_time", "")
                resets_in = format_resets_in(reset_time) if reset_time else "Unknown"
                desc = bucket.get("description") or group_desc

                # Predictive analytics
                window_str = bucket.get("window", "")
                window_seconds = _resolve_window_seconds(window_str, bucket_id)

                time_to_reset_seconds: int | None = None
                if reset_time:
                    try:
                        target_dt = datetime.fromisoformat(reset_time.replace("Z", "+00:00"))
                        if target_dt.tzinfo is None:
                            target_dt = target_dt.replace(tzinfo=timezone.utc)
                        if target_dt.timestamp() <= 0:
                            reset_time = ""
                            time_to_reset_seconds = None
                        else:
                            now_dt = datetime.now(timezone.utc)
                            time_to_reset_seconds = max(0, int((target_dt - now_dt).total_seconds()))
                    except Exception:
                        time_to_reset_seconds = None

                if time_to_reset_seconds is not None:
                    elapsed_seconds = max(0, window_seconds - time_to_reset_seconds)
                    elapsed_hours = elapsed_seconds / 3600.0
                    hours_to_reset = time_to_reset_seconds / 3600.0

                    # Smooth early-window damping: avoid 0-rate dead zones (e.g. 3.36h on weekly)
                    # and early-burst spikes by using at least 20% of the window (min 1h) as denominator.
                    damp_hours = max(1.0, (window_seconds * 0.20) / 3600.0)
                    if elapsed_seconds > 0 and used_pct > 0:
                        effective_hours = max(elapsed_hours, damp_hours)
                        burn_rate_pct_per_h = round(used_pct / effective_hours, 2)
                    else:
                        burn_rate_pct_per_h = 0.0
                else:
                    elapsed_hours = 0.0
                    hours_to_reset = 0.0
                    burn_rate_pct_per_h = 0.0

                if time_to_reset_seconds is not None and hours_to_reset > 0 and burn_rate_pct_per_h > 0:
                    projected_pct = round(min(500.0, used_pct + (burn_rate_pct_per_h * hours_to_reset)), 1)
                else:
                    projected_pct = used_pct

                if burn_rate_pct_per_h > 0 and rem_frac > 0:
                    runway_hours = rem_pct / burn_rate_pct_per_h
                    total_runway_sec = int(runway_hours * 3600)
                    r_days = total_runway_sec // 86400
                    r_hrs = (total_runway_sec % 86400) // 3600
                    r_mins = (total_runway_sec % 3600) // 60
                    if r_days > 0:
                        runway_str = f"{r_days}d {r_hrs}h"
                    elif r_hrs > 0:
                        runway_str = f"{r_hrs}h {r_mins}m"
                    else:
                        runway_str = f"{r_mins}m"
                elif rem_frac <= 0 or used_pct >= 100:
                    runway_hours = 0.0
                    runway_str = "0m (Exhausted)"
                else:
                    runway_hours = 999.0
                    runway_str = "Sufficient"

                if rem_frac <= 0 or used_pct >= 100:
                    pace_status = "Exhausted"
                    is_over_quota_risk = True
                elif time_to_reset_seconds is not None and time_to_reset_seconds > 0 and projected_pct > 100.0:
                    pace_status = "High Risk (Over Quota)"
                    is_over_quota_risk = True
                elif projected_pct > 80.0:
                    pace_status = "Elevated"
                    is_over_quota_risk = False
                else:
                    pace_status = "Safe"
                    is_over_quota_risk = False

                if hours_to_reset >= 0.05:
                    safe_pace_pct_per_h = round(min(100.0, rem_pct / hours_to_reset), 2)
                elif rem_frac <= 0:
                    safe_pace_pct_per_h = 0.0
                else:
                    safe_pace_pct_per_h = 100.0

                base_id = cfg["base_id"]
                attrs_common = {
                    "bucket_id": bucket_id,
                    "group": group_name,
                    "description": desc,
                    "window": bucket.get("window", ""),
                    "reset_time": reset_time,
                    "resets_in": resets_in,
                    "burn_rate_pct_per_h": burn_rate_pct_per_h,
                    "projected_pct": projected_pct,
                    "runway": runway_str,
                    "runway_hours": round(runway_hours, 2),
                    "pace_status": pace_status,
                    "is_over_quota_risk": is_over_quota_risk,
                    "safe_pace_pct_per_h": safe_pace_pct_per_h,
                    "last_synced": now_iso,
                    "version": VERSION,
                }

                # 1. Primary sensor (Used %)
                attrs_primary = dict(attrs_common)
                attrs_primary.update({
                    "friendly_name": cfg["name_used"],
                    "unit_of_measurement": "%",
                    "state_class": "measurement",
                    "icon": cfg["icon"],
                    "remaining_fraction": rem_frac,
                    "used_fraction": round(used_frac, 4),
                    "remaining_pct": rem_pct,
                    "used_pct": used_pct,
                })
                client.post_state(base_id, int_used_pct, attrs_primary)
                synced_count += 1

                # 2. Dedicated Used sensor
                attrs_used = dict(attrs_common)
                attrs_used.update({
                    "friendly_name": f"{cfg['name_used']} (Used)",
                    "unit_of_measurement": "%",
                    "state_class": "measurement",
                    "icon": cfg["icon"],
                    "used_fraction": round(used_frac, 4),
                    "used_pct": used_pct,
                })
                client.post_state(f"{base_id}_used", int_used_pct, attrs_used)
                synced_count += 1

                # 3. Dedicated Remaining sensor
                attrs_rem = dict(attrs_common)
                attrs_rem.update({
                    "friendly_name": f"{cfg['name_remaining']} (Remaining)",
                    "unit_of_measurement": "%",
                    "state_class": "measurement",
                    "icon": cfg["icon"],
                    "remaining_fraction": rem_frac,
                    "remaining_pct": rem_pct,
                })
                client.post_state(f"{base_id}_remaining", int_rem_pct, attrs_rem)
                synced_count += 1

                # 4. Resets In sensor
                client.post_state(
                    f"{base_id}_resets_in",
                    resets_in,
                    {
                        "friendly_name": f"{cfg['name_used']} (Resets In)",
                        "icon": "mdi:clock-outline",
                        "reset_time": reset_time,
                        "last_synced": now_iso,
                    },
                )
                synced_count += 1

                # 5. Burn Rate sensor
                client.post_state(
                    f"{base_id}_burn_rate",
                    burn_rate_pct_per_h,
                    {
                        "friendly_name": f"{group_name} ({bucket.get('window', bucket_id)}) Burn Rate",
                        "unit_of_measurement": "%/h",
                        "state_class": "measurement",
                        "icon": "mdi:fire",
                        "bucket_id": bucket_id,
                        "safe_pace_pct_per_h": safe_pace_pct_per_h,
                        "last_synced": now_iso,
                    },
                )
                synced_count += 1

                # 6. Projected Usage sensor
                client.post_state(
                    f"{base_id}_projected",
                    projected_pct,
                    {
                        "friendly_name": f"{group_name} ({bucket.get('window', bucket_id)}) Projected Usage",
                        "unit_of_measurement": "%",
                        "state_class": "measurement",
                        "icon": "mdi:chart-timeline-variant",
                        "bucket_id": bucket_id,
                        "last_synced": now_iso,
                    },
                )
                synced_count += 1

                # 7. Runway sensor
                client.post_state(
                    f"{base_id}_runway",
                    runway_str,
                    {
                        "friendly_name": f"{group_name} ({bucket.get('window', bucket_id)}) Runway",
                        "icon": "mdi:timer-sand",
                        "bucket_id": bucket_id,
                        "runway_hours": round(runway_hours, 2),
                        "last_synced": now_iso,
                    },
                )
                synced_count += 1

                # 8. Pace Status sensor
                client.post_state(
                    f"{base_id}_pace",
                    pace_status,
                    {
                        "friendly_name": f"{group_name} ({bucket.get('window', bucket_id)}) Pace Status",
                        "icon": "mdi:speedometer",
                        "bucket_id": bucket_id,
                        "last_synced": now_iso,
                    },
                )
                synced_count += 1

                # 9. Over-Quota Risk Problem Binary Sensor
                client.post_state(
                    base_id.replace("sensor.", "binary_sensor.") + "_over_quota_risk",
                    "on" if is_over_quota_risk else "off",
                    {
                        "friendly_name": f"{group_name} ({bucket.get('window', bucket_id)}) Over-Quota Risk",
                        "device_class": "problem",
                        "icon": "mdi:alert-circle" if is_over_quota_risk else "mdi:check-circle-outline",
                        "bucket_id": bucket_id,
                        "projected_pct": projected_pct,
                        "last_synced": now_iso,
                    },
                )
                synced_count += 1

                slug_key = base_id.removeprefix("sensor.antigravity_")
                json_buckets[slug_key] = {
                    "label": f"{group_name} ({bucket.get('window', bucket_id)})",
                    "used": int_used_pct,
                    "used_exact": used_pct,
                    "remaining": int_rem_pct,
                    "projected": round(projected_pct),
                    "projected_exact": projected_pct,
                    "resets_in": resets_in,
                    "runway": runway_str,
                    "pace": pace_status,
                    "risk": is_over_quota_risk,
                }

        # Overarching health sensor
        client.post_state(
            "sensor.antigravity_quota_status",
            "Online",
            {
                "friendly_name": "Antigravity Quota Status",
                "icon": "mdi:cloud-check",
                "synced_sensors": synced_count,
                "last_synced": now_iso,
                "version": VERSION,
            },
        )

        # Integration version sensor
        client.post_state(
            "sensor.antigravity_version",
            VERSION,
            {
                "friendly_name": "Antigravity Integration Version",
                "icon": "mdi:tag-outline",
                "installed_version": VERSION,
                "last_synced": now_iso,
            },
        )

        # Optional G1 AI Credits sensor
        ai_credits_val: int | None = None
        if credits_data is not None:
            ai_credits_val = credits_data["remaining_credits"]
            client.post_state(
                "sensor.antigravity_ai_credits",
                ai_credits_val,
                {
                    "friendly_name": "Antigravity AI Credits Remaining",
                    "unit_of_measurement": "credits",
                    "state_class": "measurement",
                    "icon": "mdi:wallet-outline",
                    "upgrade_uri": credits_data.get("upgrade_uri", ""),
                    "last_synced": now_iso,
                    "version": VERSION,
                },
            )
            synced_count += 1

        # Local transcript Usage Time, Tokens Used & Time Logs sensors
        if usage_stats is not None:
            idle_to = usage_stats.get("idle_timeout_seconds", DEFAULT_SESSION_IDLE_TIMEOUT)
            window_meta = [
                ("today", "Today", "measurement"),
                ("7d", "Last 7 Days", "measurement"),
                ("month", "This Month", "measurement"),
                ("total", "All-Time", "total_increasing"),
            ]
            for w_key, w_label, s_class in window_meta:
                w_data = usage_stats.get(w_key, {})
                client.post_state(
                    f"sensor.antigravity_tokens_{w_key}",
                    w_data.get("tokens_total", 0),
                    {
                        "friendly_name": f"Antigravity Tokens Used ({w_label})",
                        "unit_of_measurement": "tokens",
                        "state_class": s_class,
                        "icon": "mdi:counter",
                        "input_tokens": w_data.get("tokens_input", 0),
                        "output_tokens": w_data.get("tokens_output", 0),
                        "cache_read_tokens": w_data.get("tokens_cache_read", 0),
                        "thinking_tokens": w_data.get("tokens_thinking", 0),
                        "sessions": w_data.get("sessions", 0),
                        "turns": w_data.get("turns", 0),
                        "prompts": w_data.get("prompts", 0),
                        "by_model": w_data.get("by_model", {}),
                        "last_synced": now_iso,
                        "version": VERSION,
                    },
                )
                synced_count += 1

                client.post_state(
                    f"sensor.antigravity_usage_time_{w_key}",
                    w_data.get("usage_minutes", 0.0),
                    {
                        "friendly_name": f"Antigravity Usage Time ({w_label})",
                        "unit_of_measurement": "min",
                        "device_class": "duration",
                        "state_class": s_class,
                        "icon": "mdi:timer-outline",
                        "formatted": w_data.get("usage_formatted", "0m"),
                        "hours": w_data.get("usage_hours", 0.0),
                        "seconds": w_data.get("usage_seconds", 0),
                        "sessions": w_data.get("sessions", 0),
                        "turns": w_data.get("turns", 0),
                        "prompts": w_data.get("prompts", 0),
                        "idle_timeout_seconds": idle_to,
                        "last_synced": now_iso,
                        "version": VERSION,
                    },
                )
                synced_count += 1

            last_sess = usage_stats.get("last_session")
            last_sess_state = last_sess["duration"] if last_sess else "None"
            last_sess_attrs: dict[str, Any] = {
                "friendly_name": "Antigravity Last Session",
                "icon": "mdi:history",
                "total_sessions_logged": usage_stats.get("total_sessions_logged", 0),
                "idle_timeout_seconds": idle_to,
                "recent_sessions": usage_stats.get("recent_sessions", []),
                "daily_logs": usage_stats.get("daily_logs", []),
                "last_synced": now_iso,
                "version": VERSION,
            }
            if last_sess:
                last_sess_attrs.update({
                    "conversation_id": last_sess["conversation_id"],
                    "start": last_sess["start"],
                    "end": last_sess["end"],
                    "duration_seconds": last_sess["duration_seconds"],
                    "turns": last_sess["turns"],
                    "prompts": last_sess["prompts"],
                    "tokens_total": last_sess["tokens_total"],
                    "tokens_input": last_sess["tokens_input"],
                    "tokens_output": last_sess["tokens_output"],
                    "tokens_cache_read": last_sess["tokens_cache_read"],
                    "models": last_sess["models"],
                })
            client.post_state(
                "sensor.antigravity_last_session",
                last_sess_state,
                last_sess_attrs,
            )
            synced_count += 1

        _update_quota_snapshot(
            "Online",
            now_iso,
            json_buckets,
            ai_credits=ai_credits_val,
            usage_stats=usage_stats,
            all_sessions=all_sessions,
        )

    except HomeAssistantUnreachableError as exc:
        _LOGGER.warning("Home Assistant became unreachable during sync (%s). Aborting remaining updates.", exc)
        return False

    _LOGGER.info("Successfully synced %d Antigravity quota sensors to Home Assistant.", synced_count)
    return synced_count > 0


# ---------------------------------------------------------------------------
# Signal Handling & Daemon Entrypoint
# ---------------------------------------------------------------------------

def _sig_handler(signum: int, frame: Any) -> None:
    sig_name = signal.Signals(signum).name
    _LOGGER.info("Received %s. Initiating clean graceful shutdown...", sig_name)
    SHUTDOWN_EVENT.set()


def main() -> None:
    """CLI entrypoint."""
    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    parser = argparse.ArgumentParser(description="Sync Antigravity Quotas to Home Assistant")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument("--ha-url", help="Home Assistant base URL")
    parser.add_argument("--ha-token", help="Home Assistant Long-Lived Access Token")
    parser.add_argument("--interval", type=int, help="Sync interval in seconds (default 60)")
    parser.add_argument(
        "--json-port",
        type=int,
        help="Port for read-only /quota.json feed (0 to disable, default 8787)",
    )
    parser.add_argument("--once", action="store_true", help="Run sync once and exit")
    parser.add_argument(
        "--cleanup-ghosts",
        action="store_true",
        help="Purge unavailable sensors left over from old vibe-coded sessions",
    )
    args = parser.parse_args()

    default_url, default_token, default_interval = get_config()
    default_json_port, json_token = get_json_server_config()
    ha_url = (args.ha_url or default_url).rstrip("/")
    ha_token = args.ha_token or default_token
    interval = args.interval or default_interval
    json_port = default_json_port if args.json_port is None else args.json_port

    if not ha_token:
        _LOGGER.error("Missing HA_TOKEN. Provide via env or .env file.")
        sys.exit(1)

    client = HomeAssistantClient(ha_url, ha_token)

    if args.cleanup_ghosts:
        _LOGGER.info("Cleaning up unavailable ghost entities from previous sessions...")
        deleted = cleanup_vibe_coded_ghost_sensors(client)
        _LOGGER.info("Cleanup complete. Removed %d ghost entities.", deleted)

    if args.once:
        success = sync_once(client)
        sys.exit(0 if success else 1)

    json_server: ThreadingHTTPServer | None = None
    if json_port > 0:
        try:
            json_server = start_quota_http_server(json_port, json_token)
        except OSError as exc:
            _LOGGER.warning("Could not start KWGT JSON server on port %d: %s", json_port, exc)

    sd_notify("READY=1")
    _LOGGER.info(
        "Starting Antigravity -> Home Assistant quota sync daemon (interval: %ds, target: %s)",
        interval,
        ha_url,
    )

    ha_was_offline = False

    while not SHUTDOWN_EVENT.is_set():
        cycle_start = time.monotonic()
        try:
            success = sync_once(client)
            if success and ha_was_offline:
                _LOGGER.info("Home Assistant connection restored.")
                ha_was_offline = False
            elif not success and not ha_was_offline:
                ha_was_offline = True
        except HomeAssistantAuthError as err:
            _LOGGER.critical("Authentication failed: %s. Pausing for 300s.", err)
            for _ in range(30):
                if SHUTDOWN_EVENT.wait(10):
                    break
                sd_notify("WATCHDOG=1")
            continue
        except Exception as exc:
            _LOGGER.error("Error during sync cycle: %s", exc)

        sd_notify("WATCHDOG=1")

        elapsed = time.monotonic() - cycle_start
        sleep_duration = max(1.0, interval - elapsed)
        SHUTDOWN_EVENT.wait(timeout=sleep_duration)

    if json_server is not None:
        json_server.shutdown()
        json_server.server_close()

    sd_notify("STOPPING=1")
    _LOGGER.info("Antigravity sync daemon stopped cleanly.")


if __name__ == "__main__":
    main()
