"""Verify Connect stress splits on export dates, then refresh the correction window."""

import io
import logging
import time
import zipfile
from datetime import datetime, timedelta
from datetime import time as day_time
from functools import lru_cache

from cloud_fields import sleep_record
from connect_sources import http_status
from fit_records import FitFile
from garminconnect import GarminConnectConnectionError
from importer import members
from observations import local_day, timestamp
from psycopg.types.json import Jsonb
from stress import KEYS, calculate

from archive import ZONE, connect


def fit_points(blob):
    # The chart omits negative status codes. The original signed FIT records
    # distinguish active minutes from those with no valid measurement.
    if not blob:
        return []
    points = []
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for _, stream in members(archive, fits=True):
            fit = FitFile(stream)
            for record in fit.get_messages("stress_level"):
                stamp = record.get_value("stress_level_time")
                if stamp is not None:
                    points.append(
                        (
                            timestamp(stamp).timestamp(),
                            record.get_value("stress_level_value"),
                        )
                    )
    return points


def sleep_window(data, day):
    if local_day(data, "sleep") != day:
        return None
    start, end = data.get("sleepStartTimestampGMT"), data.get("sleepEndTimestampGMT")
    if start and end:
        return timestamp(start).timestamp(), timestamp(end).timestamp()
    return None


def compare_day(read, day, today):
    stats = read("get_stats", day)
    if not stats or local_day(stats, "daily") != day:
        return {}, "Tagesdaten fehlen"
    start = timestamp(stats["wellnessStartTimeGmt"]).timestamp()
    end = timestamp(stats["wellnessEndTimeGmt"]).timestamp()
    if not 0 < end - start <= 27 * 3600:
        return {}, "Tagesgrenzen prüfen"
    morning = sleep_window(read("get_sleep_data", day), day)
    if not morning:
        return {}, "Schlafzeit fehlt"
    tomorrow = day + timedelta(days=1)
    following = None
    if tomorrow <= today:
        following = sleep_window(read("get_sleep_data", tomorrow), tomorrow)
        if not following:
            return {}, "Folgenacht fehlt"
    # Uploads can straddle the day. Only the timestamps inside the validated
    # wellness interval are used, including the final minute at midnight.
    points = list(read("download_health_snapshot", day))
    if tomorrow <= today:
        points.extend(read("download_health_snapshot", tomorrow))
    readings, reason = calculate(
        points, start, end, morning, following, stats, today=day == today
    )
    if reason == "Tagessumme abweichend":
        points.extend(read("download_health_snapshot", day - timedelta(days=1)))
        readings, reason = calculate(
            points, start, end, morning, following, stats, today=day == today
        )
    return readings, reason


def stress_jobs(db, today):
    # Sample the full history, preferring days with many recorded categories.
    # Pick dates before inspecting any calculated values.
    if db.execute("""INSERT INTO archive_status VALUES('stress_reference_export',
            coalesce((SELECT value FROM archive_status WHERE key='export_signature'),''))
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        WHERE archive_status.value<>excluded.value RETURNING key""").fetchone():
        db.execute(
            """INSERT INTO stress_day(day)
        WITH candidates AS (
            SELECT s.day, count(*) AS fields, ntile(12) OVER (ORDER BY s.day) AS section
            FROM summary_value s WHERE s.source='export' AND s.metric=ANY(%s)
              AND s.day < %s AND EXISTS (SELECT FROM source_record r WHERE r.family='sleep' AND r.day=s.day)
              AND EXISTS (SELECT FROM source_record r WHERE r.family='sleep' AND r.day=s.day+1)
            GROUP BY s.day
        ) SELECT DISTINCT ON (section) day FROM candidates ORDER BY section,fields DESC,day DESC
        ON CONFLICT DO NOTHING""",
            (KEYS, today),
        )
    db.execute(
        "INSERT INTO archive_status VALUES('stress_since',%s) ON CONFLICT DO NOTHING",
        (str(today - timedelta(days=2)),),
    )
    db.execute(
        """INSERT INTO stress_day(day)
        SELECT day FROM checked_day WHERE day BETWEEN
            (SELECT value::date FROM archive_status WHERE key='stress_since') AND %s
            AND EXISTS (SELECT FROM summary_value WHERE source='export' AND metric=ANY(%s))
        ON CONFLICT DO NOTHING""",
        (today, KEYS),
    )
    return pending_stress(db, today, 8)


def pending_stress(db, today, limit=None):
    return [
        day
        for (day,) in db.execute(
            """SELECT day FROM stress_day
        WHERE checked IS NULL OR (expires<=now() AND checked<expires)
          OR (day >= %s AND checked < now()-interval '1 hour'
               AND EXISTS(SELECT FROM checked_day d WHERE d.day=stress_day.day AND d.fetched>stress_day.checked))
        ORDER BY day DESC LIMIT %s""",
            (today - timedelta(days=30), limit),
        )
    ]


def sync_stress(client, today, cache, pause=time.sleep):
    @lru_cache(maxsize=12)
    def read(method, day):
        key = (method, str(day))
        if key in cache:
            data = cache[key]
        else:
            pause(1)
            try:
                data = getattr(client, method)(str(day))
            except GarminConnectConnectionError as err:
                if http_status(err) not in (404, 410):
                    raise
                data = None
        if method == "download_health_snapshot":
            return fit_points(data)
        if method == "get_sleep_data":
            return sleep_record(data or {})
        return data

    with connect() as db:
        jobs = stress_jobs(db, today)
    for day in jobs:
        try:
            values, result = compare_day(read, day, today)
        except GarminConnectConnectionError as err:
            if http_status(err) not in (400, 403):
                raise
            values, result = None, "Abruf fehlgeschlagen"
        except (ValueError, KeyError, TypeError, OverflowError, zipfile.BadZipFile):
            values, result = None, "Quelldaten prüfen"
        expires = (
            datetime.combine(day + timedelta(days=1), day_time.min, ZONE)
            if day == today
            else None
        )
        with connect() as db:
            if values is None:
                # Preserve the last successful comparison and its original expiry.
                db.execute(
                    "UPDATE stress_day SET result=%s, checked=now() WHERE day=%s",
                    (result, day),
                )
                continue
            db.execute(
                """UPDATE stress_day SET readings=%s, result=%s, checked=now(), expires=%s
                WHERE day=%s""",
                (Jsonb(values), result, expires, day),
            )
    if jobs:
        with connect() as db:
            counts = db.execute(
                """SELECT count(*) FILTER(WHERE verified), coalesce(sum(tested),0),
                    coalesce(sum(tested-matches),0),
                    (SELECT count(*) FROM metric_days WHERE source='api_samples' AND metric=ANY(%s))
                    FROM stress_evidence""",
                (KEYS,),
            ).fetchone()
        logging.getLogger(__name__).info(
            "Stress summaries: %d verified fields, %d comparisons, %d differences, %d published values",
            *counts,
        )
    return len(jobs) == 8
