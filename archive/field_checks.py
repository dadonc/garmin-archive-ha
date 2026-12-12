"""Verify Connect readers on dates for which the archive has a source measurement."""

import io
import math
import re
import time
import zipfile
from collections import defaultdict
from datetime import timedelta

from battery_windows import publish_boundaries
from cloud_fields import fitness_record, hydration_record, sleep_record
from connect_sources import http_status, wellness_files
from fitness_totals import totals
from garminconnect import Garmin, GarminConnectConnectionError
from importer import fit_data, members, sample_rows
from observations import (
    date_evidence,
    local_day,
    observation_time,
    observe,
    record_fields,
    timestamp,
)
from psycopg.types.json import Jsonb
from remote import dated_rows

from archive import connect, same_wellness_total, sleep

# Each request accepts a specific calendar day or a closed range.
REQUESTS = {
    "daily": (
        "get_stats",
        "get_daily_summaries",
        "get_daily_stress_stats",
        "get_hydration_all_data",
        "get_respiration_data",
        "get_body_battery",
        "get_intensity_minutes_data",
        "get_heart_rates",
        "get_stress_data",
        "previous_stress_data",
        "get_sleep_data",
        "daily_graph",
        "download_health_snapshot",
    ),
    "sleep": (
        "get_daily_sleep",
        "get_sleep_data",
        "get_naps",
        "get_sleep_daily",
        "get_spo2_acclimation_data",
        "download_health_snapshot",
        "following_wellness_files",
    ),
    "fitness_age": (
        "get_fitness_age_details",
        "get_fitnessage_data",
        "get_fitness_age_daily",
        "fitness_age_totals",
    ),
    "hill": ("get_hill_score", "get_hill_score_range"),
    "race": ("get_race_predictions",),
    "acclimation": ("get_heat_altitude_acclimation", "get_training_status"),
    "cycling": ("get_cycling_ability", "get_cycling_ability_range"),
    "training": ("get_daily_training_status", "get_training_status"),
    "vo2_running": (
        "get_max_metrics",
        "get_max_metrics_latest",
        "download_health_snapshot",
        "following_wellness_files",
    ),
    "session_running": ("download_activity",),
}
RANGE = {
    "get_daily_summaries",
    "get_daily_stress_stats",
    "get_body_battery",
    "get_sleep_daily",
    "get_fitness_age_daily",
    "get_cycling_ability_range",
    "get_hill_score_range",
}
CROSS = {"get_hydration_all_data": "hydration", "get_respiration_data": "respiration"}
# Additional responses used by the normal correction window as well as by the checks.
EXTRA = {
    "daily": ("get_daily_summaries", "get_daily_stress_stats"),
    "sleep": ("get_daily_sleep", "get_naps", "get_sleep_daily"),
    "fitness_age": (
        "get_fitnessage_data",
        "get_fitness_age_daily",
        "fitness_age_totals",
    ),
    "cycling": ("get_cycling_ability_range",),
    "hill": ("get_hill_score_range",),
    "training": ("get_training_status",),
    "vo2_running": ("get_max_metrics_latest",),
}


def plan_fitness_windows(db):
    if not db.execute("""INSERT INTO archive_status VALUES('fitness_window_checks_v1',
            coalesce((SELECT value FROM archive_status WHERE key='export_signature'),''))
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        WHERE archive_status.value<>excluded.value RETURNING key""").fetchone():
        return
    # Sparse fitness-age observations can sit next to a gap in daily activity.
    # Check both ends of the span that can actually supply the complete source window.
    db.execute("""WITH refs AS (
        SELECT v.day,v.value,(r.document->>'numOfWeeksForIM')::integer AS weeks
        FROM summary_value v JOIN source_record r ON r.day=v.day AND r.family='fitness_age'
        WHERE v.source='export' AND v.metric='fitness_age_vigorous_minutes'
        AND r.document->>'numOfWeeksForIM' ~ '^[0-9]{1,2}$'
    ), complete AS (
        SELECT DISTINCT day,value FROM refs r WHERE weeks BETWEEN 1 AND 12 AND
        (SELECT count(*) FROM summary_value s WHERE s.metric='vigorous_minutes' AND s.source='export'
        AND s.day BETWEEN r.day-(7*weeks-1) AND r.day)=7*weeks
    ), edges AS (
        (SELECT * FROM complete ORDER BY day LIMIT 1) UNION
        (SELECT * FROM complete ORDER BY day DESC LIMIT 1)
    ) INSERT INTO api_field_check(metric,day,family,reference)
      SELECT 'fitness_age_vigorous_minutes',day,'fitness_age',value FROM edges ON CONFLICT DO NOTHING""")
    db.execute(
        "UPDATE api_field_check SET result=NULL,requests=NULL,candidates=NULL WHERE metric='fitness_age_vigorous_minutes'"
    )


def plan_checks():
    with connect() as db:
        plan_fitness_windows(db)
        if not db.execute(
            """INSERT INTO archive_status VALUES('dated_reader_checks_v1',coalesce((SELECT value FROM archive_status WHERE key='export_signature'),''))
            ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE archive_status.value<>excluded.value RETURNING key"""
        ).fetchone():
            return
        rows = db.execute(
            """SELECT DISTINCT ON (v.day,v.metric) v.metric,c.family,v.day,v.value FROM summary_value v
               JOIN metric_catalog c USING(metric) LEFT JOIN api_seen a USING(metric)
               WHERE a.metric IS NULL AND starts_with(c.updating,'API eingerichtet') AND c.family=ANY(%s)
               AND v.source IN ('export','fit') ORDER BY v.day,v.metric,(v.source='export') DESC,v.measured DESC""",
            (list(REQUESTS),),
        )
        groups = defaultdict(lambda: defaultdict(dict))
        for key, family, day, value in rows:
            groups[family][day][key] = value
        # Greedily group fields sharing a reference day. Prefer a different reading on
        # a second date when available, while keeping the number of Garmin calls small.
        for family, dates in groups.items():
            first = {}
            for round_no in range(2):
                todo = {k for vals in dates.values() for k in vals}
                while todo:

                    def score(entry, todo=todo, first=first, round_no=round_no):
                        d, vals = entry
                        available = {
                            k
                            for k in todo & vals.keys()
                            if k not in first or first[k][0] != d
                        }
                        return (
                            len(available),
                            sum(
                                k in first and first[k][1] != vals[k] for k in available
                            ),
                            d.toordinal() * (1 if round_no == 0 else -1),
                        )

                    day, vals = max(dates.items(), key=score)
                    keys = {
                        k
                        for k in todo & vals.keys()
                        if k not in first or first[k][0] != day
                    }
                    if not keys:
                        break
                    with db.cursor() as cur:
                        cur.executemany(
                            "INSERT INTO api_field_check(metric,day,family,reference) VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                            [(k, day, family, Jsonb(vals[k])) for k in keys],
                        )
                    for k in keys:
                        first.setdefault(k, (day, vals[k]))
                    todo -= keys


def schema_paths(obj, prefix=""):
    """Read summary schema, skipping identifiers, private notes and raw sample arrays."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]+", str(k)):
                k = "entry"
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,64}", str(k)) or re.search(
                r"id$|pk$|uuid|displayname|note|timestamp|latitude|longitude",
                k,
                re.IGNORECASE,
            ):
                continue
            yield from schema_paths(v, prefix + "." + k if prefix else k)
    elif isinstance(obj, list):
        for item in obj[:4]:
            if isinstance(item, dict):
                yield from schema_paths(item, prefix)
    elif prefix:
        yield prefix, obj


def same(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(a, b, abs_tol=1e-6, rel_tol=1e-8)
    return type(a) is type(b) and a == b


def consume(db, family, method, data, day):
    if method == "get_hydration_all_data" and isinstance(data, dict):
        data = hydration_record(data)
    if method == "get_sleep_daily":
        for row in dated_rows("sleep", data, day):
            vals = row.get("values") or {}
            end = vals.get("gmtSleepEndTimeInMillis")
            if end:
                record = {
                    "averageRespiration": vals.get("respiration"),
                    "spo2SleepSummary": {"averageSPO2": vals.get("spO2")},
                }
                observe(db, "sleep", record, day, timestamp(end), "cloud")
        return
    if method in ("get_daily_sleep", "get_sleep_data"):
        record = sleep_record(data) if isinstance(data, dict) else {}
        if record and local_day(record, "sleep") == day:
            sleep(db, record, "cloud")
        return
    if method == "get_naps":
        # An empty endpoint does not supply a recorded zero-duration nap.
        entries = data if isinstance(data, list) else (data or {}).get("napList", [])
        items = [
            r
            for r in entries
            if isinstance(r, dict) and local_day(r, "sleep") in (None, day)
        ]
        durations = [r.get("napTimeSec", r.get("napTimeSeconds")) for r in items]
        if items and all(isinstance(s, (int, float)) and s >= 0 for s in durations):
            observe(
                db,
                "sleep",
                {"napCount": len(items), "napMinutes": sum(durations) / 60},
                day,
                observation_time({}, day),
                "cloud",
            )
        return
    target = CROSS.get(method, "vo2" if family == "vo2_running" else family)
    for row in dated_rows(target, data, day):
        if method == "get_max_metrics_latest" and not row.get("calendarDate"):
            continue
        if family == "fitness_age":
            row = fitness_record(row)
        if (
            method == "get_stats"
            and row.get("wellnessKilocalories") is not None
            and same_wellness_total(db)
        ):
            row = {"wellnessTotalKilocalories": row["wellnessKilocalories"], **row}
        observe(db, target, row, day, observation_time(row, day), "cloud")


def requests(db, client, family, day, methods, pause, inspect=None):
    stats = {}
    night = {}
    components = {}
    results = []
    for name in methods:
        stamp = str(day)
        args = (stamp, stamp) if name in RANGE else (stamp,)
        method = "get_hill_score" if name == "get_hill_score_range" else name
        if name == "get_race_predictions":
            args = (stamp, stamp, "daily")
        pause(1)
        try:
            if name == "fitness_age_totals":
                results.append(name + " " + totals(db, client, day, components, pause))
                continue
            if name in ("download_health_snapshot", "following_wellness_files"):
                count = wellness_files(
                    db,
                    lambda name, *args: getattr(client, name)(*args),
                    day + timedelta(days=name == "following_wellness_files"),
                    compare=True,
                )
                results.append(name + (" OK" if count else " leer"))
                continue
            if name == "download_activity":
                for (uid,) in db.execute(
                    "SELECT garmin_id FROM workout WHERE day=%s AND sport_group='running' AND garmin_id IS NOT NULL",
                    (day,),
                ).fetchall():
                    blob = client.download_activity(
                        uid, Garmin.ActivityDownloadFormat.ORIGINAL
                    )
                    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                        for _, stream in members(archive, fits=True):
                            fit_data(
                                db,
                                io.BytesIO(stream.read()),
                                activity_id=uid,
                                source_day=day,
                                api_fit=True,
                            )
                results.append(name + " OK")
                continue
            if name == "daily_graph":
                data = client.query_garmin_graphql(
                    {
                        "query": 'query{userDailySummaryV2Scalar(startDate:"'
                        + stamp
                        + '",endDate:"'
                        + stamp
                        + '") epochChartScalar(date:"'
                        + stamp
                        + '",include:["stress"])}'
                    }
                )
                if data.get("errors"):
                    results.append(name + " GraphQL-Fehler")
                    continue
            elif name == "previous_stress_data":
                data = client.get_stress_data(str(day - timedelta(days=1)))
            else:
                data = getattr(client, method)(*args)
            if name in (
                "get_fitness_age_details",
                "get_fitnessage_data",
            ) and isinstance(data, dict):
                components.update(data.get("components") or {})
            if name in ("get_stress_data", "previous_stress_data"):
                points = [
                    ("body_battery", timestamp(r[0]), r[2])
                    for r in (data or {}).get("bodyBatteryValuesArray") or []
                    if isinstance(r, list)
                    and len(r) > 2
                    and r[0]
                    and isinstance(r[2], (float, int))
                    and 0 <= r[2] <= 100
                ]
                sample_rows(db, points, 1)
                results.append(name + (" OK" if points else " leer"))
                continue
            if family == "daily":
                if name == "get_stats":
                    stats = data or {}
                elif name == "get_sleep_data":
                    night = sleep_record(data or {})
                    results.append(name + (" OK" if night else " leer"))
                    continue
            if inspect:
                inspect(name, data)
            if name == "daily_graph":
                # Epoch records describe intervals, not a calendar-day summary.
                data = (data.get("data") or {}).get("userDailySummaryV2Scalar")
            if name not in (
                "get_body_battery",
                "get_intensity_minutes_data",
                "get_heart_rates",
                "get_spo2_acclimation_data",
            ):
                consume(db, family, name, data, day)
            results.append(name + (" OK" if data else " leer"))
        except (ValueError, TypeError, KeyError, zipfile.BadZipFile) as err:
            results.append(f"{name} Format {type(err).__name__}")
        except GarminConnectConnectionError as err:
            status = http_status(err)
            if status not in (400, 403, 404, 410):
                raise
            results.append(f"{name} HTTP {status}")
    if stats:
        publish_boundaries(db, day, stats, night)
    return results


def supplements(db, client, family, day, pause):
    results = requests(db, client, family, day, EXTRA[family], pause)
    return next(
        (
            "Format prüfen · " + result
            for result in results
            if " Format " in result
            or "HTTP 4" in result
            and not result.endswith(("404", "410"))
        ),
        "abgefragt",
    )


def recheck_hydration(client, pause):
    with connect() as db:
        days = db.execute(
            "SELECT day FROM hydration_recheck ORDER BY day DESC LIMIT 8"
        ).fetchall()
    for (day,) in days:
        pause(1)
        try:
            data = client.get_hydration_all_data(str(day))
        except GarminConnectConnectionError as err:
            if http_status(err) not in (404, 410):
                raise
            data = {}
        if data and local_day(data, "hydration") != day:
            continue
        with connect() as db:
            # Previous single-goal hydration responses were stored under the base goal.
            # Keep separately sourced export/daily records while rebuilding this projection.
            db.execute(
                """UPDATE summary_event SET metrics=metrics-'hydration_goal'
                WHERE day=%s AND source='cloud' AND family='hydration' AND metrics?'hydration_goal'""",
                (day,),
            )
            db.execute(
                "DELETE FROM summary_value WHERE day=%s AND source='cloud' AND metric='hydration_goal'",
                (day,),
            )
            db.execute(
                """INSERT INTO summary_value(day,metric,source,measured,value)
                SELECT day,'hydration_goal',source,measured,metrics->'hydration_goal'
                FROM summary_event WHERE day=%s AND source='cloud' AND metrics?'hydration_goal'
                ORDER BY measured DESC LIMIT 1""",
                (day,),
            )
            consume(db, "daily", "get_hydration_all_data", data or {}, day)
            db.execute("DELETE FROM hydration_recheck WHERE day=%s", (day,))


def run_checks(client, pause=time.sleep):
    recheck_hydration(client, pause)
    with connect() as db:
        jobs = db.execute(
            "SELECT DISTINCT family,day FROM api_field_check WHERE result IS NULL ORDER BY day DESC,family LIMIT 8"
        ).fetchall()
    for family, day in jobs:
        with connect() as db:
            refs = dict(
                db.execute(
                    "SELECT metric,reference FROM api_field_check WHERE day=%s AND family=%s",
                    (day, family),
                )
            )
            matches = defaultdict(set)
            formats = {}

            def inspect(
                name, data, refs=refs, matches=matches, db=db, formats=formats, day=day
            ):
                if (
                    "fitness_trend" in refs
                    and name in ("get_daily_training_status", "get_training_status")
                    and any(
                        type(r.get("fitnessTrend")) is int
                        and local_day(r, "training") == day
                        for r in dated_rows("training", data, day)
                    )
                ):
                    formats["fitness_trend"] = "API-Code vorhanden · Zuordnung offen"
                paths = {}
                for path, value in schema_paths(data):
                    paths[path] = (type(value).__name__, None)
                    if value is not None and value not in (0, 1, False, True):
                        for k, ref in refs.items():
                            if same(value, ref):
                                matches[k].add(name + "." + path)
                record_fields(db, "compare." + name, paths)

            with date_evidence(day) as got:
                results = requests(
                    db, client, family, day, REQUESTS[family], pause, inspect
                )
            for k, ref in refs.items():
                if k in got:
                    outcome = (
                        "Identisch" if same(got[k], ref) else "API-Wert abweichend"
                    )
                elif k in formats:
                    outcome = formats[k]
                else:
                    outcome = (
                        "Abruf teilweise fehlgeschlagen"
                        if any(
                            " Format " in r or "GraphQL-Fehler" in r or "HTTP 403" in r
                            for r in results
                        )
                        else "Kein Feldwert"
                        if any(r.endswith((" OK", " leer")) for r in results)
                        else "Abruf fehlgeschlagen"
                    )
                db.execute(
                    "UPDATE api_field_check SET result=%s,requests=%s,candidates=%s WHERE day=%s AND metric=%s",
                    (
                        outcome,
                        ", ".join(results),
                        ", ".join(sorted(matches[k])),
                        day,
                        k,
                    ),
                )

    return len(jobs) == 8
