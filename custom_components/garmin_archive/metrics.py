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
