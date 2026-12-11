"""Paced, date-scoped Garmin requests for observed metric families."""

import re
import time
from datetime import date

from cloud_fields import fitness_record, hydration_record
from metrics import CLOUD_READERS, OCCASIONAL
from observations import local_day, observation_time, observe


def dated_rows(family, payload, target):
    """Garmin wraps some single-day results by device, sport, or date."""

    def walk(obj, day, sport=None):
        if isinstance(obj, list):
            for item in obj:
                yield from walk(item, day, sport)
        if not isinstance(obj, dict):
            return
        own = local_day(obj, family) or day
        if isinstance(obj.get("date"), str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}", obj["date"]
        ):
            own = date.fromisoformat(obj["date"])
        current = {**obj}
        if family == "vo2" and sport:
            current.setdefault("sport", sport)
        if own == target:
            yield current
        for key, value in obj.items():
            if isinstance(value, (list, dict)):
                yield from walk(
                    value,
                    date.fromisoformat(key)
                    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", key)
                    else own,
                    key if key in ("generic", "running", "cycling") else sport,
                )

    yield from walk(payload, target)


def collect_family(db, client, family, day, pause=time.sleep):
    method = getattr(client, CLOUD_READERS[family], None)
    if method is None:
        return
    stamp = str(day)
    pause(1)
    args = (stamp,)
    if family in ("hydration", "race"):
        args = (stamp, stamp)
        if family == "race":
            args += ("daily",)
    if family == "tolerance":
        args = (stamp, stamp, "daily")
    try:
        payload = method(*args)
        result = "abgefragt"
    except Exception as err:
        cause = err
        while cause:
            status = getattr(getattr(cause, "response", None), "status_code", None)
            if status in (400, 403, 404, 410):
                result = f"HTTP {status}"
                payload = []
                break
            cause = cause.__cause__
        else:
            raise
    for row in dated_rows(family, payload, day):
        if family == "training" and isinstance(row.get("trainingStatus"), dict):
            continue
        if family == "hydration":
            # The daily stats call has the adjusted goal only.
            row = hydration_record(row)
        if family == "fitness_age":
            row = fitness_record(row)
        observe(db, family, row, day, observation_time(row, day), "cloud")
    db.execute(
        """INSERT INTO family_check(day,family,result) VALUES(%s,%s,%s) ON CONFLICT(day,family)
        DO UPDATE SET result=excluded.result,checked=now()""",
        (day, family, result),
    )


def family_gaps(db, start, end, limit=16):
    # A missing field in an otherwise populated day still qualifies. Only ask within
    # a metric's observed span, once per date/family, including explicit empty results.
    return db.execute(
        """WITH spans AS (
        SELECT metric,min(day) lo,max(day) hi FROM summary_value
        WHERE day BETWEEN %s AND %s GROUP BY metric)
        SELECT DISTINCT d::date,c.family FROM spans s JOIN metric_catalog c USING(metric)
        CROSS JOIN LATERAL generate_series(s.lo::timestamp,s.hi::timestamp,'1 day') d
        WHERE c.family=ANY(%s) AND NOT (s.metric=ANY(%s))
        AND NOT EXISTS (SELECT 1 FROM summary_value v WHERE v.day=d::date AND v.metric=s.metric)
        AND NOT EXISTS (SELECT 1 FROM family_check f WHERE f.day=d::date AND f.family=c.family)
        ORDER BY 1 DESC,2 LIMIT %s""",
        (start, end, list(CLOUD_READERS), list(OCCASIONAL), limit),
    ).fetchall()
