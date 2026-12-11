"""Verify an overlapping export and a later cloud correction in a disposable archive."""

import os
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
