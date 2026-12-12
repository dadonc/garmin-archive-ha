"""Read the household summary API and reconcile completed Garmin days into Recorder."""

import asyncio
import logging
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite

from aiohttp import ClientError
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.const import Platform
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .insights import analyse, bedrooms
from .metrics import DOMAIN, METRICS, TEXT

_LOGGER = logging.getLogger(__name__)


async def read(hass, config, endpoint):
    host = config["host"]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", host):
        raise ValueError("Invalid archive hostname")
    async with (
        asyncio.timeout(60),
        async_get_clientsession(hass).get(
            f"http://{host}:8098/v1/{endpoint}",
            headers={"Authorization": "Bearer " + config["token"]},
            allow_redirects=False,
            raise_for_status=True,
        ) as response,
    ):
        return await response.json()


HOUSEHOLD = {
    "steps_today",
    "step_goal",
    "distance_today",
    "active_minutes",
    "sleep_hours",
    "workouts_all",
    "workout_minutes_all",
    "workout_km_all",
}


def selected(options):
    profile = options.get("profile", "personal")
    allow = {"personal": set(METRICS), "household": HOUSEHOLD}.get(profile, set())
    return allow - set(options.get("exclude", []))


def bounds(label, zone):
    day = date.fromisoformat(label)
    return tuple(
        datetime.combine(d, time.min, zone).astimezone(UTC)
        for d in (day, day + timedelta(days=1))
    )


def series(days, previous, timezone):
    """Correct means individually, and cumulative sums only along the affected metric."""
    totals = defaultdict(float)
    changed = set()
    pending: dict[str, list[StatisticData]] = defaultdict(list)
    clear = []
    for label in sorted(previous.keys() | days.keys()):
        old = previous.get(label, {})
        row = days.get(label, {})
        start, end = bounds(label, timezone)
        stamp = end - timedelta(hours=1)
        missing = (old.keys() - row.keys()) & METRICS.keys()
        if missing:
            clear.append(([f"{DOMAIN}:{key}" for key in sorted(missing)], start, end))
            changed.update(missing)
        for key, value in row.items():
            if key not in METRICS:
                continue
            if METRICS[key][2]:
                if old.get(key) != value:
                    changed.add(key)
                if key in changed:
                    pending[key].append({"start": start, "sum": totals[key]})
                totals[key] += value
                if key in changed:
                    pending[key].append(
                        {"start": stamp, "state": value, "sum": totals[key]}
                    )
            elif old.get(key) != value:
                pending[key].append(
                    {
                        "start": stamp,
                        "mean": value,
                        "min": value,
                        "max": value,
                        "mean_weight": 1,
                    }
                )
    return clear, pending


def existing(hass, labels, allowed, zone):
    """Migrate the old per-day hash cache without mistaking hidden fields for withdrawals."""
    previous = defaultdict(dict)
    if not labels:
        return previous
    keys = sorted(allowed - TEXT)
    for offset in range(0, len(keys), 24):
        ids = {f"{DOMAIN}:{key}" for key in keys[offset : offset + 24]}
        result = statistics_during_period(
            hass,
            bounds(min(labels), zone)[0],
            bounds(max(labels), zone)[1],
            ids,
            "hour",
            None,
            {"mean", "state"},
        )
        for identifier, rows in result.items():
            key = identifier.split(":", 1)[1]
            for row in rows:
                if "start" not in row:
                    continue
                label = str(datetime.fromtimestamp(row["start"], zone).date())
                value = row.get("state" if METRICS[key][2] else "mean")
                if value is not None:
                    previous[label][key] = value
    return previous


def apply_delta(previous, history, allowed, today):
    days = {} if history["full"] else previous.copy()
    keys = allowed - TEXT
    if "sleep_hours" in allowed:
        keys = keys | {"_start", "_end"}
    for row in history["days"]:
        label = row["day"]
        if date.fromisoformat(label) >= today:
            raise ValueError("Incomplete day in archive")
        if row["metrics"] is None:
            days.pop(label, None)
        else:
            days[label] = {
                key: value
                for key, value in row["metrics"].items()
                if key in keys and type(value) in (float, int) and isfinite(value)
            }
    return days


def submit(hass, clear, pending):
    for ids, start, end in clear:
        get_instance(hass).async_clear_statistics(ids, start_time=start, end_time=end)
    for key, points in pending.items():
        name, unit, is_total = METRICS[key]
        metadata: StatisticMetaData = {
            "source": DOMAIN,
            "statistic_id": f"{DOMAIN}:{key}",
            "name": f"Garmin · {name}",
            "unit_of_measurement": unit,
            "unit_class": {
                "km": "distance",
                "min": "duration",
                "ms": "duration",
                "h": "duration",
            }.get(unit or ""),
            "has_sum": is_total,
            "mean_type": StatisticMeanType.NONE
            if is_total
            else StatisticMeanType.ARITHMETIC,
        }
        for offset in range(0, len(points), 300):
            async_add_external_statistics(hass, metadata, points[offset : offset + 300])


class ArchiveCoordinator(DataUpdateCoordinator[dict]):
    publication: Callable[[], dict]
    history_task: asyncio.Task | None = None


async def async_setup_entry(hass, entry):
    allowed = selected(entry.options)
    store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
    cache = await store.async_load() or {}
    task = None
    last = {"history_status": "Ausstehend" if allowed else "Deaktiviert"}

    async def reconcile(current) -> None:
        nonlocal cache, last
        try:
            today = date.fromisoformat(current["day"])
            zone = dt_util.get_default_time_zone()
            recorder = get_instance(hass)
            same = cache.get("keys") == sorted(allowed)
            cursor = cache.get("cursor", "") if same else ""
            history = await read(hass, entry.data, "history?cursor=" + cursor)
            if history.get("full") and not history.get("days") and cache:
                raise ValueError("Empty archive during recovery")
            if not history["full"] and not cursor:
                raise ValueError("Missing baseline")
            previous = cache.get("days", {})
            days = apply_delta(previous, history, allowed, today)
            if not same:
                labels = set(days) | set(previous)
                if "days" not in cache:
                    labels.update(cache)
                previous = await recorder.async_add_executor_job(
                    existing, hass, labels, allowed, zone
                )
            if history["full"] or history["days"]:
                clear, pending = await recorder.async_add_executor_job(
                    series, days, previous, zone
                )
                submit(hass, clear, pending)
                if clear or pending:
                    await recorder.async_block_till_done()
            rooms = (
                bedrooms(hass, entry.options)
                if "sleep_hours" in allowed
                and entry.options.get("profile", "personal") == "personal"
                else {}
            )
            insights, nights = await recorder.async_add_executor_job(
                analyse, hass, days, current, rooms, cache.get("nights", {}), zone
            )
            updated = {
                "keys": sorted(allowed),
                "days": days,
                "cursor": history["cursor"],
                "nights": nights,
            }
            if updated != cache:
                await store.async_save(updated)
                cache = updated
            last = {"history_status": "Aktuell", "insights": insights}
        except Exception as err:  # noqa: BLE001 - isolate historical failures from current values
            _LOGGER.warning("Garmin history delayed (%s)", type(err).__name__)
            last = {"history_status": "Wiederholung"}
        coordinator.async_update_listeners()

    async def refresh():
        nonlocal task
        try:
            current = await read(hass, entry.data, "current")
            for part in ("metrics", "observed", "latest"):
                current[part] = {
                    key: v for key, v in current.get(part, {}).items() if key in allowed
                }
            if "sleep_hours" not in allowed:
                current.pop("night", None)
            elif "sleep_score" not in allowed:
                current.get("night", {}).pop("score", None)
            if allowed and hass.is_running and (task is None or task.done()):
                task = entry.async_create_background_task(
                    hass, reconcile(current), "Garmin history"
                )
                coordinator.history_task = task
            return current
        except (ClientError, TimeoutError, KeyError, ValueError) as err:
            raise UpdateFailed(
                f"Garmin archive unavailable ({type(err).__name__})"
            ) from err

    coordinator = ArchiveCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        config_entry=entry,
        update_method=refresh,
        update_interval=timedelta(minutes=10),
    )
    coordinator.publication = lambda: last
    coordinator.history_task = None
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
    if not hass.is_running:

        async def catch_up(_hass):
            await coordinator.async_refresh()

        entry.async_on_unload(async_at_started(hass, catch_up))
    return True


async def reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR])
