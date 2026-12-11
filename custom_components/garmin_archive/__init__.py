"""Read the household summary API and reconcile completed Garmin days into Recorder."""

import asyncio
import hashlib
import json
import logging
import re
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from math import isfinite

from aiohttp import ClientError
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.const import Platform
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .metrics import DOMAIN, METRICS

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


def series(days, previous, timezone):
    """Emit the changed suffix; a correction to yesterday also changes later cumulative totals."""
    fingerprints = {}
    changed = False
    totals = defaultdict(float)
    pending: dict[str, list[StatisticData]] = defaultdict(list)
    for row in days:
        label, metrics = row["day"], row["metrics"]
        fingerprint = hashlib.sha256(
            json.dumps(metrics, sort_keys=True).encode()
        ).hexdigest()
        fingerprints[label] = fingerprint
        changed |= previous.get(label) != fingerprint
        day = date.fromisoformat(label)
        # Last local hour belongs to this calendar day at both Berlin DST transitions.
        end = datetime.combine(day + timedelta(days=1), time.min, timezone).astimezone(
            UTC
        )
        stamp = end - timedelta(hours=1)
        for key, value in metrics.items():
            if (
                key not in METRICS
                or not isinstance(value, (int, float))
                or not isfinite(value)
            ):
                continue
            if METRICS[key][2]:
                if changed:
                    pending[key].append(
                        {
                            "start": datetime.combine(
                                day, time.min, timezone
                            ).astimezone(UTC),
                            "sum": totals[key],
                        }
                    )
                totals[key] += value
                if changed:
                    pending[key].append(
                        {"start": stamp, "state": value, "sum": totals[key]}
                    )
            elif changed:
                pending[key].append(
                    {
                        "start": stamp,
                        "mean": value,
                        "min": value,
                        "max": value,
                        "mean_weight": 1,
                    }
                )
    return fingerprints, pending


async def async_setup_entry(hass, entry):
    store = Store[dict[str, str]](hass, 1, f"{DOMAIN}.{entry.entry_id}")
    previous = await store.async_load() or {}

    async def refresh():
        nonlocal previous
        try:
            current = await read(hass, entry.data, "current")
            if not hass.is_running:
                return current
            history = await read(hass, entry.data, "history")
            hashes, pending = series(
                history["days"], previous, dt_util.get_default_time_zone()
            )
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
                    async_add_external_statistics(
                        hass, metadata, points[offset : offset + 300]
                    )
            if hashes != previous:
                await get_instance(hass).async_block_till_done()
                await store.async_save(hashes)
                previous = hashes
            return current
        except (ClientError, TimeoutError, KeyError, ValueError) as err:
            raise UpdateFailed(
                f"Garmin archive unavailable ({type(err).__name__})"
            ) from err

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=DOMAIN,
        config_entry=entry,
        update_method=refresh,
        update_interval=timedelta(minutes=10),
    )
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
    if not hass.is_running:

        async def catch_up(_hass):
            await coordinator.async_refresh()

        entry.async_on_unload(async_at_started(hass, catch_up))
    return True


async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR])
