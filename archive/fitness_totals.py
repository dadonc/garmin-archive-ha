"""Reconstruct fitness-age totals only from unambiguous, dated Connect inputs."""

from datetime import timedelta
from decimal import Decimal
from math import isfinite

from observations import local_day, observation_time, observe


def qualifying_days(component):
    # A weekly mean may be rounded or truncated. Find every integer day count
    # compatible with the supplied decimal precision in either direction.
    weeks, avg = component.get("numOfWeeksForIm"), component.get("value")
    if (
        type(weeks) is not int
        or not 1 <= weeks <= 52
        or not isinstance(avg, float)
        or not isfinite(avg)
        or not 0 <= avg <= 7
    ):
        return None
    mean = Decimal(str(avg))
    resolution = Decimal(1).scaleb(mean.as_tuple().exponent)
    center = mean * weeks
    candidates = [
        i
        for i in range(
            max(0, int(center) - weeks), min(7 * weeks, int(center) + weeks) + 1
        )
        if abs(Decimal(i) - center) < resolution * weeks
    ]
    return candidates[0] if len(candidates) == 1 else None


def minute_total(rows, day, weeks):
    if type(weeks) is not int or not 1 <= weeks <= 52:
        return None
    days = {day - timedelta(days=i) for i in range(weeks * 7)}
    minutes = {}
    for row in rows:
        date = local_day(row, "daily")
        if date not in days:
            continue
        value = (row.get("intensityMinutes") or {}).get("vigorous")
        if (
            type(value) is not int
            or not 0 <= value <= 1440
            or (date in minutes and minutes[date] != value)
        ):
            return None
        minutes[date] = value
    return sum(minutes.values()) if minutes.keys() == days else None


def publish_total(db, day, metric, field, value):
    if value is None:
        return
    ref = db.execute(
        "SELECT value FROM summary_value WHERE day=%s AND metric=%s AND source='export'",
        (day, metric),
    ).fetchone()
    if ref:
        db.execute(
            """INSERT INTO api_total_check VALUES(%s,%s,%s) ON CONFLICT(metric,day)
            DO UPDATE SET matched=excluded.matched""",
            (metric, day, ref[0] == value),
        )
        if ref[0] != value:
            return
    elif not db.execute(
        "SELECT count(*)>=2 AND bool_and(matched) FROM api_total_check WHERE metric=%s",
        (metric,),
    ).fetchone()[0]:
        return
    observe(
        db, "fitness_age", {field: value}, day, observation_time({}, day), "api_samples"
    )


def totals(db, client, day, components, pause):
    days = components.get("vigorousDaysAvg") or {}
    if not days.get("stale"):
        publish_total(
            db,
            day,
            "fitness_age_vigorous_days",
            "totalVigorousDays",
            qualifying_days(days),
        )
    minutes = components.get("vigorousMinutesAvg") or {}
    weeks = minutes.get("numOfWeeksForIm")
    if minutes.get("stale") or type(weeks) is not int or not 1 <= weeks <= 12:
        return False
    rows = []
    start = day - timedelta(days=7 * weeks - 1)
    while start <= day:
        end = min(start + timedelta(days=27), day)
        pause(1)
        payload = client.get_daily_summaries(str(start), str(end)) or {}
        rows.extend(payload.get("data") or [])
        start = end + timedelta(days=1)
    total = minute_total(rows, day, weeks)
    publish_total(db, day, "fitness_age_vigorous_minutes", "totalVigorousIMs", total)
    return total is not None
