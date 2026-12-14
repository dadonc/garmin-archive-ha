"""Load the production config flow, entities and Recorder in a disposable HA instance."""

import asyncio
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import yaml
from homeassistant import config_entries, loader
from homeassistant.bootstrap import async_load_base_functionality
from homeassistant.components.recorder import get_instance
from homeassistant.core import HomeAssistant
from homeassistant.helpers.recorder import async_initialize_recorder
from homeassistant.helpers.template import Template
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
        entry = result["result"]

        async def settled():
            await entry.runtime_data.history_task
            assert entry.runtime_data.publication()["history_status"] == "Aktuell"
            await get_instance(hass).async_block_till_done()

        await settled()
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
        await settled()
        assert await asyncio.to_thread(counts) == (6, 12303)
        from datetime import UTC, datetime
        from types import SimpleNamespace

        from custom_components import garmin_archive
        from custom_components.garmin_archive.insights import average, correlations

        def state(t, value):
            return SimpleNamespace(
                last_updated=datetime.fromtimestamp(t, UTC), state=value
            )

        assert average(
            [state(0, "off"), state(60, "on"), state(180, "off")], 0, 240, True
        ) == [2, 1, 100]
        assert average([state(0, "19"), state(60, "21")], 0, 240, False) == [
            20.5,
            0,
            100,
        ]
        assert average([state(0, "unknown"), state(60, "21")], 0, 240, False) is None
        matched = {
            i: {
                "rooms": {"sensor.room": "temperature"},
                "values": {"sensor.room": [i, 0, 100]},
            }
            for i in range(10)
        }
        records = {i: {"sleep_hours": i, "sleep_score": 50} for i in range(10)}
        sample = correlations(matched, ["sensor.room"], records)
        assert sample[0]["sleep_hours"] == [1.0, 10] and sample[0]["sleep_score"] == [
            None,
            10,
        ]
        for view in yaml.safe_load(Path("/dashboards/garmin.yaml").read_text())[
            "views"
        ]:
            for card in view["cards"]:
                if card["type"] == "markdown":
                    if card.get("title") == "Tagesziel":
                        # The sensor rounds to one decimal before the card rounds to percent.
                        for steps, percent in (
                            (9999, "100.0"),
                            (9990, "99.9"),
                            (10000, "100.0"),
                        ):
                            values = {
                                "sensor.garmin_steps_today": str(steps),
                                "sensor.garmin_step_goal": "10000",
                                "sensor.garmin_goal_progress": percent,
                            }
                            preview = Template(card["content"], hass).async_render(
                                {"states": values.get}, parse_result=False, strict=True
                            )
                            if steps < 10000:
                                assert "Fast 100 %" in preview and "▱" in preview
                                assert (
                                    "Noch 1 Schritt"
                                    if steps == 9999
                                    else "Noch 10 Schritte"
                                ) in preview
                            else:
                                assert "Fast" not in preview and "▰" * 20 in preview
                                assert "Ziel erreicht" in preview
                    if card.get("title") == "Korrekturen":
                        corrections_template = Template(card["content"], hass)
                    rendered = Template(card["content"], hass).async_render(
                        parse_result=False, strict=True
                    )
                    assert rendered.strip(), card.get("title", view["title"])
        from homeassistant.util import dt as dt_util

        for label, hours in (("2026-03-29", 23), ("2026-10-25", 25)):
            start, end = garmin_archive.bounds(label, dt_util.get_default_time_zone())
            assert (end - start).total_seconds() == 3600 * hours
        import json
        from datetime import date, timedelta

        from custom_components.garmin_archive import insights

        synthetic = {
            str(date(2021, 1, 1) + timedelta(days=i)): {"steps_today": 1}
            for i in range(577)
        }
        try:
            garmin_archive.protect(
                synthetic, dict(list(synthetic.items())[-30:]), {"steps_today"}
            )
        except garmin_archive.UnsafeWithdrawal:
            pass
        else:
            raise AssertionError("partial restore accepted")
        personal = [dict.fromkeys(insights.COVERAGE, 1)] * 56
        cells, gaps = insights.coverage(
            {}, {"metrics": personal[0]}, personal, garmin_archive.HOUSEHOLD
        )
        assert cells == ["🟩"] * 56 and gaps == [0, 0, "Ausgeblendet", "Ausgeblendet"]
        assert insights.coverage(
            {}, {"metrics": {"steps_today": 1}}, [{}] * 56, garmin_archive.HOUSEHOLD
        )[1][:2] == [28, "Noch nie erfasst"]
        with patch.object(insights, "get_significant_states", return_value={}):
            old = {
                "night": {
                    "window": [1, 99],
                    "values": {"sensor.room": [19, 0, 100]},
                    "rooms": {"sensor.room": "temperature"},
                    "complete": True,
                }
            }
            for selected in (
                {"sensor.room": "temperature", "sensor.other": "humidity"},
                {"sensor.other": "humidity"},
                {},
                {"sensor.room": "temperature"},
            ):
                old, keys = insights.matched(hass, {"night": (1, 99)}, selected, old)
                assert old["night"]["values"]["sensor.room"] == [
                    19,
                    0,
                    100,
                ] and keys == sorted(selected)
            old, keys = insights.matched(hass, {"night": (2, 99)}, selected, old)
            assert old["night"]["values"]["sensor.room"] is None
        from custom_components.garmin_archive.trends import trends

        today = date(2026, 1, 7)
        past = [{} for _ in range(91)]
        history = {}
        for i in range(14):
            past[i] = {
                "workouts_all": i % 2,
                "steps_today": 8000,
                "step_goal": 8000 if i % 2 else 9000,
                "distance_today": 2.5,
                "sleep_hours": 8 - i % 2,
                "resting_heart_rate": 60,
                "workout_km_running": 1,
            }
            history[str(today - timedelta(days=i + 1))] = past[i]
        # Twelve complete pairs. Both unknown preceding days are excluded.
        del past[13]["workouts_all"]
        del past[13]["steps_today"]
        past[12]["step_goal"] = 0
        del past[10]["step_goal"]
        past[3]["workout_km_running"] = 3
        room = {
            "n": {
                "rooms": {"sensor.t": "temperature_f"},
                "values": {"sensor.t": [68, 0, 100]},
            }
        }
        from custom_components.garmin_archive.weekly import missing_dates, report

        labels = [str(today - timedelta(days=i + 1)) for i in range(56)]
        measured = [
            {
                "steps_today": 0 if i == 0 else 5000,
                "step_goal": 4500,
                "sleep_hours": 8 if i < 7 else 7,
            }
            for i in range(56)
        ]
        del measured[1]["sleep_hours"]
        del measured[2]["steps_today"]
        checks = {
            "coverage_checks": {
                labels[1]: ["2026-01-02T02:00:00+00:00", False],
                labels[2]: [None, True],
            }
        }
        gaps = missing_dates(
            labels,
            measured,
            [1, 1, "Ausgeblendet", "Noch nie erfasst"],
            insights.COVERAGE,
            checks,
        )
        assert [x["reason"] for x in gaps["rows"]] == ["absent", "retry"]
        assert gaps["tracked"] == ["steps_today", "sleep_hours"]
        rooms = {
            label: {"rooms": {"t": "temperature_f"}, "values": {"t": [68, 0, 100]}}
            for label in labels[:5]
        }
        week = report(labels, measured, rooms, ["t"], gaps)
        assert week["goals"] == [[5, 6], [28, 28]] and week["complete"] == 5
        assert (
            week["metrics"]["sleep_hours"]["flag"]
            and week["metrics"]["sleep_hours"]["delta"] == 1
        )
        assert week["bedroom"]["temperature"] == {"mean": 20, "n": 5}
        for i in (0, 2):
            del measured[i]["sleep_hours"]
        del rooms[labels[0]]
        sparse = report(labels, measured, rooms, ["t"], gaps)
        assert (
            sparse["metrics"]["sleep_hours"]["delta"] is None
            and sparse["bedroom"]["temperature"]["mean"] is None
        )
        assert hass.states.get("sensor.garmin_week").state == "Aktuell"
        print(
            "Verified weekly windows, hidden and unknown metrics, true zeroes, coverage, bedroom thresholds and source gaps."
        )
        computed = trends(
            today,
            history,
            {"sleep_hours": 9, "workout_km_walking": 5, "steps_today": 6000},
            past,
            room,
            ["sensor.t"],
            {"n": {"sleep_hours": 7}},
        )
        assert computed["baseline"]["sleep_hours"]["delta"] == 1.5
        assert computed["after_training"]["sleep_hours"] == [[8, 6], [7, 6]]
        assert computed["after_goal"]["sleep_hours"] == [[8, 6], [7, 4]]
        daily = computed["daily_milestones"]
        assert daily["steps_today"] == {
            "steps": 110000,
            "days": 14,
            "reached": 100000,
            "day": "2026-01-06",
            "target": 250000,
            "remaining": 140000,
        }
        assert (
            daily["distance_today"]["km"] == 35
            and daily["distance_today"]["remaining"] == 15
        )
        from custom_components.garmin_archive.trends import progress

        assert (
            progress(
                {"a": {"steps_today": 999999}, "b": {"steps_today": 1}},
                "steps_today",
                steps=True,
            )["target"]
            == 2000000
        )
        assert (
            progress({"a": {"distance_today": 2000}}, "distance_today")["target"]
            == 2500
        )
        assert progress({"a": {"distance_today": 0}}, "distance_today")["day"] is None
        assert progress({"a": {}}, "distance_today") is None
        assert (
            progress(
                {"a": {"distance_today": 2.7}, "b": {"distance_today": 2.3}},
                "distance_today",
            )["day"]
            == "b"
        )
        assert (
            progress(
                {"a": {"distance_today": 2.6}, "b": {"distance_today": 2.3}},
                "distance_today",
            )["day"]
            is None
        )
        assert [n for _, n in computed["weekdays"]["sleep_hours"]] == [10, 4]
        assert computed["records"]["workout_km_running"][0] == [3, "2026-01-03"]
        assert computed["milestones"]["running"]["remaining"] == 9
        assert computed["milestones"]["walking"]["day"] == str(today)
        assert computed["temperature"][0]["bands"][0]["low"] == 20
        assert not computed["temperature"][0]["bands"][0]["scores"]
        status = {
            "sync_reason": "watch",
            "last_connection": datetime.now(UTC).isoformat(),
            "last_watch": (datetime.now(UTC) - timedelta(hours=13)).isoformat(),
        }
        with (
            patch.object(
                garmin_archive.persistent_notification, "async_create"
            ) as create,
            patch.object(
                garmin_archive.persistent_notification, "async_dismiss"
            ) as dismiss,
        ):
            alerts = garmin_archive.ArchiveAlerts()
            alerts.check(hass, status, 0, True)
            alerts.check(hass, {}, 12, True)
            alerts.check(hass, status, 12, False)
            assert not create.called
            alerts.check(hass, status, 12, True)
            alerts.check(hass, status, 12, True)
            assert create.call_count == 1 and "Uhr prüfen" in create.call_args.args[2]
            assert "Seit mindestens 12h" in create.call_args.args[1]
            for reason in ("measurements", "summary", "unknown_upload"):
                alerts.check(hass, {**status, "sync_reason": reason}, 12, True)
                assert garmin_archive.STALE_HELP[reason] in create.call_args.args[1]
                assert create.call_args.args[2].endswith(
                    garmin_archive.SYNC_LABELS[reason]
                )
            for i, reason in enumerate(
                ("cloud", "collector", "login", "daily", "app"), start=4
            ):
                payload = {**status, "sync_reason": reason} if reason != "app" else None
                alerts.check(hass, payload, 12, True)
                assert create.call_count == i
                alerts.check(hass, payload, 12, True)
                assert (
                    create.call_count == i + 1
                    and garmin_archive.SYNC_LABELS[reason] in create.call_args.args[2]
                )
            status["last_watch"] = datetime.now(UTC).isoformat()
            alerts.check(hass, status, 12, True)
            assert not alerts.active["watch"] and dismiss.called
            status.update(
                storage_state="Vor Update Platz prüfen",
                integrity_status="Originale fehlen",
                integrity={"missing": 1},
            )
            alerts.check(hass, status, 12, True)
            assert alerts.active["integrity"] and not alerts.active.get("storage")
            alerts.check(hass, status, 12, True)
            assert alerts.active["storage"]
            alerts.check(
                hass, {"integrity_status": "OK", "storage_state": "OK"}, 12, True
            )
            assert not any(alerts.active.values())
        print(
            "Verified watch alert lifecycle, baselines, next-night pairing, records, milestones and temperature bands."
        )
        original_read = garmin_archive.read

        await settled()
        full = await original_read(hass, entry.data, "history?cursor=")
        rows = full["days"]

        async def erase():
            recorder = get_instance(hass)
            recorder.async_clear_statistics(["garmin_archive:steps_today"])
            await recorder.async_block_till_done()
            assert await asyncio.to_thread(counts) == (0, None)

        assert (
            len(json.dumps(entry.runtime_data.publication()["trends"]).encode()) < 16000
        )
        await erase()
        assert await hass.config_entries.async_reload(entry.entry_id)
        await settled()
        assert await asyncio.to_thread(counts) == (6, 12303)
        await erase()
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": "button.garmin_rebuild_statistics"},
            blocking=True,
        )
        assert await asyncio.to_thread(counts) == (6, 12303)
        assert (
            len(json.dumps(entry.runtime_data.publication()["insights"]).encode())
            < 16000
        )
        await erase()

        async def next_day(*args):
            payload = await original_read(*args)
            if args[-1] == "current":
                payload["day"] = str(
                    date.fromisoformat(payload["day"]) + timedelta(days=1)
                )
            else:
                assert args[-1] == "history?cursor="
            return payload

        with patch.object(garmin_archive, "read", next_day):
            await entry.runtime_data.async_refresh()
            await settled()
        assert await asyncio.to_thread(counts) == (6, 12303)
        print(
            "Verified guarded recovery, automatic repair, manual rebuild, room selection and private coverage."
        )

        async def late_sync(*args):
            if args[-1].startswith("history"):
                return full
            return await original_read(*args)

        def readings(key, field):
            with sqlite3.connect(root / "home-assistant_v2.db") as db:
                return [
                    r[0]
                    for r in db.execute(
                        f"""SELECT {field} FROM statistics s JOIN statistics_meta m ON m.id=s.metadata_id
                    WHERE m.statistic_id=? AND {field} IS NOT NULL ORDER BY s.start_ts""",
                        ("garmin_archive:" + key,),
                    )
                ]

        async def sync():
            await entry.runtime_data.async_refresh()
            await settled()

        with patch.object(garmin_archive, "read", late_sync):
            assert not entry.runtime_data.publication()["corrections"]["rows"]
            full["days"] = rows[-1:]
            await entry.runtime_data.async_refresh()
            await entry.runtime_data.history_task
            assert (
                entry.runtime_data.publication()["history_status"]
                == "Wiederherstellung prüfen"
            )
            assert await asyncio.to_thread(counts) == (6, 12303)
            full["days"] = rows
            rows[0]["metrics"]["steps_today"] += 100
            rows[1]["metrics"]["average_stress_asleep"] = 12
            await sync()
            assert await asyncio.to_thread(counts) == (6, 12403)
            changed = hass.states.get("sensor.garmin_corrections").attributes["rows"]
            assert any(
                r["day"] == rows[0]["day"]
                and r["before"] == 4100
                and r["after"] == 4200
                and r["stamp"]
                for r in changed
            )
            await sync()
            assert (
                hass.states.get("sensor.garmin_corrections").attributes["rows"]
                == changed
            )
            assert await asyncio.to_thread(counts) == (6, 12403)
            assert 12 in await asyncio.to_thread(
                readings, "average_stress_asleep", "mean"
            )
            del rows[1]["metrics"]["average_stress_asleep"]
            del rows[1]["metrics"]["steps_today"]
            await sync()
            result = corrections_template.async_render(parse_result=False, strict=True)
            assert "4101 → –" in result and "4100 → 4200" in result, result
            assert any(
                r["day"] == rows[1]["day"]
                and r["before"] == 4101
                and r["after"] is None
                for r in entry.runtime_data.publication()["corrections"]["rows"]
            )
            assert await asyncio.to_thread(readings, "steps_today", "sum") == [
                0,
                4200,
                4200,
                8302,
            ]
            assert 12 not in await asyncio.to_thread(
                readings, "average_stress_asleep", "mean"
            )
            rows[0]["metrics"] = None
            await sync()
            assert await asyncio.to_thread(readings, "steps_today", "sum") == [0, 4102]

        async def timeout(*args):
            if args[-1].startswith("history"):
                raise TimeoutError
            return await original_read(*args)

        with (
            patch.object(
                garmin_archive.persistent_notification, "async_create"
            ) as create,
            patch.object(
                garmin_archive.persistent_notification, "async_dismiss"
            ) as dismiss,
        ):
            last_ok = entry.runtime_data.publication()["last_success"]
            with patch.object(garmin_archive, "read", timeout):
                for n in range(1, 5):
                    await entry.runtime_data.async_refresh()
                    await entry.runtime_data.history_task
                    state = entry.runtime_data.publication()
                    assert (
                        state["history_status"] == "Wiederholung"
                        and state["failures"] == n
                    )
                    assert state["last_success"] == last_ok and state["last_import"]
                    assert create.call_count == int(n >= 3)
                    assert (
                        float(hass.states.get("sensor.garmin_steps_today").state)
                        == 4103
                    )
            assert create.call_args.args[3] == "garmin_archive_history"
            await sync()
            dismiss.assert_any_call(hass, "garmin_archive_history")
            assert (
                hass.states.get("sensor.garmin_history_status").attributes["failures"]
                == 0
            )
        assert not garmin_archive.selected({"profile": "archive"})
        assert not garmin_archive.selected({"profile": "minimal"})
        assert "overnight_hrv" not in garmin_archive.selected({"profile": "household"})
        assert "sleep_hours" not in garmin_archive.selected(
            {"exclude": ["sleep_hours"]}
        )
        flow = await hass.config_entries.options.async_init(entry.entry_id)
        assert flow["type"] == "form"
        options = flow["data_schema"].schema
        metrics = options["exclude"].config["options"]
        assert {m["value"]: m["label"] for m in metrics} == {
            key: spec[0] for key, spec in garmin_archive.METRICS.items()
        }
        assert len({m["label"].casefold() for m in metrics}) == len(metrics)
        assert options["watch_hours"].config["options"][0] == {
            "value": "0",
            "label": "Aus · alle Sync-Hinweise deaktiviert",
        }
        await hass.config_entries.options.async_configure(
            flow["flow_id"], user_input={"profile": "household", "environment": False}
        )
        await hass.async_block_till_done()
        await settled()
        assert "overnight_hrv" not in entry.runtime_data.data["metrics"]
        assert (
            "overnight_hrv" not in entry.runtime_data.publication()["gaps"]["tracked"]
        )
        hidden = hass.states.get("sensor.garmin_week")
        assert hidden is None or (
            hidden.state == "unavailable"
            and not set(hidden.attributes).intersection(
                (
                    "metrics",
                    "goals",
                    "bedroom",
                    "complete",
                    "tracked",
                    "start",
                    "end",
                    "baseline_start",
                    "baseline_end",
                )
            )
        ), hidden
        assert not entry.runtime_data.publication()["week"]
        private_log = hass.states.get("sensor.garmin_corrections")
        assert private_log is None or (
            private_log.state == "unavailable" and "rows" not in private_log.attributes
        )
        private = entry.runtime_data.publication()["trends"]
        assert (
            not private["milestones"]
            and "steps_today" in private["daily_milestones"]
            and "overnight_hrv" not in private["after_goal"]
            and not private["temperature"]
            and "overnight_hrv" not in private["baseline"]
        )
        assert await asyncio.to_thread(counts) == (6, 12303)
        print(
            "Verified withdrawals, cumulative corrections, timeout isolation and publication profile reload."
        )
        print(
            "Verified native entities, exact historic step sum, and idempotent config-entry reload in Home Assistant."
        )
    finally:
        await hass.async_stop(force=True)


with tempfile.TemporaryDirectory() as folder:
    asyncio.run(run(Path(folder)))
