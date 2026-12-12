"""Expand FIT monitoring clocks and repair the old, shared-clock interpretation."""

import hashlib
import io
import logging
from datetime import UTC, datetime, timedelta

from fit_records import SAMPLES, FitFile

from archive import instant, mark, number

EPOCH = datetime(1989, 12, 31, tzinfo=UTC)
LOG = logging.getLogger(__name__)


def expand(anchor, low):
    seconds = int((anchor - EPOCH).total_seconds())
    return anchor + timedelta(seconds=(low - seconds) % 65536)


def timed_records(fit):
    """An event can follow the interval it describes. It mustn't advance the monitoring clock."""
    shared = monitor = None
    for msg in fit.get_messages():
        data = msg.get_values()
        stamp = data.get("timestamp") or data.get("stress_level_time")
        if isinstance(stamp, datetime):
            shared = instant(stamp)
            if msg.name == "monitoring":
                monitor = shared
            yield msg, shared, shared
        elif (
            msg.name == "monitoring" and shared and data.get("timestamp_16") is not None
        ):
            low = data["timestamp_16"]
            monitor = expand(monitor or shared, low)
            shared = expand(shared, low)
            yield msg, monitor, shared


def replay_rows(content):
    fit = FitFile(io.BytesIO(content))
    if any(fit.get_messages("session")):
        return
    for msg, stamp, old in timed_records(fit):
        if msg.name != "monitoring":
            continue
        for field, metric in SAMPLES["monitoring"].items():
            value = msg.get_value(field)
            if number(value):
                yield metric, stamp, old, value


def repair_monitoring(db):
    """Replay once in one transaction. Neither the old nor new clock may replace a cloud reading."""
    if db.execute(
        "SELECT 1 FROM archive_status WHERE key='monitoring_clock_v1'"
    ).fetchone():
        return
    db.execute("""CREATE TEMP TABLE clocks(metric text, stamp timestamptz, old_stamp timestamptz,
            value float8) ON COMMIT DROP""")
    with db.cursor(name="fit_replay") as originals:
        originals.execute("SELECT digest,content FROM original_fit ORDER BY digest")
        while batch := originals.fetchmany(32):
            with db.cursor().copy("COPY clocks FROM STDIN") as copy:
                for digest, blob in batch:
                    if hashlib.sha256(blob).hexdigest() != digest:
                        raise ValueError("FIT digest mismatch")
                    for row in replay_rows(blob):
                        copy.write_row(row)
    db.execute("ANALYZE clocks")
    # Keep a legitimate point sharing the old timestamp, even across files.
    # Only repair points produced by the old decoder, including on pilot archives.
    db.execute("""CREATE TEMP TABLE moved ON COMMIT DROP AS
        SELECT c.* FROM clocks c JOIN sample s ON s.metric=c.metric AND s.stamp=c.old_stamp
        WHERE c.stamp<>c.old_stamp AND (s.priority>0 OR s.value=c.value)""")
    db.execute("ANALYZE moved")
    removed = db.execute("""DELETE FROM sample s USING moved m
        WHERE s.metric=m.metric AND s.stamp=m.old_stamp AND s.value=m.value AND s.priority=0
        AND NOT EXISTS (SELECT 1 FROM clocks c WHERE c.metric=m.metric AND c.stamp=m.old_stamp AND c.value=m.value)""").rowcount
    # Prefer the unshifted record on collisions. Leave ambiguous values for review.
    inserted = db.execute("""WITH affected AS (
            SELECT metric,stamp FROM moved UNION SELECT metric,old_stamp FROM moved
        ), candidates AS (
            SELECT c.*,bool_or(c.stamp=c.old_stamp) OVER (PARTITION BY c.metric,c.stamp) AS anchored
            FROM clocks c JOIN affected USING(metric,stamp)
        )
        INSERT INTO sample(metric,stamp,value,priority)
        SELECT metric,stamp,min(value),0 FROM candidates
        WHERE NOT anchored OR stamp=old_stamp GROUP BY metric,stamp HAVING min(value)=max(value)
        ON CONFLICT DO NOTHING""").rowcount
    displaced, missing = (
        db.execute("""SELECT count(*),count(*) FILTER(WHERE s.stamp IS NULL)
        FROM moved m LEFT JOIN sample s ON s.metric=m.metric AND s.stamp=m.stamp""").fetchone()
    )
    if missing:
        raise ValueError("Unresolved monitoring collisions")
    result = f"{displaced} shifted, {removed} removed, {inserted} inserted"
    mark(db, "monitoring_clock_v1", result)
    LOG.info("FIT monitoring replay: %s", result)
