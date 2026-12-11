"""Read Garmin account ZIPs in place. Never extract member names onto the filesystem."""

import hashlib
import json
import shutil
import tempfile
import zipfile
from collections import Counter
from datetime import UTC, datetime, timedelta

from fit_records import SAMPLES, STAGE, SUMMARY, FitFile, audit_fit, detail_fields
from fit_records import FitDecodeError as FitParseError
from observations import (
    api_seen,
    flush_audit,
    kind_of,
    local_day,
    observation_time,
    observe,
    scalar_paths,
    timestamp,
)
from psycopg.types.json import Jsonb

from archive import (
    ZONE,
    connect,
    daily,
    instant,
    mark,
    number,
    sleep,
    sport_group,
    wellness,
    workout,
)


def members(zipped, prefix="", depth=0, fits=False):
    for item in zipped.infolist():
        path = prefix + item.filename
        name = path.lower()
        if fits and depth < 2 and name.endswith(".zip"):
            with zipped.open(item) as src, tempfile.TemporaryFile() as nested:
                free = shutil.disk_usage(tempfile.gettempdir()).free
                if item.file_size + 256 * 1024**2 > free:
                    raise OSError("Insufficient temporary disk space for nested ZIP")
                shutil.copyfileobj(src, nested, 1024 * 1024)
                nested.seek(0)
                with zipfile.ZipFile(nested) as child:
                    yield from members(child, path + "!", depth + 1, True)
        elif (fits and name.endswith(".fit")) or (not fits and name.endswith(".json")):
            with zipped.open(item) as src:
                yield path, src


def json_kind(path):
    return kind_of(path)


def records(src, kind):
    data = json.load(src)
    if isinstance(data, dict):
        data = [data]
    for row in data:
        if not isinstance(row, dict):
            continue
        if kind == "activity":
            yield from row.get("summarizedActivitiesExport", [])
        elif kind == "personal_records":
            yield from row.get("personalRecords", [])
        else:
            yield row


def activity_day(row):
    # Garmin's local epoch representation encodes the wall clock in UTC.
    if row.get("startTimeLocal") is not None:
        return instant(row["startTimeLocal"]).date()
    return instant(row["startTimeGmt"]).astimezone(ZONE).date()


def inventory(path):
    counts = Counter()
    dates = set()
    longest = None
    local_days = {}
    extra = set()
    with zipfile.ZipFile(path) as archive:
        for name, src in members(archive):
            kind = json_kind(name)
            if not kind:
                continue
            try:
                for row in records(src, kind):
                    day = (
                        activity_day(row)
                        if kind == "activity"
                        else local_day(row, kind)
                    )
                    if day is None:
                        continue
                    dates.add(day)
                    if kind == "ecg" or (
                        kind == "activity"
                        and sport_group(str(row.get("activityType"))) == "swimming"
                    ):
                        extra.add(day)
                    counts[kind] += 1
                    if kind == "activity":
                        local_days[instant(row["startTimeGmt"])] = day
            except (ValueError, KeyError, TypeError):
                counts["unreadable_json"] += 1
        for name, src in members(archive, fits=True):
            if "ecg" in name.lower():
                continue
            counts["fit_files"] += 1
            try:
                fit = FitFile(src)
                sessions = [m.get_values() for m in fit.get_messages("session")]
                if sessions and sessions[0].get("start_time"):
                    start = instant(sessions[0]["start_time"])
                    day = local_days.get(start, start.astimezone(ZONE).date())
                    dates.add(day)
                    duration = sum(
                        s.get("total_timer_time") or s.get("total_elapsed_time") or 0
                        for s in sessions
                    )
                    if any(
                        m.get_value("position_lat") is not None
                        and m.get_value("position_long") is not None
                        for m in fit.get_messages("record")
                    ):
                        longest = max(longest or (duration, day), (duration, day))
                else:
                    for m in fit.get_messages():
                        stamp = m.get_value("timestamp") or m.get_value(
                            "stress_level_time"
                        )
                        if isinstance(stamp, datetime):
                            dates.add(instant(stamp).astimezone(ZONE).date())
            except (FitParseError, ValueError, KeyError, TypeError):
                counts["unreadable_fit"] += 1
    selected = set()
    if dates:
        months = {min(dates).strftime("%Y-%m"), max(dates).strftime("%Y-%m")}
        selected = {d for d in dates if d.strftime("%Y-%m") in months}
    if longest:
        selected.add(longest[1])
    return dates, selected | extra, counts


def sleep_samples(record):
    for stage in record.get("sleepLevels") or ():
        if number(stage.get("activityLevel")) and stage.get("startGMT"):
            yield "sleep_stage", instant(stage["startGMT"]), stage["activityLevel"]


def sample_rows(db, rows, priority):
    with db.cursor() as cur:
        cur.executemany(
            """INSERT INTO sample VALUES(%s,%s,%s,%s)
            ON CONFLICT(metric,stamp) DO UPDATE SET value=excluded.value, priority=excluded.priority
            WHERE sample.priority<=excluded.priority AND (sample.value,sample.priority) IS DISTINCT FROM
            (excluded.value,excluded.priority)""",
            (
                (metric, stamp, value, priority)
                for metric, stamp, value in rows
                if number(value)
                or (metric.startswith("skin_temp") and isinstance(value, (float, int)))
            ),
        )


SLEEP_COMPONENTS = {
    "combined_awake_score": "combinedAwakeScore",
    "awake_time_score": "awakeTimeScore",
    "awakenings_count_score": "awakeningsCountScore",
    "deep_sleep_score": "deepScore",
    "sleep_duration_score": "durationScore",
    "light_sleep_score": "lightScore",
    "sleep_quality_score": "qualityScore",
    "sleep_recovery_score": "recoveryScore",
    "rem_sleep_score": "remScore",
    "sleep_restlessness_score": "restfulnessScore",
    "interruptions_score": "interruptionsScore",
}


def wellness_summaries(db, fit, selected=None, *, api_fit=False):
    source = "cloud" if api_fit else "fit"
    assessments = list(fit.get_messages("sleep_assessment"))
    stages = [
        r.get_value("timestamp")
        for r in fit.get_messages("sleep_level")
        if isinstance(r.get_value("timestamp"), datetime)
    ]
    if len(assessments) == 1 and stages:
        # The assessment itself has no timestamp. A single night's staged recording
        # supplies its end; a midnight boundary or the upload date does not.
        stamp = instant(max(stages))
        day = stamp.astimezone(ZONE).date()
        if selected is None or day in selected:
            scores = {
                key: assessments[0].get_value(field)
                for field, key in SLEEP_COMPONENTS.items()
            }
            observe(db, "sleep", {"sleepScores": scores}, day, stamp, source)
    for record in fit.get_messages("max_met_data"):
        stamp = record.get_value("update_time")
        if isinstance(stamp, datetime) and record.get_value("sport") in (
            "running",
            "cycling",
        ):
            stamp = instant(stamp)
            day = stamp.astimezone(ZONE).date()
            if selected is None or day in selected:
                observe(
                    db,
                    "vo2",
                    {
                        "sport": record.get_value("sport"),
                        "vo2MaxValue": record.get_value("vo2_max"),
                    },
                    day,
                    stamp,
                    source,
                )
    for record in fit.get_messages("monitoring_hr_data"):
        stamp = record.get_value("timestamp")
        if isinstance(stamp, datetime):
            stamp = instant(stamp)
            day = stamp.astimezone(ZONE).date()
            if selected is None or day in selected:
                observe(
                    db,
                    "daily",
                    {
                        "currentDayRestingHeartRate": record.get_value(
                            "current_day_resting_heart_rate"
                        )
                    },
                    day,
                    stamp,
                    source,
                )


def fit_data(
    db,
    file,
    selected=None,
    activity_id=None,
    source_day=None,
    audit=None,
    *,
    api_fit=False,
    wellness_only=False,
):
    fit = FitFile(file)

    def preserve():
        db.execute(
            "INSERT INTO original_fit VALUES (%s,%s) ON CONFLICT DO NOTHING",
            (hashlib.sha256(fit.content).hexdigest(), fit.content),
        )

    if audit is not None:
        audit_fit(audit, fit)
    sessions = [m.get_values() for m in fit.get_messages("session")]
    if sessions and not wellness_only:
        first = sessions[0]
        start = first.get("start_time")
        if not start:
            return False
        start = instant(start)
        sport = str(first.get("sport") or "other")
        durations = [
            s.get("total_timer_time", s.get("total_elapsed_time")) for s in sessions
        ]
        distances = [s.get("total_distance") for s in sessions]
        seconds = sum(durations) if all(number(v) for v in durations) else None
        meters = sum(distances) if all(number(v) for v in distances) else None
        if len({s.get("sport") for s in sessions}) > 1:
            sport = "multi_sport"
        # The activity file identity and date come from its matching summary when available.
        match = db.execute(
            """SELECT garmin_id,day FROM workout WHERE
            (%s::text IS NOT NULL AND garmin_id=%s) OR
            (abs(extract(epoch from (started-%s)))<=5 AND abs(seconds-%s)<=5 AND sport_group=%s)
            ORDER BY (garmin_id=%s) DESC NULLS LAST LIMIT 2""",
            (activity_id, activity_id, start, seconds, sport_group(sport), activity_id),
        ).fetchall()
        if activity_id and match:
            match = [r for r in match if r[0] == activity_id]
        if len(match) > 1:
            raise ValueError("ambiguous FIT summary")
        day = source_day or (match[0][1] if match else start.astimezone(ZONE).date())
        if selected is not None and day not in selected:
            return False
        preserve()
        wid = workout(
            db,
            activity_id or (match[0][0] if match else None),
            start,
            day,
            sport,
            seconds,
            meters,
            "fit",
        )
        for session in sessions:
            observe(
                db,
                "session_" + sport_group(sport),
                session,
                day,
                start,
                "fit",
                audit,
                api_fit=api_fit,
            )
        proof = {"private:workout_fit"}
        for kind in ("record", "lap", "length", "split", "split_summary"):
            points = []
            occurrences = Counter()
            for seq, msg in enumerate(fit.get_messages(kind)):
                values = msg.get_values()
                stamp = values.get(
                    "start_time" if kind == "lap" else "timestamp"
                ) or values.get("timestamp")
                fields = detail_fields(values)
                if stamp and fields:
                    if kind in ("lap", "split", "split_summary"):
                        proof.add("private:workout_laps")
                    if kind == "length":
                        proof.add("private:swim_lengths")
                    if kind == "record":
                        if {"latitude", "longitude"} <= fields.keys():
                            proof.add("private:workout_gps")
                        if fields.keys() & {
                            "stance_time",
                            "vertical_oscillation",
                            "vertical_ratio",
                            "step_length",
                        }:
                            proof.add("private:running_dynamics")
                    if kind == "record":
                        seq = occurrences[stamp]
                        occurrences[stamp] += 1
                    points.append((wid, kind, instant(stamp), seq, Jsonb(fields)))
            with db.cursor() as cur:
                cur.executemany(
                    """INSERT INTO workout_point VALUES(%s,%s,%s,%s,%s) ON CONFLICT
                (workout_id,kind,stamp,seq) DO UPDATE SET fields=workout_point.fields || excluded.fields""",
                    points,
                )
        if api_fit:
            api_seen(db, proof)
            if activity_id:
                db.execute(
                    "INSERT INTO api_workout_check VALUES(%s) ON CONFLICT DO NOTHING",
                    (activity_id,),
                )
        return True
    wellness_summaries(db, fit, selected, api_fit=api_fit)
    anchor = None
    matched = selected is None
    rows = []
    for msg in fit.get_messages():
        data = msg.get_values()
        stamp = data.get("timestamp") or data.get("stress_level_time")
        if isinstance(stamp, datetime):
            anchor = instant(stamp)
        elif (
            msg.name == "monitoring" and anchor and data.get("timestamp_16") is not None
        ):
            epoch = datetime(1989, 12, 31, tzinfo=UTC)
            previous = int((anchor - epoch).total_seconds())
            anchor += timedelta(seconds=(data["timestamp_16"] - previous) % 65536)
        else:
            continue
        if selected is not None and anchor.astimezone(ZONE).date() not in selected:
            continue
        matched = True
        family = SUMMARY.get(msg.name)
        if family:
            observe(
                db,
                family,
                data,
                anchor.astimezone(ZONE).date(),
                anchor,
                "fit",
                audit,
                api_fit=api_fit,
            )
        for key, metric in SAMPLES.get(msg.name, {}).items():
            value = data.get(key)
            if metric == "sleep_stage" and isinstance(value, str):
                value = STAGE.get(value)
            if number(value) or (
                metric.startswith("skin_temp") and isinstance(value, (float, int))
            ):
                rows.append((metric, anchor, value))
    sample_rows(db, rows, 0)
    if api_fit:
        api_seen(db, {"detail:" + metric for metric, _, _ in rows})
    if matched:
        preserve()
    return matched


def import_json(db, src, kind, selected, audit):
    for row in records(src, kind):
        day = activity_day(row) if kind == "activity" else local_day(row, kind)
        if day is not None and selected is not None and day not in selected:
            continue
        if (
            not (kind == "sleep" and day is None and set(row) <= {"retro"})
            and kind != "ecg"
        ):
            payload = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
            db.execute(
                "INSERT INTO source_record VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (
                    hashlib.sha256(kind.encode() + b"\0" + payload).hexdigest(),
                    kind,
                    day,
                    Jsonb(row),
                ),
            )
        if day is None and kind in (
            "hr_zones",
            "power_zones",
            "biometrics",
            "bio_profile",
        ):
            observe(db, kind, row, None, None, "export", audit)
            continue
        if day is None:
            for path, _ in scalar_paths(row):
                audit.setdefault(
                    (kind, path),
                    (
                        "Metadaten" if path == "retro" else "Privater Quelldatensatz",
                        None,
                    ),
                )
            continue
        if kind == "ecg":
            summary = row["summary"]
            db.execute(
                """INSERT INTO ecg_record VALUES (%s,%s,%s) ON CONFLICT(id) DO UPDATE SET document=excluded.document
                WHERE ecg_record.document IS DISTINCT FROM excluded.document""",
                (summary["detailId"], timestamp(summary["startTime"]), Jsonb(row)),
            )
            for path, _ in scalar_paths(row):
                audit[(kind, path)] = ("Privates EKG", None)
        elif kind == "daily":
            wellness(db, row, "export", audit)
        elif kind == "sleep":
            sleep(db, row, "export", audit)
            sample_rows(db, sleep_samples(row), 0)
        elif kind == "activity":
            workout(
                db,
                row.get("activityId"),
                row["startTimeGmt"],
                day,
                row.get("activityType", "other"),
                row["duration"] / 1000 if number(row.get("duration")) else None,
                row["distance"] / 100 if number(row.get("distance")) else None,
                "export",
            )
            for path, _ in scalar_paths(row):
                audit[(kind, path)] = ("Privater Aktivitätsbericht", None)
        elif kind == "hrv":
            daily(db, day, {"overnight_hrv": row.get("lastNightAvg")}, "export")
        else:
            observe(db, kind, row, day, observation_time(row, day), "export", audit)


def import_export(path, mode):
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    dates, pilot, counts = inventory(path)
    if mode == "pilot" and not pilot:
        raise ValueError("No decodable dates in the account export")
    selected = pilot if mode == "pilot" else None
    with connect() as db:
        mark(
            db,
            "export_inventory",
            json.dumps(
                {
                    "first": str(min(dates)) if dates else None,
                    "last": str(max(dates)) if dates else None,
                    "counts": counts,
                    "pilot_days": len(pilot),
                }
            ),
        )
    selection = mode + ":2"
    seen = {}
    with connect() as db, zipfile.ZipFile(path) as zipped:
        done = {
            r[0]
            for r in db.execute(
                "SELECT member FROM imported_file WHERE digest=%s AND selection=%s AND outcome NOT LIKE 'unreadable %%'",
                (digest, selection),
            )
        }
        db.commit()
        for fits in (False, True):
            for name, src in members(zipped, fits=fits):
                kind = "fit" if fits else json_kind(name)
                if not kind or name in done:
                    continue
                outcome = "ok"
                audit = {}
                try:
                    with db.transaction():
                        if fits and "ecg" in name.lower():
                            content = src.read()
                            db.execute(
                                "INSERT INTO ecg_original VALUES(%s,%s) ON CONFLICT DO NOTHING",
                                (hashlib.sha256(content).hexdigest(), content),
                            )
                        elif fits:
                            if not fit_data(db, src, selected, audit=audit):
                                outcome = "outside pilot or missing timestamp"
                        else:
                            import_json(db, src, kind, selected, audit)
                        flush_audit(
                            db, {k: v for k, v in audit.items() if seen.get(k) != v}
                        )
                        db.execute(
                            "INSERT INTO imported_file VALUES (%s,%s,%s,%s) ON CONFLICT(digest,member,selection) DO UPDATE SET outcome=excluded.outcome",
                            (digest, name, selection, outcome),
                        )
                    seen.update(audit)
                except (FitParseError, ValueError, KeyError, TypeError) as err:
                    with db.transaction():
                        db.execute(
                            "INSERT INTO imported_file VALUES (%s,%s,%s,%s) ON CONFLICT(digest,member,selection) DO UPDATE SET outcome=excluded.outcome",
                            (
                                digest,
                                name,
                                selection,
                                "unreadable " + type(err).__name__,
                            ),
                        )
    with connect() as db:
        if (
            mode == "full"
            and counts["activity"]
            and not db.execute(
                "SELECT 1 FROM imported_file WHERE digest=%s AND selection=%s AND member ILIKE %s AND outcome!='ok'",
                (digest, selection, "%summarizedactivities.json"),
            ).fetchone()
        ):
            db.execute(
                "INSERT INTO export_activity_day SELECT DISTINCT day FROM day_source WHERE source='export' ON CONFLICT DO NOTHING"
            )
        mark(
            db,
            "export_result",
            json.dumps(
                dict(
                    db.execute(
                        "SELECT outcome,count(*) FROM imported_file WHERE digest=%s AND selection=%s GROUP BY outcome",
                        (digest, selection),
                    )
                )
            ),
        )
        mark(db, "export_done", digest + ":" + mode)
