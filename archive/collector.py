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
from capacity import SCRATCH, SpaceShortage, budget, import_slot, inspect_export, limits
from cloud_fields import sleep_record
from connect_sources import http_status, sync_sources
from diagnostics import record_volume, source_clocks
from field_checks import EXTRA, plan_checks, run_checks, supplements
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from importer import fit_data, import_export, sample_rows, sleep_samples
from integrity import audit_originals
from metrics import CLOUD_READERS
from monitoring import repair_monitoring
from observations import api_seen, observation_time, observe
from publication import prune_uploads, publish
from remote import collect_family, family_gaps
from schedule import Cycle, cadence
from stress_sync import pending_stress, sync_stress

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
        seen = []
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
            seen.append(wid)
            if uid is not None and not a.get("manualActivity"):
                db.execute(
                    """INSERT INTO workout_download(workout_id)
                    SELECT %s::bigint WHERE NOT EXISTS(SELECT FROM cloud_original WHERE workout_id=%s)
                    ON CONFLICT DO NOTHING""",
                    (wid, wid),
                )
            elif a.get("manualActivity"):
                db.execute("DELETE FROM workout_download WHERE workout_id=%s", (wid,))
        # Only a complete listing can retire previously cloud-confirmed activities.
        # Retain all originals, require a second observation and allow reactivation.
        if len(activities) < 100 and all(
            a.get("activityId") is not None for a in activities
        ):
            db.execute(
                """UPDATE workout SET missing_since=coalesce(missing_since,now()),
                    active=missing_since IS NULL OR missing_since>now()-interval '1 hour'
                    WHERE day=%s AND active AND priority=2 AND garmin_id IS NOT NULL AND NOT(id=ANY(%s::bigint[]))""",
                (day, seen),
            )
            db.execute(
                "DELETE FROM workout_download USING workout WHERE workout_id=id AND NOT active"
            )
        db.execute(
            """INSERT INTO checked_day VALUES(%s,now()) ON CONFLICT(day) DO UPDATE SET fetched=now()""",
            (day,),
        )
        now = datetime.now(UTC)
        mark(db, "last_connection", now.isoformat())
        if (
            day == now.astimezone(ZONE).date()
            and stats.get("includesWellnessData", True)
            and any(
                number(stats.get(field))
                for field in (
                    "totalSteps",
                    "restingHeartRate",
                    "totalDistanceMeters",
                    "bodyBatteryMostRecentValue",
                )
            )
            and (stats.get("calendarDate") or stamp) == stamp
        ):
            mark(db, "last_sync", now.isoformat())
            mark(db, "last_daily", now.isoformat())
    return {("get_stats", stamp): stats, ("get_sleep_data", stamp): nights}


def backfill_days(end, first, pilot_days):
    start = date.fromisoformat(first)
    days = {start + timedelta(days=n) for n in range(max(0, (end - start).days))}
    days.update(d for d in pilot_days if d < end)
    return sorted(days)


def attempt_export(mode, failed_signature, retry_at):
    try:
        with import_slot():
            return import_current_export(mode, failed_signature, retry_at)
    except BlockingIOError:
        return failed_signature, retry_at


def import_current_export(mode, failed_signature, retry_at):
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
            try:
                _, reserve, update = limits()
                floor = reserve + update + SCRATCH
                inspect_export(source, floor)
                with connect() as db:
                    mark(db, "import_status", "Import läuft")
                import_export(source, mode, floor=floor)
            except SpaceShortage as exc:
                with connect() as db:
                    mark(db, "export_result", str(exc))
                return signature, time.monotonic() + 3600
            except (zipfile.BadZipFile, ValueError, OSError, RuntimeError) as exc:
                with connect() as db:
                    mark(
                        db,
                        "export_result",
                        "Export erneut prüfen: " + type(exc).__name__,
                    )
                return signature, time.monotonic() + 3600
            with connect() as db:
                mark(db, "export_signature", signature)
        if upload.is_symlink() and upload.resolve() == source:
            with connect() as db:
                result = db.execute(
                    "SELECT value FROM archive_status WHERE key='export_result'"
                ).fetchone()
            if (
                result
                and result[0].startswith("{")
                and not any(
                    k.startswith("unreadable") and v
                    for k, v in json.loads(result[0]).items()
                )
            ):
                with connect() as db:
                    done = db.execute(
                        "SELECT value FROM archive_status WHERE key='export_done'"
                    ).fetchone()
                    if (
                        mode == "full"
                        and done
                        and done[0] == source.stem + ":full"
                        and json.loads(result[0]).get("ok")
                    ):
                        db.execute(
                            "INSERT INTO completed_upload VALUES(%s) ON CONFLICT DO NOTHING",
                            (source.stem,),
                        )
                        completed = {
                            r[0]
                            for r in db.execute("SELECT digest FROM completed_upload")
                        }
                        prune_uploads(upload.parent, time.time(), completed)
    return None, 0


def critical(err):
    return isinstance(
        err, (GarminConnectAuthenticationError, GarminConnectTooManyRequestsError)
    ) or http_status(err) in (401, 429)


def downloads(client, pause=time.sleep):
    with connect() as db:
        tasks = db.execute("""SELECT id,garmin_id,day,attempts FROM workout_download JOIN workout ON id=workout_id
             WHERE active AND retry_at<=now() ORDER BY retry_at LIMIT 3""").fetchall()
    for wid, uid, day, attempts in tasks:
        try:
            pause(1)
            payload = client.download_activity(
                uid, dl_fmt=client.ActivityDownloadFormat.ORIGINAL
            )
            with zipfile.ZipFile(io.BytesIO(payload)) as activity, connect() as db:
                filename = next(
                    (f for f in activity.namelist() if f.lower().endswith(".fit")), None
                )
                if not filename or not fit_data(
                    db,
                    io.BytesIO(activity.read(filename)),
                    activity_id=uid,
                    source_day=day,
                    api_fit=True,
                ):
                    raise ValueError("Missing original")
                api_seen(db, ["private:workout_fit"])
                db.execute(
                    "INSERT INTO cloud_original VALUES(%s) ON CONFLICT DO NOTHING",
                    (wid,),
                )
                db.execute("DELETE FROM workout_download WHERE workout_id=%s", (wid,))
        except Exception as err:
            if critical(err):
                raise
            with connect() as db:
                delay = (
                    timedelta(days=7)
                    if http_status(err) in (404, 410)
                    else timedelta(minutes=min(1440, 15 * 2 ** min(7, attempts)))
                )
                db.execute(
                    """UPDATE workout_download SET attempts=attempts+1,retry_at=now()+%s,problem=%s
                        WHERE workout_id=%s""",
                    (delay, type(err).__name__, wid),
                )


def attempt(day, family, call, *args, **kwargs):
    """Retry a failed source separately. Keep service-wide limits global."""
    try:
        result = call(*args, **kwargs)
    except Exception as err:
        if critical(err):
            raise
        LOG.warning("%s: %s", family, type(err).__name__)
        with connect() as db:
            db.execute(
                """INSERT INTO sync_issue(day,family,problem) VALUES(%s,%s,%s)
                ON CONFLICT(day,family) DO UPDATE SET checked=now(),problem=excluded.problem""",
                (day, family, type(err).__name__),
            )
        return None
    with connect() as db:
        db.execute("DELETE FROM sync_issue WHERE day=%s AND family=%s", (day, family))
    return result


def detail(client, day, name):
    with connect() as db:
        if name in CLOUD_READERS:
            collect_family(db, client, name, day)
        else:
            result = supplements(
                db, client, name.removeprefix("additional_"), day, time.sleep
            )
            db.execute(
                """INSERT INTO family_check(day,family,result) VALUES(%s,%s,%s)
                    ON CONFLICT(day,family) DO UPDATE SET result=excluded.result,checked=now()""",
                (day, name, result),
            )
        return db.execute(
            "SELECT 1 FROM family_check WHERE day=%s AND family=%s", (day, name)
        ).fetchone()


def record_queues(db, today, daily_count, detail_count, gap_count):
    checks = db.execute("""SELECT
         (SELECT count(DISTINCT (family,day)) FROM api_field_check WHERE result IS NULL)
        +(SELECT count(*) FROM hydration_recheck)""").fetchone()[0]
    verification = checks + gap_count + len(pending_stress(db, today))
    mark(db, "pending_daily", str(daily_count))
    mark(db, "pending_details", str(detail_count))
    mark(db, "pending_verification", str(verification))
    mark(
        db,
        "import_status",
        "Historischer Import"
        if daily_count or detail_count or verification
        else "Aktuell",
    )


def daily_checks(db, today):
    synced = dict(db.execute("SELECT day,fetched FROM checked_day"))
    # Collect the new diagnostics once after an upgrade, then use the normal cadence.
    probe = db.execute(
        "SELECT 1 FROM archive_status WHERE key='source_clocks'"
    ).fetchone()
    if probe is None:
        synced.pop(today, None)
    return synced


def collect(client, today, mode):
    now = datetime.now(UTC)
    with connect() as db:
        synced = daily_checks(db, today)
        raw = db.execute(
            "SELECT value FROM archive_status WHERE key='export_inventory'"
        ).fetchone()
        db.execute(
            "INSERT INTO archive_status VALUES('cloud_live_since',%s) ON CONFLICT DO NOTHING",
            (str(today - timedelta(days=2)),),
        )
        live_since = db.execute(
            "SELECT value FROM archive_status WHERE key='cloud_live_since'"
        ).fetchone()[0]
        pilot_days = (
            [
                r[0]
                for r in db.execute(
                    "SELECT day FROM day_source WHERE source='export' UNION SELECT day FROM workout"
                )
            ]
            if mode == "pilot" and raw
            else []
        )
        complete = {
            r[0]
            for r in db.execute("""SELECT d.day FROM ha_daily d JOIN export_activity_day a USING(day)
            WHERE d.metrics ?& ARRAY['steps_today','sleep_hours','overnight_hrv','resting_heart_rate']""")
        }
        checked = {
            (d, f): stamp
            for d, f, stamp in db.execute(
                "SELECT day,family,checked FROM family_check WHERE day>=%s",
                (today - timedelta(days=30),),
            )
        }
        issues = {
            (d, f): stamp
            for d, f, stamp in db.execute("SELECT day,family,checked FROM sync_issue")
        }
    oldest = json.loads(raw[0]).get("first") if raw else None
    first = (os.environ.get("CLOUD_START") or oldest) if mode == "full" else None
    span = 30 if mode == "full" else 2
    recent = [
        today - timedelta(days=i)
        for i in range(span + 1)
        if i <= 2 or not first or today - timedelta(days=i) >= date.fromisoformat(first)
    ]
    backfill = backfill_days(recent[-1], first or live_since, pilot_days)

    def retry(d, f):
        return (d, f) not in issues or now - issues[d, f] >= timedelta(hours=1)

    pending = [
        d
        for d in recent
        if d not in synced or now - synced[d] >= cadence((today - d).days)
    ]
    pending.extend(
        day for day in reversed(backfill) if day not in synced and day not in complete
    )
    for d, f in issues:
        if f == "daily" and d not in pending:
            pending.append(d)
    inputs = {}
    todo = [d for d in pending if retry(d, "daily")]
    with connect() as db:
        mark(db, "pending_days", str(sum(d < today for d in pending)))
        mark(db, "pending_daily", str(len(pending)))
    for day in todo[:4]:
        with connect() as db:
            mark(db, "import_status", f"Synchronisiere {day}")
        result = attempt(day, "daily", fetch_day, client, day)
        if result is not None:
            pending.remove(day)
            if day in recent:
                inputs.update(result)
            if day == today:
                clocks = source_clocks(
                    client,
                    result.get(("get_stats", str(day)), {}),
                    sleep_record(result.get(("get_sleep_data", str(day)), {})),
                    datetime.now(UTC),
                )
                with connect() as db:
                    mark(db, "source_clocks", json.dumps(clocks))
        time.sleep(5)
    with connect() as db:
        mark(db, "pending_days", str(sum(d < today for d in pending)))
        if todo:
            publish(db, today)
    downloads(client)
    names = [*CLOUD_READERS, *("additional_" + f for f in EXTRA)]
    due = [
        (d, f)
        for d in recent
        for f in names
        if retry(d, f)
        and (
            (d, f) not in checked
            or now - checked[d, f] >= max(timedelta(hours=1), cadence((today - d).days))
        )
    ]
    due.extend(
        (d, f) for d, f in issues if d not in recent and f in names and retry(d, f)
    )
    with connect() as db:
        mark(db, "pending_daily", str(len(pending)))
        mark(db, "pending_details", str(len(due)))
    for day, family in due[:16]:
        attempt(day, family, detail, client, day, family)
    source_backlog = attempt(
        today,
        "sources",
        sync_sources,
        client,
        today,
        stress_inputs=inputs,
        recent=recent,
    )
    stress_pending = attempt(today, "validation", sync_stress, client, today, inputs)
    plan_checks()
    checks_pending = attempt(today, "checks", run_checks, client)
    gap_count = 0
    if first and mode == "full":
        with connect() as db:
            gaps = family_gaps(db, first, recent[-1] - timedelta(days=1), limit=None)
        scheduled = set(due)
        gaps = [pair for pair in gaps if pair not in scheduled]
        retryable = [pair for pair in gaps if retry(*pair)]
        gap_count = len(gaps)
        for day, family in retryable[:4]:
            if attempt(day, family, detail, client, day, family):
                gap_count -= 1
            time.sleep(4)
    with connect() as db:
        publish(db, today)
        db.execute(
            "DELETE FROM sync_issue WHERE day<%s AND family IN ('checks','validation','sources')",
            (today,),
        )
        record_queues(
            db,
            today,
            len(pending),
            max(0, len(due) - 16) + (source_backlog or 0),
            gap_count,
        )
    return (
        len(todo) > 4
        or len(due) > 16
        or gap_count
        or checks_pending
        or stress_pending
        or source_backlog
    )


def fault(error):
    code = http_status(error)
    if isinstance(error, GarminConnectAuthenticationError) or code == 401:
        return "login"
    if (
        isinstance(
            error,
            (
                GarminConnectConnectionError,
                GarminConnectTooManyRequestsError,
                TimeoutError,
                ConnectionError,
            ),
        )
        or code
    ):
        return "cloud"
    return "collector"


def run():
    from garminconnect import Garmin

    logging.basicConfig(level=logging.INFO)
    delay = 60
    client = None
    failed_signature, retry_at = None, 0
    published = None
    audit_retry = 0
    while True:
        try:
            mode = os.environ["EXPORT_MODE"]
            with connect() as db:
                mark(db, "collector_heartbeat", datetime.now(UTC).isoformat())
                record_volume(db, datetime.now(ZONE).date(), budget()[0])
                if not db.execute(
                    "SELECT 1 FROM archive_status WHERE key='monitoring_clock_v1'"
                ).fetchone():
                    mark(db, "import_status", "Import · FIT-Zeitstempel")
                    db.commit()
                    repair_monitoring(db)
            failed_signature, retry_at = attempt_export(
                mode, failed_signature, retry_at
            )
            today = datetime.now(ZONE).date()
            with connect() as db:
                version = (
                    today,
                    db.execute(
                        "SELECT value FROM archive_status WHERE key='export_signature'"
                    ).fetchone(),
                )
                if version != published:
                    publish(db, today)
            published = version
            if time.monotonic() >= audit_retry:
                try:
                    with connect() as db:
                        audit_originals(db)
                except Exception as error:  # noqa: BLE001 - a failed audit must not pause cloud sync
                    LOG.warning("Original audit delayed (%s)", type(error).__name__)
                    audit_retry = time.monotonic() + 3600
                    with connect() as db:
                        mark(db, "integrity_error", "Prüfung fehlgeschlagen")
            tokens = Path(os.environ["TOKEN_DIR"])
            if not any(tokens.glob("*.json")):
                with connect() as db:
                    mark(db, "collector_fault", "login")
                    mark(db, "import_status", "Garmin-Anmeldung ausstehend")
                time.sleep(30)
                continue
            if client is None:
                client = Garmin()
                client.login(str(tokens))
            busy = collect(Cycle(client), today, mode)
            with connect() as db:
                mark(db, "collector_heartbeat", datetime.now(UTC).isoformat())
                db.execute("DELETE FROM archive_status WHERE key='collector_fault'")
            delay = 60
            time.sleep(180 if busy else 300)
        except Exception as err:  # noqa: BLE001 - supervise the worker across provider errors
            LOG.warning("Import will resume: %s", type(err).__name__)
            if critical(err):
                delay = max(delay, 900)
            try:
                with connect() as db:
                    mark(db, "collector_heartbeat", datetime.now(UTC).isoformat())
                    mark(db, "collector_fault", fault(err))
                    mark(db, "import_status", f"Wiederholung: {type(err).__name__}")
            except Exception as offline:  # noqa: BLE001 - diagnostics must not terminate the worker
                LOG.warning("Archive offline: %s", type(offline).__name__)
            client = None
            time.sleep(delay)
            delay = min(delay * 2, 3600)


if __name__ == "__main__":
    run()
