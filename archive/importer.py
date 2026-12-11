"""Read Garmin account ZIPs in place. Never extract member names onto the filesystem."""

import hashlib
import io
import json
import shutil
import tempfile
import zipfile
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from fitparse import FitFile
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
                shutil.copyfileobj(src, nested, 1024 * 1024)
                nested.seek(0)
                with zipfile.ZipFile(nested) as child:
                    yield from members(child, path + "!", depth + 1, True)
        elif (fits and name.endswith(".fit")) or (not fits and name.endswith(".json")):
            with zipped.open(item) as src:
                yield path, src


def json_kind(path):
    name = Path(path).name.lower()
    if name.endswith("summarizedactivities.json"):
        return "activity"
    if "udsfile" in name:
        return "daily"
    if name.endswith("sleepdata.json"):
        return "sleep"
    if "hrv" in name:
        return "hrv"
    return None


def records(src, kind):
    data = json.load(src)
    if isinstance(data, dict):
        data = [data]
    for row in data:
        if not isinstance(row, dict):
            continue
        if kind == "activity":
            yield from row.get("summarizedActivitiesExport", [])
        elif row.get("calendarDate"):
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
    with zipfile.ZipFile(path) as archive:
        for name, src in members(archive):
            kind = json_kind(name)
            if not kind:
                continue
            for row in records(src, kind):
                day = (
                    activity_day(row)
                    if kind == "activity"
                    else date.fromisoformat(row["calendarDate"])
                )
                dates.add(day)
                counts[kind] += 1
                if kind == "activity" and number(row.get("duration")):
                    candidate = (row["duration"], day)
                    longest = max(longest or candidate, candidate)
    selected = set()
    if dates:
        months = {min(dates).strftime("%Y-%m"), max(dates).strftime("%Y-%m")}
        selected = {d for d in dates if d.strftime("%Y-%m") in months}
    if longest:
        selected.add(longest[1])
    return dates, selected, counts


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
            ),
        )


def fit_data(db, file, selected=None, activity_id=None, source_day=None):
    fit = FitFile(file)
    sessions = list(fit.get_messages("session"))
    if sessions:
        first = sessions[0].get_values()
        start = first.get("start_time")
        if not start:
            return False
        start = instant(start)
        sport = str(first.get("sport") or "other")
        seconds = first.get("total_timer_time", first.get("total_elapsed_time"))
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
        wid = workout(
            db,
            activity_id or (match[0][0] if match else None),
            start,
            day,
            sport,
            seconds,
            first.get("total_distance"),
            "fit",
        )
        mapping = {
            "heart_rate": "hr",
            "enhanced_speed": "speed",
            "speed": "speed",
            "cadence": "cadence",
            "power": "power",
            "enhanced_altitude": "altitude",
            "altitude": "altitude",
            "distance": "distance",
            "total_distance": "distance",
            "total_timer_time": "seconds",
            "avg_heart_rate": "hr",
            "position_lat": "latitude",
            "position_long": "longitude",
        }
        for kind in ("record", "lap"):
            points = []
            for seq, msg in enumerate(fit.get_messages(kind)):
                values = msg.get_values()
                stamp = values.get(
                    "start_time" if kind == "lap" else "timestamp"
                ) or values.get("timestamp")
                fields = {}
                for key, dest in mapping.items():
                    value = values.get(key)
                    if isinstance(value, (int, float)) and dest not in fields:
                        fields[dest] = (
                            value * 180 / 2**31 if key.startswith("position") else value
                        )
                if stamp and fields:
                    points.append((wid, kind, instant(stamp), seq, Jsonb(fields)))
            with db.cursor() as cur:
                cur.executemany(
                    """INSERT INTO workout_point VALUES(%s,%s,%s,%s,%s) ON CONFLICT
                (workout_id,kind,stamp,seq) DO UPDATE SET fields=workout_point.fields || excluded.fields""",
                    points,
                )
        return True
    anchor = None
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
        for key, metric in (
            ("heart_rate", "heart_rate"),
            ("stress_level_value", "stress"),
            ("body_battery_level", "body_battery"),
        ):
            if number(data.get(key)):
                rows.append((metric, anchor, data[key]))
    sample_rows(db, rows, 0)
    return bool(rows)


def import_export(path, mode):
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    dates, pilot, counts = inventory(path)
    if mode == "pilot" and not pilot:
        raise ValueError(
            "No dated summaries to select a pilot; inspect the export inventory"
        )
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
    skipped = 0
    for fits in (False, True):
        with zipfile.ZipFile(path) as zipped:
            for name, src in members(zipped, fits=fits):
                kind = json_kind(name) if not fits else "fit"
                if not kind:
                    continue
                with connect() as db:
                    args = (digest, name, mode)
                    if db.execute(
                        "SELECT 1 FROM imported_file WHERE digest=%s AND member=%s AND selection=%s",
                        args,
                    ).fetchone():
                        continue
                    if fits:
                        if not fit_data(db, io.BytesIO(src.read()), selected):
                            skipped += 1
                    else:
                        for row in records(src, kind):
                            day = (
                                activity_day(row)
                                if kind == "activity"
                                else date.fromisoformat(row["calendarDate"])
                            )
                            if selected is not None and day not in selected:
                                continue
                            if kind == "daily":
                                wellness(db, row, "export")
                            if kind == "sleep":
                                sleep(db, row, "export")
                            if kind == "hrv":
                                daily(
                                    db,
                                    day,
                                    {"overnight_hrv": row.get("lastNightAvg")},
                                    "export",
                                )
                            if kind == "activity":
                                workout(
                                    db,
                                    row.get("activityId"),
                                    row["startTimeGmt"],
                                    day,
                                    row.get("activityType") or "other",
                                    row["duration"] / 1000
                                    if number(row.get("duration"))
                                    else None,
                                    row["distance"] / 100
                                    if number(row.get("distance"))
                                    else None,
                                    "export",
                                )
                    db.execute("INSERT INTO imported_file VALUES(%s,%s,%s)", args)
    with connect() as db:
        mark(
            db,
            "export_result",
            f"{mode} complete; {skipped} FIT files outside selection or without supported records",
        )
        mark(db, "export_done", digest + ":" + mode)
