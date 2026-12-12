"""Audit retained binary originals inside PostgreSQL without exporting payloads."""

import json
import time
from datetime import UTC, datetime, timedelta

from archive import mark


def verify(db, pause=time.sleep):
    counts = {"fit": 0, "ecg": 0, "mismatches": 0}
    with db.cursor(name="garmin_originals") as cursor:
        cursor.execute("""SELECT 'fit', digest = encode(sha256(content),'hex') FROM original_fit
            UNION ALL SELECT 'ecg', digest = encode(sha256(content),'hex') FROM ecg_original""")
        while batch := cursor.fetchmany(128):
            for kind, valid in batch:
                counts[kind] += 1
                counts["mismatches"] += int(not valid)
            pause(0.1)
    return counts


def audit_originals(db, pause=time.sleep):
    values = dict(
        db.execute("""SELECT key,value FROM archive_status WHERE key IN
        ('integrity','integrity_export','export_signature')""")
    )
    last = json.loads(values.get("integrity", "{}"))
    signature = values.get("export_signature", "")
    if (
        last.get("checked")
        and values.get("integrity_export") == signature
        and (
            timedelta(0)
            <= datetime.now(UTC) - datetime.fromisoformat(last["checked"])
            < timedelta(days=7)
        )
    ):
        return
    report = verify(db, pause)
    report["checked"] = datetime.now(UTC).isoformat()
    mark(db, "integrity", json.dumps(report))
    mark(db, "integrity_export", signature)
    db.execute("DELETE FROM archive_status WHERE key='integrity_error'")
