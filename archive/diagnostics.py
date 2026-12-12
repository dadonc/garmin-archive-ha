"""Distinguish source clocks, recorded measurements and the collector's own reads."""

import math
import time
from datetime import UTC, datetime
from statistics import median

from capacity import update_buffer
from connect_sources import http_status
from garminconnect import GarminConnectTooManyRequestsError

MIB = 1024**2
GIB = 1024**3
SIGNALS = (
    "heart_rate",
    "stress",
    "body_battery",
    "respiration",
    "spo2",
    "monitoring_steps",
)


def utc_stamp(raw, now):
    """Garmin's GMT fields may have no offset. Never parse an unzoned local field."""
    try:
        if isinstance(raw, str) and "T" in raw:
            stamp = datetime.fromisoformat(raw)
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
        elif type(raw) in (str, int, float) and not isinstance(raw, bool):
            num = float(raw)
            stamp = datetime.fromtimestamp(num / 1000 if num > 10**11 else num, UTC)
        else:
            return None
        if stamp.year >= 2000 and stamp <= now:
            return stamp.astimezone(UTC).isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def source_clocks(client, stats, sleep, now, pause=time.sleep):
    """Run only on today's scheduled read. Never persist device IDs or names."""
    result = {
        "checked": now.isoformat(),
        "daily_sync": utc_stamp(stats.get("lastSyncTimestampGMT"), now),
    }

    def read(method, *args):
        pause(1)
        return getattr(client, method)(*args)

    try:
        sync = read("get_sync_timestamp")
        if isinstance(sync, dict):
            sync = sync.get("syncTimestamp") or sync.get("timestamp")
        result["account_sync"] = utc_stamp(sync, now)
    except Exception as exc:
        if http_status(exc) in (401, 429) or isinstance(
            exc, GarminConnectTooManyRequestsError
        ):
            raise
        result["account_error"] = True
    try:
        # Prefer the watch that recorded this sleep. Otherwise require a unique tracker.
        device = (sleep or {}).get("deviceId")
        if not device:
            devices = read("get_devices")
            if not isinstance(devices, list):
                devices = []
            preferred = [
                d
                for d in devices
                if d.get("preferredActivityTracker") is True
                or d.get("primaryWearable") is True
                or d.get("isPrimaryWearable") is True
            ]
            choices = preferred or devices
            if len(choices) == 1:
                device = choices[0].get("deviceId")
        if device and str(device).isdigit():
            registration = read("get_user_device", device)
            if isinstance(registration, dict):
                for key in (
                    "lastUploadTimeGMT",
                    "lastUploadTimestampGMT",
                    "lastUploadDateGMT",
                    "lastUploadTime",
                    "lastUploadTimestamp",
                    "lastUploadDate",
                    "lastUpload",
                ):
                    raw = registration.get(key)
                    if (
                        isinstance(raw, str)
                        and "T" in raw
                        and not key.endswith("GMT")
                        and not raw.endswith("Z")
                        and not any(c in raw[10:] for c in "+-")
                    ):
                        continue
                    value = utc_stamp(raw, now)
                    if value:
                        result["upload"] = value
                        break
    except Exception as exc:
        if http_status(exc) in (401, 429) or isinstance(
            exc, GarminConnectTooManyRequestsError
        ):
            raise
        result["upload_error"] = True
    return result


def signal_times(db):
    return {
        key: stamp.isoformat()
        for key, stamp in db.execute(
            """
        SELECT m.key,r.stamp FROM unnest(%s::text[]) m(key)
        CROSS JOIN LATERAL (SELECT stamp FROM sample WHERE metric=m.key AND stamp<=now()
                            ORDER BY stamp DESC LIMIT 1) r
    """,
            (list(SIGNALS),),
        )
    }


def coverage_checks(db, today):
    """Source evidence is independent of historical metric revisions."""
    return {
        str(day): [stamp.isoformat() if stamp else None, failed]
        for day, stamp, failed in db.execute(
            """
        SELECT d.day,c.fetched,EXISTS(SELECT FROM sync_issue i WHERE i.day=d.day AND i.family='daily')
        FROM (SELECT %s::date-n AS day FROM generate_series(1,56) n) d
        LEFT JOIN checked_day c USING(day)
    """,
            (today,),
        )
    }


def record_volume(db, today, free):
    db.execute(
        """INSERT INTO volume_day(day,available,lowest,highest) VALUES(%s,%s,%s,%s)
        ON CONFLICT(day) DO UPDATE SET available=excluded.available,
          lowest=least(volume_day.lowest,excluded.available),highest=greatest(volume_day.highest,excluded.available)
        WHERE volume_day.available<>excluded.available""",
        (today, free, free, free),
    )


def forecast(rows, free, reserve):
    """Median of pairwise daily rates resists short space spikes. Rows are date-ordered."""
    swing = max((hi - lo for _, _, lo, hi in rows), default=0)
    buffer = update_buffer(swing)
    margin = free - reserve - buffer
    result = {
        "buffer_short": margin < 0,
        "dates": len(rows),
        "swing_gb": round(swing / GIB, 2),
        "buffer_gb": round(buffer / GIB, 2),
        "margin_gb": round(margin / GIB, 2),
        "rate_mb": None,
        "days": None,
        "update_days": None,
    }
    if len(rows) < 8 or (rows[-1][0] - rows[0][0]).days < 7:
        return result
    rate = median(
        (a[1] - b[1]) / (b[0] - a[0]).days
        for i, a in enumerate(rows)
        for b in rows[i + 1 :]
    )
    result["rate_mb"] = round(rate / MIB, 2)
    if rate >= MIB:
        result["days"] = max(0, math.floor((free - reserve) / rate))
        result["update_days"] = max(0, math.floor(margin / rate))
    return result
