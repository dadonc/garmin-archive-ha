"""Native household sensors with stable entity IDs."""

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo

from .metrics import DOMAIN, LEGACY, METRICS, OCCASIONAL


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    added = set()

    @callback
    def discover():
        keys = (
            LEGACY
            | {"last_sync", "import_status"}
            | (METRICS.keys() & coordinator.data.get("observed", {}).keys())
        )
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
        elif key == "last_sync":
            self._attr_name = "Letzte Synchronisierung"
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        else:
            self._attr_name = "Importstatus"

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
            return
        value = data["status"].get(self.key)
        self._attr_native_value = (
            datetime.fromisoformat(value)
            if value and self.key == "last_sync"
            else value
        )
