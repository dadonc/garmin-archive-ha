"""Translate dated Connect response fields into the archive's published definitions."""

# Keys on the right are paths in the export schema, including the same units.
ALIASES = {
    "daily": {
        "bodyBattery.endOfDayValue": "bodyBattery.bodyBatteryStatList.ENDOFDAY.statsValue",
        "intensityMinutes.goal": "userIntensityMinutesGoal",
        "pulseOx.avgValue": "averageSpo2Value",
        "pulseOx.minValue": "lowestSpo2Value",
        "pulseOx.latestValue": "latestSpo2Value",
        "intensityMinutesGoal": "userIntensityMinutesGoal",
        "maxStressLevel": "allDayStress.aggregatorList.TOTAL.maxStressLevel",
        "stressDuration": "allDayStress.aggregatorList.TOTAL.stressDuration",
        "bodyBatteryDuringSleep": "bodyBattery.bodyBatteryStatList.DURINGSLEEP.statsValue",
        "bodyBatteryAtWakeTime": "bodyBattery.bodyBatteryStatList.SLEEPEND.statsValue",
        "averageSpo2": "averageSpo2Value",
        "lowestSpo2": "lowestSpo2Value",
        "latestSpo2": "latestSpo2Value",
        "hydrationValueInML": "hydration.valueInML",
        "latestRespirationValue": "respiration.latestRespirationValue",
    },
    "sleep": {
        "averageSpO2Value": "spo2SleepSummary.averageSPO2",
        "lowestSpO2Value": "spo2SleepSummary.lowestSPO2",
        "averageSpO2HRSleep": "spo2SleepSummary.averageHR",
        "averageRespirationValue": "averageRespiration",
        "lowestRespirationValue": "lowestRespiration",
        "highestRespirationValue": "highestRespiration",
        "unmeasurableSleepSeconds": "unmeasurableSeconds",
        "restlessMomentsCount": "restlessMomentCount",
        "sleepScoreFeedback": "sleepScores.feedback",
        "sleepScoreInsight": "sleepScores.insight",
        "sleepNeed": "sleepNeedDTO.actual",
    },
    "training": {
        "trainingStatusFeedbackPhrase": "trainingStatus2FeedbackPhrase",
    },
    "race": {
        "time5K": "raceTime5K",
        "time10K": "raceTime10K",
        "timeHalfMarathon": "raceTimeHalf",
        "timeMarathon": "raceTimeMarathon",
    },
    "fitness_age": {
        "fitnessAge": "currentBioAge",
        "achievableFitnessAge": "healthyAllBioAge",
    },
}
for stress in ("rest", "low", "medium", "high", "activity", "uncategorized"):
    ALIASES["daily"][stress + "StressDuration"] = (
        "allDayStress.aggregatorList.TOTAL." + stress + "Duration"
    )
for score in (
    "deep",
    "light",
    "rem",
    "duration",
    "quality",
    "recovery",
    "restfulness",
    "awakeTime",
    "awakeningsCount",
    "combinedAwake",
    "interruptions",
):
    ALIASES["sleep"]["sleepScores." + score + ".value"] = (
        "sleepScores." + score + "Score"
    )


def sleep_record(payload):
    dto = payload.get("dailySleepDTO")
    if not isinstance(dto, dict) or not dto:
        return {}
    # Only use explicitly named nightly summaries at the outer level. Arrays contain samples.
    result = {
        **{
            k: payload[k]
            for k in (
                "restlessMomentsCount",
                "avgOvernightHrv",
                "sleepNeed",
                "sleepNeedDTO",
                "sleepAlignmentDto",
                "sleepScoreFeedback",
                "sleepScoreInsight",
            )
            if k in payload
        },
        **dto,
    }
    spo2 = payload.get("wellnessSpO2SleepSummaryDTO") or {}
    for api, key in (
        ("averageSPO2", "averageSpO2Value"),
        ("lowestSPO2", "lowestSpO2Value"),
        ("averageSpO2HR", "averageSpO2HRSleep"),
    ):
        if spo2.get(api) is not None:
            result[key] = spo2[api]
    for actual, canonical in (
        ("sleepNeed", "sleepNeedDTO"),
        ("sleepAlignment", "sleepAlignmentDto"),
    ):
        if isinstance(result.get(actual), dict):
            result.setdefault(canonical, result[actual])
    naps = result.get("dailyNapDTOS")
    if isinstance(naps, list) and all(
        isinstance(n, dict) and isinstance(n.get("napTimeSec"), (int, float))
        for n in naps
    ):
        result["napList"] = naps
    return result


def hydration_record(data):
    # Connect's goal includes the activity adjustment. The export stores both goals.
    record = {
        k: data[k]
        for k in ("calendarDate", "valueInML", "activityIntakeInML", "sweatLossInML")
        if k in data
    }
    for actual, canonical in (
        ("baseGoalInML", "goalInML"),
        ("goalInML", "adjustedGoalInML"),
    ):
        if data.get(actual) is not None:
            record[canonical] = data[actual]
    return record


def fitness_record(row):
    # Connect reports averages by week, while the export records totals. For
    # these units, a rounded average does not identify a unique source total.
    components = row.get("components") or {}
    record = dict(row)
    for name in ("bmi", "rhr"):
        block = components.get(name) or {}
        if block.get("value") is not None:
            record.setdefault(name, block["value"])
    return record
