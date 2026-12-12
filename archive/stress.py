"""Reconcile minute-ending Garmin FIT stress readings with a wellness day."""

from collections import Counter

from metrics import FIELDS

GROUPS = ("AWAKE", "ASLEEP")
BANDS = ("rest", "low", "medium", "high", "activity", "uncategorized")
PATH = "allDayStress.aggregatorList."
FIELDS_BY_GROUP = {
    group: {
        path.split(".")[-1]: spec
        for path, spec in FIELDS["daily"].items()
        if path.startswith(PATH + group + ".")
    }
    for group in GROUPS
}
KEYS = [key for group in FIELDS_BY_GROUP.values() for key, _ in group.values()]


def summary(values):
    """Keep active and off-wrist minutes out of the measured average and maximum."""
    counts = Counter(values)
    measured = [v for v in values if v >= 0]
    result = {
        "activityDuration": counts[-2] * 60,
        "uncategorizedDuration": counts[-1] * 60,
    }
    for band, first, last in (
        ("rest", 0, 25),
        ("low", 26, 50),
        ("medium", 51, 75),
        ("high", 76, 100),
    ):
        result[band + "Duration"] = 60 * sum(counts[i] for i in range(first, last + 1))
    result["stressDuration"] = len(measured) * 60 - result["restDuration"]
    if measured:
        result["averageStressLevel"] = (2 * sum(measured) + len(measured)) // (
            2 * len(measured)
        )
        result["maxStressLevel"] = max(measured)
    return result


def matches_day(total, stats):
    # Missing buckets are only acceptable when they account for zero minutes.
    if "maxStressLevel" not in total:
        return False
    for field in ("averageStressLevel", "maxStressLevel", "stressDuration"):
        if total[field] != stats.get(field):
            return False
    return all(
        total[band + "Duration"] == (stats.get(band + "StressDuration") or 0)
        for band in BANDS
    )


def split(points, morning, evening):
    grouped = {group: [] for group in GROUPS}
    for stamp, value in points:
        sleeping = morning[0] <= stamp <= morning[1] or (
            evening is not None and evening[0] <= stamp <= evening[1]
        )
        grouped["ASLEEP" if sleeping else "AWAKE"].append(value)
    values = {}
    lengths = []
    for group, samples in grouped.items():
        row = summary(samples)
        lengths.append(row["restDuration"] + row["stressDuration"])
        for field, (key, divisor) in FIELDS_BY_GROUP[group].items():
            value = row.get(field)
            # The export omits empty duration buckets.
            if value is not None and (value or not field.endswith("Duration")):
                values[key] = value // divisor
    return values, tuple(lengths)


def calculate(points, start, end, morning, following, stats, *, today=False):
    """Use only the device's reporting window and cloud inputs, never the target split."""
    if not morning or not start < morning[1] <= end or morning[0] >= morning[1]:
        return {}, "Schlafzeit fehlt"
    if not today and not following:
        return {}, "Folgenacht fehlt"
    if following and (
        following[0] <= morning[1]
        or following[1] <= end
        or following[0] >= following[1]
    ):
        return {}, "Schlafzeiten prüfen"
    minutes = {}
    for stamp, value in points:
        # A timestamp at midnight closes the previous minute.
        if not start < stamp <= end:
            continue
        if (
            stamp % 60
            or type(value) is not int
            or not -2 <= value <= 100
            or (stamp in minutes and minutes[stamp] != value)
        ):
            return {}, "Messpunkte prüfen"
        minutes[stamp] = value
    total = summary(list(minutes.values()))
    if not matches_day(total, stats):
        return {}, "Tagessumme abweichend"

    first, first_lengths = split(minutes.items(), morning, None)
    if not following or following[0] > end:
        return first, "Hauptschlaf · vorläufig" if today else "Hauptschlaf"
    # Some days include the next night's pre-midnight portion. Resolve that
    # choice only if both independent measured durations agree with a single split.
    both, both_lengths = split(minutes.items(), morning, following)
    durations = (
        stats.get("measurableAwakeDuration"),
        stats.get("measurableAsleepDuration"),
    )
    if first_lengths != both_lengths:
        if durations == first_lengths:
            return first, "Hauptschlaf · Messdauer bestätigt"
        if durations == both_lengths:
            return both, "Mit Abend · Messdauer bestätigt"
    return {
        k: v for k, v in first.items() if both.get(k) == v
    }, "Übereinstimmende Felder beider Varianten"
