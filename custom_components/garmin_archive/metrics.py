"""Public daily metrics. The detailed archive never travels through this integration."""

DOMAIN = "garmin_archive"
METRICS = {
    "steps_today": ("Schritte heute", "Schritte", True),
    "step_goal": ("Schrittziel", "Schritte", False),
    "distance_today": ("Distanz heute", "km", True),
    "active_minutes": ("Aktive Minuten", "min", True),
    "resting_heart_rate": ("Ruhepuls", "bpm", False),
    "average_stress": ("Durchschnittlicher Stress", None, False),
    "body_battery": ("Body Battery", None, False),
    "body_battery_high": ("Body Battery Maximum", None, False),
    "body_battery_low": ("Body Battery Minimum", None, False),
    "body_battery_charged": ("Body Battery geladen", None, False),
    "sleep_hours": ("Schlafdauer", "h", False),
    "sleep_score": ("Schlafscore", None, False),
    "overnight_hrv": ("Nächtliche HRV", "ms", False),
}
SPORTS = {
    "all": "Gesamt",
    "running": "Laufen",
    "cycling": "Radfahren",
    "walking": "Gehen und Wandern",
    "swimming": "Schwimmen",
    "strength": "Krafttraining",
    "other": "Sonstige",
}
for sport, label in SPORTS.items():
    for prefix, title, unit in (
        ("workouts", "Einheiten", "Einheiten"),
        ("workout_minutes", "Trainingsdauer", "min"),
        ("workout_km", "Trainingsdistanz", "km"),
    ):
        METRICS[f"{prefix}_{sport}"] = (f"{title} · {label}", unit, True)

# The release builder also installs this module in the collector image.
# Only declared fields can cross the household summary API.
LEGACY = frozenset(METRICS)
FIELDS = {}
FAMILIES = {}
OCCASIONAL = set()
TEXT = set()
SIGNED = set()
ORIGINS = {}


def field(
    family,
    path,
    key,
    label,
    unit=None,
    *,
    divisor=1,
    total=False,
    latest=False,
    text=False,
    signed=False,
):
    if key not in METRICS:
        METRICS[key] = (label, unit, total)
    FIELDS.setdefault(family, {})[path] = (key, divisor)
    FAMILIES.setdefault(key, family)
    ORIGINS.setdefault(key, set()).add(family)
    if latest:
        OCCASIONAL.add(key)
    if text:
        TEXT.add(key)
    if signed:
        SIGNED.add(key)


def group(family, specs, **options):
    for path, key, label, unit, *scale in specs:
        field(
            family, path, key, label, unit, divisor=scale[0] if scale else 1, **options
        )


group(
    "daily",
    [
        ("totalKilocalories", "calories", "Kalorien gesamt", "kcal"),
        ("activeKilocalories", "active_calories", "Aktivitätskalorien", "kcal"),
        ("bmrKilocalories", "basal_calories", "Grundumsatz", "kcal"),
        ("highlyActiveSeconds", "highly_active_minutes", "Hochaktive Zeit", "min", 60),
        (
            "moderateIntensityMinutes",
            "moderate_minutes",
            "Mäßige Intensitätsminuten",
            "min",
        ),
        (
            "vigorousIntensityMinutes",
            "vigorous_minutes",
            "Hohe Intensitätsminuten",
            "min",
        ),
        ("floorsAscended", "floors", "Etagen", "Etagen"),
        ("floorsAscendedInMeters", "ascent_m", "Aufstieg", "m"),
        ("floorsDescendedInMeters", "descent_m", "Abstieg", "m"),
    ],
    total=True,
)
group(
    "daily",
    [
        (
            "userIntensityMinutesGoal",
            "intensity_goal",
            "Wochenziel Intensitätsminuten",
            "min",
        ),
        ("userFloorsAscendedGoal", "floors_goal", "Etagenziel", "Etagen"),
        ("minHeartRate", "min_hr", "Niedrigster Puls", "bpm"),
        ("maxHeartRate", "max_hr", "Höchster Puls", "bpm"),
        ("minAvgHeartRate", "min_avg_hr", "Niedrigster Durchschnittspuls", "bpm"),
        ("maxAvgHeartRate", "max_avg_hr", "Höchster Durchschnittspuls", "bpm"),
        ("averageSpo2Value", "spo2_avg", "Pulse Ox Mittelwert", "%"),
        ("lowestSpo2Value", "spo2_low", "Pulse Ox Minimum", "%"),
        ("latestSpo2Value", "spo2_latest", "Pulse Ox letzter Wert", "%"),
        (
            "bodyBattery.chargedValue",
            "body_battery_charged",
            "Body Battery geladen",
            None,
        ),
        (
            "bodyBattery.drainedValue",
            "body_battery_drained",
            "Body Battery verbraucht",
            None,
        ),
        (
            "bodyBatteryDrainedValue",
            "body_battery_drained",
            "Body Battery verbraucht",
            None,
        ),
    ],
)
field(
    "daily",
    "averageMonitoringEnvironmentAltitude",
    "environment_altitude",
    "Durchschnittliche Umgebungshöhe",
    "m",
    signed=True,
)
for path, key, label in [
    ("avgWakingRespirationValue", "avg", "Wachmittel"),
    ("highestRespirationValue", "max", "Maximum"),
    ("lowestRespirationValue", "min", "Minimum"),
    ("latestRespirationValue", "latest", "letzter Wert"),
]:
    for family, prefix in [("daily", "respiration."), ("respiration", "")]:
        field(
            family,
            prefix + path,
            "respiration_" + key,
            "Atemfrequenz " + label,
            "Atemzüge/min",
        )
for path, key, label in [
    ("valueInML", "intake", "protokollierte Trinkmenge"),
    ("goalInML", "goal", "Trinkziel"),
    ("adjustedGoalInML", "adjusted_goal", "angepasstes Trinkziel"),
    ("sweatLossInML", "sweat_loss", "geschätzter Schweißverlust"),
    ("activityIntakeInML", "activity_intake", "Trinkmenge bei Aktivitäten"),
]:
    for family, prefix in [("daily", "hydration."), ("hydration", "")]:
        field(
            family,
            prefix + path,
            "hydration_" + key,
            label[0].upper() + label[1:],
            "mL",
        )
for typ, key, label in [
    ("HIGHEST", "high", "Maximum"),
    ("LOWEST", "low", "Minimum"),
    ("MOSTRECENT", "", "aktueller Wert"),
    ("STARTOFDAY", "day_start", "Tagesbeginn"),
    ("ENDOFDAY", "day_end", "Tagesende"),
    ("SLEEPSTART", "sleep_start", "Schlafbeginn"),
    ("SLEEPEND", "sleep_end", "Schlafende"),
    ("DURINGSLEEP", "in_sleep", "im Schlaf"),
]:
    field(
        "daily",
        "bodyBattery.bodyBatteryStatList." + typ + ".statsValue",
        "body_battery" + ("_" + key if key else ""),
        "Body Battery " + label,
    )
for typ, suffix, label in [
    ("TOTAL", "", ""),
    ("AWAKE", "_awake", " wach"),
    ("ASLEEP", "_asleep", " im Schlaf"),
]:
    for path, k, title, unit, scale in [
        ("averageStressLevel", "average_stress", "Durchschnittlicher Stress", None, 1),
        ("maxStressLevel", "max_stress", "Maximaler Stress", None, 1),
        *(
            (
                p + "Duration",
                "stress_" + p.lower() + "_minutes",
                "Stresszeit " + n,
                "min",
                60,
            )
            for p, n in [
                ("rest", "Erholung"),
                ("low", "niedrig"),
                ("medium", "mittel"),
                ("high", "hoch"),
                ("activity", "aktiv"),
                ("uncategorized", "unklassifiziert"),
                ("stress", "belastet"),
            ]
        ),
    ]:
        field(
            "daily",
            "allDayStress.aggregatorList." + typ + "." + path,
            k + suffix,
            title + label,
            unit,
            divisor=scale,
        )
group(
    "sleep",
    [
        ("deepSleepSeconds", "sleep_deep", "Tiefschlaf", "min", 60),
        ("lightSleepSeconds", "sleep_light", "Leichtschlaf", "min", 60),
        ("remSleepSeconds", "sleep_rem", "REM-Schlaf", "min", 60),
        ("awakeSleepSeconds", "sleep_awake", "Wachzeit", "min", 60),
        (
            "unmeasurableSeconds",
            "sleep_unmeasurable",
            "Nicht messbare Schlafzeit",
            "min",
            60,
        ),
        ("awakeCount", "awakenings", "Aufwachphasen", None),
        ("restlessMomentCount", "restless_moments", "Unruhige Momente", None),
        ("avgSleepStress", "sleep_stress", "Durchschnittlicher Schlafstress", None),
        (
            "averageRespiration",
            "sleep_respiration",
            "Atemfrequenz im Schlaf",
            "Atemzüge/min",
        ),
        (
            "lowestRespiration",
            "sleep_respiration_min",
            "Atemfrequenz im Schlaf Minimum",
            "Atemzüge/min",
        ),
        (
            "highestRespiration",
            "sleep_respiration_max",
            "Atemfrequenz im Schlaf Maximum",
            "Atemzüge/min",
        ),
        ("spo2SleepSummary.averageSPO2", "sleep_spo2", "Pulse Ox im Schlaf", "%"),
        (
            "spo2SleepSummary.lowestSPO2",
            "sleep_spo2_min",
            "Pulse Ox im Schlaf Minimum",
            "%",
        ),
        (
            "spo2SleepSummary.averageHR",
            "sleep_hr",
            "Durchschnittlicher Schlafpuls",
            "bpm",
        ),
        ("sleepNeedDTO.actual", "sleep_need", "Ermittelter Schlafbedarf", "min"),
        ("sleepNeedDTO.baseline", "sleep_need_baseline", "Basis-Schlafbedarf", "min"),
        ("napMinutes", "nap_minutes", "Mittagsschlaf", "min"),
        ("napCount", "nap_count", "Anzahl Nickerchen", None),
        ("sleepScores.overallScore", "sleep_score", "Schlafscore", None),
    ],
)
for prefix, label in [
    ("deep", "Tiefschlaf"),
    ("light", "Leichtschlaf"),
    ("rem", "REM-Schlaf"),
    ("duration", "Dauer"),
    ("quality", "Qualität"),
    ("recovery", "Erholung"),
    ("restfulness", "Ruhe"),
    ("awakeTime", "Wachzeit"),
    ("awakeningsCount", "Aufwachphasen"),
    ("combinedAwake", "Wachphasen gesamt"),
    ("interruptions", "Unterbrechungen"),
]:
    field(
        "sleep",
        "sleepScores." + prefix + "Score",
        "sleep_score_" + prefix.lower(),
        "Schlafscore " + label,
    )
for kind, key, label, unit in [
    ("HRV", "hrv", "HRV", "ms"),
    ("HR", "hr", "Ruhepuls", "bpm"),
    ("SPO2", "spo2", "Pulse Ox", "%"),
    ("SKIN_TEMP_C", "skin_temp", "Hauttemperatur", "°C"),
    ("RESPIRATION", "respiration", "Atemfrequenz", "Atemzüge/min"),
]:
    for path, k, title in [
        ("value", "", ""),
        ("baselineLowerLimit", "_baseline_low", " untere Basislinie"),
        ("baselineUpperLimit", "_baseline_high", " obere Basislinie"),
    ]:
        field(
            "health",
            kind + "." + path,
            "health_" + key + k,
            "Gesundheitsstatus " + label + title,
            unit,
            signed=kind == "SKIN_TEMP_C",
        )
    field(
        "health",
        kind + ".status",
        "health_" + key + "_status",
        "Gesundheitsstatus " + label + " Einstufung",
        text=True,
    )
group(
    "readiness",
    [
        ("score", "training_readiness", "Trainingsbereitschaft", None),
        ("recoveryTime", "recovery_minutes", "Erholungszeit", "min"),
        ("hrvWeeklyAverage", "hrv_weekly", "HRV Wochenmittel", "ms"),
        ("acuteLoad", "readiness_acute_load", "Akute Belastung bei Bewertung", None),
        ("sleepScore", "readiness_sleep_score", "Schlafscore bei Bewertung", None),
    ],
)
for k, label in [
    ("sleepScore", "Schlafscore"),
    ("recoveryTime", "Erholungszeit"),
    ("acwr", "Belastung"),
    ("stressHistory", "Stressverlauf"),
    ("hrv", "HRV"),
    ("sleepHistory", "Schlafverlauf"),
]:
    field(
        "readiness",
        k + "FactorPercent",
        "readiness_" + k.lower() + "_factor",
        "Trainingsbereitschaft Faktor " + label,
        "%",
    )
field(
    "readiness",
    "level",
    "readiness_level",
    "Trainingsbereitschaft Einstufung",
    text=True,
)
group(
    "load",
    [
        (
            "dailyTrainingLoadAcute",
            "training_load_acute",
            "Akute Trainingsbelastung",
            None,
        ),
        (
            "dailyTrainingLoadChronic",
            "training_load_chronic",
            "Chronische Trainingsbelastung",
            None,
        ),
        ("dailyAcuteChronicWorkloadRatio", "load_ratio", "Belastungsverhältnis", None),
        ("acwrPercent", "load_ratio_percent", "Belastungsverhältnis Prozent", "%"),
    ],
)
for fam, path, key, label in [
    ("load", "acwrStatus", "load_status", "Belastungsstatus"),
    ("training", "trainingStatus", "training_status", "Trainingszustand"),
    ("training", "fitnessLevelTrend", "fitness_trend", "Fitnesstrend"),
]:
    field(fam, path, key, label, text=True)
group(
    "acclimation",
    [
        ("altitudeAcclimation", "altitude_acclimation", "Höhenakklimatisierung", "m"),
        ("heatAcclimationPercentage", "heat_acclimation", "Hitzeakklimatisierung", "%"),
        ("acclimationPercentage", "acclimation_percent", "Akklimatisierung", "%"),
    ],
)
field(
    "acclimation",
    "currentAltitude",
    "training_altitude",
    "Trainingshöhe",
    "m",
    signed=True,
)
group(
    "tolerance",
    [
        ("acuteImpactLoad", "run_impact", "Akute Laufbelastung", None),
        ("acuteDistance", "run_acute_distance", "Akute Laufdistanz", "km", 1000),
        ("acuteTolerance", "run_tolerance", "Lauftoleranz", "km", 1000),
    ],
)
group(
    "tolerance_week",
    [
        ("totalImpactLoad", "run_week_impact", "Wöchentliche Laufbelastung", None),
        ("totalDistance", "run_week_distance", "Wöchentliche Laufdistanz", "km", 1000),
        ("tolerance", "run_week_tolerance", "Wöchentliche Lauftoleranz", "km", 1000),
    ],
)
for path, k, label in [
    ("raceTime5K", "5k", "5 km"),
    ("raceTime10K", "10k", "10 km"),
    ("raceTimeHalf", "half", "Halbmarathon"),
    ("raceTimeMarathon", "marathon", "Marathon"),
]:
    field(
        "race",
        path,
        "race_prediction_" + k,
        "Laufzeitprognose " + label,
        "s",
        latest=True,
    )
group(
    "hill",
    [
        ("overallScore", "hill_score", "Berglaufwert", None),
        ("strengthScore", "hill_strength", "Berglaufkraft", None),
        ("enduranceScore", "hill_endurance", "Berglaufausdauer", None),
    ],
)
field("endurance", "overallScore", "endurance_score", "Ausdauerwert")
for k, label in [
    ("aerobicCapacity", "Aerobe Kapazität"),
    ("aerobicEndurance", "Aerobe Ausdauer"),
    ("anaerobicCapacity", "Anaerobe Kapazität"),
]:
    field("cycling", k, "cycling_" + k.lower(), "Radfahrvermögen " + label)
for fam in ["running", "cycling"]:
    field(
        "vo2_" + fam,
        "vo2MaxValue",
        "vo2max_" + fam,
        "VO₂max " + SPORTS[fam],
        "mL/kg/min",
        latest=True,
    )
group(
    "fitness_age",
    [
        ("currentBioAge", "fitness_age", "Fitnessalter", "Jahre"),
        (
            "healthyAllBioAge",
            "fitness_age_target",
            "Erreichbares Fitnessalter",
            "Jahre",
        ),
        ("bmi", "fitness_bmi", "BMI zur Fitnessalter-Berechnung", "kg/m²"),
    ],
    latest=True,
)
for fam in ("running", "swimming"):
    for path, key, label, unit in [
        ("avg_heart_rate", "avg_hr", "Durchschnittspuls", "bpm"),
        ("max_heart_rate", "max_hr", "Maximalpuls", "bpm"),
        ("total_calories", "energy", "Energie", "kcal"),
        ("avg_speed", "speed", "Durchschnittsgeschwindigkeit", "m/s"),
        ("total_training_effect", "aerobic_effect", "Aerober Trainingseffekt", None),
        (
            "total_anaerobic_training_effect",
            "anaerobic_effect",
            "Anaerober Trainingseffekt",
            None,
        ),
        ("avg_power", "power", "Durchschnittsleistung", "W"),
        ("max_power", "power_max", "Spitzenleistung", "W"),
        (
            "avg_vertical_oscillation",
            "vertical_oscillation",
            "Vertikale Bewegung",
            "mm",
        ),
        ("avg_vertical_ratio", "vertical_ratio", "Vertikales Verhältnis", "%"),
        ("avg_stance_time", "ground_contact", "Bodenkontaktzeit", "ms"),
        ("avg_step_length", "step_length", "Schrittlänge", "mm"),
        ("total_strokes", "strokes", "Schwimmzüge", "Züge"),
        ("num_active_lengths", "lengths", "Aktive Bahnen", "Bahnen"),
        ("pool_length", "pool_length", "Beckenlänge", "m"),
        ("avg_swolf", "swolf", "SWOLF", None),
        ("avg_cadence", "cadence", "Durchschnittskadenz", "rpm"),
        ("total_ascent", "ascent", "Aufstieg", "m"),
        ("total_descent", "descent", "Abstieg", "m"),
        ("normalized_power", "normalized_power", "Normalisierte Leistung", "W"),
    ]:
        field(
            "session_" + fam,
            path,
            "last_" + fam + "_" + key,
            "Letztes Training " + SPORTS[fam] + " · " + label,
            unit,
            latest=True,
        )
for path, key, label in [
    ("weekly_average", "hrv_weekly", "HRV Wochenmittel"),
    ("last_night_average", "overnight_hrv", "Nächtliche HRV"),
    ("last_night_5_min_high", "hrv_5min_high", "Höchste nächtliche 5-Minuten-HRV"),
    ("baseline_low_upper", "hrv_low_upper", "HRV Obergrenze niedrig"),
    ("baseline_balanced_lower", "hrv_balanced_low", "HRV Basislinie unten"),
    ("baseline_balanced_upper", "hrv_balanced_high", "HRV Basislinie oben"),
]:
    field("hrv_summary", path, key, label, "ms")
field("hrv_summary", "status", "hrv_status", "HRV-Status", text=True)
for path, key, label in [
    ("nightly_value", "skin_temp_night", "Nächtliche Hauttemperatur"),
    ("average_deviation", "skin_temp_delta", "Hauttemperatur Abweichung"),
    (
        "average_7_day_deviation",
        "skin_temp_delta_week",
        "Hauttemperatur Abweichung 7 Tage",
    ),
]:
    field("skin", path, key, label, "°C", signed=True)
field(
    "sleep",
    "breathingDisruptionSeverity",
    "sleep_breathing_disruption",
    "Atemschwankungen im Schlaf",
    text=True,
)
for fam in ["running", "swimming"]:
    for path, key, label, unit in [
        ("total_timer_time", "duration", "Dauer", "s"),
        ("total_elapsed_time", "elapsed", "Verstrichene Zeit", "s"),
        ("total_distance", "distance", "Distanz", "m"),
        ("enhanced_avg_speed", "speed", "Durchschnittsgeschwindigkeit", "m/s"),
        ("enhanced_max_speed", "max_speed", "Höchstgeschwindigkeit", "m/s"),
        ("avg_running_cadence", "run_cadence", "Laufkadenz", "Schritte/min"),
        ("avg_stroke_distance", "stroke_distance", "Zuglänge", "m"),
        ("avg_strokes_per_length", "strokes_per_length", "Züge pro Bahn", None),
        ("avg_swimming_cadence", "swim_cadence", "Zugfrequenz", "Züge/min"),
        ("total_work", "work", "Mechanische Arbeit", "J"),
        ("num_laps", "laps", "Runden", None),
        ("num_lengths", "all_lengths", "Bahnen gesamt", None),
        ("total_strides", "strides", "Schritte", None),
        ("training_load_peak", "peak_load", "Spitzenbelastung", None),
        ("workout_rpe", "rpe", "Subjektive Anstrengung", None),
        ("workout_feel", "feel", "Trainingsgefühl", None),
    ]:
        field(
            "session_" + fam,
            path,
            "last_" + fam + "_" + key,
            "Letztes Training " + SPORTS[fam] + " · " + label,
            unit,
            latest=True,
        )
    for path, label in [
        ("avg_temperature", "Durchschnittstemperatur"),
        ("min_temperature", "Mindesttemperatur"),
        ("max_temperature", "Höchsttemperatur"),
    ]:
        field(
            "session_" + fam,
            path,
            "last_" + fam + "_" + path,
            "Letztes Training " + SPORTS[fam] + " · " + label,
            "°C",
            latest=True,
            signed=True,
        )

# These adapters accept a historical date. Missing optional endpoints never invalidate another family.
CLOUD_READERS = {
    "readiness": "get_training_readiness",
    "hill": "get_hill_score",
    "endurance": "get_endurance_score",
    "cycling": "get_cycling_ability",
    "acclimation": "get_heat_altitude_acclimation",
    "fitness_age": "get_fitness_age_details",
    "training": "get_daily_training_status",
    "hydration": "get_daily_hydration_stats",
    "tolerance": "get_running_tolerance",
    "load": "get_training_status",
    "race": "get_race_predictions",
    "vo2": "get_max_metrics",
}
for path, key, label, unit, scale in [
    ("totalSteps", "steps_today", "Schritte heute", "Schritte", 1),
    ("dailyStepGoal", "step_goal", "Schrittziel", "Schritte", 1),
    ("totalDistanceMeters", "distance_today", "Distanz heute", "km", 1000),
    ("activeSeconds", "active_minutes", "Aktive Minuten", "min", 60),
    ("restingHeartRate", "resting_heart_rate", "Ruhepuls", "bpm", 1),
    ("averageStressLevel", "average_stress", "Durchschnittlicher Stress", None, 1),
    ("bodyBatteryHighestValue", "body_battery_high", "Body Battery Maximum", None, 1),
    ("bodyBatteryLowestValue", "body_battery_low", "Body Battery Minimum", None, 1),
    ("bodyBatteryMostRecentValue", "body_battery", "Body Battery aktuell", None, 1),
    (
        "bodyBatteryChargedValue",
        "body_battery_charged",
        "Body Battery geladen",
        None,
        1,
    ),
]:
    field("daily", path, key, label, unit, divisor=scale)
for path, key, label, unit in [
    ("sleepTimeSeconds", "sleep_hours", "Schlafdauer", "h"),
    ("avgOvernightHrv", "overnight_hrv", "Nächtliche HRV", "ms"),
    ("overallSleepScore", "sleep_score", "Schlafscore", None),
    ("sleepScores.overall.value", "sleep_score", "Schlafscore", None),
]:
    field("sleep", path, key, label, unit, divisor=3600 if key == "sleep_hours" else 1)

for prefix, label, unit in [
    ("HEART_RATE", "Puls", "bpm"),
    ("RESPIRATION", "Atemfrequenz", "Atemzüge/min"),
    ("STRESS", "Stress", None),
    ("SPO2", "Pulse Ox", "%"),
    ("RMSSD_HRV", "HRV RMSSD", "ms"),
    ("SDRR_HRV", "HRV SDRR", "ms"),
]:
    for path, suffix, description in [
        ("avgValue", "avg", "Mittelwert"),
        ("minValue", "min", "Minimum"),
        ("maxValue", "max", "Maximum"),
    ]:
        field(
            "snapshot",
            prefix + "." + path,
            "snapshot_" + prefix.lower() + "_" + suffix,
            "Health Snapshot " + label + " " + description,
            unit,
            latest=True,
        )
group(
    "daily",
    [
        ("wellnessKilocalories", "wellness_calories", "Wellnesskalorien", "kcal"),
        (
            "wellnessTotalKilocalories",
            "wellness_calories_total",
            "Wellnesskalorien gesamt",
            "kcal",
        ),
        (
            "wellnessActiveKilocalories",
            "wellness_calories_active",
            "Aktive Wellnesskalorien",
            "kcal",
        ),
        (
            "restingCaloriesFromActivity",
            "activity_resting_calories",
            "Ruhekalorien bei Aktivitäten",
            "kcal",
        ),
        ("wellnessDistanceMeters", "wellness_distance", "Wellnessdistanz", "km", 1000),
        (
            "currentDayRestingHeartRate",
            "current_day_resting_hr",
            "Tagesruhepuls",
            "bpm",
        ),
    ],
)
for path, k, label in [
    ("hrvAdjustment", "hrv", "HRV"),
    ("trainingFeedback", "training", "Training"),
    ("napAdjustment", "nap", "Nickerchen"),
    ("sleepHistoryAdjustment", "history", "Schlafhistorie"),
]:
    field(
        "sleep",
        "sleepNeedDTO." + path,
        "sleep_need_adjustment_" + k,
        "Schlafbedarfsanpassung " + label,
        text=True,
    )
field(
    "sleep",
    "sleepAlignmentDto.status",
    "sleep_alignment",
    "Schlafrhythmus Status",
    text=True,
)
for path, k, label in [
    ("profileType", "profile", "Profil"),
    ("profileTypeFeedback", "profile_feedback", "Profilbewertung"),
]:
    field("cycling", path, "cycling_" + k, "Radfahrvermögen " + label, text=True)
for fam in ["hill", "endurance"]:
    field(
        fam,
        "classification" if fam == "endurance" else "hillScoreClassificationId",
        fam + "_classification",
        ("Ausdauerwert" if fam == "endurance" else "Berglaufwert") + " Einstufung",
        text=True,
    )
field(
    "hydration_log",
    "estimatedSweatLossInML",
    "estimated_event_sweat_loss",
    "Geschätzter Schweißverlust beim letzten Eintrag",
    "mL",
    latest=True,
)
for fam, unit, count in [("hr_zones", "bpm", 5), ("power_zones", "W", 7)]:
    sports = ["running", "cycling", "default"]
    if fam == "power_zones":
        sports.append("cross_country_skiing")
    for sport in sports:
        label = (
            "Skilanglauf"
            if sport == "cross_country_skiing"
            else SPORTS.get(sport, "Standard")
        )
        for zone in range(1, count + 1):
            field(
                fam + "_" + sport,
                f"zone{zone}Floor",
                f"{fam}_{sport}_{zone}",
                f"{label} "
                + ("Pulszone" if fam == "hr_zones" else "Leistungszone")
                + f" {zone} Untergrenze",
                unit,
                latest=True,
            )
for k, key, label, unit in [
    ("lactateThresholdHeartRate", "threshold_hr", "Laktatschwellenpuls", "bpm"),
    ("functionalThresholdPower", "ftp", "Funktionelle Schwellenleistung", "W"),
    (
        "lactateThresholdSpeed",
        "threshold_speed",
        "Laktatschwellengeschwindigkeit",
        "m/s",
    ),
]:
    field("biometrics", k, key, label, unit, latest=True)

for path, key, label in [
    ("hrvFactorFeedback", "hrv", "HRV"),
    ("sleepScoreFactorFeedback", "sleep", "Schlafscore"),
    ("sleepHistoryFactorFeedback", "nights", "Schlafhistorie"),
    ("acwrFactorFeedback", "load", "Belastung"),
    ("recoveryTimeFactorFeedback", "recovery", "Erholung"),
    ("stressHistoryFactorFeedback", "stress", "Stressverlauf"),
    ("feedbackShort", "overall", "Gesamtbewertung"),
]:
    field(
        "readiness",
        path,
        "readiness_feedback_" + key,
        "Trainingsbereitschaft Bewertung " + label,
        text=True,
    )
for fam, path, key, label in [
    (
        "cycling",
        "aerobicCapacityFeedback",
        "cycling_capacity_status",
        "Radfahren aerobe Kapazität Bewertung",
    ),
    (
        "cycling",
        "aerobicEnduranceFeedback",
        "cycling_endurance_status",
        "Radfahren aerobe Ausdauer Bewertung",
    ),
    (
        "cycling",
        "anaerobicCapacityFeedback",
        "cycling_anaerobic_status",
        "Radfahren anaerobe Kapazität Bewertung",
    ),
    (
        "tolerance",
        "runningToleranceFeedBackPhrase",
        "run_tolerance_status",
        "Lauftoleranz Bewertung",
    ),
    (
        "training",
        "trainingStatus2FeedbackPhrase",
        "training_feedback",
        "Trainingszustand Bewertung",
    ),
    ("load", "acwrStatusFeedback", "load_feedback", "Belastungsverhältnis Bewertung"),
    ("acclimation", "altitudeTrend", "altitude_trend", "Höhenakklimatisierung Trend"),
    ("acclimation", "heatTrend", "heat_trend", "Hitzeakklimatisierung Trend"),
    ("sleep", "sleepNeedDTO.feedback", "sleep_need_status", "Schlafbedarf Bewertung"),
    ("sleep", "sleepScores.insight", "sleep_insight", "Schlafscore Einordnung"),
    ("sleep", "sleepScores.feedback", "sleep_feedback", "Schlafscore Bewertung"),
    ("endurance", "feedbackPhrase", "endurance_feedback", "Ausdauerwert Bewertung"),
]:
    field(fam, path, key, label, text=True)
group(
    "health",
    [
        (
            "outliersCount",
            "health_outlier_count",
            "Werte außerhalb der persönlichen Basislinie",
            None,
        )
    ],
)
group(
    "fitness_age",
    [
        (
            "biometricVo2Max",
            "fitness_age_vo2",
            "VO₂max zur Fitnessalter-Berechnung",
            "mL/kg/min",
        ),
        ("rhr", "fitness_age_rhr", "Ruhepuls zur Fitnessalter-Berechnung", "bpm"),
        (
            "totalVigorousDays",
            "fitness_age_vigorous_days",
            "Intensive Tage zur Fitnessalter-Berechnung",
            "Tage",
        ),
        (
            "totalVigorousIMs",
            "fitness_age_vigorous_minutes",
            "Intensitätsminuten zur Fitnessalter-Berechnung",
            "min",
        ),
    ],
    latest=True,
)
group(
    "hydration_log",
    [("valueInML", "hydration_last_drink", "Letzte protokollierte Trinkmenge", "mL")],
    latest=True,
)
for fam, path, key, label, unit in [
    (
        "bio_history",
        "functionalThresholdPower",
        "ftp",
        "Funktionelle Schwellenleistung",
        "W",
    ),
    (
        "bio_history",
        "lactateThresholdHearRate",
        "threshold_hr",
        "Laktatschwellenpuls",
        "bpm",
    ),
    (
        "bio_history",
        "lactateThresholdSpeed",
        "threshold_speed",
        "Laktatschwellengeschwindigkeit",
        "m/s",
    ),
    ("bio_history", "vo2MaxRunning", "vo2max_running", "VO₂max Laufen", "mL/kg/min"),
    ("bio_history", "height", "profile_height", "Protokollierte Körpergröße", "cm"),
    (
        "bio_history",
        "weight.weight",
        "profile_weight",
        "Protokolliertes Körpergewicht",
        "kg",
    ),
]:
    field(
        fam,
        path,
        key,
        label,
        unit,
        latest=True,
        divisor=1000 if key == "profile_weight" else 1,
    )
for fam in ["running", "swimming"]:
    group(
        "session_" + fam,
        [
            (
                "metabolic_calories",
                "last_" + fam + "_metabolic_energy",
                "Letztes Training " + SPORTS[fam] + " · Stoffwechselenergie",
                "kcal",
            ),
            (
                "active_time",
                "last_" + fam + "_active_time",
                "Letztes Training " + SPORTS[fam] + " · Aktive Zeit",
                "s",
            ),
            (
                "avg_grade_adjusted_speed",
                "last_" + fam + "_grade_speed",
                "Letztes Training "
                + SPORTS[fam]
                + " · Steigungsbereinigte Geschwindigkeit",
                "m/s",
            ),
        ],
        latest=True,
    )
