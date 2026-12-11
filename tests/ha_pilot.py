"""Load the production config flow, entities and Recorder in a disposable HA instance."""

import asyncio
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from homeassistant import config_entries, loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import async_initialize_recorder
from homeassistant.setup import async_setup_component


async def run(root):
    sys.path.insert(0, str(root))
    shutil.copytree(Path(sys.argv[1]), root / "custom_components" / "garmin_archive")
    (root / "configuration.yaml").write_text("")
    hass = HomeAssistant(str(root))
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    try:
        assert await async_load_base_functionality(hass)
        await hass.config.async_set_time_zone("Europe/Berlin")
        assert await async_setup_component(hass, "network", {})
        async_initialize_recorder(hass)
        assert await async_setup_component(
            hass, "recorder", {"recorder": {"auto_purge": False}}
        )
        await hass.async_start()
        result = await hass.config_entries.flow.async_init(
            "garmin_archive",
            context={"source": "user"},
            data={"host": "archive", "token": Path(sys.argv[2]).read_text()},
        )
        assert result["type"] == "create_entry", result["type"]
        await hass.async_block_till_done()
        for key, val in (
            ("steps_today", "4103"),
            ("resting_heart_rate", "55"),
            ("sleep_hours", "7.0"),
            ("training_readiness", "75"),
            ("health_skin_temp", "-0.4"),
            ("vo2max_running", "45"),
            ("workout_km_running", "1.5"),
        ):
            state = hass.states.get("sensor.garmin_" + key)
            assert state and float(state.state) == float(val), (key, state)
        await get_instance(hass).async_block_till_done()

        def counts():
            with sqlite3.connect(root / "home-assistant_v2.db") as db:
                return db.execute("""SELECT count(*),max(sum) FROM statistics s JOIN statistics_meta m ON m.id=s.metadata_id
                    WHERE m.statistic_id='garmin_archive:steps_today'""").fetchone()

        assert await asyncio.to_thread(counts) == (6, 12303)
        assert await hass.config_entries.async_reload(result["result"].entry_id)
        assert await asyncio.to_thread(counts) == (6, 12303)
        from custom_components import garmin_archive

        original_read = garmin_archive.read

        async def late_sync(*args):
            payload = await original_read(*args)
            if args[-1] == "history":
                payload["days"][0]["metrics"]["steps_today"] += 100
            return payload

        entry = result["result"]
        with patch.object(garmin_archive, "read", late_sync):
            await entry.runtime_data.async_refresh()
            await get_instance(hass).async_block_till_done()
            assert await asyncio.to_thread(counts) == (6, 12403)
            await entry.runtime_data.async_refresh()
            assert await asyncio.to_thread(counts) == (6, 12403)
        print(
            "Verified native entities, exact historic step sum, and idempotent config-entry reload in Home Assistant."
        )
    finally:
        await hass.async_stop(force=True)


with tempfile.TemporaryDirectory() as folder:
    asyncio.run(run(Path(folder)))
