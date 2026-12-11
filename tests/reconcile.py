"""Verify an overlapping export and a later cloud correction in a disposable archive."""

import os
import tempfile
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path

from collector import backfill_days, fetch_day
from importer import import_export, inventory
from psycopg.types.json import Jsonb

from archive import connect, daily, initialize, projection, sleep_seconds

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
