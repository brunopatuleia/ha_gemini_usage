"""
Gemini Usage Monitor — Home Assistant custom integration entry point.

This module is loaded by Home Assistant when the integration is first set up
and whenever a config entry is loaded at startup.  Its responsibilities are:

1. **Read poll intervals** from ``ConfigEntry.options`` (preferred) or
   ``ConfigEntry.data`` (set during initial config flow), falling back to the
   defaults defined in ``const.py``.

2. **Instantiate the coordinator** (``GeminiUsageCoordinator``) with the
   resolved intervals and perform the first data refresh.  HA waits for this
   refresh to complete before marking the integration as ready; if it fails
   the integration will be put into a retry loop rather than crashing.

3. **Store the coordinator** in ``hass.data[DOMAIN][entry.entry_id]`` so that
   platform modules (``sensor.py``) can retrieve it without circular imports.

4. **Forward platform setup** to the ``sensor`` platform, which registers all
   sensor entities.

5. **Register an options listener** so that changes made via the UI options
   flow (changing a poll interval, rotating an API key, etc.) automatically
   trigger a full reload of the integration — ensuring the new settings take
   effect immediately without a full HA restart.

Lifecycle
---------
- ``async_setup_entry``   called on startup / after options change
- ``async_unload_entry``  called on removal / before reload
- ``async_reload_entry``  registered as the options-change listener;
                          calls unload then setup
"""
from __future__ import annotations

import logging
from datetime import timedelta

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_GCP_INTERVAL,
    CONF_LOCAL_INTERVAL,
    CONF_RATE_LIMIT_INTERVAL,
    DEFAULT_GCP_INTERVAL,
    DEFAULT_LOCAL_INTERVAL,
    DEFAULT_RATE_LIMIT_INTERVAL,
    DOMAIN,
    PLATFORMS,
    WEBHOOK_ID_ANTIGRAVITY,
)
from .coordinator import GeminiUsageCoordinator


_LOGGER = logging.getLogger(__name__)


class AntigravityQuotaJsonView(HomeAssistantView):
    """Read-only JSON endpoint for Android KWGT widgets."""

    url = "/api/gemini_usage/quota.json"
    name = "api:gemini_usage:quota_json"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        """Return current Antigravity quota states as compact JSON."""
        hass: HomeAssistant = request.app["hass"]

        def _state_val(entity_id: str, default: str = "") -> str:
            st = hass.states.get(entity_id)
            return st.state if st is not None else default

        def _num_val(entity_id: str, default: float = 0.0) -> float:
            try:
                return float(_state_val(entity_id, str(default)))
            except (ValueError, TypeError):
                return default

        status_state = hass.states.get("sensor.antigravity_quota_status")
        status_val = status_state.state if status_state else "Unknown"
        last_synced = status_state.attributes.get("last_synced") if status_state else None

        bucket_keys = [
            "gemini_5h",
            "gemini_weekly",
            "claude_gpt_5h",
            "claude_gpt_weekly",
        ]
        for st in hass.states.async_all("sensor"):
            eid = st.entity_id
            if (
                eid.startswith("sensor.antigravity_")
                and eid.endswith("_used")
                and st.state not in ("unknown", "unavailable", "")
            ):
                key = eid[len("sensor.antigravity_") : -len("_used")]
                if key and key not in bucket_keys:
                    bucket_keys.append(key)

        buckets: dict[str, dict] = {}
        for key in bucket_keys:
            used_exact = round(_num_val(f"sensor.antigravity_{key}_used"), 1)
            proj_exact = round(_num_val(f"sensor.antigravity_{key}_projected"), 1)
            rem_exact = round(_num_val(f"sensor.antigravity_{key}_remaining"), 1)
            buckets[key] = {
                "used": round(used_exact),
                "used_exact": used_exact,
                "remaining": round(rem_exact),
                "projected": round(proj_exact),
                "projected_exact": proj_exact,
                "resets_in": _state_val(f"sensor.antigravity_{key}_resets_in", "Unknown"),
                "runway": _state_val(f"sensor.antigravity_{key}_runway", "Unknown"),
                "pace": _state_val(f"sensor.antigravity_{key}_pace", "Unknown"),
                "risk": _state_val(f"binary_sensor.antigravity_{key}_over_quota_risk") == "on",
            }

        payload: dict = {
            "status": status_val,
            "last_synced": last_synced,
            "buckets": buckets,
        }
        credits_state = hass.states.get("sensor.antigravity_ai_credits")
        if credits_state is not None and credits_state.state not in ("unknown", "unavailable", ""):
            try:
                payload["ai_credits"] = int(round(float(credits_state.state)))
            except (ValueError, TypeError):
                pass

        tok_today_st = hass.states.get("sensor.antigravity_tokens_today")
        time_today_st = hass.states.get("sensor.antigravity_usage_time_today")
        if tok_today_st is not None or time_today_st is not None:
            payload["usage"] = {
                "tokens_today": int(round(_num_val("sensor.antigravity_tokens_today"))),
                "tokens_7d": int(round(_num_val("sensor.antigravity_tokens_7d"))),
                "tokens_month": int(round(_num_val("sensor.antigravity_tokens_month"))),
                "tokens_total": int(round(_num_val("sensor.antigravity_tokens_total"))),
                "usage_minutes_today": round(_num_val("sensor.antigravity_usage_time_today"), 1),
                "usage_formatted_today": (
                    time_today_st.attributes.get("formatted", "0m") if time_today_st else "0m"
                ),
                "usage_minutes_7d": round(_num_val("sensor.antigravity_usage_time_7d"), 1),
                "sessions_today": (
                    time_today_st.attributes.get("sessions", 0) if time_today_st else 0
                ),
            }

        return self.json(
            payload,
            headers={"Cache-Control": "no-store"},
        )


class AntigravityTimeLogsJsonView(HomeAssistantView):
    """Read-only JSON endpoint returning recent Antigravity session time logs and daily summaries."""

    url = "/api/gemini_usage/timelogs.json"
    name = "api:gemini_usage:timelogs_json"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        """Return recent sessions and daily logs from sensor.antigravity_last_session."""
        hass: HomeAssistant = request.app["hass"]
        last_st = hass.states.get("sensor.antigravity_last_session")
        if last_st is None:
            return self.json(
                {"sessions": [], "daily_logs": [], "total_sessions_logged": 0},
                headers={"Cache-Control": "no-store"},
            )
        attrs = last_st.attributes
        return self.json(
            {
                "last_session": last_st.state,
                "total_sessions_logged": attrs.get("total_sessions_logged", 0),
                "sessions": attrs.get("recent_sessions", []),
                "daily_logs": attrs.get("daily_logs", []),
                "last_synced": attrs.get("last_synced"),
            },
            headers={"Cache-Control": "no-store"},
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Gemini Usage Monitor from a config entry.

    Called by HA on initial setup and after each reload.

    The coordinator's ``update_interval`` (the frequency at which HA *wakes*
    the coordinator) is set to the **minimum** of the three source-specific
    intervals so that no source is starved.  Each source then tracks its own
    last-fetch timestamp and only runs when its own interval has elapsed.

    Args:
        hass:  The Home Assistant instance.
        entry: The ``ConfigEntry`` created by the config flow.

    Returns:
        ``True`` on success.  Raising ``ConfigEntryNotReady`` inside
        ``coordinator.async_config_entry_first_refresh()`` will cause HA to
        retry automatically.
    """
    # Options take priority over the original data values so that the user
    # can change intervals at runtime without re-running the config flow.
    rate_limit_interval: int = entry.options.get(
        CONF_RATE_LIMIT_INTERVAL,
        entry.data.get(CONF_RATE_LIMIT_INTERVAL, DEFAULT_RATE_LIMIT_INTERVAL),
    )
    gcp_interval: int = entry.options.get(
        CONF_GCP_INTERVAL,
        entry.data.get(CONF_GCP_INTERVAL, DEFAULT_GCP_INTERVAL),
    )
    local_interval: int = entry.options.get(
        CONF_LOCAL_INTERVAL,
        entry.data.get(CONF_LOCAL_INTERVAL, DEFAULT_LOCAL_INTERVAL),
    )

    coordinator = GeminiUsageCoordinator(
        hass=hass,
        entry=entry,
        # Wake the coordinator as often as the fastest source needs it.
        update_interval=timedelta(seconds=min(rate_limit_interval, gcp_interval, local_interval)),
        rate_limit_interval=rate_limit_interval,
        gcp_interval=gcp_interval,
        local_interval=local_interval,
    )

    # Block until the first fetch completes (or raises ConfigEntryNotReady).
    # This populates coordinator.data so that sensor entities can read their
    # initial state synchronously during platform setup.
    await coordinator.async_config_entry_first_refresh()

    # Modern HA Core: store coordinator on entry.runtime_data
    entry.runtime_data = coordinator
    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data[entry.entry_id] = coordinator

    if not domain_data.get("_quota_json_view_registered"):
        hass.http.register_view(AntigravityQuotaJsonView())
        hass.http.register_view(AntigravityTimeLogsJsonView())
        domain_data["_quota_json_view_registered"] = True

    # Tell HA to set up our sensor platform.  HA calls sensor.async_setup_entry
    # for each platform listed here.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register Webhook for Antigravity Quota push updates
    async def async_handle_antigravity_webhook(hass: HomeAssistant, webhook_id: str, request) -> None:
        """Handle incoming Antigravity quota updates via webhook."""
        try:
            data = await request.json()
        except Exception as exc:
            _LOGGER.warning("Invalid JSON received on Antigravity webhook: %s", exc)
            return

        if not isinstance(data, dict):
            _LOGGER.warning("Invalid payload received on Antigravity webhook: expected JSON object")
            return

        target_coordinator: GeminiUsageCoordinator | None = getattr(entry, "runtime_data", None) or hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if target_coordinator:
            await target_coordinator.async_update_antigravity_data(data)

    try:
        from homeassistant.components import webhook
        webhook.async_register(
            hass,
            DOMAIN,
            "Antigravity Quotas",
            WEBHOOK_ID_ANTIGRAVITY,
            async_handle_antigravity_webhook,
        )
    except Exception as exc:
        _LOGGER.debug("Webhook registration note: %s", exc)

    # Register async_reload_entry as the options-change listener.  HA calls
    # it whenever the user saves changes in the options flow UI.
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry and clean up all associated resources.

    Called by HA when:
    - The user removes the integration via the UI.
    - A reload is triggered (by ``async_reload_entry``).

    Forwards the unload to each registered platform so entity state is
    cleaned up, then removes the coordinator from ``hass.data``.

    Args:
        hass:  The Home Assistant instance.
        entry: The config entry being unloaded.

    Returns:
        ``True`` if all platforms unloaded successfully.
    """
    try:
        from homeassistant.components import webhook
        webhook.async_unregister(hass, WEBHOOK_ID_ANTIGRAVITY)
    except Exception:
        pass

    target_coordinator: GeminiUsageCoordinator | None = getattr(entry, "runtime_data", None) or hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if target_coordinator:
        target_coordinator._webhook_active = False

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok and DOMAIN in hass.data:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the integration after an options change.

    Delegates cleanly to Home Assistant Core's config entry state machine.
    """
    await hass.config_entries.async_reload(entry.entry_id)
