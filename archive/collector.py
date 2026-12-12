"""One worker writes the archive. A completed date also serves as its resume marker."""

import io
import json
import logging
import os
import time
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from battery_windows import publish_boundaries
from cloud_fields import sleep_record
from connect_sources import sync_sources
from field_checks import EXTRA, plan_checks, run_checks, supplements
from importer import fit_data, import_export, sample_rows, sleep_samples
from metrics import CLOUD_READERS
from observations import api_seen, observation_time, observe
from remote import collect_family, family_gaps
from stress_sync import sync_stress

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

LOG = logging.getLogger(__name__)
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
        raise TypeError("Missing activity response")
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
        dto = sleep_record(nights)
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
        observe(db, "respiration", breath, day, observation_time(breath, day), "cloud")
        summary = hrv.get("hrvSummary") or {}
        observe(
            db,
            "hrv_summary",
            {
                "weekly_average": summary.get("weeklyAvg"),
                "last_night_average": summary.get("lastNightAvg"),
                "last_night_5_min_high": summary.get("lastNight5MinHigh"),
                "status": summary.get("status"),
                "baseline_low_upper": (summary.get("baseline") or {}).get("lowUpper"),
                "baseline_balanced_lower": (summary.get("baseline") or {}).get(
                    "balancedLow"
                ),
                "baseline_balanced_upper": (summary.get("baseline") or {}).get(
                    "balancedUpper"
                ),
            },
            day,
            observation_time(summary, day),
            "cloud",
        )
        sample_rows(db, points, 1)
        publish_boundaries(db, day, stats, dto)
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
                        imported = fit_data(
                            db,
                            io.BytesIO(activity.read(filename)),
                            activity_id=str(uid),
                            source_day=local_day,
                            api_fit=True,
                        )
                        if not imported:
                            continue
                        api_seen(db, ["private:workout_fit"])
                        db.execute(
                            "INSERT INTO cloud_original VALUES(%s) ON CONFLICT DO NOTHING",
                            (wid,),
                        )
        db.execute(
            """INSERT INTO checked_day VALUES(%s,now()) ON CONFLICT(day) DO UPDATE SET fetched=now()""",
            (day,),
        )
        mark(db, "last_sync", datetime.now(UTC).isoformat())
    return {("get_stats", stamp): stats, ("get_sleep_data", stamp): nights}


def backfill_days(end, first, pilot_days):
    start = date.fromisoformat(first)
    days = {start + timedelta(days=n) for n in range(max(0, (end - start).days))}
    days.update(d for d in pilot_days if d < end)
    return sorted(days)


def attempt_export(mode, failed_signature, retry_at):
    try:
        upload = Path("/data/imports/current")
        source = upload.resolve(strict=True) if upload.is_symlink() else EXPORT
        stat = source.stat()
    except FileNotFoundError:
        return None, 0
    except PermissionError:
        with connect() as db:
            mark(db, "export_result", "Kein Lesezugriff auf den Exportordner")
        return None, 0
    if source.is_file():
        signature = f"v2.3:{stat.st_size}:{stat.st_mtime_ns}:{mode}"
        if signature == failed_signature and time.monotonic() < retry_at:
            return failed_signature, retry_at
        with connect() as db:
            done = db.execute(
                "SELECT value FROM archive_status WHERE key='export_signature'"
            ).fetchone()
        if not done or done[0] != signature:
            with connect() as db:
                mark(db, "import_status", "Import läuft")
            try:
                import_export(source, mode)
            except (zipfile.BadZipFile, ValueError, OSError) as exc:
                with connect() as db:
                    mark(
                        db,
                        "export_result",
                        "Export erneut prüfen: " + type(exc).__name__,
                    )
                return signature, time.monotonic() + 3600
            with connect() as db:
                mark(db, "export_signature", signature)
    return None, 0


def run():
    from garminconnect import Garmin

    logging.basicConfig(level=logging.INFO)
    delay = 60
    client = None
    failed_signature, retry_at = None, 0
    while True:
        try:
            mode = os.environ["EXPORT_MODE"]
            failed_signature, retry_at = attempt_export(
                mode, failed_signature, retry_at
            )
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
            plan_checks()
            checks_pending = run_checks(client)
            with connect() as db:
                synced = dict(db.execute("SELECT day,fetched FROM checked_day"))
                raw = db.execute(
                    "SELECT value FROM archive_status WHERE key='export_inventory'"
                ).fetchone()
                db.execute(
                    "INSERT INTO archive_status(key,value) VALUES('cloud_live_since',%s) ON CONFLICT DO NOTHING",
                    (str(today - timedelta(days=2)),),
                )
                live_since = db.execute(
                    "SELECT value FROM archive_status WHERE key='cloud_live_since'"
                ).fetchone()[0]
                pilot_days = (
                    [
                        row[0]
                        for row in db.execute(
                            "SELECT day FROM day_source WHERE source='export' UNION SELECT day FROM workout"
                        )
                    ]
                    if mode == "pilot" and raw
                    else []
                )
            recent = [today - timedelta(days=d) for d in range(3)]
            oldest = json.loads(raw[0]).get("first") if raw else None
            first = (
                (os.environ.get("CLOUD_START") or oldest) if mode == "full" else None
            )
            backfill = backfill_days(recent[-1], first or live_since, pilot_days)
            pending = [
                day
                for day in recent
                if day not in synced
                or datetime.now(UTC) - synced[day] >= timedelta(hours=1)
            ]
            with connect() as db:
                complete = {
                    r[0]
                    for r in db.execute("""SELECT d.day FROM ha_daily d JOIN export_activity_day a USING(day)
                    WHERE d.metrics ?& ARRAY['steps_today','sleep_hours','overnight_hrv','resting_heart_rate']""")
                }
            pending.extend(
                day for day in backfill if day not in synced and day not in complete
            )
            stress_inputs = {}
            for day in pending[:24]:
                with connect() as db:
                    mark(db, "import_status", f"Synchronisiere {day}")
                inputs = fetch_day(client, day)
                if day in recent:
                    stress_inputs.update(inputs)
                time.sleep(5)
            for day in recent:
                for family in CLOUD_READERS:
                    with connect() as db:
                        fresh = db.execute(
                            "SELECT 1 FROM family_check WHERE day=%s AND family=%s AND checked>now()-interval '1 hour'",
                            (day, family),
                        ).fetchone()
                        if not fresh:
                            collect_family(db, client, family, day)
            for day in recent:
                for family in EXTRA:
                    with connect() as db:
                        name = "additional_" + family
                        if not db.execute(
                            "SELECT 1 FROM family_check WHERE day=%s AND family=%s AND checked>now()-interval '1 hour'",
                            (day, name),
                        ).fetchone():
                            supplements(db, client, family, day, time.sleep)
                            db.execute(
                                """INSERT INTO family_check(day,family,result) VALUES(%s,%s,'abgefragt') ON CONFLICT(day,family) DO UPDATE SET result=excluded.result,checked=now()""",
                                (day, name),
                            )
            sync_sources(client, today, stress_inputs=stress_inputs)
            stress_pending = sync_stress(client, today, stress_inputs)
            gaps = []
            if first and mode == "full":
                with connect() as db:
                    gaps = family_gaps(db, first, recent[-1])
                for day, family in gaps:
                    with connect() as db:
                        collect_family(db, client, family, day)
                    time.sleep(4)
            with connect() as db:
                mark(
                    db,
                    "import_status",
                    "Aktuell"
                    if len(pending) <= 24 and not gaps
                    else "Historischer Import",
                )
            delay = 60
            time.sleep(
                30 if pending or gaps or checks_pending or stress_pending else 300
            )
        except Exception as err:  # noqa: BLE001 - keep the unattended sync worker running
            # Provider errors can contain account details. Only log the exception type.
            LOG.warning("Import will resume: %s", type(err).__name__)
            with connect() as db:
                mark(db, "import_status", f"Wiederholung: {type(err).__name__}")
            client = None
            time.sleep(delay)
            delay = min(delay * 2, 3600)


if __name__ == "__main__":
    run()
