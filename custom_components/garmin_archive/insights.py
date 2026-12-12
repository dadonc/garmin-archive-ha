"""Descriptive comparisons on completed local days and matched sleep windows."""

import contextlib
from datetime import UTC, date, datetime, timedelta
from math import isfinite
from statistics import StatisticsError, correlation, fmean, pstdev

from homeassistant.components.recorder.history import get_significant_states
from homeassistant.helpers import area_registry, device_registry, entity_registry

from .metrics import SPORTS
from .trends import goal, trends
from .weekly import missing_dates, report

ENVIRONMENT = {
    "temperature",
    "humidity",
    "carbon_dioxide",
    "pm25",
    "volatile_organic_compounds",
    "aqi",
    "illuminance",
}
COMPARE = (
    "steps_today",
    "distance_today",
    "active_minutes",
    "active_calories",
    "sleep_hours",
    "sleep_score",
    "overnight_hrv",
    "resting_heart_rate",
    "average_stress",
    "average_stress_awake",
    "average_stress_asleep",
    "sleep_spo2",
    "sleep_respiration",
    "skin_temp_delta",
    "health_skin_temp",
    "training_readiness",
    "workout_minutes_all",
    "ascent_m",
    "battery_gain",
)
COVERAGE = ("steps_today", "sleep_hours", "overnight_hrv", "resting_heart_rate")


def bedrooms(hass, options):
    if not options.get("environment", True):
        return {}
    entities = entity_registry.async_get(hass)
    devices = device_registry.async_get(hass)
    areas = area_registry.async_get(hass)
    selected = options.get("bedroom", [])
    found = {}
    for state in hass.states.async_all(["light", "sensor"]):
        key = state.entity_id
        kind = (
            "light"
            if key.startswith("light.")
            else state.attributes.get("device_class")
            or (
                "illuminance"
                if state.attributes.get("unit_of_measurement") == "lx"
                else None
            )
        )
        if kind not in ENVIRONMENT | {"light"}:
            continue
        if selected:
            if key not in selected:
                continue
        else:
            entity = entities.async_get(key)
            if not entity:
                continue
            if entity.entity_category is not None:
                continue
            device = devices.async_get(entity.device_id) if entity.device_id else None
            if (
                device
                and kind == "temperature"
                and "plug" in (getattr(device, "model", None) or "").casefold()
            ):
                continue
            area_id = entity.area_id or (device.area_id if device else None)
            area = areas.async_get_area(area_id) if area_id else None
            if not area or area.name.casefold() not in (
                "schlafzimmer",
                "bedroom",
                "main bedroom",
                "master bedroom",
            ):
                continue
        if kind == "temperature":
            unit = state.attributes.get("unit_of_measurement")
            if unit not in ("°C", "°F"):
                continue
            if unit == "°F":
                kind = "temperature_f"
        found[key] = str(kind)
    return found


def average(states, start, end, light):
    """Use time in each known state. An unknown interval never counts as darkness."""
    total = known = 0
    switches = 0
    previous = None
    for i, state in enumerate(states):
        at = state.last_updated.timestamp()
        if at >= end:
            break
        until = (
            min(end, states[i + 1].last_updated.timestamp())
            if i + 1 < len(states)
            else end
        )
        seconds = max(0, until - max(at, start))
        if light and start <= at < end and state.state == "on" and previous == "off":
            switches += 1
        previous = state.state
        if not seconds:
            continue
        try:
            value = {"on": 1, "off": 0}[state.state] if light else float(state.state)
        except ValueError, TypeError, KeyError:
            continue
        if isfinite(value):
            total += value * seconds
            known += seconds
    if known < 0.9 * (end - start):
        return None
    return [
        round(total / 60 if light else total / known, 3),
        switches,
        round(100 * known / (end - start)),
    ]


def matched(hass, windows, rooms, old):
    cache = {}
    batch = {}
    for label, (start, end) in windows.items():
        prior = old.get(label, {})
        if prior.get("window") != [start, end]:
            prior = {}
        values = dict(prior.get("values", {}))
        kinds = dict(prior.get("rooms", {}))
        missing = []
        for key, kind in rooms.items():
            if kinds.get(key) != kind:
                values.pop(key, None)
            if key not in values or not prior.get("complete"):
                missing.append(key)
        cache[label] = {
            "window": [start, end],
            "rooms": kinds | rooms,
            "values": values,
            "complete": label != max(windows),
        }
        if missing:
            batch[label] = missing
    if batch:
        start = min(windows[d][0] for d in batch)
        end = max(windows[d][1] for d in batch)
        history = get_significant_states(
            hass,
            datetime.fromtimestamp(start, UTC),
            datetime.fromtimestamp(end, UTC),
            sorted({key for group in batch.values() for key in group}),
            significant_changes_only=False,
            no_attributes=True,
        )
        for label, keys in batch.items():
            a, b = windows[label]
            vals = cache[label]["values"]
            for key in keys:
                reading = average(history.get(key, []), a, b, rooms[key] == "light")
                vals[key] = reading or vals.get(key)
    return cache, sorted(rooms) if cache else []


def correlations(cache, keys, records):
    result = []
    for key in keys:
        for index in range(
            2 if next(iter(cache.values()))["rooms"][key] == "light" else 1
        ):
            values = {
                day: night["values"][key]
                for day, night in cache.items()
                if night["values"][key]
            }
            row = {
                "entity": key,
                "events": bool(index),
                "n": len(values),
                "windows": len(cache),
                "coverage": round(fmean(v[2] for v in values.values()))
                if values
                else None,
            }
            for metric in ("sleep_hours", "sleep_score"):
                pairs = [
                    (v[index], records[d][metric])
                    for d, v in values.items()
                    if metric in records[d]
                ]
                coefficient = None
                if len(pairs) >= 10:
                    with contextlib.suppress(StatisticsError):
                        coefficient = round(correlation(*zip(*pairs, strict=True)), 2)
                row[metric] = [coefficient, len(pairs)]
            result.append(row)
    return result


def gain(row):
    if "body_battery_sleep_start" in row and "body_battery_sleep_end" in row:
        return row["body_battery_sleep_end"] - row["body_battery_sleep_start"]
    return None


def coverage(days, current, past, allowed):
    active = []
    missing = []
    for key in COVERAGE:
        if key not in allowed:
            missing.append("Ausgeblendet")
        elif (
            key in current["metrics"]
            or key in current.get("observed", {})
            or any(key in row for row in days.values())
        ):
            active.append(key)
            missing.append(sum(key not in row for row in past[:28]))
        else:
            missing.append("Noch nie erfasst")
    cells = []
    if active:
        for row in reversed(past[:56]):
            n = sum(key in row for key in active)
            cells.append("🟩" if n == len(active) else "🟨" if n else "⬜")
    return cells, missing


def analyse(hass, days, current, rooms, old, zone, allowed):
    today = date.fromisoformat(current["day"])
    labels = [str(today - timedelta(days=i)) for i in range(1, 366)]
    past = [dict(days.get(d, {})) for d in labels]
    for row in past:
        if (value := gain(row)) is not None:
            row["battery_gain"] = value
    output = {}
    for key in COMPARE:
        values = []
        for n in (7, 28, 90):
            group = [r[key] for r in past[:n] if key in r]
            values.append([round(fmean(group), 2) if group else None, len(group)])
        if values[-1][1]:
            output[key] = values

    hits = [goal(row) for row in past]
    streak = next((i for i, v in enumerate(hits) if not v), len(hits))
    if streak == len(hits):
        for d in sorted((d for d in days if d < labels[-1]), reverse=True):
            if d != str(today - timedelta(days=streak + 1)) or not goal(days[d]):
                break
            streak += 1
    now = current["metrics"]
    windows = {
        d: (days[d]["_start"], days[d]["_end"])
        for d in labels[:90]
        if d in days
        and "sleep_hours" in days[d]
        and days[d].get("_end", 0) > days[d].get("_start", 0) > 0
    }
    records = {d: days[d] for d in windows}
    night = current.get("night", {})
    if (
        night.get("day") == str(today)
        and night.get("start")
        and night.get("end")
        and night["start"] < night["end"]
    ):
        windows[str(today)] = (night["start"], night["end"])
        records[str(today)] = now
    cache, keys = matched(hass, windows, rooms, old)
    bedtimes = []
    for d in labels[:28]:
        if d in windows:
            local = datetime.fromtimestamp(windows[d][0], zone)
            bedtimes.append((local.hour * 60 + local.minute + 720) % 1440 - 720)
    durations = [r["sleep_hours"] * 60 for r in past[:28] if "sleep_hours" in r]
    volume = {}
    for name, length in (("week", today.weekday()), ("month", today.day - 1)):
        rows = [now, *past[:length]]
        volume[name] = {}
        for sport in SPORTS:
            stats = []
            for prefix in ("workouts_", "workout_minutes_", "workout_km_"):
                nums = [r[prefix + sport] for r in rows if prefix + sport in r]
                stats.append([round(sum(nums), 2) if nums else None, len(nums)])
            if stats[0][0] or sport == "all":
                volume[name][sport] = stats
        volume[name]["days"] = len(rows)

    def grid(values):
        return [values[i : i + 7] for i in range(0, len(values), 7)]

    cells, missing = coverage(days, current, past, allowed)
    gaps = missing_dates(labels, past, missing, COVERAGE, current.get("status", {}))
    return (
        {
            "means": output,
            "gaps": gaps,
            "week": report(labels, past, cache, keys, gaps),
            "runs": [
                [
                    label,
                    round(1000 / row["last_running_speed"]),
                    round(row["last_running_avg_hr"]),
                ]
                for label, row in sorted(days.items(), reverse=True)
                if row.get("workouts_running") == 1
                and row.get("last_running_speed", 0) > 0
                and row.get("last_running_avg_hr", 0) > 0
            ][:6],
            "last_training": next(
                (
                    label
                    for label, row in sorted(days.items(), reverse=True)
                    if row.get("workouts_all", 0) > 0
                ),
                None,
            ),
            "last_gain": next(
                (
                    [label, gain(row)]
                    for label, row in sorted(days.items(), reverse=True)
                    if gain(row) is not None
                ),
                None,
            ),
            "streak": streak + int(goal(now) is True),
            "goals": [hits[:28].count(True), 28 - hits[:28].count(None)],
            "activity": grid(
                ["·" if v is None else "🟩" if v else "🟨" for v in reversed(hits[:56])]
            ),
            "coverage": grid(cells),
            "missing": missing,
            "volume": volume,
            "bedtime": [
                round(pstdev(bedtimes)) if len(bedtimes) > 1 else None,
                len(bedtimes),
            ],
            "duration": [
                round(pstdev(durations)) if len(durations) > 1 else None,
                len(durations),
            ],
            "environment": correlations(cache, keys, records),
        },
        cache,
        trends(today, days, now, past, cache, keys, records),
    )
