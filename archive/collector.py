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
from importer import fit_data, import_export, sample_rows

LOG = logging.getLogger(__name__)
CONFIG = Path("/data/options.json")
EXPORT = Path("/config/garmin.zip")


class DayClient:
    """The upstream parsers sometimes request the same endpoint more than once for a day."""

    def __init__(self, client):
        self.client = client
        self.responses = {}

    def __getattr__(self, name):
        method = getattr(self.client, name)

        def read(*args):
            key = (name, args)
            if key not in self.responses:
                self.responses[key] = method(*args)
            return self.responses[key]

        return read


def fetch_day(client, day):
    import garmin_fetch as upstream

    upstream.garmin_obj = cache = DayClient(client)
    stamp = str(day)
    stats = cache.get_stats(stamp) or {}
    nights = cache.get_sleep_data(stamp) or {}
    hrv = cache.get_hrv_data(stamp) or {}
    activities = cache.get_activities_by_date(stamp, stamp)
    if not isinstance(activities, list):
        raise ValueError("Missing activity response")
    points = []
    metrics = {
        "HeartRate": "heart_rate",
        "stressLevel": "stress",
        "BodyBatteryLevel": "body_battery",
        "hrvValue": "hrv",
        "SleepStageLevel": "sleep_stage",
        "BreathingRate": "respiration",
    }
    for read in (
        upstream.get_intraday_hr,
        upstream.get_intraday_stress,
        upstream.get_intraday_hrv,
        upstream.get_intraday_br,
        upstream.get_sleep_data,
    ):
        if read == upstream.get_sleep_data and not (
            nights.get("dailySleepDTO") or {}
        ).get("sleepEndTimestampGMT"):
            continue
        for point in read(stamp):
            for field, value in point["fields"].items():
                if field in metrics and number(value):
                    points.append((metrics[field], instant(point["time"]), value))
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
                    "SELECT 1 FROM workout_point WHERE workout_id=%s LIMIT 1", (wid,)
                ).fetchone()
            ):
                continue
            try:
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
                else min(max(synced, default=recent[-1]), recent[-1])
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
