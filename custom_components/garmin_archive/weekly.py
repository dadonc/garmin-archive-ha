"""Completed local days only. Use the same profile-filtered observations as the dashboard."""

from statistics import fmean

from .trends import goal

# Display thresholds flag changes in the means, not statistical significance.
METRIC_THRESHOLDS = {
    "sleep_hours": 0.5,
    "sleep_score": 5,
    "overnight_hrv": 5,
    "resting_heart_rate": 3,
    "battery_gain": 5,
    "steps_today": 1000,
    "active_minutes": 10,
    "distance_today": 1,
}


def missing_dates(labels, past, missing, keys, status):
    active = [
        k for k, count in zip(keys, missing, strict=True) if isinstance(count, int)
    ]
    checks = status.get("coverage_checks", {})
    rows = []
    for day, row in zip(labels[:56], past[:56], strict=True):
        absent = [k for k in active if k not in row]
        if not absent:
            continue
        checked, failed = checks.get(day, (None, False))
        if failed:
            reason = "retry"
        elif checked:
            reason = "absent"
        elif "Export" in status.get("problems", []):
            reason = "check_export"
        else:
            reason = "unchecked"
        rows.append({"day": day, "keys": absent, "reason": reason, "checked": checked})
    return {"rows": rows, "tracked": active}


def room_summary(labels, cache, keys):
    # Compare like-for-like readings from a single sensor per quantity.
    best = {}
    kinds = {"temperature", "humidity", "carbon_dioxide", "light"}
    for key in keys:
        samples = []
        kind = None
        for day in labels[:7]:
            night = cache.get(day)
            if not night:
                continue
            reading = night["values"].get(key)
            if not reading:
                continue
            kind = night["rooms"][key]
            value = reading[0]
            if kind == "temperature_f":
                value = (value - 32) * 5 / 9
                kind = "temperature"
            samples.append(value)
        if kind in kinds and len(samples) > best.get(kind, {}).get("n", 0):
            best[kind] = {
                "n": len(samples),
                "mean": round(fmean(samples), 1) if len(samples) >= 5 else None,
            }
    return best


def report(labels, past, cache, keys, gaps):
    recent, prior = past[:7], past[7:35]
    measurements = {}
    for key, threshold in METRIC_THRESHOLDS.items():
        a = [r[key] for r in recent if key in r]
        b = [r[key] for r in prior if key in r]
        if not (a or b):
            continue
        current = fmean(a) if len(a) >= 5 else None
        baseline = fmean(b) if len(b) >= 21 else None
        delta = (
            current - baseline if current is not None and baseline is not None else None
        )
        measurements[key] = {
            "current": round(current, 2) if current is not None else None,
            "prior": round(baseline, 2) if baseline is not None else None,
            "delta": round(delta, 2) if delta is not None else None,
            "flag": delta is not None and abs(delta) >= threshold,
            "n": len(a),
            "before": len(b),
        }
    goals = []
    for group in (recent, prior):
        hits = [goal(r) for r in group]
        goals.append([hits.count(True), len(hits) - hits.count(None)])
    return {
        "start": labels[6],
        "end": labels[0],
        "baseline_start": labels[34],
        "baseline_end": labels[7],
        "metrics": measurements,
        "goals": goals,
        "bedroom": room_summary(labels, cache, keys),
        "complete": 7 - sum(row["day"] >= labels[6] for row in gaps["rows"])
        if gaps["tracked"]
        else None,
        "tracked": len(gaps["tracked"]),
    }
