"""Native household sensors with stable entity IDs."""

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo

from . import STALE_HELP, SYNC_LABELS, selected
from .insights import gain
from .metrics import DOMAIN, LEGACY, METRICS, OCCASIONAL

TIMES = {
    "collector_heartbeat": "Datensammler",
    "last_upload": "Letzter Geräteupload",
    "last_device_sync": "Garmin-Kontosynchronisierung",
    "last_summary_sync": "Synchronisierung des Tagesberichts",
    "last_sync": "Letzte Synchronisierung",
    "last_connection": "Garmin-Verbindung",
    "last_watch": "Letzte Aufzeichnung",
    "last_daily": "Tagesdaten",
    "last_detail": "Wellness-FIT",
}
STATUS = {
    "health": "Archivzustand",
    "sync_status": "Datenabruf",
    "volume_rate_mb": "Verbrauch auf dem Datenträger",
    "reserve_days": "Tage bis zur Speicherreserve",
    "headroom_gb": "Über der Speicherreserve",
    "import_status": "Importstatus",
    "pending_daily": "Offene Tagesabfragen",
    "pending_details": "Offene Detailabfragen",
    "pending_verification": "Historische Prüfungen",
    "retrying_sources": "Quellen in Wiederholung",
    "failed_sources": "Fehlerhafte Quellen",
    "pending_days": "Offene Tage",
    "queued_workouts": "Offene Aktivitäten",
    "database_mb": "Datenbank",
    "growth_mb": "Wachstum pro Tag",
    "free_gb": "Speicher frei",
    "reserve_gb": "Speicherreserve",
    "storage_state": "Speicherstatus",
    "history_status": "HA-Statistiken",
    "integrity_status": "Integrität der Originale",
    **TIMES,
}
EXTRA = {
    "insights": "Vergleiche",
    "trends": "Persönliche Trends",
    "week": "Wochenrückblick",
    "corrections": "Korrekturen",
    "gaps": "Tage mit Lücken",
    "confirmed_sleep": "Letzte bestätigte Nacht",
    "goal_progress": "Schrittziel erreicht",
    "battery_gain": "Nächtliche Veränderung",
}
UNITS = {
    "database_mb": "MiB",
    "growth_mb": "MiB/d",
    "volume_rate_mb": "MiB/d",
    "reserve_days": "d",
    "free_gb": "GiB",
    "headroom_gb": "GiB",
    "reserve_gb": "GiB",
    "goal_progress": "%",
    "confirmed_sleep": "h",
}


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    added = set()

    @callback
    def discover():
        data = coordinator.data
        allowed = selected(entry.options)
        keys = set(STATUS) if entry.options.get("profile") != "archive" else {"health"}
        keys.update(
            allowed
            & (LEGACY | data.get("observed", {}).keys() | data["metrics"].keys())
        )
        if allowed:
            keys.update({"insights", "trends", "gaps"})
            if entry.options.get("profile", "personal") == "personal":
                keys.update({"week", "corrections"})
        if "sleep_hours" in allowed:
            keys.add("confirmed_sleep")
        if {"step_goal", "steps_today"} <= allowed:
            keys.add("goal_progress")
        if {"body_battery_sleep_start", "body_battery_sleep_end"} <= allowed:
            keys.add("battery_gain")
        new = sorted(keys - added)
        if new:
            added.update(new)
            async_add_entities(ArchiveSensor(coordinator, key) for key in new)

    discover()
    entry.async_on_unload(coordinator.async_add_listener(discover))


class ArchiveSensor(SensorEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_device_info = DeviceInfo(
        identifiers={(DOMAIN, "archive")}, name="Garmin Archiv"
    )

    def __init__(self, coordinator, key):
        super().__init__()
        self.coordinator = coordinator
        self.key = key
        self.entity_id = f"sensor.garmin_{key}"
        self._attr_unique_id = f"garmin_archive_{key}"
        if key in METRICS:
            self._attr_name, self._attr_native_unit_of_measurement, _ = METRICS[key]
        else:
            self._attr_name = (STATUS | EXTRA)[key]
            self._attr_native_unit_of_measurement = UNITS.get(key)
            if key in TIMES:
                self._attr_device_class = SensorDeviceClass.TIMESTAMP

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_listener(self._updated))
        self._read()

    @callback
    def _updated(self):
        self._read()
        self.async_write_ha_state()

    def _read(self):
        self._attr_available = self.coordinator.last_update_success
        data = self.coordinator.data
        if self.key in METRICS:
            self._attr_native_value = data["metrics"].get(self.key)
            if self.key in OCCASIONAL:
                self._attr_native_value = data.get("latest", {}).get(
                    self.key, self._attr_native_value
                )
                measured = data.get("observed", {}).get(self.key)
                self._attr_extra_state_attributes = (
                    {"measurement_date": measured} if measured else {}
                )
            elif self.key in {
                "steps_today",
                "step_goal",
                "floors",
                "floors_goal",
                "ascent_m",
            }:
                # The history task can publish the same daily snapshot after midnight.
                self._attr_extra_state_attributes = {"measurement_date": data["day"]}
            return
        publication = self.coordinator.publication()
        value = data["status"].get(self.key)
        if self.key in ("reserve_days", "volume_rate_mb"):
            value = (
                data["status"]
                .get("forecast", {})
                .get("days" if self.key == "reserve_days" else "rate_mb")
            )
        elif self.key == "storage_state":
            self._attr_extra_state_attributes = data["status"].get("forecast", {})
        elif self.key in TIMES and value:
            value = datetime.fromisoformat(value)
        elif self.key == "sync_status":
            value = SYNC_LABELS.get(data["status"].get("sync_reason"))
            self._attr_extra_state_attributes = {
                "signals": data["status"].get("signals", {}),
                "clocks": data["status"].get("clocks", {}),
                "advice": STALE_HELP.get(data["status"].get("sync_reason")),
                "past_failures": data["status"].get("past_failures", 0),
            }
        elif self.key == "history_status":
            value = publication["history_status"]
            self._attr_extra_state_attributes = {
                "audit_day": publication.get("audit_day"),
                "last_success": publication.get("last_success"),
                "last_import": publication.get("last_import"),
                "failures": publication.get("failures", 0),
            }
        elif self.key == "integrity_status":
            self._attr_extra_state_attributes = data["status"].get("integrity", {})
        elif self.key in ("insights", "trends", "week", "gaps", "corrections"):
            value = publication["history_status"]
            self._attr_extra_state_attributes = publication.get(self.key, {})
        elif self.key == "confirmed_sleep":
            night = data.get("night", {})
            value = night.get("hours")
            self._attr_extra_state_attributes = {
                "measurement_date": night.get("day"),
                "score": night.get("score"),
            }
        elif self.key == "goal_progress":
            m = data["metrics"]
            value = (
                round(100 * m["steps_today"] / m["step_goal"], 1)
                if m.get("step_goal", 0) > 0 and "steps_today" in m
                else None
            )
        elif self.key == "battery_gain":
            value = gain(data["metrics"])
        elif self.key == "health":
            self._attr_extra_state_attributes = {
                k: data["status"].get(k)
                for k in ("monitoring_clock_v1", "future_sample", "problems")
            }
        self._attr_native_value = value
