"""Budget for the archive, ingress buffer, nested ZIPs and database writes."""

import fcntl
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta

from archive import ZONE, connect

MIB = 1024**2
GIB = 1024**3
SCRATCH = 64 * MIB
IMPORTS = "/data/imports"


class SpaceShortage(OSError):
    """Keep the original upload and existing file checkpoints intact."""


@contextmanager
def import_slot():
    """Serialize staging and importing across the two app processes."""
    with open(IMPORTS + "/.import.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def budget():
    total, _, free = shutil.disk_usage("/data")
    return free, max(256 * MIB, min(total // 4, 8 * GIB))


def update_buffer(swing):
    return max(2 * GIB, swing)


def limits():
    today = datetime.now(ZONE).date()
    with connect() as db:
        swing = db.execute(
            "SELECT coalesce(max(highest-lowest),0) FROM volume_day WHERE day BETWEEN %s AND %s",
            (today - timedelta(days=30), today),
        ).fetchone()[0]
    return *budget(), update_buffer(swing)


def estimate(size, free, reserve, update, *, nested=None, records=None):
    """Before upload size is an estimate. Staged data already occupies disk."""
    buffer = size
    nested = size if nested is None else nested
    database = max(256 * MIB, 2 * (size if records is None else records))
    required = size + buffer + nested + database + SCRATCH
    margin = free - reserve - update - required
    return {
        "ok": margin >= 0,
        "size": size,
        "buffer": buffer,
        "nested": nested,
        "database": database,
        "scratch": SCRATCH,
        "free": free,
        "reserve": reserve,
        "update": update,
        "required": required,
        "margin": margin,
    }


def require_space(floor, extra=0):
    if budget()[0] < floor + extra:
        raise SpaceShortage("Import pausiert · Speicherreserve und Update-Puffer")


def inspect_export(path, floor):
    """Sum relevant uncompressed members, allowing for simultaneous parent/child ZIPs."""
    peak = records = 0

    def scan(stream, depth=0, active=0):
        nonlocal peak, records
        with zipfile.ZipFile(stream) as archive:
            for item in archive.infolist():
                name = item.filename.lower()
                if depth < 2 and name.endswith(".zip"):
                    peak = max(peak, active + item.file_size)
                    require_space(floor, item.file_size + 256 * MIB)
                    with (
                        archive.open(item) as src,
                        tempfile.TemporaryFile(dir=IMPORTS) as child,
                    ):
                        shutil.copyfileobj(src, child, MIB)
                        child.seek(0)
                        scan(child, depth + 1, active + item.file_size)
                elif name.endswith(".fit") or (depth == 0 and name.endswith(".json")):
                    records += item.file_size

    scan(path)
    # The outer file and any pending HTTP body are already counted in free space.
    plan = estimate(0, budget()[0], floor - SCRATCH, 0, nested=peak, records=records)
    if not plan["ok"]:
        raise SpaceShortage("Zu wenig Platz für entpackte Daten und Datenbank")
    return plan
