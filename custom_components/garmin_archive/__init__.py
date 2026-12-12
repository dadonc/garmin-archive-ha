"""Read the household summary API and reconcile completed Garmin days into Recorder."""

import asyncio
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, time, timedelta
from math import isclose, isfinite

from aiohttp import ClientError
from homeassistant.components import persistent_notification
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


class UnsafeWithdrawal(Exception):
    """The incoming history could be an incomplete restore."""


def protect(previous, days, allowed):
    """Account for both missing dates and disappearance of one measurement."""
    keys = allowed - TEXT
    removed = Counter()
    affected = 0
    for label, row in previous.items():
        missing = (row.keys() & keys) - days.get(label, {}).keys()
        if missing:
            removed.update(missing)
            affected += 1
    if affected > 7 or (affected >= 2 and affected * 5 >= len(previous)):
        raise UnsafeWithdrawal
    for key, count in removed.items():
        if count >= 2 and count * 5 >= sum(key in row for row in previous.values()):
            raise UnsafeWithdrawal


def existing(hass, labels, allowed, zone):
    """Check actual hourly values, including both endpoints of each daily total."""
    previous = defaultdict(dict)
    if not labels:
        return previous
    keys = sorted(allowed - TEXT)
    start, end = bounds(min(labels), zone)[0], bounds(max(labels), zone)[1]
    for offset in range(0, len(keys), 24):
        ids = {f"{DOMAIN}:{key}" for key in keys[offset : offset + 24]}
        result = statistics_during_period(
            hass, start, end, ids, "hour", None, {"mean", "state", "sum"}
        )
        for identifier, rows in result.items():
            key = identifier.split(":", 1)[1]
            total = 0.0
            opened = None
            for row in rows:
                if "start" not in row:
                    continue
                stamp = datetime.fromtimestamp(row["start"], zone)
                label = str(stamp.date())
                if not METRICS[key][2]:
                    if stamp.hour == 23 and row.get("mean") is not None:
                        previous[label][key] = row.get("mean")
                    continue
                value = row.get("sum")
                if stamp.hour == 0:
                    previous[label][key] = None
                    opened = (
                        label
                        if value is not None and isclose(value, total, abs_tol=1e-6)
                        else None
                    )
                elif stamp.hour == 23:
                    amount = row.get("state")
                    total += amount or 0
                    valid = (
                        opened == label
                        and value is not None
                        and isclose(value, total, abs_tol=1e-6)
                    )
                    previous[label][key] = amount if valid else None
    return previous


def reconcile_plan(hass, days, previous, allowed, zone, audit, rebuild, legacy):
    protect(previous, days, allowed)
    if audit:
        labels = set(days) | set(previous) | set(legacy)
        previous = existing(hass, labels, allowed, zone)
        protect(previous, days, allowed)
    clear, pending = series(days, previous, zone)
    if rebuild:
        _, pending = series(days, {}, zone)
    return clear, pending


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


def watch_alert(hass, status, hours, active):
    """Raise one local notification per outage, and clear it after recovery."""
    stamp = status.get("last_watch")
    if hours and (not stamp or not status.get("last_connection")):
        return active
    overdue = False
    if hours:
        try:
            overdue = datetime.now(UTC) - datetime.fromisoformat(stamp) >= timedelta(
                hours=hours
            )
        except ValueError, TypeError:
            return active
    if overdue and not active:
        persistent_notification.async_create(
            hass,
            f"Seit mindestens {hours} Stunden fehlen neue Messwerte der Uhr. Bitte die Synchronisierung in Garmin Connect und den Archivstatus prüfen.",
            "Garmin · Uhr prüfen",
            "garmin_archive_watch",
        )
    elif not overdue and active:
        persistent_notification.async_dismiss(hass, "garmin_archive_watch")
    return overdue


class ArchiveCoordinator(DataUpdateCoordinator[dict]):
    publication: Callable[[], dict]
    rebuild: Callable[[], Awaitable[None]]
    history_task: asyncio.Task | None = None


async def async_setup_entry(hass, entry):
    allowed = selected(entry.options)
    store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
    cache = await store.async_load() or {}
    task = None
    alert_hours = (
        int(entry.options.get("watch_hours", "12"))
        if entry.options.get("profile") != "archive"
        else 0
    )
    alert_active = False
    persistent_notification.async_dismiss(hass, "garmin_archive_watch")
    last = {"history_status": "Ausstehend" if allowed else "Deaktiviert"}

    lock = asyncio.Lock()
    audited = None

    async def reconcile(current, *, rebuild=False) -> None:
        async with lock:
            await reconcile_locked(current, rebuild)
        coordinator.async_update_listeners()

    async def reconcile_locked(current, rebuild):
        nonlocal cache, last, audited
        try:
            today = date.fromisoformat(current["day"])
            zone = dt_util.get_default_time_zone()
            recorder = get_instance(hass)
            same = cache.get("keys") == sorted(allowed)
            audit = rebuild or not same or audited != today
            cursor = cache.get("cursor", "") if not audit else ""
            history = await read(hass, entry.data, "history?cursor=" + cursor)
            if history.get("full") and not history.get("days") and cache:
                raise UnsafeWithdrawal
            if not history["full"] and not cursor:
                raise ValueError("Missing baseline")
            previous = cache.get("days", {})
            days = apply_delta(previous, history, allowed, today)
            audit = audit or history["full"]
            if audit or history["days"]:
                clear, pending = await recorder.async_add_executor_job(
                    reconcile_plan,
                    hass,
                    days,
                    previous,
                    allowed,
                    zone,
                    audit,
                    rebuild,
                    () if "days" in cache else cache.keys(),
                )
                submit(hass, clear, pending)
                if clear or pending:
                    await recorder.async_block_till_done()
                    if audit:
                        remaining = await recorder.async_add_executor_job(
                            reconcile_plan,
                            hass,
                            days,
                            previous,
                            allowed,
                            zone,
                            True,
                            False,
                            () if "days" in cache else cache.keys(),
                        )
                        if any(remaining):
                            raise ValueError("Recorder verification pending")
                if audit:
                    audited = today
            rooms = (
                bedrooms(hass, entry.options)
                if "sleep_hours" in allowed
                and entry.options.get("profile", "personal") == "personal"
                else {}
            )
            insights, nights, trends = await recorder.async_add_executor_job(
                analyse,
                hass,
                days,
                current,
                rooms,
                cache.get("nights", {})
                if entry.options.get("environment", True)
                and entry.options.get("profile", "personal") == "personal"
                else {},
                zone,
                allowed,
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
            last = {
                "history_status": "Aktuell",
                "insights": insights,
                "trends": trends,
                "audit_day": str(audited),
            }
            persistent_notification.async_dismiss(hass, "garmin_archive_recovery")
        except UnsafeWithdrawal:
            if last["history_status"] == "Wiederherstellung prüfen":
                return
            last = {"history_status": "Wiederherstellung prüfen"}
            persistent_notification.async_create(
                hass,
                "Das Archiv enthält deutlich weniger Daten. Die HA-Statistiken bleiben unverändert. Vollständigkeit des Archivs prüfen und danach die Statistiken neu aufbauen.",
                "Garmin Archiv",
                "garmin_archive_recovery",
            )
        except Exception as err:  # noqa: BLE001 - isolate historical failures from current values
            _LOGGER.warning("Garmin history delayed (%s)", type(err).__name__)
            last = {"history_status": "Wiederholung"}

    async def rebuild_statistics():
        await reconcile(coordinator.data, rebuild=True)

    async def refresh():
        nonlocal task, alert_active
        try:
            current = await read(hass, entry.data, "current")
            alert_active = watch_alert(
                hass, current["status"], alert_hours, alert_active
            )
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
    coordinator.rebuild = rebuild_statistics
    coordinator.history_task = None
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(reload_entry))
    await hass.config_entries.async_forward_entry_setups(
        entry, [Platform.SENSOR, Platform.BUTTON]
    )
    if not hass.is_running:

        async def catch_up(_hass):
            await coordinator.async_refresh()

        entry.async_on_unload(async_at_started(hass, catch_up))
    return True


async def reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(
        entry, [Platform.SENSOR, Platform.BUTTON]
    )
