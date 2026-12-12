"""Manual full comparison and republishing for selected measurements."""

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo

from . import selected
from .metrics import DOMAIN


async def async_setup_entry(hass, entry, async_add_entities):
    if selected(entry.options):
        async_add_entities([RebuildStatistics(entry.runtime_data)])


class RebuildStatistics(ButtonEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_info = DeviceInfo(
        identifiers={(DOMAIN, "archive")}, name="Garmin Archiv"
    )
    _attr_icon = "mdi:database-sync"
    _attr_name = "Statistiken neu aufbauen"
    _attr_unique_id = "garmin_archive_rebuild_statistics"

    def __init__(self, coordinator):
        self.coordinator = coordinator
        self.entity_id = "button.garmin_rebuild_statistics"

    async def async_press(self):
        await self.coordinator.rebuild()
        status = self.coordinator.publication()["history_status"]
        if status != "Aktuell":
            raise HomeAssistantError(f"Garmin Archiv · {status}")
