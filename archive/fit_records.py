"""Decode the official FIT profile and retain Garmin's observation timestamps."""

import math
from datetime import datetime

from garmin_fit_sdk import Decoder, Profile, Stream
from observations import METADATA


class FitDecodeError(ValueError):
    pass


class FitRecord:
    def __init__(self, name, values):
        self.name = name
        self.values = values

    def get_values(self):
        return self.values

    def get_value(self, key):
        return self.values.get(key)


class FitFile:
    def __init__(self, file):
        self.content = file.read()
        self.records = []

        def consume(number, values):
            profile = Profile["messages"].get(number)
            name = profile["name"] if profile else f"unknown_{number}"
            self.records.append(FitRecord(name, values))

        _, errors = Decoder(Stream.from_byte_array(bytearray(self.content))).read(
            mesg_listener=consume
        )
        if errors:
            raise FitDecodeError(type(errors[0]).__name__)

    def get_messages(self, kind=None):
        return (r for r in self.records if kind is None or r.name == kind)


SAMPLES = {
    "monitoring": {
        "heart_rate": "heart_rate",
        "steps": "monitoring_steps",
        "active_calories": "active_calories",
        "ascent": "ascent",
        "descent": "descent",
        "distance": "distance",
        "active_time": "active_time",
        "intensity": "intensity",
    },
    "stress_level": {
        "stress_level_value": "stress",
        "body_battery_level": "body_battery",
    },
    "respiration_rate": {"respiration_rate": "respiration"},
    "spo2_data": {"reading_spo2": "spo2"},
    "hrv_value": {"value": "hrv"},
    "sleep_level": {"sleep_level": "sleep_stage"},
    "skin_temp_overnight": {
        "average_deviation": "skin_temp_delta",
        "average_7_day_deviation": "skin_temp_delta_week",
        "nightly_value": "skin_temp_night",
    },
}
SUMMARY = {"hrv_status_summary": "hrv_summary", "skin_temp_overnight": "skin"}
STAGE = {"deep": 0, "light": 1, "rem": 2, "awake": 3}
DETAIL_KINDS = {"record", "lap", "length", "split", "split_summary", "session"}
IDENTITY_FIELDS = {
    "sport_profile_name",
    "message_index",
    "first_lap_index",
    "event",
    "event_type",
    "trigger",
    "device_index",
}


def audit_fit(audit, fit):
    for record in fit.get_messages():
        name = record.name
        for key in record.values:
            path = str(key)
            identity = (f"fit.{name}", path)
            if identity in audit:
                continue
            if name.startswith("unknown_") or path.isdigit():
                disposition = "Undekodiert"
            elif name in DETAIL_KINDS or key in SAMPLES.get(name, {}):
                disposition = "Privates Detail"
            elif (
                name
                in (
                    "file_id",
                    "file_creator",
                    "device_info",
                    "software",
                    "device_settings",
                    "user_profile",
                    "zones_target",
                )
                or key in IDENTITY_FIELDS
                or METADATA.search(path)
            ):
                disposition = "Metadaten"
            else:
                disposition = "Privates FIT-Original"
            audit[identity] = (disposition, None)


def detail_fields(record):
    keys = {
        "position_lat": "latitude",
        "position_long": "longitude",
        "enhanced_speed": "speed",
        "enhanced_altitude": "altitude",
        "heart_rate": "hr",
        "avg_heart_rate": "hr",
        "total_timer_time": "seconds",
        "total_distance": "distance",
    }
    fields = {}
    for key, value in record.items():
        if (
            not isinstance(key, str)
            or key in IDENTITY_FIELDS
            or isinstance(value, (bool, datetime))
        ):
            continue
        if key in ("swim_stroke", "length_type", "sport", "sub_sport") and isinstance(
            value, str
        ):
            fields[key] = value
        if isinstance(value, (int, float)) and math.isfinite(value):
            if key in ("position_lat", "position_long"):
                value = value * 180 / 2**31
            dest = keys.get(key, key)
            if key.startswith("enhanced_") or dest not in fields:
                fields[dest] = value
    return fields
