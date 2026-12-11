"""One worker writes the archive. A completed date also serves as its resume marker."""

import io
import json
import logging
import os
import time
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from archive import (
    ZONE,
    connect,
    daily,
    instant,
    mark,
    number,
    sleep,
    wellness,
    workout,
)
from importer import fit_data, import_export, sample_rows, sleep_samples

LOG = logging.getLogger(__name__)
CONFIG = Path("/data/options.json")
EXPORT = Path("/config/garmin.zip")


def optional(method, day):
    """Garmin may have no records for a metric on an older device or day."""
    try:
        return method(day) or {}
    except Exception as error:
        # The client wraps HTTP errors; preserve auth, rate limits and outages for retry.
        cause = error
        while cause is not None:
            if getattr(getattr(cause, "response", None), "status_code", None) in (
                404,
                410,
            ):
                return {}
            cause = cause.__cause__
        raise


def fetch_day(client, day, *, pause=time.sleep):
    stamp = str(day)

    def read(method):
        pause(1)
        return optional(method, stamp)

    stats = read(client.get_stats)
    nights = read(client.get_sleep_data)
    hrv = read(client.get_hrv_data)
    heart = read(client.get_heart_rates)
    stress = read(client.get_stress_data)
    breath = read(client.get_respiration_data)
    pause(1)
    activities = client.get_activities_by_date(stamp, stamp)
    if not isinstance(activities, list):
        raise ValueError("Missing activity response")
    points = []
    for key, rows, index in (
        ("heart_rate", heart.get("heartRateValues"), 1),
        ("stress", stress.get("stressValuesArray"), 1),
        ("body_battery", stress.get("bodyBatteryValuesArray"), 2),
        ("respiration", breath.get("respirationValuesArray"), 1),
    ):
        for row in rows or ():
            if len(row) > index and row[0] is not None and number(row[index]):
                points.append((key, instant(row[0]), row[index]))
    for row in hrv.get("hrvReadings") or ():
        if row.get("readingTimeGMT") and number(row.get("hrvValue")):
            points.append(("hrv", instant(row["readingTimeGMT"]), row["hrvValue"]))
    points.extend(sleep_samples(nights))
    with connect() as db:
        if stats:
            wellness(
                db,
                {**stats, "calendarDate": stats.get("calendarDate") or stamp},
                "cloud",
            )
        dto = nights.get("dailySleepDTO") or {}
        if dto:
            sleep(
                db, {**dto, "calendarDate": dto.get("calendarDate") or stamp}, "cloud"
            )
        daily(
            db,
            day,
            {"overnight_hrv": (hrv.get("hrvSummary") or {}).get("lastNightAvg")},
            "cloud",
        )
        sample_rows(db, points, 1)
        battery = [(t, v) for m, t, v in points if m == "body_battery"]
        if battery:
            daily(db, day, {"body_battery": max(battery)[1]}, "cloud")
        for a in activities:
            uid = a.get("activityId")
            local_day = date.fromisoformat((a.get("startTimeLocal") or stamp)[:10])
            wid = workout(
                db,
                uid,
                a["startTimeGMT"],
                local_day,
                (a.get("activityType") or {}).get("typeKey", "other"),
                a.get("duration"),
                a.get("distance"),
                "cloud",
            )
            if (
                uid is None
                or a.get("manualActivity")
                or db.execute(
                    "SELECT 1 FROM cloud_original WHERE workout_id=%s", (wid,)
                ).fetchone()
            ):
                continue
            try:
                pause(1)
                payload = client.download_activity(
                    uid, dl_fmt=client.ActivityDownloadFormat.ORIGINAL
                )
            except Exception as err:
                response = getattr(err, "response", None)
                if getattr(response, "status_code", None) in (404, 410):
                    continue
                raise
            if payload:
                with zipfile.ZipFile(io.BytesIO(payload)) as activity:
                    filename = next(
                        (f for f in activity.namelist() if f.lower().endswith(".fit")),
                        None,
                    )
                    if filename:
                        fit_data(
                            db,
                            io.BytesIO(activity.read(filename)),
                            activity_id=str(uid),
                            source_day=local_day,
                        )
                        db.execute(
                            "INSERT INTO cloud_original VALUES(%s) ON CONFLICT DO NOTHING",
                            (wid,),
                        )
        db.execute(
            """INSERT INTO checked_day VALUES(%s,now()) ON CONFLICT(day) DO UPDATE SET fetched=now()""",
            (day,),
        )
        mark(db, "last_sync", datetime.now(UTC).isoformat())


def run():
    from garminconnect import Garmin

    logging.basicConfig(level=logging.INFO)
    delay = 60
    client = None
    while True:
        try:
            options = json.loads(CONFIG.read_text())
            mode = options["export_mode"]
            if EXPORT.is_file():
                stat = EXPORT.stat()
                signature = f"{stat.st_size}:{stat.st_mtime_ns}:{mode}"
                with connect() as db:
                    done = db.execute(
                        "SELECT value FROM archive_status WHERE key='export_signature'"
                    ).fetchone()
                if not done or done[0] != signature:
                    with connect() as db:
                        mark(db, "import_status", "Import läuft")
                    import_export(EXPORT, mode)
                    with connect() as db:
                        mark(db, "export_signature", signature)
            tokens = Path(os.environ["TOKEN_DIR"])
            if not any(tokens.glob("*.json")):
                with connect() as db:
                    mark(db, "import_status", "Garmin-Anmeldung ausstehend")
                time.sleep(30)
                continue
            if client is None:
                client = Garmin()
                client.login(str(tokens))
            today = datetime.now(ZONE).date()
            with connect() as db:
                synced = dict(db.execute("SELECT day,fetched FROM checked_day"))
                raw = db.execute(
                    "SELECT value FROM archive_status WHERE key='export_inventory'"
                ).fetchone()
            recent = [today - timedelta(days=d) for d in range(3)]
            oldest = json.loads(raw[0]).get("first") if raw else None
            first = options.get("cloud_start") or (oldest if mode == "full" else None)
            start = (
                date.fromisoformat(first)
                if first
                else min(min(synced, default=recent[-1]), recent[-1])
            )
            backfill = (
                start + timedelta(days=i)
                for i in range(max(0, (recent[-1] - start).days))
            )
            if oldest and mode == "pilot" and not first:
                with connect() as db:
                    pilot_days = [
                        row[0]
                        for row in db.execute(
                            "SELECT day FROM day_source WHERE source='export' UNION SELECT day FROM workout ORDER BY day"
                        )
                    ]
                from itertools import chain

                backfill = dict.fromkeys(
                    chain(backfill, (d for d in pilot_days if d < recent[-1]))
                )
            pending = [
                day
                for day in recent
                if day not in synced
                or datetime.now(UTC) - synced[day] >= timedelta(hours=1)
            ]
            pending.extend(day for day in backfill if day not in synced)
            for day in pending[:24]:
                with connect() as db:
                    mark(db, "import_status", f"Synchronisiere {day}")
                fetch_day(client, day)
                time.sleep(5)
            with connect() as db:
                mark(
                    db,
                    "import_status",
                    "Aktuell" if len(pending) <= 24 else "Historischer Import",
                )
            delay = 60
            time.sleep(30 if pending else 300)
        except Exception as err:
            # Provider errors can contain account details. Only log the exception type.
            LOG.warning("Import will resume: %s", type(err).__name__)
            with connect() as db:
                mark(db, "import_status", f"Wiederholung: {type(err).__name__}")
            client = None
            time.sleep(delay)
            delay = min(delay * 2, 3600)


if __name__ == "__main__":
    run()
