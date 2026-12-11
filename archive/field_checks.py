"""Verify Connect readers on dates for which the archive has a source measurement."""

import io
import math
import re
import time
import zipfile
from collections import defaultdict

from cloud_fields import sleep_record
from connect_sources import http_status
from garminconnect import Garmin, GarminConnectConnectionError
from importer import fit_data, members
from observations import (
    date_evidence,
    local_day,
    observation_time,
    observe,
    record_fields,
)
from psycopg.types.json import Jsonb
from remote import dated_rows

from archive import connect, sleep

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
    ),
    "sleep": (
        "get_daily_sleep",
        "get_sleep_data",
        "get_naps",
        "get_sleep_daily",
        "get_spo2_acclimation_data",
    ),
    "fitness_age": (
        "get_fitness_age_details",
        "get_fitnessage_data",
        "get_fitness_age_daily",
    ),
    "hill": ("get_hill_score", "get_hill_score_range"),
    "race": ("get_race_predictions",),
    "acclimation": ("get_heat_altitude_acclimation", "get_training_status"),
    "cycling": ("get_cycling_ability", "get_cycling_ability_range"),
    "training": ("get_daily_training_status", "get_training_status"),
    "vo2_running": ("get_max_metrics", "get_max_metrics_latest"),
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
    "sleep": ("get_daily_sleep", "get_naps"),
    "fitness_age": ("get_fitnessage_data", "get_fitness_age_daily"),
    "cycling": ("get_cycling_ability_range",),
    "hill": ("get_hill_score_range",),
    "training": ("get_training_status",),
    "vo2_running": ("get_max_metrics_latest",),
}


def plan_checks():
    with connect() as db:
        if not db.execute(
            """INSERT INTO archive_status VALUES('dated_reader_checks_v1',coalesce((SELECT value FROM archive_status WHERE key='export_signature'),''))
            ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE archive_status.value<>excluded.value RETURNING key"""
        ).fetchone():
            return
        rows = db.execute(
            """SELECT v.metric,c.family,v.day,v.value FROM summary_value v
               JOIN metric_catalog c USING(metric) LEFT JOIN api_seen a USING(metric)
               WHERE a.metric IS NULL AND starts_with(c.updating,'API eingerichtet') AND c.family=ANY(%s)
               AND v.source IN ('export','fit') ORDER BY v.day""",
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
        observe(db, target, row, day, observation_time(row, day), "cloud")


def requests(db, client, family, day, methods, pause, inspect=None):
    results = []
    for name in methods:
        stamp = str(day)
        args = (stamp, stamp) if name in RANGE else (stamp,)
        method = "get_hill_score" if name == "get_hill_score_range" else name
        if name == "get_race_predictions":
            args = (stamp, stamp, "daily")
        pause(1)
        try:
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
            data = getattr(client, method)(*args)
            if inspect:
                inspect(name, data)
            consume(db, family, name, data, day)
            results.append(name + (" OK" if data else " leer"))
        except (ValueError, TypeError, KeyError, zipfile.BadZipFile) as err:
            results.append(f"{name} Format {type(err).__name__}")
        except GarminConnectConnectionError as err:
            status = http_status(err)
            if status not in (400, 403, 404, 410):
                raise
            results.append(f"{name} HTTP {status}")
    return results


def supplements(db, client, family, day, pause):
    requests(db, client, family, day, EXTRA[family], pause)


def run_checks(client, pause=time.sleep):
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

            def inspect(name, data, refs=refs, matches=matches, db=db):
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
                else:
                    outcome = (
                        "Kein Feldwert"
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
