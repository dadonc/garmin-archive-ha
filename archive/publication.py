"""Publish consistent, resumable history and non-sensitive operational diagnostics."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from capacity import budget
from diagnostics import coverage_checks, forecast, signal_times
from integrity import inventory

MIB = 1024**2


def publish(db, today):
    rev = db.execute("SELECT revision FROM history_head FOR UPDATE").fetchone()[0]
    changed = db.execute(
        """WITH fresh AS MATERIALIZED (
        SELECT d.day,d.metrics || CASE WHEN w.day IS NULL THEN '{}'::jsonb ELSE
            jsonb_build_object('_start',extract(epoch FROM w.started),'_end',extract(epoch FROM w.ended)) END metrics
        FROM ha_daily d LEFT JOIN sleep_window w USING(day) WHERE d.day<%s
    ), delta AS (
        SELECT coalesce(f.day,h.day) AS day,f.metrics FROM fresh f FULL JOIN history_day h USING(day)
        WHERE f.metrics IS DISTINCT FROM h.metrics
    ) INSERT INTO history_day SELECT day,metrics,%s FROM delta
    ON CONFLICT(day) DO UPDATE SET metrics=excluded.metrics,revision=excluded.revision""",
        (today, rev + 1),
    ).rowcount
    if changed or not rev:
        db.execute("UPDATE history_head SET revision=revision+1")
    db.execute(
        """INSERT INTO storage_day SELECT %s,pg_database_size(current_database())
        ON CONFLICT(day) DO UPDATE SET bytes=excluded.bytes WHERE storage_day.bytes<>excluded.bytes""",
        (today,),
    )


def history(db, cursor):
    db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    generation, rev = db.execute(
        "SELECT generation::text,revision FROM history_head"
    ).fetchone()
    if not rev:
        return None
    token, _, raw = cursor.partition(":")
    old = int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 18 else -1
    full = token != generation or not 0 < old <= rev
    rows = db.execute(
        """SELECT day,metrics FROM history_day
        WHERE (CASE WHEN %s THEN metrics IS NOT NULL ELSE revision>%s END) ORDER BY day""",
        (full, old),
    )
    return {
        "cursor": f"{generation}:{rev}",
        "full": full,
        "days": [{"day": str(day), "metrics": metrics} for day, metrics in rows],
    }


def prune_uploads(directory, now, completed):
    """Keep the selected ZIP and one previous version, with a grace period for new uploads."""
    current = directory / "current"
    if not current.is_symlink() or not current.exists():
        return
    selected = current.readlink()
    if selected.is_absolute() or selected.parent != Path("."):
        return
    others = sorted(
        (
            f
            for f in directory.glob("*.zip")
            if not f.is_symlink()
            and f.is_file()
            and Path(f.name) != selected
            and len(f.stem) == 64
            and all(c in "0123456789abcdef" for c in f.stem)
        ),
        key=lambda f: f.stat().st_ctime,
        reverse=True,
    )
    for f in others[1:]:
        if (
            f.stem in completed
            and now - f.stat().st_ctime > 7 * 86400
            and current.readlink() == selected
        ):
            f.unlink(missing_ok=True)


def sync_reason(status, now):
    """Check each stage in order. Never blame the watch for an upstream outage."""

    def old(key, minutes):
        stamp = status.get(key)
        return bool(
            stamp and now - datetime.fromisoformat(stamp) > timedelta(minutes=minutes)
        )

    fault = status.get("collector_fault")
    # Provider backoff may deliberately sleep for up to an hour.
    if old("collector_heartbeat", 75 if fault else 30):
        return "collector"
    if fault:
        return fault
    if not status.get("last_connection"):
        return "waiting"
    if old("last_connection", 120):
        return "cloud"
    if (
        status.get("today_failed")
        or not status.get("last_daily")
        or old("last_daily", 120)
    ):
        return "daily"
    if not status.get("last_watch"):
        return "waiting"
    if not old("last_watch", 180):
        return "ok"
    clocks = status.get("clocks", {})
    checked = clocks.get("checked")
    if not checked or now - datetime.fromisoformat(checked) > timedelta(hours=2):
        return "unknown_upload"
    upload = clocks.get("upload")
    summary = clocks.get("daily_sync")
    # Account sync alone may refer to another device. Allow for provider lag.
    if not upload:
        return "unknown_upload"
    uploaded = datetime.fromisoformat(upload)
    grace = timedelta(hours=1)
    if uploaded <= datetime.fromisoformat(status["last_watch"]) + grace:
        return "watch"
    if summary and uploaded > datetime.fromisoformat(summary) + grace:
        return "summary"
    return "measurements"


def diagnostics(db, today):
    free, reserve = budget()
    status = dict(
        db.execute("""SELECT key,value FROM archive_status WHERE key IN
        ('source_clocks','last_sync','import_status','last_connection','last_daily','last_detail','pending_days', 'pending_daily', 'pending_details', 'pending_verification',
         'integrity','integrity_error','original_floor','collector_heartbeat','collector_fault','export_result','future_sample','monitoring_clock_v1','last_error')""")
    )
    for key in (
        "pending_days",
        "pending_daily",
        "pending_details",
        "pending_verification",
    ):
        status[key] = int(status.get(key, 0))
    status["retrying_sources"] = db.execute("""SELECT count(*) FROM (
        SELECT family FROM sync_issue
        UNION SELECT family FROM family_check WHERE result LIKE 'Wiederholung%'
        UNION SELECT 'workout' FROM workout_download WHERE problem IS NOT NULL
    ) retrying""").fetchone()[0]
    signals = signal_times(db)
    status["signals"] = signals
    status["last_watch"] = max(
        signals.values(), key=datetime.fromisoformat, default=None
    )
    clocks = json.loads(status.pop("source_clocks", "{}"))
    status["clocks"] = clocks
    status["last_upload"] = clocks.get("upload")
    status["last_device_sync"] = clocks.get("account_sync")
    status["last_summary_sync"] = clocks.get("daily_sync")
    status["coverage_checks"] = coverage_checks(db, today)
    status["today_failed"], status["past_failures"] = db.execute(
        """SELECT count(*) FILTER (WHERE day=%s)>0, count(*) FILTER (WHERE day<%s)
           FROM sync_issue WHERE family='daily'""",
        (today, today),
    ).fetchone()
    issues = db.execute(
        """SELECT array_agg(DISTINCT family ORDER BY family) FROM (
        SELECT family FROM sync_issue UNION ALL
        SELECT family FROM family_check WHERE day>=%s AND (result LIKE 'Wiederholung%%' OR result LIKE 'Format%%' OR result IN ('HTTP 401','HTTP 403','HTTP 400'))
        UNION ALL SELECT 'workout' FROM workout_download WHERE problem IS NOT NULL
        UNION ALL SELECT 'stress' FROM stress_day WHERE day>=%s AND result IN ('Abruf fehlgeschlagen','Quelldaten prüfen')
        UNION ALL SELECT 'comparison' FROM api_field_check WHERE result LIKE 'Abruf%%fehlgeschlagen'
    ) x""",
        (today - timedelta(days=30), today - timedelta(days=30)),
    ).fetchone()[0]
    status["problems"] = issues or []
    report = json.loads(status.pop("integrity", "{}"))
    report.update(inventory(db, json.loads(status.pop("original_floor", "{}"))))
    status["integrity"] = report
    status["integrity_status"] = (
        "Originale fehlen"
        if report["missing"]
        else "Prüfsummenfehler"
        if report.get("mismatches")
        else "Prüfung fehlgeschlagen"
        if status.get("integrity_error")
        else "Ausstehend"
        if not report.get("checked")
        else "Prüfung überfällig"
        if datetime.now(UTC) - datetime.fromisoformat(report["checked"])
        > timedelta(days=8)
        else "OK"
        if report["fit"] + report["ecg"]
        else "Keine Originale"
    )

    export = status.pop("export_result", "{}")
    try:
        problems = any(
            k.startswith("unreadable") and v for k, v in json.loads(export).items()
        )
    except (ValueError, AttributeError):
        problems = True
    if problems:
        status["problems"].append("Export")
    if status.get("future_sample"):
        status["problems"].append("FIT-Zeitstempel")
    status["failed_sources"] = len(status["problems"])
    status["queued_workouts"] = db.execute(
        "SELECT count(*) FROM workout_download"
    ).fetchone()[0]
    status["pending_details"] += status["queued_workouts"]
    status["database_mb"] = round(
        db.execute("SELECT pg_database_size(current_database())").fetchone()[0] / MIB, 1
    )
    growth = db.execute(
        """SELECT (b.bytes-a.bytes)::float8/(b.day-a.day) FROM storage_day a,storage_day b
        WHERE b.day=%s AND a.day BETWEEN b.day-30 AND b.day-1 ORDER BY a.day LIMIT 1""",
        (today,),
    ).fetchone()
    status["growth_mb"] = round(growth[0] / MIB, 2) if growth else None
    status["free_gb"] = round(free / 1024**3, 2)
    status["reserve_gb"] = round(reserve / 1024**3, 2)
    status["headroom_gb"] = round((free - reserve) / 1024**3, 2)
    rows = db.execute(
        "SELECT day,available,lowest,highest FROM volume_day WHERE day BETWEEN %s AND %s ORDER BY day",
        (today - timedelta(days=30), today),
    ).fetchall()
    status["forecast"] = forecast(rows, free, reserve)
    status["storage_state"] = (
        "Reserve unterschritten"
        if free < reserve
        else "Vor Update Platz prüfen"
        if status["forecast"]["buffer_short"]
        else "OK"
    )
    status["sync_reason"] = reason = sync_reason(status, datetime.now(UTC))
    raw = status.get("import_status", "")
    if reason == "collector":
        health = "Datensammler prüfen"
    elif reason == "login" or "Anmeldung" in raw or "Authentication" in raw:
        health = "Anmeldung erforderlich"
    elif free < reserve:
        health = "Speicher prüfen"
    elif reason == "cloud":
        health = "Garmin Connect prüfen"
    elif raw.startswith("Wiederholung") or status.get("last_error"):
        health = "Fehler"
    elif status["integrity_status"] in (
        "Originale fehlen",
        "Prüfsummenfehler",
        "Prüfung fehlgeschlagen",
        "Prüfung überfällig",
    ):
        health = "Originale prüfen"
    elif status["failed_sources"] or status["retrying_sources"]:
        health = "Teilweise synchronisiert"
    elif (
        raw.startswith("Import")
        or status["pending_days"]
        or status["pending_details"]
        or status["pending_verification"]
        or status["pending_daily"]
    ):
        health = "Import läuft"
    elif raw.startswith("Synchronisiere"):
        health = raw
    elif reason == "daily":
        health = "Tagesdaten fehlen"
    elif reason == "waiting":
        health = "Warte auf Daten"
    elif reason == "watch":
        health = "Warte auf Uhr"
    elif reason == "measurements":
        health = "Messwerte ausstehend"
    elif reason == "summary":
        health = "Tagesbericht verzögert"
    elif reason == "unknown_upload":
        health = "Geräteupload unbekannt"
    else:
        health = "Aktuell"
    status["health"] = health
    if health != "Aktuell" and raw == "Aktuell":
        status["import_status"] = health
    return status
