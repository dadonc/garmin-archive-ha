"""Verify an overlapping export and a later cloud correction in a disposable archive."""

import os
from datetime import date
from pathlib import Path

from archive import connect, projection, daily
from importer import import_export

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
    db.execute(
        "INSERT INTO imported_file SELECT digest,member,'full' FROM imported_file WHERE member LIKE '%sleepData.json' AND selection='pilot' ON CONFLICT DO NOTHING"
    )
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
