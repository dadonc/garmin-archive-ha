"""Personal comparisons. All inputs have already passed the publication profile."""

from datetime import date, timedelta
from math import floor
from statistics import fmean

RECOVERY = (
    "sleep_hours",
    "sleep_score",
    "overnight_hrv",
    "resting_heart_rate",
    "battery_gain",
)
RECORDS = (
    "steps_today",
    "distance_today",
    "active_minutes",
    "workout_minutes_all",
    "workout_km_walking",
    "workout_km_running",
)


def baseline(days):
    result = {}
    for key in ("sleep_hours", "overnight_hrv", "resting_heart_rate"):
        latest = max((d for d, row in days.items() if key in row), default=None)
        if latest is None:
            continue
        target = date.fromisoformat(latest)
        start = str(target - timedelta(days=28))
        values = [
            row[key] for d, row in days.items() if start <= d < latest and key in row
        ]
        value = days[latest][key]
        mean = fmean(values) if len(values) >= 7 else None
        result[key] = {
            "day": latest,
            "value": round(value, 2),
            "n": len(values),
            "mean": round(mean, 2) if mean is not None else None,
            "delta": round(value - mean, 2) if mean is not None else None,
        }
    return result


def compare(groups, metrics):
    result = {}
    for key in metrics:
        pair = []
        for rows in groups:
            values = [row[key] for row in rows if key in row]
            pair.append(
                [round(fmean(values), 2) if len(values) >= 3 else None, len(values)]
            )
        if any(n for _, n in pair):
            result[key] = pair
    return result


def best_days(today, days):
    result = {}
    for key in RECORDS:
        best = []
        for prefix in (str(today)[:7], str(today)[:4]):
            entries = [
                (row[key], d)
                for d, row in days.items()
                if d.startswith(prefix) and key in row and row[key] > 0
            ]
            if entries:
                value, day = max(entries)
                best.append([round(value, 2), day])
            else:
                best.append(None)
        if any(best):
            result[key] = best
    return result


def milestones(days):
    result = {}
    for sport in ("walking", "running"):
        key = "workout_km_" + sport
        total = 0.0
        reached = None
        reached_day = None
        target = 5
        for day, row in sorted(days.items()):
            if row.get(key, 0) <= 0:
                continue
            total += row[key]
            km = round(total, 6)
            if km >= target:
                reached_day = day
                if km >= 500:
                    reached = floor(km / 500) * 500
                    target = reached + 500
                else:
                    markers = (5, 10, 25, 50, 100, 250, 500)
                    target = next(value for value in markers if value > km)
                    reached = markers[markers.index(target) - 1]
        if total:
            result[sport] = {
                "km": round(total, 3),
                "reached": reached,
                "day": reached_day,
                "target": target,
                "remaining": round(target - total, 3),
            }
    return result


def temperature(cache, keys, records):
    result = []
    for key in keys:
        buckets = {}
        for day, night in cache.items():
            kind = night["rooms"].get(key)
            reading = night["values"].get(key)
            if (
                kind not in ("temperature", "temperature_f")
                or not reading
                or "sleep_hours" not in records[day]
            ):
                continue
            degrees = (
                (reading[0] - 32) * 5 / 9 if kind == "temperature_f" else reading[0]
            )
            lower = 2 * floor(degrees / 2)
            buckets.setdefault(lower, []).append((degrees, records[day]))
        if buckets:
            bands = []
            for lower, entries in sorted(buckets.items()):
                scores = [
                    row["sleep_score"] for _, row in entries if "sleep_score" in row
                ]
                bands.append(
                    {
                        "low": lower,
                        "n": len(entries),
                        "temp": round(fmean(t for t, _ in entries), 1),
                        "hours": round(
                            fmean(row["sleep_hours"] for _, row in entries), 2
                        ),
                        "score": round(fmean(scores), 1) if scores else None,
                        "scores": len(scores),
                    }
                )
            result.append({"entity": key, "bands": bands})
    return result


def trends(today, days, now, past, cache, keys, records):
    history = {**days, str(today): now}
    weekdays = ([], [])
    training = ([], [])
    for age, row in enumerate(past[:90], start=1):
        wake = today - timedelta(days=age)
        weekdays[int(wake.weekday() >= 5)].append(row)
        before = past[age].get("workouts_all")
        if before is not None:
            training[int(before == 0)].append(row)
    return {
        "baseline": baseline(history),
        "weekdays": compare(weekdays, RECOVERY[:3]),
        "after_training": compare(training, RECOVERY),
        "records": best_days(today, history),
        "milestones": milestones(history),
        "temperature": temperature(cache, keys, records),
    }
