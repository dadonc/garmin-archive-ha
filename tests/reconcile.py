"""Verify an overlapping export and a later cloud correction in a disposable archive."""

import io
import os
import struct
import tempfile
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path

from collector import backfill_days, fetch_day
from connect_sources import (
    electrocardiograms,
    health,
    hydration_log,
    profile,
    records,
    snapshots,
    step_intervals,
    tolerance_week,
    zones,
)
from importer import import_export, inventory
from psycopg.types.json import Jsonb

from archive import (
    connect,
    daily,
    initialize,
    projection,
    repair_api_sources,
    sleep_seconds,
)

os.environ.update(
    POSTGRES_HOST="127.0.0.1",
    POSTGRES_USER="garmin_writer",
    POSTGRES_DATABASE="garmin",
    POSTGRES_PASSWORD=Path("/data/writer.key").read_text(),
    POSTGRES_SSLMODE="disable",
)
day = None
with connect() as db:
    before = projection(db)
    counts = db.execute(
        "SELECT (SELECT count(*) FROM workout),(SELECT count(*) FROM workout_point)"
    ).fetchone()
    assert counts == (1, 4), counts
    day = date.fromisoformat(before[0]["day"])
    daily(db, day, {"steps_today": 4200}, "cloud")
    # Simulate restarting the full import between source members.
    inserted = db.execute(
        "INSERT INTO imported_file SELECT digest,member,'full:2',outcome FROM imported_file WHERE member LIKE '%sleepData.json' AND selection='pilot:2' ON CONFLICT DO NOTHING"
    )
    assert inserted.rowcount == 1
import_export(Path("/config/garmin.zip"), "full")
import_export(Path("/config/garmin.zip"), "pilot")
with connect() as db:
    after = projection(db)
    assert len(before) == len(after) and after[0]["metrics"]["steps_today"] == 4200
    assert (
        db.execute(
            "SELECT (SELECT count(*) FROM workout),(SELECT count(*) FROM workout_point)"
        ).fetchone()
        == counts
    )
print(
    "Verified late correction, export overlap, partial checkpoint resume and workout deduplication."
)


# Exercise the real collector entry point with a deterministic Garmin client and no network.
class GarminDay:
    def get_stats(self, _day):
        return {"totalSteps": 4300}

    def get_sleep_data(self, _day):
        return {
            "dailySleepDTO": {"sleepTimeSeconds": 28800},
            "sleepLevels": [{"startGMT": "2023-02-01T22:30:00Z", "activityLevel": 0}],
        }

    def get_hrv_data(self, _day):
        return None

    def get_heart_rates(self, _day):
        return {"heartRateValues": [[1675285200000, 62]]}

    def get_stress_data(self, _day):
        return {
            "stressValuesArray": [[1675285200000, -1]],
            "bodyBatteryValuesArray": [[1675285200000, "MEASURED", 74]],
        }

    def get_respiration_data(self, _day):
        return {}

    def get_activities_by_date(self, _first, _last):
        return []


for _ in range(2):
    fetch_day(GarminDay(), day, pause=lambda _: None)
with connect() as db:
    latest = projection(db, since=day, until=day)[0]["metrics"]
    assert latest["steps_today"] == 4300 and latest["sleep_hours"] == 8
    assert latest["body_battery"] == 74 and latest["workouts_all"] == 0
    assert db.execute(
        "SELECT value FROM sample WHERE metric='sleep_stage' AND stamp=%s",
        (datetime(2023, 2, 1, 22, 30, tzinfo=UTC),),
    ).fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM sample WHERE value<0").fetchone() == (0,)

with tempfile.TemporaryDirectory() as temp:
    fit_only = Path(temp) / "old.zip"
    with (
        zipfile.ZipFile("/config/garmin.zip") as original,
        zipfile.ZipFile(fit_only, "w") as archive,
    ):
        archive.writestr(
            "originals.zip", original.read("DI-Connect-Uploaded-Files/files.zip")
        )
        archive.writestr("broken.fit", b"unreadable")
    dates, selected, counts = inventory(fit_only)
    assert len(dates) == len(selected) == 1 and counts["unreadable_fit"] == 1
    import_export(fit_only, "pilot")
with connect() as db:
    assert db.execute("SELECT count(*) FROM workout_point").fetchone() == (4,)
    assert db.execute(
        "SELECT count(*) FROM imported_file WHERE outcome LIKE 'unreadable %'"
    ).fetchone() == (1,)
print(
    "Verified paced cloud ingestion, missing optional metrics, FIT-only inventory and damaged member isolation."
)

partial_night = {
    "sleepStartTimestampGMT": "2021-01-02T18:00:00Z",
    "sleepEndTimestampGMT": "2021-01-03T02:00:00Z",
    "deepSleepSeconds": 7200,
    "lightSleepSeconds": 18000,
    "awakeSleepSeconds": 3000,
    "unmeasurableSeconds": 600,
}
assert sleep_seconds(partial_night) == 25200
assert sleep_seconds({**partial_night, "awakeSleepSeconds": 0}) is None
assert sleep_seconds({**partial_night, "unmeasurableSeconds": None}) is None
assert sleep_seconds({**partial_night, "sleepEndTimestampGMT": "invalid"}) is None
assert sleep_seconds({**partial_night, "sleepTimeSeconds": 12345}) == 12345
with connect() as db:
    db.execute(
        "INSERT INTO source_record VALUES ('synthetic-partial-night','sleep','2021-01-03',%s)",
        (Jsonb(partial_night),),
    )
for _ in range(2):
    initialize()
with connect() as db:
    assert db.execute(
        "SELECT metrics->'sleep_hours' FROM day_source WHERE day='2021-01-03' AND source='export'"
    ).fetchall() == [(7,)]


# An old pilot month must not turn a bounded preview into a multi-year cloud import.
assert backfill_days(date(2026, 12, 8), "2026-12-05", [date(2018, 1, 1)]) == [
    date(2018, 1, 1),
    date(2026, 12, 5),
    date(2026, 12, 6),
    date(2026, 12, 7),
]

# The catalogue confirms individual fields only after an adapter consumes a real value.

responses = {
    "connectapi": {
        "calendarDate": str(day),
        "metrics": [{"type": "SKIN_TEMP_C", "value": -0.2, "status": "NORMAL"}],
    },
    "get_health_snapshots": [
        {
            "calendarDate": str(day),
            "activityUuid": {"uuid": "synthetic-session"},
            "startTimestampGMT": str(day) + "T10:00:00Z",
            "summaryTypeDataList": [{"summaryType": "STRESS", "avgValue": 14}],
        }
    ],
    "get_health_snapshot_epochs": [{"time": 1}],
    "download_health_snapshot_session": None,
    "get_ecg_list": {"content": [{"detailId": "synthetic-api"}]},
    "get_ecg": {
        "summary": {"detailId": "synthetic-api", "startTime": 1675285200000},
        "reading": {"samples": [1, 2], "sampleRate": 100},
    },
    "get_current_biometrics": {
        "functionalThresholdPower": {"value": 145, "bioDate": "2023-01-03"},
        "height": {"value": 175, "bioDate": "2023-01-04"},
    },
    "get_user_profile": {"userData": {"height": 175, "weight": 72000}},
    "get_latest_weight": {"calendarDate": str(day), "weight": 72000},
    "get_heart_rate_zones": [
        {"sport": "RUNNING", "zone1Floor": 85},
        {"sport": "OTHER_SPORT", "zone1Floor": 321},
    ],
    "get_power_zones": [{"sport": "CROSS_COUNTRY_SKIING", "zone1Floor": 64}],
    "get_personal_record": [
        {
            "id": 123,
            "typeId": 1,
            "value": 240,
            "prStartTimeGMT": str(day) + "T10:00:00Z",
        }
    ],
    "get_hydration_all_data": {"valueInML": 1500, "containerSizeInML": 250},
    "get_running_tolerance": [
        {"calendarDate": str(day), "totalDistance": 12000, "tolerance": 150}
    ],
    "get_steps_data": [{"startGMT": str(day) + "T11:00:00Z", "steps": 42}],
}


def read_source(name, *args):
    return responses[name]


with connect() as db:
    for _ in range(2):
        for handler in (
            health,
            snapshots,
            electrocardiograms,
            profile,
            records,
            hydration_log,
            tolerance_week,
            step_intervals,
        ):
            handler(db, read_source, day)
        zones(db, read_source, day, "hr_zones", "get_heart_rate_zones")
        zones(db, read_source, day, "power_zones", "get_power_zones")
    proofs = {r[0] for r in db.execute("SELECT metric FROM api_seen")}
    assert {
        "health_skin_temp",
        "private:ecg",
        "private:snapshot",
        "snapshot_stress_avg",
        "private:personal_records",
        "hr_zones_running_1",
        "power_zones_cross_country_skiing_1",
        "profile_height",
        "profile_weight",
        "ftp",
        "run_week_distance",
        "detail:steps_interval",
    } <= proofs
    assert {
        "hr_zones_default_1",
        "power_zones_default_1",
        "hydration_last_drink",
        "estimated_event_sweat_loss",
        "private:snapshot_fit",
    }.isdisjoint(proofs)
    assert db.execute("SELECT count(*) FROM api_snapshot").fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM api_ecg").fetchone() == (1,)
    assert db.execute("SELECT count(*) FROM api_personal_record").fetchone() == (1,)
    assert db.execute(
        "SELECT day,value FROM summary_value WHERE metric='ftp' AND source='cloud'"
    ).fetchall() == [(date(2023, 1, 3), 145)]
    assert db.execute(
        "SELECT count(*) FROM metric_catalog WHERE metric IN ('hydration_last_drink','estimated_event_sweat_loss') AND updating LIKE 'Export erforderlich%'"
    ).fetchone() == (2,)
    assert db.execute(
        "SELECT value FROM summary_value WHERE day=%s AND metric='profile_weight' AND source='cloud'",
        (day,),
    ).fetchone() == (72,)
    db.execute("DELETE FROM archive_status WHERE key='api_zone_migration'")
    db.execute("""INSERT INTO source_record VALUES ('test-ski','power_zones',NULL,'{"sport":"CROSS_COUNTRY_SKIING","zone1Floor":64,"zone2Floor":80}'),
                    ('test-default','power_zones',NULL,'{"sport":"DEFAULT","zone1Floor":72}')""")
    db.execute(
        """INSERT INTO summary_snapshot VALUES ('power_zones_default_1','64',now()),('power_zones_default_2','80',now())"""
    )
    repair_api_sources(db)
    repair_api_sources(db)
    assert db.execute(
        "SELECT metric,value FROM summary_snapshot WHERE metric LIKE 'power_zones_%' ORDER BY 1"
    ).fetchall() == [
        ("power_zones_cross_country_skiing_1", 64),
        ("power_zones_cross_country_skiing_2", 80),
        ("power_zones_default_1", 72),
    ]
    assert all(
        "synthetic-api" not in str(row) and "synthetic-session" not in str(row)
        for row in projection(db)
    )
print(
    "Verified exact per-field API evidence, privacy, units, empty endpoints and repeat sync."
)

# Compare on the date of the archived reference, even if another date has a value.
from field_checks import consume, plan_checks, run_checks
from observations import date_evidence, observe

with connect() as db:
    with date_evidence(day) as seen:
        consume(
            db,
            "daily",
            "get_stats",
            {
                "calendarDate": str(day),
                "lowStressDuration": 600,
                "intensityMinutesGoal": 150,
            },
            day,
        )
        consume(
            db,
            "sleep",
            "get_daily_sleep",
            {
                "dailySleepDTO": {"calendarDate": str(day), "averageSpO2Value": 94},
                "restlessMomentsCount": 5,
            },
            day,
        )
        consume(
            db,
            "race",
            "get_race_predictions",
            [{"calendarDate": "2000-01-01", "time5K": 1550}],
            day,
        )
    assert (
        seen["stress_low_minutes"] == 10
        and seen["restless_moments"] == 5
        and seen["sleep_spo2"] == 94
        and "race_prediction_5k" not in seen
    )
    for d, sec in [(date(2020, 1, 1), 1440), (date(2020, 1, 2), 1420)]:
        observe(
            db,
            "race",
            {"raceTime5K": sec, "raceTime10K": 3000},
            d,
            datetime.combine(d, datetime.min.time(), UTC),
            "export",
        )
plan_checks()


class CheckRace:
    def get_race_predictions(self, start, end, kind):
        return [{"calendarDate": start, "time5K": 1440}]


with connect() as db:
    db.execute("UPDATE api_field_check SET result='fixture' WHERE family<>'race'")
run_checks(CheckRace(), pause=lambda _: None)
with connect() as db:
    assert db.execute(
        "SELECT DISTINCT result FROM api_field_check WHERE metric='race_prediction_5k' ORDER BY result"
    ).fetchall() == [("API-Wert abweichend",), ("Identisch",)]
    assert db.execute(
        "SELECT DISTINCT result FROM api_field_check WHERE metric='race_prediction_10k'"
    ).fetchall() == [("Kein Feldwert",)]
print(
    "Verified same-date API comparisons, dated aliases and independently missing fields."
)

# Date an untimestamped assessment by the staged night, independently of upload day.
from fit_records import FitRecord
from importer import wellness_summaries


class NightFile:
    def get_messages(self, kind):
        values = {
            "sleep_level": [
                {"timestamp": datetime(2022, 1, 1, 22, tzinfo=UTC)},
                {"timestamp": datetime(2022, 1, 2, 6, tzinfo=UTC)},
            ],
            "sleep_assessment": [
                {"deep_sleep_score": 83, "awakenings_count_score": 99}
            ],
            "monitoring_hr_data": [
                {
                    "timestamp": datetime(2022, 1, 2, 8, tzinfo=UTC),
                    "current_day_resting_heart_rate": 48,
                }
            ],
        }
        return [FitRecord(kind, v) for v in values.get(kind, [])]


with connect() as db:
    with date_evidence(date(2022, 1, 2)) as fit_values:
        wellness_summaries(db, NightFile(), api_fit=True)
    assert fit_values == {
        "sleep_score_deep": 83,
        "sleep_score_awakeningscount": 99,
        "current_day_resting_hr": 48,
    }
    with date_evidence(date(2022, 1, 1)) as wrong_day:
        wellness_summaries(db, NightFile(), api_fit=True)
    assert not wrong_day

from battery_windows import publish_boundaries
from cloud_fields import fitness_record
from importer import sample_rows
from psycopg.types.json import Jsonb

with connect() as db:
    with date_evidence(day) as response:
        consume(
            db,
            "daily",
            "get_hydration_all_data",
            {"calendarDate": str(day), "baseGoalInML": 1500, "goalInML": 1650},
            day,
        )
        consume(
            db,
            "sleep",
            "get_daily_sleep",
            {
                "dailySleepDTO": {"calendarDate": str(day), "averageSpO2Value": 94},
                "wellnessSpO2SleepSummaryDTO": {"averageSPO2": 94.48},
            },
            day,
        )
    assert (
        response["hydration_goal"] == 1500
        and response["hydration_adjusted_goal"] == 1650
    )
    assert response["sleep_spo2"] == 94.48
    assert "totalVigorousDays" not in fitness_record(
        {"components": {"vigorousDaysAvg": {"numOfWeeksForIm": 6, "value": 2}}}
    )
    for n in range(1, 5):
        d = date(2020, 3, n)
        stamp = datetime(2020, 3, n, 4, tzinfo=UTC)
        if n < 4:
            db.execute(
                "INSERT INTO source_record VALUES(%s,'daily',%s,%s)",
                (
                    "battery-fixture-" + str(n),
                    d,
                    Jsonb(
                        {
                            "bodyBattery": {
                                "bodyBatteryStatList": [
                                    {
                                        "bodyBatteryStatType": "SLEEPSTART",
                                        "statsValue": 72,
                                        "statTimestamp": stamp.isoformat(),
                                    }
                                ]
                            }
                        }
                    ),
                ),
            )
        sample_rows(db, [("body_battery", stamp, 72 if n != 2 else 71)], 1)
        with date_evidence(d) as seen:
            publish_boundaries(
                db,
                d,
                {"calendarDate": str(d)},
                {"calendarDate": str(d), "sleepStartTimestampGMT": stamp.isoformat()},
            )
        assert seen.get("body_battery_sleep_start") == (None if n == 2 else 72)
    assert db.execute(
        "SELECT count(*) FROM api_boundary_proof WHERE metric='body_battery_sleep_start'"
    ).fetchone() == (2,)
print(
    "Verified hydration base and adjusted goals, precise sleep readings, and timestamp-matched battery boundaries."
)

from datetime import timedelta

from fitness_totals import minute_total, publish_total, weekly_total

start = date(2020, 4, 1)
window = [
    {
        "calendarDate": str(start + timedelta(days=i)),
        "intensityMinutes": {"vigorous": i},
    }
    for i in range(7)
]
end = start + timedelta(days=6)
assert minute_total(window, end, 1) == 21
assert minute_total(window[1:], end, 1) is None
assert (
    minute_total(
        window + [{"calendarDate": str(start), "intensityMinutes": {"vigorous": 9}}],
        end,
        1,
    )
    is None
)
assert weekly_total({"numOfWeeksForIm": 6, "value": 1.6}, 7) == 10
assert weekly_total({"numOfWeeksForIm": 16, "value": 1.6}, 7) is None
assert weekly_total({"numOfWeeksForIm": 6, "value": 2}, 7) is None
with connect() as db:
    for offset, reference, candidate, expected in [
        (0, 10, 10, 10),
        (1, 13, 13, 13),
        (2, None, 11, 11),
        (3, 15, 12, None),
        (4, None, 14, None),
    ]:
        d = end + timedelta(days=offset)
        if reference is not None:
            observe(
                db,
                "fitness_age",
                {"totalVigorousDays": reference},
                d,
                datetime.combine(d, datetime.min.time(), UTC),
                "export",
            )
        with date_evidence(d) as seen:
            publish_total(
                db, d, "fitness_age_vigorous_days", "totalVigorousDays", candidate
            )
        assert seen.get("fitness_age_vigorous_days") == expected
print(
    "Verified closed fitness-age windows, missing days, ambiguous precision and reference checks."
)

assert weekly_total({"numOfWeeksForIm": 6, "value": 21.5}, 7 * 1440) == 129

from field_checks import plan_fitness_windows

with connect() as db:
    db.execute("DELETE FROM archive_status WHERE key='fitness_window_checks_v1'")
    for i in range(10):
        d = start + timedelta(days=i)
        measured = datetime.combine(d, datetime.min.time(), UTC)
        observe(db, "daily", {"vigorousIntensityMinutes": i}, d, measured, "export")
        if i >= 4:
            observe(db, "fitness_age", {"totalVigorousIMs": 21}, d, measured, "export")
            db.execute(
                "INSERT INTO source_record VALUES(%s,'fitness_age',%s,%s)",
                ("fitness-window-" + str(i), d, Jsonb({"numOfWeeksForIM": 1})),
            )
    plan_fitness_windows(db)
    plan_fitness_windows(db)
    dates = db.execute(
        "SELECT day FROM api_field_check WHERE metric='fitness_age_vigorous_minutes' AND day BETWEEN %s AND %s ORDER BY day",
        (start, start + timedelta(days=9)),
    ).fetchall()
    assert dates == [(start + timedelta(days=6),), (start + timedelta(days=9),)]
print(
    "Verified reference dates with complete intensity windows and idempotent scheduling."
)

# Midnight closes the preceding minute. Transient awake stages and naps
# do not change the main sleep interval used for a stress summary.
from pilot_fixture import compute_crc, message
from stress import KEYS, calculate
from stress_sync import compare_day, fit_points, stress_jobs

levels = [25, 26, 50, 51, 75, 76, -1, -2]
points = [(60 * i, n) for i, n in enumerate(levels + levels, 1)]
whole = {
    "averageStressLevel": 51,
    "maxStressLevel": 76,
    "stressDuration": 600,
    "restStressDuration": 120,
    "lowStressDuration": 240,
    "mediumStressDuration": 240,
    "highStressDuration": 120,
    "activityStressDuration": 120,
    "uncategorizedStressDuration": 120,
}
window = (0, 960, (60, 480), (1020, 2000))
result, _ = calculate([(0, 100), *points, points[0]], *window, whole)
assert set(result) == set(KEYS) and len(result) == 18
assert result["average_stress_asleep"] == 51 and result["max_stress_awake"] == 76
assert result["stress_activity_minutes_awake"] == 1
assert result["stress_uncategorized_minutes_asleep"] == 1
assert result["stress_stress_minutes_asleep"] == 5
assert not calculate(points[:-1], *window, whole)[0]
assert not calculate([*points, (60, 1)], *window, whole)[0]
assert not calculate(points, 0, 960, (60, 480), None, whole)[0]
assert (
    calculate(
        [(60, 0), (120, 0)],
        0,
        120,
        (60, 90),
        None,
        {
            "maxStressLevel": 0,
            "averageStressLevel": 0,
            "stressDuration": 0,
            "restStressDuration": 120,
        },
        today=True,
    )[0]["average_stress_awake"]
    == 0
)


# Exercise the SDK's signed field decoding and a midnight upload split across two ZIPs.
def stress_file(rows):
    payload = message(0, 227, [(0, "h", 0x83), (1, "I", 0x86)], rows)
    content = struct.pack("<BBHI4s", 12, 0x10, 2100, len(payload), b".FIT") + payload
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(
            "wellness.fit", content + struct.pack("<H", compute_crc(content))
        )
    return fit_points(buf.getvalue())


midnight = datetime(2021, 6, 2, tzinfo=UTC)
start_ts = int(midnight.timestamp()) - 960
offset = start_ts - int(datetime(1989, 12, 31, tzinfo=UTC).timestamp())
records = [(level, offset + stamp) for stamp, level in points]
probe = date(2021, 6, 1)
next_day = probe + timedelta(days=1)
inputs = {
    ("get_stats", probe): {
        **whole,
        "calendarDate": str(probe),
        "wellnessStartTimeGmt": start_ts - 86400 + 960,
        "wellnessEndTimeGmt": int(midnight.timestamp()),
    },
    ("download_health_snapshot", probe): stress_file(records[:-1]),
    ("download_health_snapshot", next_day): stress_file(records[-2:]),
}
for day, bounds in zip((probe, next_day), window[2:], strict=True):
    inputs["get_sleep_data", day] = {
        "calendarDate": str(day),
        "sleepStartTimestampGMT": (start_ts + bounds[0]) * 1000,
        "sleepEndTimestampGMT": (start_ts + bounds[1]) * 1000,
    }
assert (
    compare_day(lambda method, day: inputs[method, day], probe, next_day)[0] == result
)

late_window = (0, 960, (60, 480), (840, 2200))
common, _ = calculate(points, *late_window, whole)
assert "max_stress_asleep" in common and "stress_high_minutes_asleep" not in common
evening, _ = calculate(
    points,
    *late_window,
    {**whole, "measurableAwakeDuration": 300, "measurableAsleepDuration": 420},
)
assert (
    evening["stress_high_minutes_asleep"] == 2
    and "stress_high_minutes_awake" not in evening
)
assert evening["max_stress_awake"] == 75
assert (
    calculate(
        points,
        *late_window,
        {**whole, "measurableAwakeDuration": 360, "measurableAsleepDuration": 360},
    )[0]
    == result
)

# A replay counts once. A disagreement suppresses only the affected metric.
with connect() as db:
    origin = date(2021, 6, 1)
    target = origin + timedelta(days=4)
    db.execute("INSERT INTO checked_day VALUES(%s,now())", (target,))
    for i in range(4):
        d = origin + timedelta(days=i)
        db.execute(
            "INSERT INTO source_record VALUES(%s,'sleep',%s,'{}')",
            ("stress-sleep-" + str(i), d),
        )
        if i < 3:
            db.execute(
                "INSERT INTO summary_value SELECT %s,key,'export',now(),value FROM jsonb_each(%s)",
                (d, Jsonb(result)),
            )
    db.execute("DELETE FROM archive_status WHERE key='stress_reference_export'")
    assert {
        origin,
        origin + timedelta(days=1),
        origin + timedelta(days=2),
        target,
    } <= set(stress_jobs(db, target))
    stress_jobs(db, target)
    db.execute(
        "UPDATE stress_day SET readings=%s, checked=now() WHERE day BETWEEN %s AND %s",
        (Jsonb(result), origin, target),
    )
    assert db.execute(
        "SELECT count(*) FROM stress_evidence WHERE verified AND tested=3"
    ).fetchone() == (18,)
    assert (
        projection(db, since=target, until=target)[0]["metrics"][
            "average_stress_asleep"
        ]
        == 51
    )
    db.execute(
        """UPDATE stress_day SET readings=readings || '{"average_stress_asleep":52}' WHERE day=%s""",
        (origin,),
    )
    assert db.execute(
        "SELECT count(*) FROM stress_evidence WHERE verified"
    ).fetchone() == (17,)
    assert (
        "average_stress_asleep"
        not in projection(db, since=target, until=target)[0]["metrics"]
    )
    assert (
        projection(db, since=origin, until=origin)[0]["metrics"][
            "average_stress_asleep"
        ]
        == 51
    )
    db.execute(
        "UPDATE stress_day SET expires=now()-interval '1 minute' WHERE day=%s",
        (target,),
    )
    assert (
        "max_stress_asleep"
        not in projection(db, since=target, until=target)[0]["metrics"]
    )
print(
    "Verified signed stress categories, ambiguous nights, input gaps and per-field publication."
)


def reliability():
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import patch

    from collector import downloads
    from fit_records import FitRecord
    from monitoring import EPOCH, repair_monitoring, timed_records
    from publication import diagnostics, history, publish
    from schedule import Cycle, cadence

    from archive import ZONE

    base = EPOCH + timedelta(seconds=65500)
    records = [
        FitRecord("monitoring", {"timestamp": base}),
        FitRecord("event", {"timestamp": base + timedelta(seconds=120)}),
        FitRecord("monitoring", {"timestamp_16": 24}),
    ]
    _, corrected, old = list(
        timed_records(SimpleNamespace(get_messages=lambda: iter(records)))
    )[-1]
    assert corrected == base + timedelta(seconds=60) and old - corrected == timedelta(
        seconds=65536
    )
    with connect() as db:
        db.execute("DELETE FROM archive_status WHERE key='monitoring_clock_v1'")
        db.execute(
            "INSERT INTO sample VALUES('intensity',%s,10,0),('intensity',%s,11,1)",
            (old, corrected),
        )
        with patch(
            "monitoring.replay_rows",
            return_value=iter([("intensity", corrected, old, 10)]),
        ):
            repair_monitoring(db)
            repair_monitoring(db)
        assert db.execute(
            "SELECT value FROM sample WHERE metric='intensity' AND stamp IN (%s,%s)",
            (old, corrected),
        ).fetchall() == [(11,)]
        db.rollback()

    class Broken(GarminDay):
        ActivityDownloadFormat = SimpleNamespace(ORIGINAL="test")
        activity = (
            {
                "activityId": 9876543,
                "startTimeGMT": "2022-10-30T12:00:00",
                "duration": 3800,
            },
        )

        def get_activities_by_date(self, *args):
            return list(self.activity)

        def download_activity(self, *args, **kwargs):
            return b"broken"

    client = Broken()
    target = date(2022, 10, 30)

    def fetch():
        fetch_day(client, target, pause=lambda _: None)

    fetch()
    downloads(client, pause=lambda _: None)
    today = datetime.now(ZONE).date()
    with connect() as db:
        metrics = projection(db, since=target, until=target)[0]["metrics"]
        assert (
            metrics["steps_today"] == 4300
            and metrics["workouts_all"] == 1
            and "workout_km_all" not in metrics
        )
        assert db.execute(
            "SELECT attempts,problem FROM workout_download WHERE problem IS NOT NULL"
        ).fetchone() == (1, "BadZipFile")
        from hashlib import sha256

        from collector import daily_checks, fault
        from integrity import audit_originals, verify
        from publication import sync_reason

        now = datetime.now(UTC)
        with db.transaction(force_rollback=True):
            db.execute("DELETE FROM archive_status WHERE key='source_clocks'")
            db.execute(
                "INSERT INTO checked_day VALUES(%s,%s) ON CONFLICT(day) DO UPDATE SET fetched=excluded.fetched",
                (today, now),
            )
            assert today not in daily_checks(db, today)
            db.execute("INSERT INTO archive_status VALUES('source_clocks','{}')")
            fetched = daily_checks(db, today)[today]
            assert fetched == now
            assert now + timedelta(minutes=5) - fetched < cadence(0)
            assert now + timedelta(minutes=25) - fetched >= cadence(0)
        print(
            "Verified the one-time clock probe preserves the normal 25-minute interval on later cycles."
        )
        old = (now - timedelta(hours=13)).isoformat()
        state = {
            "last_watch": old,
            "last_connection": now.isoformat(),
            "last_daily": now.isoformat(),
            "collector_heartbeat": now.isoformat(),
        }
        from diagnostics import (
            GIB,
            MIB,
            coverage_checks,
            forecast,
            record_volume,
            signal_times,
            source_clocks,
            utc_stamp,
        )

        class ClockClient:
            def get_sync_timestamp(self):
                return {"syncTimestamp": "2025-01-02T03:04:05"}

            def get_devices(self):
                return [{"deviceId": 42}, {"deviceId": 43, "primaryWearable": True}]

            def get_user_device(self, device):
                assert device == 43
                return {
                    "lastUploadTimeGMT": "2025-01-02T01:00:00",
                    "lastDownloadTime": "2025-01-02T02:00:00",
                    "serialNumber": "private",
                }

        client_clocks = ClockClient()
        clocks = source_clocks(
            client_clocks,
            {"lastSyncTimestampGMT": 1735787045000},
            {},
            now,
            pause=lambda _: None,
        )
        assert clocks["upload"] == "2025-01-02T01:00:00+00:00"
        assert (
            clocks["account_sync"]
            == clocks["daily_sync"]
            == "2025-01-02T03:04:05+00:00"
        )
        assert "private" not in str(clocks) and "deviceId" not in str(clocks)
        assert (
            utc_stamp("bad", now) is None
            and utc_stamp((now + timedelta(days=1)).isoformat(), now) is None
        )

        class Partial(ClockClient):
            def get_devices(self):
                return [{"deviceId": 1}, {"deviceId": 2}]

            def get_sync_timestamp(self):
                raise TimeoutError

        clocks = source_clocks(Partial(), {}, {}, now, pause=lambda _: None)
        assert (
            clocks.get("account_error")
            and "upload" not in clocks
            and not clocks.get("upload_error")
        )
        assert source_clocks(
            Partial(), {}, {"deviceId": 43}, now, pause=lambda _: None
        )["upload"]
        with db.transaction(force_rollback=True):
            # Exclude the running pilot's real volume sample from this synthetic slope.
            last_sample = today - timedelta(days=14)
            for i in range(8):
                free = 8 * GIB + (7 - i) * 128 * MIB
                stamp = last_sample - timedelta(days=7 - i)
                if i == 3:
                    record_volume(db, stamp, free - 3 * GIB)
                record_volume(db, stamp, free)
            daily_space = db.execute(
                "select day,available,lowest,highest from volume_day where day between %s and %s order by day",
                (last_sample - timedelta(days=7), last_sample),
            ).fetchall()
            assert forecast(daily_space[:7], free, 4 * GIB)["days"] is None
            expected = forecast(daily_space, free, 4 * GIB)
            assert (
                expected["days"] == 32
                and expected["update_days"] == 8
                and expected["rate_mb"] == 128
            )
            assert (
                expected["buffer_gb"] == 3
                and forecast(daily_space, free, 6 * GIB)["buffer_short"]
            )
            assert (
                forecast(
                    [(r[0], free, free, free) for r in daily_space], free, 4 * GIB
                )["days"]
                is None
            )
            assert len(coverage_checks(db, today)) == 56
            assert all(
                datetime.fromisoformat(t) <= datetime.now(UTC)
                for t in signal_times(db).values()
            )
        print(
            "Verified source clocks, ambiguous devices, missing sync metadata, sampled disk pressure and forecast thresholds."
        )
        from capacity import (
            SCRATCH,
            SpaceShortage,
            estimate,
            import_slot,
            inspect_export,
        )

        trial = estimate(10 * MIB, 12 * GIB, 7 * GIB, 2 * GIB)
        assert trial["required"] == (30 + 256) * MIB + SCRATCH
        assert not estimate(10 * MIB, 9 * GIB, 7 * GIB, 2 * GIB)["ok"]
        assert (
            estimate(10 * MIB, 9 * GIB + trial["required"], 7 * GIB, 2 * GIB)["margin"]
            == 0
        )

        def zip_bytes(name, data):
            mem = io.BytesIO()
            with zipfile.ZipFile(mem, "w") as testzip:
                testzip.writestr(name, data)
            return mem.getvalue()

        inner = zip_bytes("demo.fit", bytes(2048))
        outer = zip_bytes("nested.zip", inner)
        layered = io.BytesIO(zip_bytes("outer.zip", outer))
        plan = inspect_export(layered, SCRATCH)
        assert (
            plan["nested"] == len(inner) + len(outer) and plan["database"] == 256 * MIB
        )
        with patch(
            "capacity.budget", return_value=(SCRATCH + 256 * MIB + len(outer) - 1, 0)
        ):
            try:
                inspect_export(layered, SCRATCH)
            except SpaceShortage:
                pass
            else:
                raise AssertionError("nested staging should be blocked")
        with import_slot():
            try:
                with import_slot():
                    raise AssertionError("overlapping upload should be blocked")
            except BlockingIOError:
                pass
        from unittest.mock import Mock

        from server import NONCE, Handler

        # A ZIP that passed the initial estimate can still be too large once staged.
        with tempfile.TemporaryDirectory() as root:
            pointer = Path(root) / "current"
            pointer.symlink_to("previous.zip")
            raw = layered.getvalue()
            request = Mock(
                headers={"Content-Length": str(len(raw)), "X-Garmin-Nonce": NONCE},
                rfile=io.BytesIO(raw),
            )
            with (
                patch("server.IMPORTS", root),
                patch("server.limits", return_value=(10 * GIB, 5 * GIB, 2 * GIB)),
                patch("capacity.budget", return_value=(7 * GIB, 5 * GIB)),
            ):
                Handler.receive_export(request)
            request.send_error.assert_called_once_with(507)
            assert list(Path(root).iterdir()) == [
                pointer
            ] and pointer.readlink() == Path("previous.zip")
        print(
            "Verified upload estimates, nested ZIP capacity, exclusive staging and preservation on rejection."
        )
        assert sync_reason(state, now) == "unknown_upload"
        stamp = now.isoformat()
        state["clocks"] = {
            "checked": stamp,
            "upload": old,
            "daily_sync": old,
            "account_sync": stamp,
        }
        assert sync_reason(state, now) == "watch"
        assert (
            sync_reason(dict(state, clocks={"checked": old, "upload": old}), now)
            == "unknown_upload"
        )
        state["clocks"]["upload"] = stamp
        assert sync_reason(state, now) == "summary"
        state["clocks"]["daily_sync"] = stamp
        assert sync_reason(state, now) == "measurements"
        assert sync_reason(dict(state, last_watch=stamp), now) == "ok"
        assert sync_reason(dict(state, today_failed=True), now) == "daily"
        with db.transaction(force_rollback=True):
            db.execute("DELETE FROM sync_issue WHERE family='daily'")
            db.execute(
                "INSERT INTO sync_issue(day,family,problem) VALUES(%s,'daily','timeout')",
                (today - timedelta(days=12),),
            )
            issue = diagnostics(db, today)
            assert issue["past_failures"] == 1 and not issue["today_failed"]
            assert (
                sync_reason(
                    dict(state, last_watch=stamp, problems=issue["problems"]), now
                )
                == "ok"
            )
            db.execute(
                "INSERT INTO sync_issue(day,family,problem) VALUES(%s,'daily','timeout')",
                (today,),
            )
            assert diagnostics(db, today)["today_failed"]
        assert sync_reason(dict(state, last_connection=old), now) == "cloud"
        assert sync_reason(dict(state, last_daily=old), now) == "daily"
        assert (
            sync_reason(dict(state, last_connection=old, collector_heartbeat=old), now)
            == "collector"
        )
        assert sync_reason(dict(state, collector_fault="login"), now) == "login"
        assert (
            sync_reason(
                dict(
                    state,
                    collector_fault="cloud",
                    collector_heartbeat=(now - timedelta(minutes=55)).isoformat(),
                ),
                now,
            )
            == "cloud"
        )
        assert fault(TimeoutError()) == "cloud" and fault(ValueError()) == "collector"
        with db.transaction(force_rollback=True):
            for table, kind in (("original_fit", "fit"), ("ecg_original", "ecg")):
                payload = b"inventory-test"
                digest = sha256(payload).hexdigest()
                db.execute(f"INSERT INTO {table} VALUES(%s,%s)", (digest, payload))
                db.execute("DELETE FROM archive_status WHERE key='integrity'")
                audit_originals(db, lambda _: None)
                before = diagnostics(db, today)["integrity"]
                assert (
                    before["missing"] == 0
                    and before["expected_" + kind] == before[kind]
                )
                db.execute(f"DELETE FROM {table} WHERE digest=%s", (digest,))
                different = b"alternate"
                db.execute(
                    f"INSERT INTO {table} VALUES(%s,%s)",
                    (sha256(different).hexdigest(), different),
                )
                report = diagnostics(db, today)
                assert report["integrity_status"] == "Originale fehlen"
                assert (
                    report["integrity"]["missing_" + kind] == 1
                    and report["integrity"]["mismatches"] == 0
                )
                db.execute("DELETE FROM archive_status WHERE key='integrity'")
                audit_originals(db, lambda _: None)
                assert diagnostics(db, today)["integrity"]["missing"] == 1
                db.execute(f"INSERT INTO {table} VALUES(%s,%s)", (digest, payload))
                assert diagnostics(db, today)["integrity"]["missing"] == 0
        print(
            "Verified missing originals despite same-count replacement, re-audit, restoration and upstream sync failure classification."
        )

        with db.transaction(force_rollback=True):
            checked = verify(db, lambda _: None)
            assert checked["fit"] > 0 and checked["mismatches"] == 0
            db.execute("INSERT INTO ecg_original VALUES('broken',%s)", (b"fixture",))
            db.execute("DELETE FROM archive_status WHERE key='integrity'")
            audit_originals(db, lambda _: None)
            audit_originals(
                db, lambda _: (_ for _ in ()).throw(AssertionError("premature rescan"))
            )
            report = diagnostics(db, today)
            assert (
                report["integrity_status"] == "Prüfsummenfehler"
                and report["integrity"]["mismatches"] == 1
            )
            assert db.execute(
                "SELECT content FROM ecg_original WHERE digest='broken'"
            ).fetchone() == (b"fixture",)
        print(
            "Verified original file checksums and detection of a damaged ECG without modification."
        )
        from collector import record_queues

        record_queues(db, today, 0, 3, 5)
        backlog = diagnostics(db, today)
        assert backlog["failed_sources"] >= 1 and backlog["retrying_sources"] >= 1
        assert backlog["pending_details"] >= 4 and backlog["pending_verification"] >= 5
        assert backlog["health"] != "Aktuell"
        db.execute("DELETE FROM archive_status WHERE key='collector_fault'")
        db.execute(
            "UPDATE archive_status SET value='Aktuell' WHERE key='import_status'"
        )
        for offset in range(3):
            db.execute(
                "INSERT INTO family_check(day,family,result) VALUES(%s,'wellness_fit','Format prüfen · BadZipFile') ON CONFLICT(day,family) DO UPDATE SET result=excluded.result",
                (today - timedelta(days=offset),),
            )
        status = diagnostics(db, today)
        assert (
            status["health"] == "Teilweise synchronisiert"
            and "wellness_fit" in status["problems"]
        )
        assert "last_daily" not in status
        publish(db, today)
    with connect() as db:
        first = history(db, "")
    client.activity = []
    fetch()
    with connect() as db:
        assert db.execute(
            "SELECT active FROM workout WHERE garmin_id='9876543'"
        ).fetchone() == (True,)
        db.execute(
            "UPDATE workout SET missing_since=now()-interval '2 hours' WHERE garmin_id='9876543'"
        )
    fetch()
    with connect() as db:
        assert db.execute(
            "SELECT active FROM workout WHERE garmin_id='9876543'"
        ).fetchone() == (False,)
        publish(db, today)
    with connect() as db:
        delta = history(db, first["cursor"])
        assert (
            not delta["full"]
            and len(delta["days"]) == 1
            and delta["days"][0]["metrics"]["workouts_all"] == 0
        )
    with connect() as db:
        assert history(db, delta["cursor"])["days"] == []
    client.activity = Broken.activity
    fetch()
    with connect() as db:
        assert db.execute(
            "SELECT active FROM workout WHERE garmin_id='9876543'"
        ).fetchone() == (True,)
    assert [cadence(i).total_seconds() / 60 for i in (0, 1, 7, 30)] == [
        25,
        150,
        1440,
        10080,
    ]
    with patch.object(client, "get_stats", wraps=client.get_stats) as mock:
        cycle = Cycle(client)
        cycle.get_stats("test")
        cycle.get_stats("test")
        assert mock.call_count == 1


reliability()
print(
    "Verified clock wrap, idempotent cloud preservation, corrupt workout recovery, partial sync, deltas and caching."
)
