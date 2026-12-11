"""Select actual Garmin readings at the start or end of a reporting window."""

from datetime import datetime, timedelta

from observations import local_day, observe, timestamp

from archive import ZONE


def publish_boundaries(db, day, stats, night):
    if local_day(stats, "daily") not in (None, day):
        return
    if local_day(night, "sleep") != day:
        night = {}
    references = {}
    for (doc,) in db.execute(
        "SELECT document FROM source_record WHERE family='daily' AND day=%s", (day,)
    ):
        references.update(
            {
                r.get("bodyBatteryStatType"): r
                for r in (doc.get("bodyBattery") or {}).get("bodyBatteryStatList", [])
            }
        )
    for kind, key, when, start in (
        ("STARTOFDAY", "day_start", stats.get("wellnessStartTimeGmt"), True),
        ("ENDOFDAY", "day_end", stats.get("wellnessEndTimeGmt"), False),
        ("SLEEPSTART", "sleep_start", night.get("sleepStartTimestampGMT"), True),
    ):
        if when is None:
            continue
        instant = timestamp(when)
        delta = timedelta(minutes=3)
        low, high = (instant, instant + delta) if start else (instant - delta, instant)
        sql = "SELECT stamp,value FROM sample WHERE metric='body_battery' AND priority>=1 AND stamp BETWEEN %s AND %s ORDER BY stamp "
        row = db.execute(
            sql + ("ASC" if start else "DESC") + " LIMIT 1", (low, high)
        ).fetchone()
        if not row:
            continue
        measured, value = row
        metric = "body_battery_" + key
        ref = references.get(kind)
        if ref:
            if (
                not ref.get("statTimestamp")
                or timestamp(ref["statTimestamp"]) != measured
                or value != ref.get("statsValue")
            ):
                continue
            db.execute(
                "INSERT INTO api_boundary_proof VALUES(%s,%s) ON CONFLICT DO NOTHING",
                (metric, day),
            )
        elif (
            db.execute(
                "SELECT count(*) FROM api_boundary_proof WHERE metric=%s", (metric,)
            ).fetchone()[0]
            < 2
        ):
            continue
        if not start and day >= datetime.now(ZONE).date():
            continue
        observe(
            db,
            "daily",
            {
                "bodyBattery": {
                    "bodyBatteryStatList": [
                        {"bodyBatteryStatType": kind, "statsValue": value}
                    ]
                }
            },
            day,
            measured,
            "api_samples",
        )
