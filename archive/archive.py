"""Private archive and the allowlisted daily projection used by both dashboards."""

import math
import os
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from observations import (
    api_seen,
    catalog_rows,
    local_day,
    observation_time,
    observe,
    timestamp,
)
from psycopg.types.json import Jsonb

ZONE = ZoneInfo(os.getenv("TZ", "Europe/Berlin"))
SPORTS = ("running", "cycling", "walking", "swimming", "strength", "other")
DAILY = {
    "steps_today": "totalSteps",
    "step_goal": "dailyStepGoal",
    "resting_heart_rate": "restingHeartRate",
    "average_stress": "averageStressLevel",
    "body_battery_high": "bodyBatteryHighestValue",
    "body_battery_low": "bodyBatteryLowestValue",
    "body_battery": "bodyBatteryMostRecentValue",
    "body_battery_charged": "bodyBatteryChargedValue",
}


def connect():
    return psycopg.connect(
        host=os.environ["POSTGRES_HOST"],
        port=os.getenv("POSTGRES_PORT", "5432"),
        dbname=os.environ["POSTGRES_DATABASE"],
        user=os.environ["POSTGRES_USER"],
        password=os.environ["POSTGRES_PASSWORD"],
        sslmode=os.environ["POSTGRES_SSLMODE"],
    )


def initialize():
    with connect() as db:
        db.execute(Path(__file__).with_name("archive.sql").read_text())
        with db.cursor() as cur:
            cur.executemany(
                """INSERT INTO metric_catalog VALUES(%s,%s,%s,%s,%s) ON CONFLICT(metric)
                DO UPDATE SET label=excluded.label,unit=excluded.unit,family=excluded.family,updating=excluded.updating""",
                catalog_rows(),
            )
        repair_api_sources(db)
        if db.execute(
            "INSERT INTO archive_status VALUES('sleep_windows_v1','1') ON CONFLICT DO NOTHING RETURNING key"
        ).fetchone():
            for day, doc in db.execute(
                "SELECT day,document FROM source_record WHERE family='sleep' ORDER BY day,digest"
            ).fetchall():
                save_window(db, day, doc, "export")
        if db.execute(
            "INSERT INTO archive_status VALUES('reference_reader_revision','2') ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE archive_status.value<>excluded.value RETURNING key"
        ).fetchone():
            db.execute("""INSERT INTO hydration_recheck SELECT DISTINCT day FROM summary_event
                WHERE source='cloud' AND family='hydration' AND metrics ? 'hydration_goal' ON CONFLICT DO NOTHING""")
            db.execute(
                "UPDATE api_field_check SET result=NULL,requests=NULL,candidates=NULL"
            )

        if db.execute(
            "INSERT INTO archive_status VALUES('fitness_totals_revision','1') ON CONFLICT DO NOTHING RETURNING key"
        ).fetchone():
            db.execute(
                "UPDATE api_field_check SET result=NULL,requests=NULL,candidates=NULL WHERE family IN ('fitness_age','training')"
            )

        # Older imports already retain the source nights, including those without a REM field.
        for day, record in db.execute(
            """SELECT r.day,r.document FROM source_record r
            LEFT JOIN day_source d ON d.day=r.day AND d.source='export'
            WHERE r.family='sleep' AND r.day IS NOT NULL AND NOT coalesce(d.metrics?'sleep_hours',false)
            ORDER BY r.day,r.digest"""
        ).fetchall():
            seconds = sleep_seconds(record)
            if seconds is not None:
                daily(db, day, {"sleep_hours": seconds / 3600}, "export")


def repair_api_sources(db):
    if not db.execute(
        "INSERT INTO archive_status VALUES('api_zone_migration','1') ON CONFLICT DO NOTHING RETURNING key"
    ).fetchone():
        return
    rows = [
        r
        for (r,) in db.execute(
            "SELECT document FROM source_record WHERE family='power_zones' AND day IS NULL ORDER BY digest"
        )
    ]
    defaults = [
        r
        for r in rows
        if str(r.get("sport", "")).lower() in {"default", "", "all", "generic"}
    ]
    for row in rows:
        if str(row.get("sport", "")).lower() != "cross_country_skiing":
            continue
        observe(db, "power_zones", row, None, None, "export")
        for i in range(1, 8):
            field = f"zone{i}Floor"
            if field in row and not any(field in d for d in defaults):
                db.execute(
                    "DELETE FROM summary_snapshot WHERE metric=%s AND value=%s",
                    (f"power_zones_default_{i}", Jsonb(row[field])),
                )
    for row in defaults:
        observe(db, "power_zones", row, None, None, "export")
    db.execute(
        "DELETE FROM family_check WHERE family IN ('biometrics','power_zones','personal_records')"
    )


def instant(value):
    if isinstance(value, (float, int)):
        return datetime.fromtimestamp(value / 1000, UTC)
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def daily(db, day, values, source):
    values = {key: value for key, value in values.items() if number(value)}
    if not values:
        return
    if source == "cloud":
        api_seen(db, values, day)
    # Stage each source independently so replaying the export cannot undo a cloud correction.
    db.execute(
        """INSERT INTO day_source(day,source,metrics) VALUES (%s,%s,%s)
        ON CONFLICT(day,source) DO UPDATE SET metrics=day_source.metrics || excluded.metrics
        WHERE NOT day_source.metrics @> excluded.metrics""",
        (day, source, Jsonb(values)),
    )


def same_wellness_total(db):
    # Some sources expose both names. Only use the single-name cloud response
    # when archived pairs agree across this account.
    return db.execute("""SELECT count(*) >= 2 AND bool_and(a.value=b.value) FROM summary_value a
       JOIN summary_value b ON b.day=a.day AND b.source=a.source AND b.metric='wellness_calories'
       WHERE a.metric='wellness_calories_total' AND a.source='export'""").fetchone()[0]


def wellness(db, data, source, audit=None):
    if (
        source == "cloud"
        and data.get("wellnessKilocalories") is not None
        and same_wellness_total(db)
    ):
        data = {"wellnessTotalKilocalories": data["wellnessKilocalories"], **data}
    if not data.get("includesWellnessData", True):
        return
    day = local_day(data, "daily")
    observe(db, "daily", data, day, observation_time(data, day), source, audit)
    values = {k: data.get(v) for k, v in DAILY.items()}
    for key, field, divisor in [
        ("distance_today", "totalDistanceMeters", 1000),
        ("active_minutes", "activeSeconds", 60),
    ]:
        if number(data.get(field)):
            values[key] = data[field] / divisor
    daily(db, day, values, source)


def sleep_seconds(record):
    duration = record.get("sleepTimeSeconds")
    if number(duration):
        return duration
    deep, light, rem = (
        record.get(k)
        for k in ("deepSleepSeconds", "lightSleepSeconds", "remSleepSeconds")
    )
    if not number(deep) or not number(light):
        return None
    if number(rem):
        return deep + light + rem
    awake, unmeasurable = (
        record.get("awakeSleepSeconds"),
        record.get("unmeasurableSeconds"),
    )
    if rem is not None or not number(awake) or not number(unmeasurable):
        return None
    try:
        window = timestamp(record["sleepEndTimestampGMT"]) - timestamp(
            record["sleepStartTimestampGMT"]
        )
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        return None
    # Only use a partial stage list when it accounts for every second in the window.
    return (
        deep + light
        if window.total_seconds() == deep + light + awake + unmeasurable
        else None
    )


def save_window(db, day, record, source):
    if (
        not day
        or not record.get("sleepStartTimestampGMT")
        or not record.get("sleepEndTimestampGMT")
    ):
        return
    try:
        start, end = (
            timestamp(record[f"sleep{k}TimestampGMT"]) for k in ("Start", "End")
        )
    except (ValueError, TypeError, OverflowError, OSError):
        return
    if 0 < (end - start).total_seconds() <= 86400:
        db.execute(
            """INSERT INTO sleep_window VALUES(%s,%s,%s,%s)
          ON CONFLICT(day) DO UPDATE SET started=excluded.started,ended=excluded.ended,priority=excluded.priority
          WHERE sleep_window.priority<=excluded.priority AND
          (sleep_window.started,sleep_window.ended,sleep_window.priority) IS DISTINCT FROM
          (excluded.started,excluded.ended,excluded.priority)""",
            (day, start, end, int(source == "cloud")),
        )


def sleep(db, record, source, audit=None):
    day = local_day(record, "sleep")
    observe(db, "sleep", record, day, observation_time(record, day), source, audit)
    save_window(db, day, record, source)
    seconds = sleep_seconds(record)
    scores = record.get("sleepScores") or {}
    score = (scores.get("overall") or {}).get(
        "value", record.get("overallSleepScore", scores.get("overallScore"))
    )
    daily(
        db,
        day,
        {
            "sleep_hours": seconds / 3600 if number(seconds) else None,
            "sleep_score": score,
            "overnight_hrv": record.get("avgOvernightHrv"),
        },
        source,
    )


def sport_group(sport):
    for group, words in {
        "running": ("running", "run"),
        "cycling": ("biking", "cycling", "bicycle"),
        "walking": ("walking", "hiking"),
        "swimming": ("swim",),
        "strength": ("strength",),
    }.items():
        if any(w in sport for w in words):
            return group
    return "other"


def workout(db, uid, start, day, sport, seconds, meters, source):
    """Match an original FIT to a summary only when a unique candidate agrees."""
    start = instant(start)
    row = None
    if uid is not None:
        row = db.execute(
            "SELECT id FROM workout WHERE garmin_id=%s", (str(uid),)
        ).fetchone()
    if row is None:
        matches = db.execute(
            """SELECT id FROM workout WHERE (garmin_id IS NULL OR %s::text IS NULL)
            AND sport_group=%s AND abs(extract(epoch from (started-%s)))<=5
            AND abs(seconds-%s)<=5 ORDER BY id LIMIT 2""",
            (str(uid) if uid is not None else None, sport_group(sport), start, seconds),
        ).fetchall()
        if len(matches) == 1:
            row = matches[0]
        elif len(matches) > 1:
            raise ValueError("ambiguous workout identity")
    priority = {"fit": 0, "export": 1, "cloud": 2}[source]
    if row:
        db.execute(
            """UPDATE workout SET garmin_id=coalesce(garmin_id,%s),
            started=CASE WHEN priority<=%s THEN %s ELSE started END,
            active=CASE WHEN %s=2 THEN true ELSE active END,
            missing_since=CASE WHEN %s=2 THEN NULL ELSE missing_since END,
            day=CASE WHEN priority<=%s THEN %s ELSE day END,
            sport=CASE WHEN priority<=%s THEN %s ELSE sport END,
            sport_group=CASE WHEN priority<=%s THEN %s ELSE sport_group END,
            seconds=CASE WHEN priority<=%s THEN coalesce(%s,seconds) ELSE seconds END,
            meters=CASE WHEN %s=2 THEN %s::float8 WHEN priority<=%s THEN coalesce(%s,meters) ELSE meters END,
            priority=greatest(priority,%s) WHERE id=%s""",
            (
                str(uid) if uid is not None else None,
                priority,
                start,
                priority,
                priority,
                priority,
                day,
                priority,
                sport,
                priority,
                sport_group(sport),
                priority,
                seconds,
                priority,
                meters,
                priority,
                meters,
                priority,
                row[0],
            ),
        )
        return row[0]
    return db.execute(
        """INSERT INTO workout(garmin_id,started,day,sport,sport_group,seconds,meters,priority)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (
            str(uid) if uid is not None else None,
            start,
            day,
            sport,
            sport_group(sport),
            seconds,
            meters,
            priority,
        ),
    ).fetchone()[0]


def mark(db, key, value):
    db.execute(
        "INSERT INTO archive_status VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE archive_status.value IS DISTINCT FROM excluded.value",
        (key, value),
    )


def projection(db, since=None, until=None):
    rows = db.execute(
        """SELECT day,metrics FROM ha_daily WHERE day BETWEEN coalesce(%s::date,'-infinity') AND
        coalesce(%s::date,'infinity') ORDER BY day""",
        (since, until),
    ).fetchall()
    return [{"day": day.isoformat(), "metrics": metrics} for day, metrics in rows]
