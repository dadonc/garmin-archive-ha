"""Normalize explicitly publishable fields and audit the remaining source schema."""

import math
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from cloud_fields import ALIASES
from metrics import (
    CLOUD_READERS,
    FAMILIES,
    FIELDS,
    LEGACY,
    METRICS,
    ORIGINS,
    SIGNED,
    TEXT,
)
from psycopg.types.json import Jsonb

JSON_KINDS = {
    "personalrecord": "personal_records",
    "udsfile": "daily",
    "sleepdata": "sleep",
    "summarizedactivities": "activity",
    "healthstatusdata": "health",
    "trainingreadinessdto": "readiness",
    "hillscore": "hill",
    "endurancescore": "endurance",
    "cyclingability": "cycling",
    "metricsacutetrainingload": "load",
    "metricsheataltitudeacclimation": "acclimation",
    "metricsmaxmetdata": "vo2",
    "runracepredictions": "race",
    "runningtolerancehistory": "tolerance_week",
    "runningtolerance": "tolerance",
    "traininghistory": "training",
    "fitnessagedata": "fitness_age",
    "hydrationlogfile": "hydration_log",
    "health_uploaded_ecg_details": "ecg",
    "wellnessactivities": "snapshot",
    "hrv": "hrv",
    "heartratezones": "hr_zones",
    "powerzones": "power_zones",
    "biometrics_latest": "biometrics",
    "userbiometricprofiledata": "bio_profile",
    "userbiometrics": "bio_history",
}
CLOUD_FAMILIES = set(CLOUD_READERS) | {
    "skin",
    "health",
    "snapshot",
    "tolerance_week",
    "hydration_log",
    "bio_history",
    "biometrics",
    "hr_zones_default",
    "hr_zones_running",
    "hr_zones_cycling",
    "power_zones_default",
    "power_zones_running",
    "power_zones_cycling",
    "power_zones_cross_country_skiing",
    "daily",
    "sleep",
    "respiration",
    "hrv_summary",
    "session_running",
    "session_swimming",
    "vo2_running",
    "vo2_cycling",
}
METADATA = re.compile(
    r"(?:id$|pk$|uuid$|version$|timestamp|timegmt$|timelocal$|calendardate$|filetimecreated$|deviceinfo|sourcetype$|^source$|^retro$|^includes|^userSetNull|^primaryTrainingDevice$|^preferredActivityTracker$)",
    re.IGNORECASE,
)


def kind_of(path):
    name = Path(path).stem.lower().split("@")[-1]
    return next(
        (family for marker, family in JSON_KINDS.items() if marker in name), None
    )


def timestamp(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(
            value / (1000 if abs(value) > 100000000000 else 1), UTC
        )
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            value = datetime.strptime(value, "%a %b %d %H:%M:%S GMT %Y").replace(
                tzinfo=UTC
            )
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def local_day(row, family):
    value = row.get("calendarDate") or row.get("asOfDateGmt")
    if family == "bio_history":
        value = (row.get("metaData") or {}).get("calendarDate", value)
    if family == "personal_records":
        value = row.get("prStartTimeLocal") or value
        utc = row.get("prStartTimeGMT") or row.get("createdDate")
        if not value and utc:
            return (
                timestamp(utc)
                .astimezone(ZoneInfo(os.getenv("TZ", "Europe/Berlin")))
                .date()
            )
    if family == "ecg":
        value = row["summary"].get("startTimeLocal")
    if value is None:
        return None
    if isinstance(value, str):
        return date.fromisoformat(value[:10])
    if isinstance(value, list) and len(value) == 3:
        return date(*value)
    return timestamp(value).date()


def observation_time(row, day):
    for k in (
        "timestampGMT",
        "timestamp",
        "updateTimestampUTC",
        "updateTimestamp",
        "createTimestamp",
        "sleepEndTimestampGMT",
        "fileTimeCreated",
        "persistedTimestampGMT",
    ):
        if row.get(k):
            return timestamp(row[k])
    return datetime.combine(day, time.min, UTC)


def scalar_paths(obj, prefix=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from scalar_paths(v, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(obj, list):
        for v in obj:
            yield from scalar_paths(v, prefix)
    else:
        yield prefix, obj


def normalized(family, row):
    data = dict(row)
    if family == "daily":
        for block, items, key in [
            ("bodyBattery", "bodyBatteryStatList", "bodyBatteryStatType"),
            ("allDayStress", "aggregatorList", "type"),
        ]:
            child = row.get(block) or {}
            data[block] = {
                **child,
                items: {
                    r[key]: r
                    for r in child.get(items, [])
                    if isinstance(r, dict) and r.get(key)
                },
            }
    if family == "health":
        data.update({r["type"]: r for r in row.get("metrics", []) if r.get("type")})
        data.pop("metrics", None)
    if family == "sleep":
        naps = row.get("napList")
        if isinstance(naps, list):
            data.update(
                napCount=len(naps),
                napMinutes=sum(r.get("napTimeSec", 0) or 0 for r in naps) / 60,
            )
    if family == "snapshot":
        data.update(
            {str(r.get("summaryType")): r for r in row.get("summaryTypeDataList", [])}
        )
    return data


def catalog_rows():
    for k, (label, unit, _) in METRICS.items():
        families = ORIGINS.get(k, set())
        live = k in LEGACY or bool(families & CLOUD_FAMILIES)
        updating = (
            "API eingerichtet · Feld bisher unbestätigt"
            if live
            else "Export erforderlich"
        )
        if k in {"estimated_event_sweat_loss", "hydration_last_drink"}:
            updating = "Export erforderlich · einzelner Protokolleintrag"
        yield (
            k,
            label,
            unit,
            FAMILIES.get(k, "training" if "workout" in k else "daily"),
            updating,
        )


def record_fields(db, family, paths):
    if not paths:
        return
    with db.cursor() as cur:
        cur.executemany(
            """INSERT INTO source_field VALUES (%s,%s,%s,%s)
          ON CONFLICT(family,path) DO UPDATE SET disposition=excluded.disposition,metric=excluded.metric
          WHERE (source_field.disposition,source_field.metric) IS DISTINCT FROM (excluded.disposition,excluded.metric)""",
            [(family, p, label, metric) for p, (label, metric) in paths.items()],
        )


_check = ContextVar("garmin_date_check", default=None)


@contextmanager
def date_evidence(day):
    values = {}
    token = _check.set((day, values))
    try:
        yield values
    finally:
        _check.reset(token)


def api_seen(db, keys, day=None):
    check = _check.get()
    if check and day == check[0] and isinstance(keys, dict):
        check[1].update(keys)
    if keys:
        db.execute(
            "INSERT INTO api_seen SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING",
            (list(keys),),
        )


def observe(db, family, row, day, stamp, source, audit=None, *, api_fit=False):
    if family == "vo2":
        sport = str(row.get("sport", "")).lower()
        family = (
            "vo2_cycling"
            if sport in ("2", "cycling", "biking")
            else "vo2_running"
            if sport in ("1", "running", "generic")
            else "vo2"
        )
    if family in ("hr_zones", "power_zones"):
        sport = str(row.get("sport", "")).lower()
        if sport in ("", "all", "generic"):
            sport = "default"
        if family + "_" + sport not in FIELDS:
            return
        family += "_" + sport
    fields = FIELDS.get(family, {})
    values = {}
    for path, v in scalar_paths(normalized(family, row)):
        spec = fields.get(path)
        if source == "cloud" and spec is None:
            spec = fields.get(ALIASES.get(family, {}).get(path))
        # Free-form text and device identifiers stay out of public states.
        if audit is not None:
            audit[(family, path)] = (
                ("HA", spec[0])
                if spec
                else (
                    "Metadaten"
                    if METADATA.search(path.split(".")[-1])
                    else "Undekodiert"
                    if str(path).isdigit()
                    else "Privater Quelldatensatz",
                    None,
                )
            )
        if not spec or v is None or isinstance(v, bool):
            continue
        key, divisor = spec
        if key in TEXT:
            if isinstance(v, (str, int)) and re.fullmatch(r"[\w .+/-]{1,80}", str(v)):
                values[key] = str(v)
        elif (
            isinstance(v, (int, float))
            and math.isfinite(v)
            and (v >= 0 or key in SIGNED)
        ):
            values[key] = v if divisor == 1 else v / divisor
    if source == "cloud" or api_fit:
        api_seen(db, values, day)
    elif source == "api_samples":
        check = _check.get()
        if check and day == check[0]:
            check[1].update(values)
    if not day and values:
        db.execute(
            """INSERT INTO summary_snapshot(metric,value) SELECT key,value FROM jsonb_each(%s)
            ON CONFLICT(metric) DO UPDATE SET value=excluded.value,received=now() WHERE summary_snapshot.value IS DISTINCT FROM excluded.value""",
            (Jsonb(values),),
        )
    if not day or not values:
        return
    db.execute(
        """INSERT INTO summary_event VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT(day,family,source,measured) DO UPDATE SET metrics=summary_event.metrics||excluded.metrics
        WHERE NOT summary_event.metrics @> excluded.metrics""",
        (day, family, source, stamp, Jsonb(values)),
    )
    db.execute(
        """INSERT INTO summary_value(day,metric,source,measured,value)
        SELECT %s,key,%s,%s,value FROM jsonb_each(%s)
        ON CONFLICT(day,metric,source) DO UPDATE SET measured=excluded.measured,value=excluded.value
        WHERE summary_value.measured<=excluded.measured AND
        (summary_value.measured,summary_value.value) IS DISTINCT FROM (excluded.measured,excluded.value)""",
        (day, source, stamp, Jsonb(values)),
    )


def flush_audit(db, audit):
    families = {}
    for (family, path), value in audit.items():
        families.setdefault(family, {})[path] = value
    for family, paths in families.items():
        record_fields(db, family, paths)
