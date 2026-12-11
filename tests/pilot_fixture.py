"""Generate an artificial Garmin account export, including a real FIT workout, for smoke tests."""

import io
import json
import struct
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def compute_crc(payload):
    crc = 0
    for byte in payload:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc


def message(local, global_number, fields, rows):
    definitions = bytes([0x40 | local, 0, 0]) + struct.pack(
        "<HB", global_number, len(fields)
    )
    definitions += b"".join(
        bytes((key, struct.calcsize("<" + fmt), base)) for key, fmt, base in fields
    )
    layout = "<" + "".join(fmt for _, fmt, _ in fields)
    return definitions + b"".join(
        bytes([local]) + struct.pack(layout, *row) for row in rows
    )


def fixture_fit(at):
    epoch = int((at - datetime(1989, 12, 31, tzinfo=timezone.utc)).total_seconds())
    data = message(
        0,
        18,
        [(2, "I", 0x86), (5, "B", 0), (8, "I", 0x86), (9, "I", 0x86)],
        [(epoch, 1, 600000, 150000)],
    )
    data += message(
        1,
        20,
        [(253, "I", 0x86), (0, "i", 0x85), (1, "i", 0x85), (3, "B", 2), (6, "H", 0x84)],
        [(epoch + i, 100000000 + i, 200000000 + i, 110 + i, 2500) for i in range(3)],
    )
    data += message(
        2,
        19,
        [(2, "I", 0x86), (8, "I", 0x86), (9, "I", 0x86)],
        [(epoch, 600000, 150000)],
    )
    header = struct.pack("<BBHI4s", 12, 0x10, 2100, len(data), b".FIT")
    return header + data + struct.pack("<H", compute_crc(header + data))


def generate(path):
    today = (
        datetime.now(ZoneInfo("Europe/Berlin"))
        .replace(hour=8, minute=0, second=0, microsecond=0)
        .astimezone(timezone.utc)
    )
    dates = [today - timedelta(days=n) for n in (400, 2, 1, 0)]
    with zipfile.ZipFile(path, "w") as archive:

        def add(key, data):
            archive.writestr(key, json.dumps(data))

        # Larger than Supervisor's buffered-request limit.
        archive.writestr(
            "transfer-padding.bin", bytes(6 * 1024**2), compress_type=zipfile.ZIP_STORED
        )
        add(
            "DI-Connect-Fitness/personalRecord.json",
            [
                {
                    "personalRecords": [
                        {
                            "prStartTimeGMT": dates[-1].strftime(
                                "%a %b %d %H:%M:%S GMT %Y"
                            ),
                            "personalRecordType": "Best 1km Run",
                            "value": 300,
                            "confirmed": True,
                            "current": True,
                        }
                    ]
                }
            ],
        )
        add(
            "DI-Connect-Aggregator/UDSFile.json",
            [
                {
                    "calendarDate": str(t.date()),
                    "totalSteps": 4100 + i,
                    "dailyStepGoal": 6000,
                    "totalDistanceMeters": 3500,
                    "activeSeconds": 1800,
                    "activeKilocalories": 90,
                    "bodyBattery": {
                        "bodyBatteryStatList": [
                            {"bodyBatteryStatType": "LOWEST", "statsValue": 31}
                        ]
                    },
                    "averageStressLevel": 30,
                    "restingHeartRate": 55,
                    "bodyBatteryHighestValue": 82,
                    "bodyBatteryLowestValue": 31,
                }
                for i, t in enumerate(dates)
            ],
        )
        add(
            "DI-Connect-Wellness/sleepData.json",
            [
                {
                    "calendarDate": str(t.date()),
                    "sleepTimeSeconds": 25200,
                    "overallSleepScore": 80,
                    "avgOvernightHrv": 45,
                }
                for t in dates
            ],
        )
        add(
            "DI-Connect-Fitness/summarizedActivities.json",
            [
                {
                    "summarizedActivitiesExport": [
                        {
                            "activityId": 123,
                            "activityType": "running",
                            "startTimeGmt": int(today.timestamp() * 1000),
                            "startTimeLocal": int(today.timestamp() * 1000),
                            "distance": 150000,
                            "duration": 600000,
                        }
                    ]
                }
            ],
        )
        add(
            "DI-Connect-Metrics/MetricsMaxMetData.json",
            [
                {
                    "calendarDate": int(dates[0].timestamp() * 1000),
                    "sport": "RUNNING",
                    "vo2MaxValue": 45,
                }
            ],
        )
        add(
            "DI-Connect-Metrics/TrainingReadinessDTO.json",
            [
                {
                    "calendarDate": str(t.date()),
                    "timestamp": (t + timedelta(hours=h)).isoformat(),
                    "score": v,
                }
                for h, v in [(2, 75), (0, 65)]
                for t in dates
            ],
        )
        add(
            "DI-Connect-Wellness/healthStatusData.json",
            [
                {
                    "calendarDate": str(t.date()),
                    "metrics": [{"type": "SKIN_TEMP_C", "value": -0.4}],
                }
                for t in dates
            ],
        )
        add(
            "DI-Connect-Health-ECG/Health_Uploaded_ECG_Details.json",
            [
                {
                    "summary": {
                        "detailId": "synthetic",
                        "startTime": int(dates[1].timestamp() * 1000),
                        "startTimeLocal": dates[1].isoformat(),
                        "rhythmClassification": "SYNTHETIC_ONLY",
                    },
                    "reading": {
                        "sampleRate": 2,
                        "durationInSeconds": 2,
                        "samples": [0, 1, -1, 0],
                    },
                }
            ],
        )
        nested = io.BytesIO()
        with zipfile.ZipFile(nested, "w") as z:
            z.writestr("run.fit", fixture_fit(today))
        archive.writestr("DI-Connect-Uploaded-Files/files.zip", nested.getvalue())


if __name__ == "__main__":
    generate(sys.argv[1])
