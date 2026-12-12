"""Read additional Garmin Connect sources with the collector's existing session."""

import hashlib
import io
import re
import time
import zipfile
from datetime import UTC, datetime, timedelta

from cloud_fields import hydration_record
from fit_records import FitDecodeError, FitFile
from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
)
from importer import fit_data, members, sample_rows, wellness_summaries
from observations import (
    api_seen,
    local_day,
    observation_time,
    observe,
    record_fields,
    timestamp,
)
from psycopg.types.json import Jsonb
from schedule import cadence

from archive import ZONE, connect, mark, number


def objects(payload):
    """Garmin endpoints can return a single item, an array or a named envelope."""
    if isinstance(payload, list):
        for item in payload:
            yield from objects(item)
    elif isinstance(payload, dict):
        yield payload
        for child in payload.values():
            if isinstance(child, (list, dict)):
                yield from objects(child)


def save_schema(db, family, payload):
    # Store only field names, never identifiers used as map keys or field values.
    fields = {
        k
        for obj in objects(payload)
        for k in obj
        if re.fullmatch(r"[a-z][A-Za-z_]{0,60}", k)
    }
    record_fields(db, "api." + family, {k: ("API-Antwortfeld", None) for k in fields})


def optional_detail(read, method, *args):
    try:
        return read(method, *args)
    except GarminConnectConnectionError as err:
        if http_status(err) in (400, 403, 404, 410):
            return None
        raise


def http_status(err):
    while err is not None:
        status = getattr(getattr(err, "response", None), "status_code", None)
        if status:
            return status
        err = err.__cause__
    return None


def wellness_files(db, read, day, *, compare=False):
    blob = read("download_health_snapshot", str(day))
    if not blob:
        return
    count = 0
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        for _, stream in members(archive, fits=True):
            data = stream.read()
            digest = hashlib.sha256(data).hexdigest()
            saved = db.execute(
                "SELECT summary_version FROM api_file WHERE digest=%s", (digest,)
            ).fetchone()
            if saved:
                if compare or saved[0] < 2:
                    wellness_summaries(db, FitFile(io.BytesIO(data)), api_fit=True)
                    if saved[0] < 2:
                        db.execute(
                            "UPDATE api_file SET summary_version=2 WHERE digest=%s",
                            (digest,),
                        )
                count += 1
                continue
            if fit_data(db, io.BytesIO(data), api_fit=True, wellness_only=True):
                db.execute(
                    "INSERT INTO api_file(digest,summary_version) VALUES(%s,2) ON CONFLICT DO NOTHING",
                    (digest,),
                )
                api_seen(db, ["private:wellness_fit"])
                count += 1
    return count


def health(db, read, day):
    # The 0.3.22 client's get_health_status uses this same read-only route.
    obj = read("connectapi", "/healthstatus-service/healthstatus/summary/" + str(day))
    if obj:
        save_schema(db, "health", obj)
    for row in objects(obj):
        if row.get("metrics") and local_day(row, "health") == day:
            observe(db, "health", row, day, observation_time(row, day), "cloud")


def snapshots(db, read, day):
    rows = read("get_health_snapshots", str(day)) or []
    for row in objects(rows):
        uid = (row.get("activityUuid") or {}).get("uuid")
        if not uid or local_day(row, "snapshot") != day:
            continue
        if not row.get("summaryTypeDataList"):
            row = read("get_health_snapshot", str(day), uid) or {}
        if not row.get("summaryTypeDataList"):
            continue
        stamp = timestamp(row["startTimestampGMT"])
        observe(db, "snapshot", row, day, stamp, "cloud")
        saved = db.execute(
            "SELECT epochs IS NOT NULL,fit_digest IS NOT NULL FROM api_snapshot WHERE id=%s",
            (uid,),
        ).fetchone()
        epochs = None
        if not saved or not saved[0]:
            epochs = optional_detail(read, "get_health_snapshot_epochs", uid)
        db.execute(
            """INSERT INTO api_snapshot(id,day,document,epochs) VALUES(%s,%s,%s,%s) ON CONFLICT(id) DO UPDATE
                   SET document=excluded.document,epochs=coalesce(excluded.epochs,api_snapshot.epochs)""",
            (uid, day, Jsonb(row), Jsonb(epochs) if epochs else None),
        )
        api_seen(db, ["private:snapshot"])
        if epochs:
            api_seen(db, ["private:snapshot_epochs"])
        if not saved or not saved[1]:
            blob = optional_detail(
                read, "download_health_snapshot_session", str(day), uid
            )
            if blob:
                if zipfile.is_zipfile(io.BytesIO(blob)):
                    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                        blob = next(
                            (f.read() for _, f in members(archive, fits=True)), b""
                        )
                if blob[8:12] == b".FIT":
                    digest = hashlib.sha256(blob).hexdigest()
                    db.execute(
                        "INSERT INTO original_fit VALUES(%s,%s) ON CONFLICT DO NOTHING",
                        (digest, blob),
                    )
                    db.execute(
                        "UPDATE api_snapshot SET fit_digest=%s WHERE id=%s",
                        (digest, uid),
                    )
                    api_seen(db, ["private:snapshot_fit"])


def electrocardiograms(db, read, day):
    page = None
    visited = set()
    while True:
        reply = read("get_ecg_list", str(day), str(day), 50, page) or {}
        for entry in reply.get("content") or []:
            uid = entry.get("detailId")
            if (
                not uid
                or db.execute("SELECT 1 FROM api_ecg WHERE id=%s", (uid,)).fetchone()
            ):
                continue
            data = optional_detail(read, "get_ecg", uid) or {}
            summary = {**entry, **(data.get("summary") or {})}
            stamp = summary.get("startTime") or summary.get("startTimestampGMT")
            if str(summary.get("detailId")) != str(uid) or stamp is None:
                save_schema(db, "ecg", [entry, data])
                continue
            waveform = (data.get("reading") or {}).get("samples")
            doc = {"summary": summary}
            if waveform:
                doc["reading"] = data["reading"]
            db.execute(
                """INSERT INTO ecg_record VALUES(%s,%s,%s) ON CONFLICT(id) DO UPDATE SET
                       document=ecg_record.document || excluded.document || jsonb_build_object(
                       'summary',coalesce(ecg_record.document->'summary','{}') || (excluded.document->'summary'))""",
                (uid, timestamp(stamp), Jsonb(doc)),
            )
            if summary.get("rhythmClassification"):
                api_seen(db, ["private:ecg_summary"])
            if waveform:
                db.execute(
                    "INSERT INTO api_ecg VALUES(%s) ON CONFLICT DO NOTHING", (uid,)
                )
                api_seen(db, ["private:ecg"])
        page = reply.get("nextPageToken") or reply.get("nextPage")
        if not page or page in visited:
            break
        visited.add(page)


def tolerance_week(db, read, day):
    rows = read(
        "get_running_tolerance", str(day - timedelta(days=6)), str(day), "weekly"
    )
    save_schema(db, "tolerance_week", rows)
    for row in objects(rows):
        own = local_day(row, "tolerance_week")
        if own and own <= day:
            observe(db, "tolerance_week", row, own, observation_time(row, own), "cloud")


def hydration_log(db, read, day):
    data = read("get_hydration_all_data", str(day))
    save_schema(db, "hydration_log", data)
    if isinstance(data, dict) and local_day(data, "hydration") == day:
        observe(
            db,
            "hydration",
            hydration_record(data),
            day,
            observation_time(data, day),
            "cloud",
        )
    for row in objects(data):
        # A daily total or a container size is not an individual logged drink.
        if not row.get("persistedTimestampGMT") and not row.get("timestampLocal"):
            continue
        if row.get("calendarDate") and local_day(row, "hydration_log") != day:
            continue
        if row.get("persistedTimestampGMT"):
            stamp = timestamp(row["persistedTimestampGMT"])
        else:
            stamp = datetime.fromisoformat(row["timestampLocal"]).replace(tzinfo=ZONE)
        observe(db, "hydration_log", row, day, stamp, "cloud")


def profile(db, read, day):
    obj = read("get_current_biometrics") or {}
    save_schema(db, "biometrics", obj)
    for key in (
        "functionalThresholdPower",
        "lactateThresholdHeartRate",
        "lactateThresholdSpeed",
    ):
        sample = obj.get(key)
        if not isinstance(sample, dict):
            sample = {"value": sample}
        if number(sample.get("value")):
            own = local_day({"calendarDate": sample.get("bioDate")}, "biometrics")
            observe(
                db,
                "biometrics",
                {key: sample["value"]},
                own,
                observation_time(sample, own) if own else None,
                "cloud",
            )
    settings = optional_detail(read, "get_user_profile") or {}
    user = settings.get("userData") or {}
    for key in ("height", "weight"):
        value = user.get(key)
        if not number(value) or value <= 0:
            continue
        sample = obj.get(key)
        own = None
        if isinstance(sample, dict) and sample.get("value") == value:
            own = local_day({"calendarDate": sample.get("bioDate")}, "bio_history")
        # userData has fixed metric units (cm, g), independent of display preferences.
        data = {key: {"weight": value} if key == "weight" else value}
        observe(
            db,
            "bio_history",
            data,
            own,
            observation_time({}, own) if own else None,
            "cloud",
        )
    # The weight service returns dated measurements in grams.
    weight = read("get_latest_weight", str(day)) or {}
    for row in objects(weight):
        own = local_day(row, "bio_history")
        if own and number(row.get("weight")):
            observe(
                db,
                "bio_history",
                {"weight": {"weight": row["weight"]}},
                own,
                observation_time(row, own),
                "cloud",
            )


def zones(db, read, day, family, method):
    rows = read(method)
    stamp = datetime.now(UTC)
    for row in objects(rows):
        if "zone1Floor" in row:
            observe(db, family, row, day, stamp, "cloud")


def records(db, read, day):
    rows = read("get_personal_record", True)
    save_schema(db, "personal_records", rows)
    for row in objects(rows):
        uid = row.get("personalRecordId", row.get("id"))
        kind = (
            row.get("personalRecordType")
            or row.get("prTypeLabelKey")
            or row.get("typeId")
        )
        local = row.get("prStartTimeLocal") or row.get("actStartDateTimeLocal")
        utc = (
            row.get("prStartTimeGMT")
            or row.get("prStartTimeGmt")
            or row.get("actStartDateTimeInGMT")
            or row.get("createdDate")
        )
        if (
            uid is None
            or kind is None
            or row.get("value") is None
            or not (local or utc or row.get("calendarDate"))
        ):
            continue
        own = local_day(
            {
                "prStartTimeLocal": local,
                "prStartTimeGMT": utc,
                "calendarDate": row.get("calendarDate"),
            },
            "personal_records",
        )
        doc = {**row, "personalRecordType": kind}
        db.execute(
            """INSERT INTO api_personal_record VALUES(%s,%s,%s) ON CONFLICT(id) DO UPDATE
                   SET day=excluded.day, document=excluded.document""",
            (str(uid), own, Jsonb(doc)),
        )
        api_seen(db, ["private:personal_records"])


def workout_evidence(db, read, day):
    # One original per previously archived sport proves which detailed fields the API serves.
    for uid, own in db.execute("""SELECT DISTINCT ON (sport_group) garmin_id,day
            FROM workout WHERE active AND priority<2 AND garmin_id IS NOT NULL ORDER BY sport_group,day DESC,id DESC""").fetchall():
        if db.execute("SELECT 1 FROM api_workout_check WHERE id=%s", (uid,)).fetchone():
            continue
        blob = optional_detail(
            read, "download_activity", uid, Garmin.ActivityDownloadFormat.ORIGINAL
        )
        if blob:
            with zipfile.ZipFile(io.BytesIO(blob)) as archive:
                for _, stream in members(archive, fits=True):
                    if fit_data(
                        db,
                        io.BytesIO(stream.read()),
                        activity_id=uid,
                        source_day=own,
                        api_fit=True,
                    ):
                        break


def step_intervals(db, read, day):
    rows = read("get_steps_data", str(day)) or []
    points = [
        ("steps_interval", timestamp(r["startGMT"]), r["steps"])
        for r in rows
        if r.get("startGMT") and number(r.get("steps"))
    ]
    sample_rows(db, points, 1)
    if points:
        api_seen(db, ["detail:steps_interval"])


def pulse_ox(db, read, day):
    data = read("get_spo2_acclimation_data", str(day)) or {}
    desc = {
        str(r.get("spo2ValueDescriptorKey", "")).lower().replace("_", ""): r.get(
            "spo2ValueDescriptorIndex"
        )
        for r in data.get("spO2SingleValuesDescriptorList") or []
    }
    ti = next(
        (desc[k] for k in ("timestamp", "gmt", "epoch", "timestampgmt") if k in desc),
        None,
    )
    vi = next(
        (
            desc[k]
            for k in ("spo2", "spo2value", "saturation", "readingspo2")
            if k in desc
        ),
        None,
    )
    if not isinstance(ti, int) or not isinstance(vi, int) or min(ti, vi) < 0:
        return
    points = [
        ("spo2", timestamp(row[ti]), row[vi])
        for row in data.get("spO2SingleValues") or []
        if isinstance(row, list)
        and max(ti, vi) < len(row)
        and row[ti]
        and number(row[vi])
        and 0 < row[vi] <= 100
    ]
    sample_rows(db, points, 1)
    if points:
        api_seen(db, ["detail:spo2"])


DATED = {
    "wellness_fit": wellness_files,
    "health": health,
    "snapshot": snapshots,
    "ecg": electrocardiograms,
    "tolerance_week": tolerance_week,
    "hydration_log": hydration_log,
    "steps_interval": step_intervals,
    "pulse_ox": pulse_ox,
}
ACCOUNT = {
    "activity_original": workout_evidence,
    "biometrics": profile,
    "hr_zones": lambda db, r, d: zones(db, r, d, "hr_zones", "get_heart_rate_zones"),
    "power_zones": lambda db, r, d: zones(db, r, d, "power_zones", "get_power_zones"),
    "personal_records": records,
}


def sync_sources(client, today, pause=time.sleep, *, stress_inputs=None, recent=None):
    def read(method, *args):
        pause(1)
        data = getattr(client, method)(*args)
        if method == "download_health_snapshot" and stress_inputs is not None:
            stress_inputs[method, args[0]] = data
        return data

    with connect() as db:
        # Revisit a known recording once, including sparse data absent in the past two days.
        seeds = dict(
            db.execute("""SELECT family,max(day) FROM source_record
                                WHERE family IN ('snapshot','health','tolerance_week','hydration_log') GROUP BY family""")
        )
        ecg_day = db.execute(
            "SELECT max((recorded AT TIME ZONE %s)::date) FROM ecg_record", (str(ZONE),)
        ).fetchone()[0]
        if ecg_day:
            seeds["ecg"] = ecg_day
        db.execute(
            "INSERT INTO archive_status VALUES('extended_since',%s) ON CONFLICT DO NOTHING",
            (str(today - timedelta(days=2)),),
        )
        first = db.execute(
            "SELECT value::date FROM archive_status WHERE key='extended_since'"
        ).fetchone()[0]
        checks = {
            (d, f): (t, res)
            for d, f, t, res in db.execute(
                "SELECT day,family,checked,result FROM family_check WHERE family=ANY(%s)",
                (list(DATED) + list(ACCOUNT),),
            )
        }
    now = datetime.now(UTC)
    jobs = [(today, k, v) for k, v in ACCOUNT.items()]
    for day in recent or [today - timedelta(days=i) for i in range(3)]:
        jobs.extend((day, k, v) for k, v in DATED.items())
    jobs.extend(
        (d, k, DATED[k])
        for k, d in seeds.items()
        if d and d < today - timedelta(days=2)
    )
    day = first
    while day < today - timedelta(days=2):
        jobs.extend(
            (day, k, v)
            for k, v in DATED.items()
            if (day, k) not in checks or checks[day, k][1].startswith("Wiederholung")
        )
        day += timedelta(days=1)
    count = 0
    remaining = 0
    for day, family, handler in dict.fromkeys(jobs):
        last, prior = checks.get((day, family), (None, ""))
        if last and (
            (day < today - timedelta(days=30) and not prior.startswith("Wiederholung"))
            or now - last
            < (
                timedelta(days=1)
                if family in ACCOUNT
                else max(timedelta(hours=1), cadence((today - day).days))
            )
        ):
            continue
        if count >= (12 if recent else 32):
            remaining += 1
            continue
        with connect() as db:
            try:
                with db.transaction():
                    fetched = handler(db, read, day)
                    if family == "wellness_fit" and fetched and day == today:
                        mark(db, "last_detail", datetime.now(UTC).isoformat())
                outcome = "abgefragt"
            except (
                GarminConnectAuthenticationError,
                GarminConnectConnectionError,
            ) as err:
                status = http_status(err) or (
                    401 if isinstance(err, GarminConnectAuthenticationError) else None
                )
                if status in (401, 429):
                    raise
                outcome = (
                    "HTTP " + str(status)
                    if status in (400, 401, 403, 404, 410)
                    else "Wiederholung · "
                    + (str(status) if status else type(err).__name__)
                )
            except (
                FitDecodeError,
                zipfile.BadZipFile,
                ValueError,
                TypeError,
                KeyError,
            ) as err:
                outcome = "Format prüfen · " + type(err).__name__
            db.execute(
                """INSERT INTO family_check(day,family,result) VALUES(%s,%s,%s) ON CONFLICT(day,family)
                       DO UPDATE SET result=excluded.result,checked=now()""",
                (day, family, outcome),
            )
        count += 1
    return remaining
