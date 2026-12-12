"""Read the household summary API and reconcile completed Garmin days into Recorder."""

import asyncio
import contextlib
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


SYNC_LABELS = {
    "app": "Archiv nicht erreichbar",
    "collector": "Datensammler prüfen",
    "login": "Anmeldung erforderlich",
    "cloud": "Garmin Connect prüfen",
    "daily": "Tagesdaten fehlen",
    "waiting": "Warte auf Daten",
    "watch": "Warte auf Uhr",
    "unknown_upload": "Geräteupload unbekannt",
    "measurements": "Messwerte ausstehend",
    "summary": "Tagesbericht verzögert",
    "ok": "Aktuell",
}
STALE_HELP = {
    "watch": "Uhr prüfen. Der letzte Geräteupload liegt ebenfalls zurück. Bei getragener Uhr die Synchronisierung in Garmin Connect prüfen.",
    "unknown_upload": "Der Zeitpunkt des Geräteuploads ist unbekannt. Die Kontosynchronisierung kann von einem anderen Gerät stammen.",
    "measurements": "Es gibt einen neueren Geräteupload. In Garmin Connect prüfen, ob er neue Messwerte enthält.",
    "summary": "Der Tagesbericht ist älter als der Geräteupload. Den nächsten Abgleich mit Garmin Connect abwarten.",
}
SYNC_HELP = {
    "app": "Home Assistant erhält keine Antwort vom Archiv. App-Status und lokale Verbindung prüfen.",
    "collector": "Der Datensammler meldet einen Fehler oder bleibt aus. Protokoll der Garmin-App prüfen.",
    "login": "Bitte die Anmeldung bei Garmin Connect im Archiv prüfen.",
    "cloud": "Der Datensammler erreicht Garmin Connect nicht zuverlässig. Verbindung und Abruflimits prüfen.",
    "daily": "Garmin Connect ist erreichbar, aber die Tagesdaten fehlen. Den Tagesabruf im Archiv prüfen.",
}


class ArchiveAlerts:
    """Keep one local notification per issue, including across entry setup retries."""

    def __init__(self):
        self.active = {}
        self.pending = {}

    def update(self, hass, key, reason, title="", message="", *, delay=False):
        if reason and delay and self.pending.get(key) != reason:
            self.pending[key] = reason
            # A watch warning must not linger when a different stage is failing.
            reason = None
        else:
            self.pending[key] = reason
        if self.active.get(key) == reason:
            return
        identifier = f"{DOMAIN}_{key}"
        if reason:
            persistent_notification.async_create(
                hass, message, "Garmin · " + title, identifier
            )
        else:
            persistent_notification.async_dismiss(hass, identifier)
        self.active[key] = reason

    def check(self, hass, status, hours, enabled):
        if not enabled:
            for key in ("watch", "storage", "integrity"):
                self.update(hass, key, None)
            return
        reason = "app" if status is None else status.get("sync_reason", "waiting")
        issue = reason if hours and reason in SYNC_HELP else None
        if issue:
            self.update(
                hass, "watch", issue, SYNC_LABELS[issue], SYNC_HELP[issue], delay=True
            )
        else:
            overdue = False
            if (
                hours
                and (reason in STALE_HELP or reason == "ok")
                and status
                and status.get("last_watch")
            ):
                with contextlib.suppress(TypeError, ValueError):
                    overdue = datetime.now(UTC) - datetime.fromisoformat(
                        status["last_watch"]
                    ) >= timedelta(hours=hours)
            self.update(
                hass,
                "watch",
                (reason, hours) if overdue else None,
                "Uhr prüfen"
                if reason == "watch"
                else SYNC_LABELS.get(reason, "Messwerte prüfen"),
                f"Seit mindestens {hours} Stunden fehlen neue Messwerte. "
                + STALE_HELP.get(reason, ""),
            )
        if status is None:
            return
        disk = status.get("storage_state")
        self.update(
            hass,
            "storage",
            disk if disk and disk != "OK" else None,
            "Speicher prüfen",
            "Der freie Platz reicht nicht für Speicherreserve und Update-Puffer. Vor Import oder Update freien Platz prüfen.",
            delay=disk == "Vor Update Platz prüfen",
        )
        integrity = status.get("integrity_status")
        report = status.get("integrity", {})
        self.update(
            hass,
            "integrity",
            integrity
            if integrity
            in (
                "Originale fehlen",
                "Prüfsummenfehler",
                "Prüfung überfällig",
                "Prüfung fehlgeschlagen",
            )
            else None,
            "Originaldateien prüfen",
            f"{integrity}. {report.get('missing', 0)} fehlende Dateien und {report.get('mismatches', 0)} Prüfsummenfehler. Sicherung und Quellen prüfen.",
        )


class ArchiveCoordinator(DataUpdateCoordinator[dict]):
    publication: Callable[[], dict]
    rebuild: Callable[[], Awaitable[None]]
    history_task: asyncio.Task | None = None


def recent_changes(cache, days, allowed, today, stamp):
    """Compare accepted daily snapshots, excluding new days and profile changes."""
    if not cache.get("days") or cache.get("keys") != sorted(allowed):
        return []
    before = cache["days"]
    limit = 12
    records = []
    numeric = allowed - TEXT
    cutoff = cache.get("through", max(before))
    for label in sorted(before.keys() | days.keys(), reverse=True):
        if label > cutoff or label >= str(today):
            continue
        old, new = before.get(label, {}), days.get(label, {})
        if old == new:
            continue
        for key in sorted((old.keys() | new.keys()) & numeric):
            if old.get(key) != new.get(key):
                records.append([label, key, old.get(key), new.get(key), stamp])
                if len(records) >= limit:
                    return records
    return (records + cache.get("changes", []))[:limit]


async def async_setup_entry(hass, entry):
    allowed = selected(entry.options)
    store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
    cache = await store.async_load() or {}
    task = None
    alerts = hass.data.setdefault(DOMAIN + "_alerts", ArchiveAlerts())
    alert_hours = int(entry.options.get("watch_hours", "12"))
    enabled = entry.options.get("profile") != "archive"
    last = {"history_status": "Ausstehend" if allowed else "Deaktiviert"}
    personal = entry.options.get("profile", "personal") == "personal"
    failures = 0
    last_import = cache.get("last_import") if allowed else None
    if not allowed:
        alerts.update(hass, "history", None)

    lock = asyncio.Lock()
    audited = None

    async def reconcile(current, *, rebuild=False) -> None:
        async with lock:
            await reconcile_locked(current, rebuild)
        coordinator.async_update_listeners()

    async def reconcile_locked(current, rebuild):
        nonlocal cache, last, audited, failures, last_import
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
            stamp = datetime.now(UTC).isoformat()
            changes = (
                recent_changes(cache, days, allowed, today, stamp) if personal else []
            )
            updated = {
                "keys": sorted(allowed),
                "days": days,
                "cursor": history["cursor"],
                "nights": nights,
                "through": str(today - timedelta(days=1)),
                "changes": changes,
                "last_import": stamp
                if not last_import or days != previous or not same
                else last_import,
            }
            if updated != cache:
                await store.async_save(updated)
                cache = updated
            last_import = updated["last_import"]
            failures = 0
            alerts.update(hass, "history", None)
            weekly = insights.pop("week")
            last = {
                "history_status": "Aktuell",
                "last_success": stamp,
                "last_import": last_import,
                "corrections": {
                    "rows": [
                        {
                            "day": day,
                            "name": METRICS[k][0],
                            "unit": METRICS[k][1] or "",
                            "before": a,
                            "after": b,
                            "stamp": t,
                        }
                        for day, k, a, b, t in changes
                        if k in allowed
                    ]
                },
                "week": weekly
                if entry.options.get("profile", "personal") == "personal"
                else {},
                "gaps": insights.pop("gaps"),
                "insights": insights,
                "trends": trends,
                "audit_day": str(audited),
            }
            persistent_notification.async_dismiss(hass, "garmin_archive_recovery")
        except UnsafeWithdrawal:
            failures = 0
            alerts.update(hass, "history", None)
            if last["history_status"] == "Wiederherstellung prüfen":
                return
            last = {**last, "history_status": "Wiederherstellung prüfen", "failures": 0}
            persistent_notification.async_create(
                hass,
                "Das Archiv enthält deutlich weniger Daten. Die HA-Statistiken bleiben unverändert. Vollständigkeit des Archivs prüfen und danach die Statistiken neu aufbauen.",
                "Garmin Archiv",
                "garmin_archive_recovery",
            )
        except Exception as err:  # noqa: BLE001 - isolate historical failures from current values
            _LOGGER.warning("Garmin history delayed (%s)", type(err).__name__)
            failures += 1
            last = {
                **last,
                "history_status": "Wiederholung",
                "failures": failures,
                "last_import": last_import,
            }
            if failures >= 3:
                stamp = last.get("last_success") or last_import
                when = (
                    dt_util.as_local(datetime.fromisoformat(stamp)).strftime(
                        "%d.%m.%Y um %H:%M"
                    )
                    if stamp
                    else "unbekannt"
                )
                alerts.update(
                    hass,
                    "history",
                    "delayed",
                    "HA-Statistiken verzögert",
                    f"Drei Abgleiche in Folge fehlgeschlagen. Letzter erfolgreicher Abgleich: {when}. "
                    "Aktuelle Sensoren und historische Statistiken werden getrennt verarbeitet. Recorder und Archiv prüfen. Der nächste Versuch erfolgt automatisch.",
                )

    async def rebuild_statistics():
        await reconcile(coordinator.data, rebuild=True)

    async def refresh():
        nonlocal task
        try:
            current = await read(hass, entry.data, "current")
            status = current["status"]
            signals = status.get("signals", {})
            mapping = {
                "heart_rate": "resting_heart_rate",
                "stress": "average_stress",
                "body_battery": "body_battery",
                "respiration": "sleep_respiration",
                "spo2": "spo2_latest",
                "monitoring_steps": "steps_today",
            }
            status["signals"] = {
                key: t for key, t in signals.items() if mapping.get(key) in allowed
            }
            alerts.check(hass, status, alert_hours, enabled)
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
            alerts.check(hass, None, alert_hours, enabled)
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
