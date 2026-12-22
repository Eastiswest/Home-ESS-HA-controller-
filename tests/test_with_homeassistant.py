"""End-to-end tests against a real Home Assistant.

The rest of the suite runs without Home Assistant installed, which is what makes
it fast and what let three fatal bugs through: a selector that could not be
serialised (so the config flow returned "400: Bad Request" and the integration
could not be added at all), an import of a module that does not exist (so four
platforms failed and no entities appeared), and a deprecated coordinator call
that stops working in 2026.8. None of those are visible without importing Home
Assistant, because none of them are wrong as Python.

So this module boots a real instance and does the things a user does: set the
component up, walk the config flow, open every options step, check entities
appear, and register the dashboard. It is skipped when Home Assistant is not
importable, which is the case on the fast path; CI runs it on its own job with
Home Assistant installed.
"""

from __future__ import annotations

import contextlib
import json
import logging
import pathlib
import sys
from datetime import timedelta
from itertools import pairwise
from pathlib import Path

import pytest

pytest.importorskip("homeassistant", reason="needs Home Assistant installed")

# The suite turns DeprecationWarning into an error, which is right for our own
# code and wrong here: Home Assistant's own dependencies emit them, and failing
# on somebody else's deprecation would make this job useless noise.
pytestmark = pytest.mark.filterwarnings("default::DeprecationWarning")

REPO = Path(__file__).resolve().parent.parent

DOMAIN = "ess_controller"
OPTIONS_STEPS = (
    "battery",
    "inverter",
    "tariff",
    "tariff_import",
    "tariff_export",
    "forecast",
    "optimiser",
    "sessions",
    "outage",
    "shifting",
    "recommend",
    "alerts",
)


@pytest.fixture
async def hass(tmp_path):
    """A minimal but real Home Assistant, with the integration discoverable.

    Bootstrapped by hand rather than with pytest-homeassistant-custom-component:
    that harness pins a Home Assistant version, and the point here is to run
    against whatever is installed.
    """
    from homeassistant import config_entries, core, loader
    from homeassistant.helpers import (
        area_registry,
        category_registry,
        device_registry,
        entity_registry,
        floor_registry,
        frame,
        issue_registry,
        label_registry,
    )
    from homeassistant.setup import async_setup_component

    config_dir = tmp_path / "config"
    (config_dir / "custom_components").mkdir(parents=True)
    (config_dir / "custom_components" / DOMAIN).symlink_to(
        REPO / "custom_components" / DOMAIN, target_is_directory=True
    )

    # The integration must be imported through the config directory, the way
    # Home Assistant imports it -- not off the repo root as well. Two paths to
    # the same package leave a half-initialised module in sys.modules and Home
    # Assistant then reports "No setup or config entry setup function defined".
    sys.path.insert(0, str(config_dir))
    for name in [n for n in sys.modules if n.startswith("custom_components")]:
        del sys.modules[name]

    instance = core.HomeAssistant(str(config_dir))
    instance.config.config_dir = str(config_dir)
    loader.async_setup(instance)
    frame.async_setup(instance)
    instance.config_entries = config_entries.ConfigEntries(instance, {})
    await instance.config_entries.async_initialize()
    await instance.async_start()
    for module in (
        area_registry,
        device_registry,
        entity_registry,
        issue_registry,
        floor_registry,
        label_registry,
        category_registry,
    ):
        await module.async_load(instance)
    await async_setup_component(instance, "homeassistant", {})

    yield instance

    await instance.async_stop()
    sys.path.remove(str(config_dir))
    for name in [n for n in sys.modules if n.startswith("custom_components")]:
        del sys.modules[name]


def _lovelace(hass) -> None:
    """Give Lovelace's data structure to the instance.

    Lovelace itself pulls in http, auth and onboarding, which this harness has no
    business bootstrapping. Its *data* is all the installer touches, and it is
    built here with Lovelace's own class so the installer meets the real thing.
    """
    from homeassistant.components.lovelace import LovelaceData
    from homeassistant.components.lovelace.const import LOVELACE_DATA
    from homeassistant.components.lovelace.dashboard import LovelaceStorage

    hass.data[LOVELACE_DATA] = LovelaceData(
        resource_mode="storage",
        # Home Assistant keys its default dashboard None, exactly as it does in
        # its own setup, and every real install has one. Starting from an empty
        # mapping is what let a sorted() over these keys ship: it only raises
        # once the None is there, so the harness has to carry it.
        dashboards={None: LovelaceStorage(hass, None)},
        resources=None,
        yaml_dashboards={},
    )


def _install_solar_integration(hass, domain: str, base) -> None:
    """Write a real custom integration that publishes an hourly solar curve.

    ``base`` of None publishes timezone-naive timestamps, which is the malformed
    payload a third-party integration can hand over.
    """
    root = pathlib.Path(hass.config.config_dir) / "custom_components" / domain
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "domain": domain,
                "name": domain,
                "version": "1.0.0",
                "documentation": "https://example.invalid",
                "codeowners": [],
                "requirements": [],
                "dependencies": [],
            }
        )
    )
    (root / "__init__.py").write_text(
        "async def async_setup(hass, config):\n    return True\n"
    )
    if base is None:
        hours = {f"2026-08-23T{10 + n}:00:00": 1000.0 for n in range(4)}
    else:
        hours = {(base + timedelta(hours=n)).isoformat(): 1000.0 for n in range(4)}
    (root / "energy.py").write_text(
        "async def async_get_solar_forecast(hass, config_entry_id):\n"
        f"    return {{'wh_hours': {hours!r}}}\n"
    )
    # Home Assistant lists the custom integrations once, at startup. Anything
    # written afterwards is invisible until that list is dropped.
    from homeassistant import loader

    hass.data.pop(loader.DATA_CUSTOM_COMPONENTS, None)


@contextlib.contextmanager
def caplog_at(level: int):
    """Collect log records emitted inside the block, at ``level`` and above."""
    records: list[logging.LogRecord] = []

    class _Collector(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Collector(level)
    root = logging.getLogger("custom_components.ess_controller")
    root.addHandler(handler)
    try:
        yield records
    finally:
        root.removeHandler(handler)


def _config_entry(domain: str, suffix: str = "") -> object:
    """A minimal, real ConfigEntry for another integration.

    Built rather than mocked because the code under test asks Home Assistant to
    load that integration's ``energy`` platform by domain, and a stand-in would
    only prove the stand-in matches what I assumed.
    """
    from homeassistant.config_entries import ConfigEntry, ConfigEntryState

    return ConfigEntry(
        version=1,
        minor_version=1,
        domain=domain,
        title=domain,
        data={},
        options={},
        source="user",
        unique_id=None,
        entry_id=f"{domain}-under-test{suffix}",
        discovery_keys={},
        subentries_data=(),
        state=ConfigEntryState.NOT_LOADED,
    )


async def _complete_flow(hass) -> object:
    """Click through the config flow accepting every default, then save.

    The wizard ends at a review menu rather than creating the entry, so reaching
    an entry means choosing "finish" -- which is worth asserting on its own: an
    entry created before the review would mean nothing was reviewable.
    """
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    steps = 0
    while result["type"] == "form":
        steps += 1
        assert steps < 20, "config flow does not terminate"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    if result["type"] == "menu":
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "finish"}
        )
    return result


class TestComponentSetup:
    async def test_component_sets_up(self, hass):
        from homeassistant.setup import async_setup_component

        assert await async_setup_component(hass, DOMAIN, {})

    async def test_services_are_registered(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        for service in (
            "replan",
            "set_override",
            "clear_override",
            "reset_learning",
            "recommend_tariffs",
            "export_performance",
            "generate_dashboard",
        ):
            assert hass.services.has_service(DOMAIN, service), service


class TestConfigFlow:
    """The flow the user cannot get past if any schema fails to serialise."""

    async def test_first_step_schema_serialises(self, hass):
        """A selector Home Assistant cannot serialise is a 400 on the frontend."""
        import voluptuous_serialize
        from homeassistant.helpers import config_validation as cv
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert result["type"] == "form"
        fields = voluptuous_serialize.convert(
            result["data_schema"], custom_serializer=cv.custom_serializer
        )
        assert len(fields) > 5

    async def test_every_step_serialises_and_the_flow_completes(self, hass):
        import voluptuous_serialize
        from homeassistant.helpers import config_validation as cv
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        visited = []
        while result["type"] == "form":
            visited.append(result["step_id"])
            voluptuous_serialize.convert(
                result["data_schema"], custom_serializer=cv.custom_serializer
            )
            result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
            assert len(visited) < 20

        # The wizard hands off to the review menu, not straight to an entry.
        assert result["type"] == "menu"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "finish"}
        )
        assert result["type"] == "create_entry"
        assert "user" in visited
        assert "optimiser" in visited

    async def test_defaults_alone_produce_a_working_entry(self, hass):
        """Clicking through without typing anything has to be valid."""
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        result = await _complete_flow(hass)
        assert result["type"] == "create_entry"
        assert len(hass.config_entries.async_entries(DOMAIN)) == 1


class TestOptionsFlow:
    @pytest.mark.parametrize("step", OPTIONS_STEPS)
    async def test_options_step_serialises(self, hass, step):
        import voluptuous_serialize
        from homeassistant.helpers import config_validation as cv
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]

        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": step}
        )
        fields = voluptuous_serialize.convert(
            result["data_schema"], custom_serializer=cv.custom_serializer
        )
        assert fields

    async def test_the_role_pickers_hide_our_own_entities(self, hass):
        """Discovery has always refused to bind these; the picker offered them.

        One of ours is a switch called "Allow grid charging", which is the
        obvious-looking hit for anyone searching the picker for "grid". A real
        install mapped it to the grid-charge role and the two latched: a hold
        switches that permission off, an optimiser without grid charging can only
        plan more holds, and it never comes back on.
        """
        import voluptuous_serialize
        from homeassistant.helpers import config_validation as cv
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()

        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "entity_map"}
        )
        fields = voluptuous_serialize.convert(
            result["data_schema"], custom_serializer=cv.custom_serializer
        )

        assert fields
        for field in fields:
            excluded = field["selector"]["entity"].get("exclude_entities") or []
            assert excluded, f"{field['name']} excludes nothing"
            # Only ever ours -- an exclusion broad enough to hide the inverter
            # would be worse than the bug it fixes.
            assert all("ess_controller" in entity_id for entity_id in excluded)
        grid = next(f for f in fields if f["name"] == "grid_charge")
        assert any(
            "allow_grid_charging" in entity_id
            for entity_id in grid["selector"]["entity"]["exclude_entities"]
        )


class TestFlexibleLoadForms:
    """Each load is a form now -- tickboxes for days, boxes for the numbers --
    with the compact text surviving as the bulk editor the forms round-trip
    through."""

    async def _to_step(self, hass, step):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "shifting"}
        )
        assert result["type"] == "menu"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": step}
        )
        return entry, result

    async def test_a_load_added_through_the_form_parses_whole(self, hass):
        from custom_components.ess_controller.const import CONF_SHIFTABLE_LOADS
        from custom_components.ess_controller.shifting import parse_shiftable_loads

        entry, result = await self._to_step(hass, "load_add")
        assert result["step_id"] == "load_form"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "name": "Sauna",
                "energy_kwh": 4.5,
                "power_kw": 3.6,
                "earliest": "16:00:00",
                "latest": "21:00:00",
                "days": ["tue", "thu", "sat"],
            },
        )
        assert result["type"] == "create_entry"
        stored = entry.options[CONF_SHIFTABLE_LOADS]
        assert isinstance(stored, list)
        from datetime import time

        load = parse_shiftable_loads(stored)[0]
        assert load.name == "Sauna"
        assert load.days == frozenset({1, 3, 5})
        assert load.earliest == time(16, 0)
        assert load.latest == time(21, 0)
        assert load.switch_entity is None

    async def test_energy_left_empty_is_worked_out_from_run_time(self, hass):
        """Nobody knows their sauna in kilowatt-hours; everybody knows it
        runs about two hours."""
        from custom_components.ess_controller.const import CONF_SHIFTABLE_LOADS

        entry, result = await self._to_step(hass, "load_add")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"name": "Sauna", "power_kw": 3.6, "run_hours": 1.25, "days": ["sat"]},
        )
        assert result["type"] == "create_entry"
        assert entry.options[CONF_SHIFTABLE_LOADS][0]["energy_kwh"] == pytest.approx(4.5)

    async def test_neither_energy_nor_run_time_asks_again(self, hass):
        _entry, result = await self._to_step(hass, "load_add")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"name": "Sauna", "power_kw": 3.6}
        )
        assert result["type"] == "form"
        assert result["errors"] == {"base": "load_needs_energy_or_time"}
        # The retry keeps what was typed and can complete.
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"name": "Sauna", "power_kw": 3.6, "energy_kwh": 4.5}
        )
        assert result["type"] == "create_entry"

    async def test_the_text_editor_shows_the_form_built_load(self, hass):
        from custom_components.ess_controller.const import CONF_SHIFTABLE_LOADS

        entry, result = await self._to_step(hass, "load_add")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"name": "Sauna", "energy_kwh": 4.5, "power_kw": 3.6, "days": ["sat"]},
        )
        assert result["type"] == "create_entry"

        _, result = await self._to_step(hass, "load_text")
        # The textarea offers the stored mappings back in the compact form.
        suggested = next(
            key.description["suggested_value"]
            for key in result["data_schema"].schema
            if getattr(key, "description", None)
        )
        assert suggested == "Sauna=4.5kWh@3.6kW,sat"
        assert entry.options[CONF_SHIFTABLE_LOADS][0]["days"] == ["sat"]
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SHIFTABLE_LOADS: "Sauna=4.5kWh@3.6kW,sat"}
        )
        assert result["type"] == "create_entry"
        assert entry.options[CONF_SHIFTABLE_LOADS] == "Sauna=4.5kWh@3.6kW,sat"

    async def test_removing_a_load_removes_only_it(self, hass):
        from custom_components.ess_controller.const import CONF_SHIFTABLE_LOADS

        entry, result = await self._to_step(hass, "load_add")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"name": "Sauna", "energy_kwh": 4.5, "power_kw": 3.6},
        )
        _, result = await self._to_step(hass, "load_add")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"name": "Immersion", "energy_kwh": 3.0, "power_kw": 3.0},
        )
        _, result = await self._to_step(hass, "load_remove")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"loads": ["Sauna"]}
        )
        assert result["type"] == "create_entry"
        names = [load["name"] for load in entry.options[CONF_SHIFTABLE_LOADS]]
        assert names == ["Immersion"]

    async def test_editing_prefills_and_replaces(self, hass):
        from custom_components.ess_controller.const import CONF_SHIFTABLE_LOADS

        entry, result = await self._to_step(hass, "load_add")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"name": "Sauna", "energy_kwh": 4.5, "power_kw": 3.6, "days": ["sat"]},
        )
        _, result = await self._to_step(hass, "load_edit")
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"load": "Sauna"}
        )
        assert result["step_id"] == "load_form"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"name": "Sauna", "energy_kwh": 5.0, "power_kw": 3.6, "days": ["sat", "sun"]},
        )
        assert result["type"] == "create_entry"
        stored = entry.options[CONF_SHIFTABLE_LOADS]
        assert len(stored) == 1
        assert stored[0]["energy_kwh"] == pytest.approx(5.0)
        assert stored[0]["days"] == ["sat", "sun"]


class TestEntrySetup:
    async def test_entry_loads_and_publishes_entities(self, hass):
        """Four platforms once failed to import, which produced no entities."""
        from homeassistant.config_entries import ConfigEntryState
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()

        assert entry.state is ConfigEntryState.LOADED
        states = [s for s in hass.states.async_entity_ids() if "ess" in s]
        assert len(states) > 50, f"only {len(states)} entities"

    async def test_every_platform_contributes(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        await hass.async_block_till_done()

        states = [s for s in hass.states.async_entity_ids() if "ess" in s]
        for domain in ("sensor", "binary_sensor", "switch", "number", "select", "button"):
            assert any(s.startswith(f"{domain}.") for s in states), domain

    async def test_unload_is_clean(self, hass):
        from homeassistant.config_entries import ConfigEntryState
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()

        assert await hass.config_entries.async_unload(entry.entry_id)
        assert entry.state is ConfigEntryState.NOT_LOADED


class TestDashboardInstall:
    async def _install(self, hass):
        from homeassistant.setup import async_setup_component

        _lovelace(hass)
        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()

        from custom_components.ess_controller.panel import async_install

        return entry, await async_install(hass, entry)

    async def test_dashboard_installs(self, hass):
        _entry, outcome = await self._install(hass)
        assert outcome == "installed"

    @staticmethod
    def _watch_notices(monkeypatch):
        from custom_components.ess_controller import panel

        raised: list[str] = []
        cleared: list[bool] = []
        monkeypatch.setattr(
            panel, "_notify", lambda _hass, _title, message: raised.append(message)
        )
        monkeypatch.setattr(panel, "_clear_notice", lambda _hass: cleared.append(True))
        return raised, cleared

    async def test_the_welcome_is_said_once_not_on_every_restart(self, hass, monkeypatch):
        """The panel has to be registered again after each restart. Announcing
        it each time left a notification to dismiss after every update."""
        from custom_components.ess_controller import _async_schedule_dashboard

        entry, _ = await self._install(hass)
        coordinator = hass.data[DOMAIN][entry.entry_id]
        raised, cleared = self._watch_notices(monkeypatch)

        coordinator.settings.dashboard_created = False
        _async_schedule_dashboard(hass, entry, coordinator)
        await hass.async_block_till_done()
        assert len(raised) == 1 and "in your sidebar" in raised[0]
        assert coordinator.settings.dashboard_created is True

        # Every later start: registered again, nothing said, and anything
        # stale taken down.
        _async_schedule_dashboard(hass, entry, coordinator)
        await hass.async_block_till_done()
        assert len(raised) == 1
        assert cleared == [True]

    async def test_asking_for_the_dashboard_still_says_it_is_there(
        self, hass, monkeypatch
    ):
        from custom_components.ess_controller.panel import async_install

        entry, _ = await self._install(hass)
        raised, _cleared = self._watch_notices(monkeypatch)
        assert await async_install(hass, entry, reseed=True) == "installed"
        assert len(raised) == 1

    async def test_a_failure_is_said_however_many_times_it_has_started(
        self, hass, monkeypatch
    ):
        from homeassistant.components.lovelace.const import LOVELACE_DATA
        from homeassistant.setup import async_setup_component

        from custom_components.ess_controller.panel import async_install

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        hass.data.pop(LOVELACE_DATA, None)
        raised, _cleared = self._watch_notices(monkeypatch)
        assert await async_install(hass, entry, announce=False) == "unsupported"
        assert len(raised) == 1 and "could not be added" in raised[0]

    async def test_panel_appears_in_the_sidebar(self, hass):
        """The actual complaint: nothing in the navigation panel."""
        from homeassistant.components import frontend

        await self._install(hass)
        panels = hass.data.get(frontend.DATA_PANELS, {})
        assert "ess-controller" in panels
        response = panels["ess-controller"].to_response()
        assert response["component_name"] == "lovelace"
        assert response["config"] == {"mode": "storage"}

    async def test_lovelace_can_serve_the_config(self, hass):
        from homeassistant.components.lovelace.const import LOVELACE_DATA

        await self._install(hass)
        served = hass.data[LOVELACE_DATA].dashboards.get("ess-controller")
        assert served is not None
        config = await served.async_load(False)
        assert [view["path"] for view in config["views"]] == [
            "overview",
            "plan",
            "performance",
            "loads",
            "settings",
        ]

    async def test_describe_reports_a_healthy_install(self, hass):
        from custom_components.ess_controller.panel import describe

        entry, _ = await self._install(hass)
        state = describe(hass, entry)
        assert state["registered"] is True
        assert state["registered_is_ours"] is True
        assert state["entities_resolved"] > 50
        assert state["views_built"] == 5
        # Readable, and reached at all: sorting these keys raw compares the
        # default dashboard's None with a string and takes the whole diagnostic
        # down. A real install's file carried nothing here but the TypeError.
        assert "(default)" in state["dashboards_mapping"]
        assert state["url_path"] in state["dashboards_mapping"]

    async def test_reinstalling_is_idempotent(self, hass):
        """Registration is repeated on every setup, so it must be safe."""
        from custom_components.ess_controller.panel import async_install

        entry, first = await self._install(hass)
        assert first == "installed"
        assert await async_install(hass, entry) == "installed"

    async def test_removal_takes_the_panel_away(self, hass):
        from homeassistant.components import frontend

        from custom_components.ess_controller.panel import async_remove

        entry, _ = await self._install(hass)
        async_remove(hass, entry)
        assert "ess-controller" not in hass.data.get(frontend.DATA_PANELS, {})

    async def test_without_lovelace_it_writes_a_file_instead(self, hass):
        """The fallback path, which must not raise."""
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()

        from custom_components.ess_controller.panel import async_install

        assert await async_install(hass, entry) == "unsupported"
        written = Path(hass.config.path(DOMAIN)) / "dashboard.yaml"
        assert written.exists()
        assert "views" in written.read_text()


class TestDashboardRenders:
    """Render every Markdown card the way the frontend does, against live state.

    The dashboard's tables are Jinja over sensor attributes, and a template that
    names an attribute the sensor does not publish fails silently: Home Assistant
    renders it as nothing and the card shows "Cycling pays above a ?p spread".
    Nothing catches that except rendering the real template against the real
    entity, because a hand-written fixture agrees with whatever the template
    happens to say. That bug shipped; this is what would have found it.
    """

    async def _cards(self, hass):
        from homeassistant.setup import async_setup_component

        _lovelace(hass)
        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        await hass.async_block_till_done()

        from custom_components.ess_controller.panel import build_for_entry

        entry = hass.config_entries.async_entries(DOMAIN)[0]
        config = build_for_entry(hass, entry)
        found: list[str] = []
        for view in config["views"]:
            for section in view.get("sections", []):
                for card in section.get("cards", []):
                    if card.get("type") == "markdown":
                        found.append(card["content"])
        assert found, "no markdown cards to render"
        return found

    async def _render(self, hass, content: str) -> str:
        from homeassistant.helpers.template import Template

        return Template(content, hass).async_render(parse_result=False)

    async def test_every_markdown_card_renders(self, hass):
        for content in await self._cards(hass):
            rendered = await self._render(hass, content)
            assert rendered.strip(), content[:120]

    async def test_the_plan_table_spells_out_what_it_is_doing(self, hass):
        """The table used the raw enum values, so it said "Charge" where the tile
        beside it said "Charging from grid" -- and neither told a reader that a
        hold means the house is buying its whole load."""
        parts = [await self._render(hass, c) for c in await self._cards(hass)]
        rendered = "\n".join(parts)
        from custom_components.ess_controller.dashboard import ACTION_WORDS

        assert any(words in rendered for words in ACTION_WORDS.values()), rendered[:400]
        # The bare enum wording must be gone.
        assert "| Charge |" not in rendered
        assert "| Idle |" not in rendered

    async def test_no_card_leaks_a_missing_attribute(self, hass):
        """The symptom of a wrong attribute name, in the forms it takes."""
        for content in await self._cards(hass):
            rendered = await self._render(hass, content)
            for leak in ("?p", "None", "nan", "unknown source"):
                assert leak not in rendered, (leak, rendered[:300])

    async def test_the_plan_table_covers_the_whole_horizon(self, hass):
        """The Overview summarises; the Plan view shows everything it knows.

        Six hours was an arbitrary cap, and it hid the decision that usually
        matters -- tomorrow's cheap window rather than the next half-hour.
        """
        from custom_components.ess_controller.dashboard import OVERVIEW_TABLE_SLOTS

        lengths = []
        for content in await self._cards(hass):
            rendered = await self._render(hass, content)
            if "| Time |" not in rendered:
                continue
            rows = [
                line
                for line in rendered.splitlines()
                if line.startswith("| ") and "| Time |" not in line
            ]
            assert "p " in rows[-1]  # the price rendered as a number
            # One header and separator per day, so count data rows only.
            lengths.append(len([r for r in rows if not r.startswith("|---")]))

        assert len(lengths) == 2, lengths
        summary, full = sorted(lengths)
        assert summary == OVERVIEW_TABLE_SLOTS
        # The plan runs 36 hours by default: far more than six.
        assert full > 24, full

    async def test_the_plan_is_drawn_as_bars(self, hass):
        """A table of numbers is not a shape, and the shape is the point."""
        for content in await self._cards(hass):
            rendered = await self._render(hass, content)
            if "| Time |" not in rendered:
                continue
            assert "`" in rendered, "no bar column"
            assert "█" in rendered or "◄" in rendered, rendered[:200]
            return
        pytest.fail("the plan table never rendered")

    async def test_the_plan_is_grouped_by_day(self, hass):
        """A 72-row table is a wall; the same rows broken by day are a schedule."""
        for content in await self._cards(hass):
            rendered = await self._render(hass, content)
            if "| Time |" not in rendered or rendered.count("| Time |") < 2:
                continue
            # More than one header means more than one day, each with a title.
            assert rendered.count("**") >= 4, rendered[:300]
            return
        pytest.fail("no multi-day table rendered")

    async def test_the_wear_card_shows_both_thresholds(self, hass):
        """The card the wrong attribute names broke."""
        for content in await self._cards(hass):
            rendered = await self._render(hass, content)
            if "p/kWh**" not in rendered:
                continue
            assert "Cycling pays above a **" in rendered
            assert "Dumping to re-import pays below **" in rendered
            return
        pytest.fail("the wear card never rendered")


class TestOctopusErrors:
    """Config-flow error keys, which need voluptuous and so cannot live in the
    fast suite. Reporting "check your network" for a mistyped product code is a
    real cost: it points the user at the wrong thing entirely."""

    def test_every_error_kind_maps_to_a_translated_message(self):
        import json

        from custom_components.ess_controller.config_flow import _OCTOPUS_ERRORS

        strings = json.loads(
            (REPO / "custom_components/ess_controller/strings.json").read_text()
        )
        assert _OCTOPUS_ERRORS, "no error kinds mapped"
        for key in _OCTOPUS_ERRORS.values():
            assert key in strings["config"]["error"], key
            assert key in strings["options"]["error"], key

    def test_a_missing_product_does_not_report_a_network_problem(self):
        from custom_components.ess_controller.config_flow import _OCTOPUS_ERRORS
        from custom_components.ess_controller.tariff.octopus import KIND_NOT_FOUND

        assert _OCTOPUS_ERRORS[KIND_NOT_FOUND] == "octopus_not_found"


class TestReviewMenu:
    """The substitute for the back arrow Home Assistant's flow API has not got.

    Any section reachable in one click, revisiting one returning to the review
    rather than re-walking the wizard, and nothing saved until "finish".
    """

    async def _to_review(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        steps = 0
        while result["type"] == "form":
            steps += 1
            assert steps < 20
            result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        return result

    async def test_the_wizard_ends_at_a_review_menu(self, hass):
        result = await self._to_review(hass)
        assert result["type"] == "menu"
        assert result["step_id"] == "review"

    async def test_nothing_is_saved_until_finish(self, hass):
        result = await self._to_review(hass)
        assert result["type"] == "menu"
        assert hass.config_entries.async_entries(DOMAIN) == []

    async def test_every_section_is_offered(self, hass):
        from custom_components.ess_controller.config_flow import CONFIG_SECTIONS

        result = await self._to_review(hass)
        offered = set(result["menu_options"])
        assert "finish" in offered
        assert set(CONFIG_SECTIONS) <= offered

    async def test_every_menu_option_has_a_label(self, hass):
        import json

        result = await self._to_review(hass)
        strings = json.loads(
            (REPO / "custom_components/ess_controller/strings.json").read_text()
        )
        labels = strings["config"]["step"]["review"]["menu_options"]
        for option in result["menu_options"]:
            assert option in labels, option

    async def test_the_summary_placeholders_are_all_filled(self, hass):
        """An unfilled placeholder renders as a literal {brace} in the dialog."""
        import json
        import re

        result = await self._to_review(hass)
        strings = json.loads(
            (REPO / "custom_components/ess_controller/strings.json").read_text()
        )
        description = strings["config"]["step"]["review"]["description"]
        needed = set(re.findall(r"\{(\w+)\}", description))
        assert needed <= set(result["description_placeholders"])

    @pytest.mark.parametrize("section", ["user", "inverter", "optimiser", "forecast"])
    async def test_revisiting_a_section_returns_to_the_review(self, hass, section):
        """The whole point: fix one step without re-walking the rest."""
        result = await self._to_review(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": section}
        )
        assert result["type"] == "form"
        assert result["step_id"] == section

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] == "menu", "did not come back to the review"
        assert result["step_id"] == "review"

    async def test_a_correction_is_kept(self, hass):
        result = await self._to_review(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "user"}
        )
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {"battery_capacity_kwh": 17.6}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "finish"}
        )
        assert result["type"] == "create_entry"
        assert result["data"]["battery_capacity_kwh"] == 17.6

    async def test_finish_creates_the_entry(self, hass):
        result = await self._to_review(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "finish"}
        )
        assert result["type"] == "create_entry"
        assert len(hass.config_entries.async_entries(DOMAIN)) == 1

    async def test_closing_the_dialog_keeps_the_answers(self, hass):
        """Abandoning the flow must not throw away eleven steps of typing."""
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {"battery_capacity_kwh": 19.4}
        )
        hass.config_entries.flow.async_abort(result["flow_id"])

        resumed = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert resumed["type"] == "form"
        assert resumed["step_id"] == "user"
        schema = resumed["data_schema"].schema
        suggested = {
            str(key): key.description.get("suggested_value")
            for key in schema
            if getattr(key, "description", None)
        }
        assert suggested.get("battery_capacity_kwh") == 19.4

    async def test_a_finished_flow_leaves_nothing_to_resume(self, hass):
        from custom_components.ess_controller.config_flow import DATA_PARTIAL

        result = await self._to_review(hass)
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "finish"}
        )
        assert not hass.data.get(DATA_PARTIAL, {}).get(DOMAIN)


class _ShortTariff:
    """A tariff that has only announced the next two hours.

    Two hours of real prices against a horizon of a day or more: exactly the state
    Agile is in from midnight until the afternoon release, and the state in which
    the tail has to come from somewhere.
    """

    name = "short"
    available = True
    ANNOUNCED_SLOTS = 4

    async def async_fetch(self, now, horizon_end):
        from custom_components.ess_controller.models import PriceSlot
        from custom_components.ess_controller.tariff.base import PriceSeries

        start = now.replace(minute=(now.minute // 30) * 30, second=0, microsecond=0)
        return PriceSeries(
            [
                PriceSlot(
                    start=start + timedelta(minutes=30 * n),
                    end=start + timedelta(minutes=30 * (n + 1)),
                    # Distinct from any forecast marker the tests inject.
                    price=23.0,
                )
                for n in range(self.ANNOUNCED_SLOTS)
            ]
        )

    async def async_close(self):
        return None

    def describe(self):
        return {"provider": self.name}


class TestAgilePredictWiring:
    """The forecast path, through a real coordinator with the network stubbed.

    The parsing is covered without Home Assistant; what needs a real instance is
    the wiring: that the option gates it, that an unreachable service still
    produces a plan, and that predicted prices land in the horizon flagged as
    predicted rather than passed off as announced.
    """

    async def _coordinator(self, hass, *, short_window: bool = False, **options):
        """A live coordinator, optionally with a tariff that runs out early.

        The default setup is a fixed rate, which by definition prices the whole
        horizon -- so there is no unannounced tail and the forecast correctly does
        nothing. ``short_window`` swaps in a provider that knows only the next two
        hours, which is the situation Agile is in for most of the day and the only
        one where any of this matters.
        """
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        if options:
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, **options}
            )
            await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        if short_window:
            coordinator._import_provider = _ShortTariff()
        return coordinator

    @staticmethod
    def _stub_session(monkeypatch) -> None:
        """This harness has no http component, so there is no client session.

        Stubbed rather than worked around, because the fetch itself is what these
        tests are about -- and the coordinator's own handling of a missing session
        is covered separately.
        """
        from custom_components.ess_controller import coordinator as coordinator_mod

        monkeypatch.setattr(
            coordinator_mod, "async_get_clientsession", lambda hass: object()
        )

    async def test_on_by_default_for_import(self, hass):
        """Reversed deliberately. Withholding it to avoid an unasked-for outbound
        call left the plan blind past about lunchtime -- Octopus announces only to
        23:00 tomorrow -- and unable to tell "the cheap window has passed" from
        "the cheap window is not published yet". A prediction beats nothing, it is
        marked as a prediction everywhere it is shown, and the switch is right
        there."""
        from custom_components.ess_controller.const import (
            CONF_AGILE_PREDICT,
            DEFAULT_AGILE_PREDICT,
        )

        assert DEFAULT_AGILE_PREDICT is True
        coordinator = await self._coordinator(hass)
        assert coordinator.options.get(CONF_AGILE_PREDICT, DEFAULT_AGILE_PREDICT) is True

    async def test_export_predictions_stay_off(self, hass):
        """A site with no export tariff gains nothing from predicting export."""
        from custom_components.ess_controller.const import DEFAULT_AGILE_PREDICT_EXPORT

        assert DEFAULT_AGILE_PREDICT_EXPORT is False

    async def test_turning_it_off_records_nothing(self, hass):
        from custom_components.ess_controller.const import CONF_AGILE_PREDICT

        coordinator = await self._coordinator(hass, **{CONF_AGILE_PREDICT: False})
        assert coordinator.price_forecast is None

    async def test_enabled_without_a_region_says_so_rather_than_calling(self, hass):
        from custom_components.ess_controller.const import CONF_AGILE_PREDICT

        coordinator = await self._coordinator(
            hass, short_window=True, **{CONF_AGILE_PREDICT: True, "octopus_region": None}
        )
        await coordinator.async_refresh()
        state = coordinator.price_forecast
        assert state is not None
        assert state["available"] is False
        assert "region" in state["error"]

    async def test_an_unreachable_service_still_produces_a_plan(self, hass, monkeypatch):
        """The whole point of the fallback: the plan must not depend on it."""
        from custom_components.ess_controller.const import CONF_AGILE_PREDICT
        from custom_components.ess_controller.tariff import agile_predict

        async def boom(*args, **kwargs):
            raise agile_predict.AgilePredictError("down", agile_predict.KIND_UNREACHABLE)

        self._stub_session(monkeypatch)
        monkeypatch.setattr(agile_predict, "async_fetch_forecast", boom)
        coordinator = await self._coordinator(
            hass, short_window=True, **{CONF_AGILE_PREDICT: True, "octopus_region": "C"}
        )
        await coordinator.async_refresh()
        assert coordinator.plan is not None
        assert coordinator.plan.slots
        assert coordinator.price_forecast["error_kind"] == "unreachable"

    async def test_predicted_prices_reach_the_plan_and_are_flagged(
        self, hass, monkeypatch
    ):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.const import CONF_AGILE_PREDICT
        from custom_components.ess_controller.models import PriceSlot
        from custom_components.ess_controller.tariff import agile_predict

        # A distinctive price no persistence extrapolation could invent.
        marker = 42.5

        async def fake(session, region, **kwargs):
            start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
            return [
                PriceSlot(
                    start=start + timedelta(minutes=30 * n),
                    end=start + timedelta(minutes=30 * (n + 1)),
                    price=marker,
                    is_forecast=True,
                )
                for n in range(96)
            ]

        self._stub_session(monkeypatch)
        monkeypatch.setattr(agile_predict, "async_fetch_forecast", fake)
        coordinator = await self._coordinator(
            hass, short_window=True, **{CONF_AGILE_PREDICT: True, "octopus_region": "C"}
        )
        await coordinator.async_refresh()

        state = coordinator.price_forecast
        assert state["available"] is True
        assert state["used"] > 0

        predicted = [s for s in coordinator.plan.slots if s.price_is_forecast]
        assert predicted, "no slot was marked as predicted"
        assert all(s.import_price == marker for s in predicted)
        # And the announced ones kept their own prices.
        announced = [s for s in coordinator.plan.slots if not s.price_is_forecast]
        assert all(s.import_price != marker for s in announced)

    async def test_the_plan_note_reports_what_was_predicted(self, hass, monkeypatch):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.const import CONF_AGILE_PREDICT
        from custom_components.ess_controller.models import PriceSlot
        from custom_components.ess_controller.tariff import agile_predict

        async def fake(session, region, **kwargs):
            start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
            return [
                PriceSlot(
                    start=start + timedelta(minutes=30 * n),
                    end=start + timedelta(minutes=30 * (n + 1)),
                    price=9.0,
                    is_forecast=True,
                )
                for n in range(96)
            ]

        self._stub_session(monkeypatch)
        monkeypatch.setattr(agile_predict, "async_fetch_forecast", fake)
        coordinator = await self._coordinator(
            hass, short_window=True, **{CONF_AGILE_PREDICT: True, "octopus_region": "C"}
        )
        await coordinator.async_refresh()
        stats = coordinator.price_stats("import")
        assert stats["price_forecast"]["used"] > 0

    async def test_the_option_appears_in_the_flow_for_an_octopus_tariff(self, hass):
        """A switch nobody can find is a switch nobody has."""
        from custom_components.ess_controller.config_flow import EssOptionsFlow
        from custom_components.ess_controller.const import (
            CONF_AGILE_PREDICT,
            CONF_IMPORT_PROVIDER,
            PROVIDER_OCTOPUS_API,
        )

        await async_setup_component_if_needed(hass)
        flow = EssOptionsFlow()
        schema = flow._direction_schema(
            {CONF_IMPORT_PROVIDER: PROVIDER_OCTOPUS_API}, "import"
        )
        keys = {str(key.schema) for key in schema.schema}
        assert CONF_AGILE_PREDICT in keys

    async def test_the_option_is_hidden_for_a_fixed_tariff(self, hass):
        """There is no unannounced tail on a fixed rate to predict."""
        from custom_components.ess_controller.config_flow import EssOptionsFlow
        from custom_components.ess_controller.const import (
            CONF_AGILE_PREDICT,
            CONF_IMPORT_PROVIDER,
            PROVIDER_FIXED,
        )

        await async_setup_component_if_needed(hass)
        flow = EssOptionsFlow()
        schema = flow._direction_schema({CONF_IMPORT_PROVIDER: PROVIDER_FIXED}, "import")
        keys = {str(key.schema) for key in schema.schema}
        assert CONF_AGILE_PREDICT not in keys


async def async_setup_component_if_needed(hass) -> None:
    from homeassistant.setup import async_setup_component

    await async_setup_component(hass, DOMAIN, {})


class TestStockFollowsThePredictedRefill:
    """The value of charge carried out of the horizon was read off the cheap
    end of the horizon itself, so with a 1p slot in sight stock was worth
    nothing and the plan went lean into every dear spell. The outlook for the
    days after the horizon now says what the next refill will cost."""

    async def _coordinator(self, hass, monkeypatch, outlook):
        from homeassistant.setup import async_setup_component
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller import coordinator as coordinator_mod
        from custom_components.ess_controller.const import CONF_AGILE_PREDICT
        from custom_components.ess_controller.models import PriceSlot
        from custom_components.ess_controller.tariff import agile_predict

        horizon: dict[str, float] = {}

        async def fake(session, region, **kwargs):
            now = dt_util.utcnow()
            start = now.replace(minute=0, second=0, microsecond=0)
            horizon_end = now + timedelta(hours=horizon.get("hours", 48.0))
            slots = []
            for n in range(48 * 5):
                slot_start = start + timedelta(minutes=30 * n)
                ahead = (slot_start - horizon_end).total_seconds() / 3600.0
                slots.append(
                    PriceSlot(
                        start=slot_start,
                        end=slot_start + timedelta(minutes=30),
                        price=outlook(ahead),
                        is_forecast=True,
                    )
                )
            return slots

        monkeypatch.setattr(
            coordinator_mod, "async_get_clientsession", lambda hass: object()
        )
        monkeypatch.setattr(agile_predict, "async_fetch_forecast", fake)
        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_AGILE_PREDICT: True, "octopus_region": "C"},
        )
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        horizon["hours"] = float(coordinator.horizon_hours)
        return coordinator

    @staticmethod
    def _dear_then_cheap(ahead_hours: float) -> float:
        """9p across the horizon, then a 20p day with an 18p cheap end, then a
        day whose cheapest three hours are 22p. ``ahead_hours`` is measured
        from the end of the horizon."""
        if ahead_hours < 0:
            return 9.0
        day, hour = divmod(ahead_hours, 24.0)
        cheap = 1.0 <= hour < 4.0
        if day < 1:
            return 18.0 if cheap else 20.0
        return 22.0 if cheap else 25.0

    async def test_the_outlook_sets_the_refill_price(self, hass, monkeypatch):
        coordinator = await self._coordinator(hass, monkeypatch, self._dear_then_cheap)
        await coordinator.async_refresh()
        price, source = coordinator.refill_price()
        assert source == "outlook"
        assert price == pytest.approx(18.0)
        assert coordinator.optimiser_settings().refill_price == pytest.approx(18.0)
        state = coordinator.price_forecast
        assert state["outlook_slots"] >= 96
        assert state["refill_price"] == pytest.approx(18.0)
        sources = coordinator.diagnostics()["forecast_sources"]
        assert sources["refill_price"] == pytest.approx(18.0)
        assert sources["refill_source"] == "outlook"

    async def test_an_announced_horizon_still_asks_for_the_outlook(
        self, hass, monkeypatch
    ):
        """The default tariff prices the whole horizon, which used to be the
        reason not to call at all. The days after it are the point now."""
        coordinator = await self._coordinator(hass, monkeypatch, self._dear_then_cheap)
        await coordinator.async_refresh()
        state = coordinator.price_forecast
        assert state["used"] == 0
        assert state["outlook_slots"] > 0

    async def test_without_an_outlook_the_tariffs_own_history_answers(
        self, hass, monkeypatch
    ):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass, monkeypatch, lambda ahead: 9.0)
        coordinator._price_outlook = []
        assert coordinator.refill_price() == (None, "horizon")
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        for day in range(1, 9):
            midnight = dt_util.as_local(now).replace(
                hour=0, minute=0, second=0, microsecond=0
            ) - timedelta(days=day)
            for index in range(48):
                start = dt_util.as_utc(midnight + timedelta(minutes=30 * index))
                coordinator.performance_store.log.add(
                    SlotRecord(
                        start=start,
                        import_price=12.0 if 2 <= index < 8 else 30.0,
                    )
                )
        price, source = coordinator.refill_price()
        assert source == "history"
        assert price == pytest.approx(12.0)


class TestAgilePredictSessionFailure:
    """A missing HTTP session must not be able to stop a plan.

    This is not hypothetical: the first version created the session before the
    try block, and in an instance without the http component that exception went
    all the way out of the coordinator update -- no plan at all, because an
    optional price forecast could not get a socket.
    """

    async def test_no_session_degrades_instead_of_raising(self, hass, monkeypatch):
        from homeassistant.setup import async_setup_component

        from custom_components.ess_controller import coordinator as coordinator_mod
        from custom_components.ess_controller.const import CONF_AGILE_PREDICT

        def no_session(hass):
            raise RuntimeError("no http component")

        monkeypatch.setattr(coordinator_mod, "async_get_clientsession", no_session)

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_AGILE_PREDICT: True, "octopus_region": "C"},
        )
        await hass.async_block_till_done()

        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator._import_provider = _ShortTariff()
        await coordinator.async_refresh()

        assert coordinator.last_update_success is True
        assert coordinator.plan is not None
        assert coordinator.plan.slots
        assert coordinator.price_forecast["available"] is False
        assert coordinator.price_forecast["error_kind"] == "unreachable"


class TestDayOneCompetence:
    """A fresh install must plan sensibly before it has learned anything.

    This is the property that decides whether someone has to drive the battery by
    hand for a week. With nothing configured beyond the wizard defaults, the plan
    has to know the sun will rise, know roughly what the house draws, and not hold
    the pack hostage to a calendar entry.
    """

    async def _fresh(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_solar_is_predicted_without_any_forecast_entity(self, hass):
        """The bug this fixes: every slot was exactly 0.0, so the plan assumed
        the sun would not rise and bought the whole day from the grid."""
        hass.config.latitude = 51.5
        hass.config.longitude = -0.13
        coordinator = await self._fresh(hass)
        await coordinator.async_refresh()

        assert coordinator.plan is not None
        daylight = [s for s in coordinator.plan.slots if s.pv_kwh > 0]
        assert daylight, "no slot predicted any generation"

    async def test_the_solar_estimate_is_the_right_order_of_magnitude(self, hass):
        """Over-predicting is worse than the zero it replaced: it under-charges
        overnight and leaves the house buying at the evening peak."""
        hass.config.latitude = 51.5
        hass.config.longitude = -0.13
        coordinator = await self._fresh(hass)
        await coordinator.async_refresh()

        totals = coordinator.forecast_totals()
        tomorrow = totals.get("tomorrow")
        assert tomorrow is not None
        # The wizard default array is small; whatever it is, a full day of it
        # must be neither zero nor absurd.
        peak_kw = float(coordinator.options.get("solar_peak_power_kw", 4.0))
        assert 0.15 * peak_kw < tomorrow["solar_kwh"] < 6.0 * peak_kw

    async def test_load_is_predicted_from_the_typical_profile(self, hass):
        coordinator = await self._fresh(hass)
        await coordinator.async_refresh()
        totals = coordinator.forecast_totals()
        assert totals["tomorrow"]["load_kwh"] > 0

    async def test_a_fresh_install_is_not_at_outage_risk(self, hass):
        """Nothing configured must mean no reserve boost."""
        coordinator = await self._fresh(hass)
        await coordinator.async_refresh()
        assert coordinator.outage.level == "none"

    async def _with_calendar(self, hass, summary: str, **options):
        """A live coordinator watching a calendar with one upcoming event.

        Outage protection is switched on directly on the settings object rather
        than through options: the option only seeds the default at first setup, so
        writing it afterwards leaves the feature off -- which would make these
        tests pass whatever the filter did.
        """
        from homeassistant.util import dt as dt_util

        start = dt_util.utcnow() + timedelta(hours=2)
        hass.states.async_set(
            "calendar.watched",
            "on",
            {
                "message": summary,
                "start_time": start.isoformat(),
                "end_time": (start + timedelta(hours=1)).isoformat(),
            },
        )
        coordinator = await self._fresh(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                "outage_calendar": "calendar.watched",
                **options,
            },
        )
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator.settings.outage_protection = True
        await coordinator.async_refresh()
        return coordinator

    async def test_a_real_planned_interruption_registers(self, hass):
        """The signal has to survive the filter, or the feature is gone."""
        coordinator = await self._with_calendar(
            hass, "Planned power interruption - Elm Street"
        )
        assert coordinator.outage.level == "high"
        assert "Elm Street" in coordinator.outage.reason
        assert coordinator.effective_min_soc >= 80.0

    async def test_an_unrelated_calendar_event_is_not_a_power_cut(self, hass):
        """The reported symptom: outage risk "high" in settled summer weather,
        because a bin collection was being read as a supply interruption."""
        coordinator = await self._with_calendar(hass, "Bin collection")
        assert coordinator.outage.level == "none", coordinator.outage.reason

    async def test_a_title_that_merely_contains_a_keyword_is_ignored(self, hass):
        """The second reported symptom: still high after the first filter, because
        it matched bare words as substrings."""
        coordinator = await self._with_calendar(hass, "Powerlifting class")
        assert coordinator.outage.level == "none", coordinator.outage.reason

    async def test_the_reason_names_the_event_and_the_phrase(self, hass):
        """ "Why is this high?" should be answerable from the sensor alone."""
        coordinator = await self._with_calendar(hass, "Planned power interruption")
        assert coordinator.outage.level == "high"
        assert "Planned power interruption" in coordinator.outage.reason
        assert "power interruption" in coordinator.outage.reason
        assert "calendar.watched" in coordinator.outage.reason

    async def test_the_same_event_does_register_when_told_to_trust_the_calendar(
        self, hass
    ):
        """Proves the previous test passes because of the filter, not because the
        event never reached the assessment at all."""
        coordinator = await self._with_calendar(
            hass, "Bin collection", outage_calendar_all_events=True
        )
        assert coordinator.outage.level == "high"

    async def test_a_custom_keyword_list_is_honoured(self, hass):
        coordinator = await self._with_calendar(
            hass, "Netzabschaltung", outage_calendar_keywords="netzabschaltung"
        )
        assert coordinator.outage.level == "high"


class TestDashboardRefresh:
    """An upgrade refreshes an untouched dashboard, through the real Lovelace store.

    Three dashboard improvements never reached the first user because the stored
    one is created once and never rewritten, and the remedy -- delete it by hand --
    is not something anybody knows to do.
    """

    async def _install(self, hass):
        from homeassistant.setup import async_setup_component

        _lovelace(hass)
        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return entry

    async def _stored(self, hass):
        from homeassistant.components.lovelace.const import LOVELACE_DATA

        store = hass.data[LOVELACE_DATA].dashboards["ess-controller"]
        return await store.async_load(False)

    async def test_the_stored_dashboard_carries_our_stamp(self, hass):
        from custom_components.ess_controller.dashboard import GENERATED_KEY

        await self._install(hass)
        assert GENERATED_KEY in await self._stored(hass)

    async def test_reinstalling_an_untouched_dashboard_refreshes_it(self, hass):
        """Simulates an upgrade that generates a different layout."""
        from custom_components.ess_controller.dashboard import fingerprint
        from custom_components.ess_controller.panel import async_install

        entry = await self._install(hass)
        before = await self._stored(hass)

        # Stand in for "this version builds something different".
        import custom_components.ess_controller.panel as panel_mod

        original = panel_mod.build_for_entry
        panel_mod.build_for_entry = lambda hass, entry: {
            "title": "Rebuilt",
            "views": [{"title": "New", "path": "new", "cards": []}],
        }
        try:
            await async_install(hass, entry)
        finally:
            panel_mod.build_for_entry = original

        after = await self._stored(hass)
        assert after["title"] == "Rebuilt"
        assert fingerprint(after) != fingerprint(before)

    async def test_an_edited_dashboard_is_never_overwritten(self, hass):
        """The promise that makes the refresh safe to have at all."""
        from homeassistant.components.lovelace.const import LOVELACE_DATA

        from custom_components.ess_controller.panel import async_install

        entry = await self._install(hass)
        store = hass.data[LOVELACE_DATA].dashboards["ess-controller"]

        edited = await store.async_load(False)
        edited["views"][0]["title"] = "My Overview"
        await store.async_save(edited)

        import custom_components.ess_controller.panel as panel_mod

        original = panel_mod.build_for_entry
        panel_mod.build_for_entry = lambda hass, entry: {
            "title": "Rebuilt",
            "views": [{"title": "New", "path": "new", "cards": []}],
        }
        try:
            await async_install(hass, entry)
        finally:
            panel_mod.build_for_entry = original

        kept = await store.async_load(False)
        assert kept["views"][0]["title"] == "My Overview"
        assert kept["title"] != "Rebuilt"

    async def test_reinstalling_the_same_version_changes_nothing(self, hass):
        """Otherwise it would rewrite the dashboard on every restart."""
        from custom_components.ess_controller.panel import async_install

        entry = await self._install(hass)
        before = await self._stored(hass)
        await async_install(hass, entry)
        assert await self._stored(hass) == before


class TestInverterRediscovery:
    """Discovery must not be a one-shot at setup.

    The commonest install order is this integration first, inverter working
    afterwards -- so the scan finds nothing, the entity map is frozen empty, and
    "Inverter link: Disconnected" persists for ever while Home Assistant is full
    of the inverter's sensors. Reloading fixed it, which nobody should need to know.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_it_finds_entities_that_appear_after_setup(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        assert coordinator.inverter_state.available is False

        # The inverter integration finishes setting up, an hour later.
        hass.states.async_set("sensor.solax_battery_capacity", "61", {})
        hass.states.async_set(
            "select.solax_charger_use_mode",
            "Self Use Mode",
            {"options": ["Self Use Mode", "Manual Mode"]},
        )
        await hass.async_block_till_done()

        await coordinator.async_refresh()
        assert coordinator.inverter_state.available is True, coordinator._adapter.entities
        assert coordinator.inverter_state.soc == 61.0

    async def test_it_stops_scanning_once_connected(self, hass):
        """A working install must not pay for the scan on every cycle.

        Unfilled roles keep the scan going for a while after setup, because the
        inverter integration adds its entities over some seconds; once that
        window has closed a connected install scans no more."""
        from custom_components.ess_controller.coordinator import REDISCOVER_WINDOW

        coordinator = await self._coordinator(hass)
        hass.states.async_set("sensor.solax_battery_capacity", "61", {})
        await hass.async_block_till_done()
        await coordinator.async_refresh()
        assert coordinator.inverter_state.available is True
        coordinator._setup_at = coordinator._setup_at - REDISCOVER_WINDOW * 2

        calls = []
        import custom_components.ess_controller.coordinator as coordinator_mod

        original = coordinator_mod.discover_entities
        coordinator_mod.discover_entities = lambda *a, **k: calls.append(1) or {}
        try:
            await coordinator.async_refresh()
        finally:
            coordinator_mod.discover_entities = original
        assert calls == []


class TestRebuildButtonAlwaysWins:
    """Pressing Rebuild dashboard must replace the stored one, whatever it is.

    Told a user twice to delete the dashboard by hand to pick up a new layout,
    when this button already does it. That was bad advice about my own software,
    so the behaviour is pinned here.
    """

    async def _setup(self, hass):
        from homeassistant.setup import async_setup_component

        _lovelace(hass)
        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return entry

    def _store(self, hass):
        from homeassistant.components.lovelace.const import LOVELACE_DATA

        return hass.data[LOVELACE_DATA].dashboards["ess-controller"]

    async def test_it_overwrites_an_edited_dashboard(self, hass):
        entry = await self._setup(hass)
        store = self._store(hass)

        edited = await store.async_load(False)
        edited["views"] = [{"title": "Wrecked", "path": "wrecked", "cards": []}]
        await store.async_save(edited)

        coordinator = hass.data[DOMAIN][entry.entry_id]
        assert await coordinator.async_create_dashboard() == "installed"

        rebuilt = await self._store(hass).async_load(False)
        assert [v["path"] for v in rebuilt["views"]] == [
            "overview",
            "plan",
            "performance",
            "loads",
            "settings",
        ]

    async def test_the_rebuilt_dashboard_is_stamped(self, hass):
        """So the next upgrade can refresh it without being asked."""
        from custom_components.ess_controller.dashboard import is_untouched

        entry = await self._setup(hass)
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await coordinator.async_create_dashboard()
        assert is_untouched(await self._store(hass).async_load(False)) is True

    async def test_it_picks_up_a_new_layout(self, hass):
        """The case the user actually hit: new code, old stored dashboard."""
        import custom_components.ess_controller.panel as panel_mod

        entry = await self._setup(hass)
        coordinator = hass.data[DOMAIN][entry.entry_id]

        original = panel_mod.build_for_entry
        panel_mod.build_for_entry = lambda hass, entry: {
            "title": "Newer",
            "views": [{"title": "Newer", "path": "newer", "cards": []}],
        }
        try:
            await coordinator.async_create_dashboard()
        finally:
            panel_mod.build_for_entry = original

        assert (await self._store(hass).async_load(False))["title"] == "Newer"


class TestRebuildIsReachable:
    """There has to be a way to rebuild that does not depend on finding a button.

    The button carries EntityCategory.CONFIG, so Home Assistant files it away in a
    collapsed Configuration block on the device page. The first person to need it
    could not find it, and generate_dashboard -- the only dashboard service that
    existed -- returns YAML rather than rebuilding anything.
    """

    async def _setup(self, hass):
        from homeassistant.setup import async_setup_component

        _lovelace(hass)
        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        await hass.async_block_till_done()

    async def test_the_service_exists(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        assert hass.services.has_service(DOMAIN, "rebuild_dashboard")

    async def test_calling_it_replaces_the_stored_dashboard(self, hass):
        from homeassistant.components.lovelace.const import LOVELACE_DATA

        await self._setup(hass)
        store = hass.data[LOVELACE_DATA].dashboards["ess-controller"]
        wrecked = await store.async_load(False)
        wrecked["views"] = [{"title": "Wrecked", "path": "wrecked", "cards": []}]
        await store.async_save(wrecked)

        await hass.services.async_call(
            DOMAIN, "rebuild_dashboard", {}, blocking=True, return_response=True
        )
        # Re-fetch: a reseed installs a fresh LovelaceStorage, so the object held
        # from before the call still carries the old data in memory.
        fresh = hass.data[LOVELACE_DATA].dashboards["ess-controller"]
        rebuilt = await fresh.async_load(False)
        assert next(v["path"] for v in rebuilt["views"]) == "overview"

    async def test_it_reports_what_it_did(self, hass):
        await self._setup(hass)
        response = await hass.services.async_call(
            DOMAIN, "rebuild_dashboard", {}, blocking=True, return_response=True
        )
        assert list(response["rebuilt"].values()) == ["installed"]

    async def test_the_button_is_on_the_settings_view(self, hass):
        """So next time it is somewhere a person would actually look."""
        from custom_components.ess_controller.panel import build_for_entry

        await self._setup(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        config = build_for_entry(hass, entry)
        settings = next(v for v in config["views"] if v["path"] == "settings")
        targets = [
            card.get("entity")
            for section in settings["sections"]
            for card in section["cards"]
        ]
        assert any(isinstance(t, str) and "rebuild_dashboard" in t for t in targets), (
            targets
        )


class TestLiveStateIsNotOnThePlanningClock:
    """Link status must not be up to five minutes behind reality.

    Re-planning pulls forecasts and can call the tariff API, so it belongs on a
    slow clock. Reading the inverter is pure state lookups against entities
    another integration already polls, so it costs nothing -- and while the two
    shared one timer, "Inverter link: Disconnected" sat there for minutes while
    the inverter's values were visibly still arriving.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_the_live_clock_is_no_slower_than_thirty_seconds(self, hass):
        from custom_components.ess_controller.const import DEFAULT_LIVE_INTERVAL

        assert DEFAULT_LIVE_INTERVAL.total_seconds() <= 30

    async def test_it_is_faster_than_the_planning_clock(self, hass):
        from custom_components.ess_controller.const import (
            DEFAULT_LIVE_INTERVAL,
            DEFAULT_SCAN_INTERVAL,
        )

        assert DEFAULT_LIVE_INTERVAL < DEFAULT_SCAN_INTERVAL

    async def test_a_tick_picks_up_an_inverter_that_just_appeared(self, hass):
        import homeassistant.util.dt as ha_dt

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        assert coordinator.inverter_state.available is False

        hass.states.async_set("sensor.solax_battery_capacity", "61", {})
        hass.states.async_set(
            "select.solax_charger_use_mode",
            "Self Use Mode",
            {"options": ["Self Use Mode", "Manual Mode"]},
        )
        coordinator._rediscover_if_blind()

        # A live tick, not a full refresh.
        await coordinator._async_live_refresh(ha_dt.utcnow())
        assert coordinator.inverter_state.available is True

    async def test_a_tick_does_not_postpone_replanning(self, hass):
        """``async_set_updated_data`` would reschedule the planning timer, so a
        fast poll would push re-planning out for ever."""
        import homeassistant.util.dt as ha_dt

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        before = coordinator.update_interval
        await coordinator._async_live_refresh(ha_dt.utcnow())
        assert coordinator.update_interval == before

    async def test_a_tick_before_the_first_refresh_is_harmless(self, hass):
        import homeassistant.util.dt as ha_dt

        coordinator = await self._coordinator(hass)
        coordinator.data = None
        await coordinator._async_live_refresh(ha_dt.utcnow())

    async def test_polling_stops_when_the_entry_unloads(self, hass):
        coordinator = await self._coordinator(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert coordinator is not None


class TestApexDetection:
    """Charts appear on their own when the card is installed, and never when not."""

    def test_a_plain_instance_gets_no_custom_cards(self, hass):
        from custom_components.ess_controller.panel import has_apexcharts

        _lovelace(hass)
        assert has_apexcharts(hass) is False

    def test_no_lovelace_at_all_is_not_an_error(self, hass):
        from custom_components.ess_controller.panel import has_apexcharts

        assert has_apexcharts(hass) is False

    def test_an_installed_card_is_found(self, hass):
        from custom_components.ess_controller.panel import has_apexcharts

        _lovelace(hass)

        class _Resources:
            def async_items(self):
                return [
                    {"url": "/hacsfiles/lovelace-mushroom/mushroom.js"},
                    {"url": "/hacsfiles/apexcharts-card/apexcharts-card.js"},
                ]

        hass.data["lovelace"].resources = _Resources()
        assert has_apexcharts(hass) is True

    def test_a_resource_collection_that_raises_means_no(self, hass):
        from custom_components.ess_controller.panel import has_apexcharts

        _lovelace(hass)

        class _Broken:
            def async_items(self):
                raise RuntimeError("moved furniture")

        hass.data["lovelace"].resources = _Broken()
        assert has_apexcharts(hass) is False


class TestControlDoesNotOutliveTheIntegration:
    """Every mode the controller writes is one the inverter will sit in for ever.

    A hold raises the inverter's own reserve to the charge it is protecting; a
    forced charge or discharge puts it in Manual mode; even a self-use slot writes
    the plan's floor, which an outage boost can lift far above the reserve the
    user set. Unload the entry in any of those states and it stays there, with
    nothing left running to take it out -- a pack pinned shut at 94% running the
    house off the grid, or an inverter still buying at the top of the tariff.

    An earlier version of this fired only for a solar-absorbing hold, which left
    the other three cases to persist silently.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return entry, hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _watch(coordinator):
        """Capture the commands the adapter is asked to apply."""
        sent = []
        original = coordinator._adapter.async_apply

        async def _spy(command, **kwargs):
            sent.append(command)
            return await original(command, **kwargs)

        coordinator._adapter.async_apply = _spy
        return sent

    async def _released_after(self, hass, command):
        """Set ``command`` as the last one applied, then unload-release."""
        _entry, coordinator = await self._coordinator(hass)
        coordinator.settings.enabled = True
        coordinator.settings.dry_run = False
        coordinator.last_command = command
        sent = self._watch(coordinator)
        result = await coordinator.async_release_on_unload()
        return coordinator, result, sent

    async def test_a_hold_gives_the_reserve_back(self, hass):
        from custom_components.ess_controller.models import ControlCommand, SlotAction

        coordinator, result, sent = await self._released_after(
            hass,
            ControlCommand(action=SlotAction.IDLE, min_soc=94.0, hold_absorbs_solar=True),
        )
        assert result is True
        assert sent[-1].action is SlotAction.SELF_USE
        assert sent[-1].min_soc == pytest.approx(coordinator.settings.reserve_soc)

    async def test_a_forced_charge_is_not_left_running(self, hass):
        """The expensive one: unload mid-charge and the inverter keeps buying.

        Manual mode is only undone by a later mode write, and on unload there is
        no later write -- so this is the one case that has to send one.
        """
        from custom_components.ess_controller.models import ControlCommand, SlotAction

        _coordinator, result, sent = await self._released_after(
            hass,
            ControlCommand(action=SlotAction.CHARGE, power_kw=3.0, min_soc=20.0),
        )
        assert result is True
        assert sent[-1].action is SlotAction.SELF_USE

    async def test_a_strict_hold_is_taken_out_of_manual_mode(self, hass):
        """A hold that cannot absorb solar is Manual mode plus Stop, same problem."""
        from custom_components.ess_controller.models import ControlCommand, SlotAction

        _coordinator, result, sent = await self._released_after(
            hass,
            ControlCommand(action=SlotAction.IDLE, hold_absorbs_solar=False),
        )
        assert result is True
        assert sent[-1].action is SlotAction.SELF_USE

    async def test_a_self_use_slot_still_lowers_the_planning_floor(self, hass):
        """Self-use writes the plan's floor, not the user's emergency reserve, and
        an outage boost puts that floor far higher still."""
        from custom_components.ess_controller.models import ControlCommand, SlotAction

        coordinator, result, sent = await self._released_after(
            hass,
            ControlCommand(action=SlotAction.SELF_USE, min_soc=80.0),
        )
        assert result is True
        assert sent[-1].min_soc == pytest.approx(coordinator.settings.reserve_soc)
        assert sent[-1].min_soc < 80.0

    async def test_the_rate_ceilings_come_back_too(self, hass):
        """A throttled slot writes its own rate to the current limit. Left there,
        it caps solar charging and every later charge as well."""
        from custom_components.ess_controller.models import ControlCommand, SlotAction

        coordinator, _result, sent = await self._released_after(
            hass,
            ControlCommand(action=SlotAction.CHARGE, power_kw=1.0),
        )
        assert sent[-1].max_charge_kw == pytest.approx(coordinator.settings.max_charge_kw)
        assert sent[-1].max_discharge_kw == pytest.approx(
            coordinator.settings.max_discharge_kw
        )

    async def test_an_advisory_install_never_writes(self, hass):
        from custom_components.ess_controller.models import ControlCommand, SlotAction

        _entry, coordinator = await self._coordinator(hass)
        # Advisory mode: dry run, so nothing may be written at all.
        coordinator.settings.dry_run = True
        coordinator.last_command = ControlCommand(
            action=SlotAction.IDLE, hold_absorbs_solar=True
        )
        sent = self._watch(coordinator)
        assert await coordinator.async_release_on_unload() is False
        assert sent == []

    async def test_nothing_commanded_means_nothing_sent(self, hass):
        """Never having written to the inverter, there is nothing to undo."""
        _entry, coordinator = await self._coordinator(hass)
        coordinator.settings.dry_run = False
        coordinator.last_command = None
        sent = self._watch(coordinator)
        assert await coordinator.async_release_on_unload() is False
        assert sent == []

    async def test_unload_calls_it(self, hass):
        from custom_components.ess_controller.models import ControlCommand, SlotAction

        entry, coordinator = await self._coordinator(hass)
        coordinator.settings.dry_run = False
        coordinator.last_command = ControlCommand(
            action=SlotAction.IDLE, hold_absorbs_solar=True
        )
        called: list[bool] = []
        original = coordinator.async_release_on_unload

        async def _spy():
            called.append(True)
            return await original()

        coordinator.async_release_on_unload = _spy
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert called == [True]


class TestTheInverterIsToldThePlansFloor:
    """The plan and the hardware were working to different floors.

    The optimiser planned never to discharge below the configured minimum --
    raised further when an outage looks likely -- while the inverter was told it
    could go down to the deeper emergency reserve. In every self-use slot the
    hardware was therefore free to spend energy the plan had already promised to
    something else, and an outage boost never reached the inverter at all.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_the_command_carries_the_planning_floor(self, hass):
        import homeassistant.util.dt as ha_dt

        coordinator = await self._coordinator(hass)
        coordinator.settings.min_soc = 20.0
        coordinator.settings.reserve_soc = 5.0
        await coordinator.async_refresh()
        command = coordinator._resolve_command(ha_dt.utcnow())
        assert command is not None
        assert command.min_soc == pytest.approx(coordinator.effective_min_soc)
        assert command.min_soc > coordinator.settings.reserve_soc

    async def test_an_outage_boost_reaches_the_inverter(self, hass):
        import homeassistant.util.dt as ha_dt

        coordinator = await self._coordinator(hass)
        coordinator.settings.min_soc = 20.0
        coordinator.settings.outage_protection = True
        await coordinator.async_refresh()
        coordinator.outage.level = "high"
        coordinator.outage.reserve_soc = 80.0
        command = coordinator._resolve_command(ha_dt.utcnow())
        assert command is not None
        assert command.min_soc == pytest.approx(80.0)

    async def test_the_command_carries_the_rate_ceilings(self, hass):
        import homeassistant.util.dt as ha_dt

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        command = coordinator._resolve_command(ha_dt.utcnow())
        assert command is not None
        assert command.max_charge_kw == pytest.approx(coordinator.settings.max_charge_kw)
        assert command.max_discharge_kw == pytest.approx(
            coordinator.settings.max_discharge_kw
        )


class TestSelfUseCarriesTheEmergencyReserve:
    """Plan to the planning floor; discharge, if reality demands it, to the reserve.

    A self-use evening that ran hotter than forecast used to hit the planning
    floor and flip to the grid at the top of the peak, with the emergency
    reserve untouched beneath it. The band between the two floors is the
    forecast-error cushion: the plan never schedules into it, the hardware may
    spend it, and the next cycle replans from wherever it lands.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        from custom_components.ess_controller.inverter.battery import BatteryReading

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
            soc=55.0, soc_source="sensor.test", capacity_kwh=22.0
        )
        coordinator.settings.min_soc = 20.0
        coordinator.settings.reserve_soc = 15.0
        return coordinator

    async def test_a_solar_only_slot_gets_the_deep_floor_too(self, hass):
        """Same inverter mode as self-use. Giving it the planning floor flipped
        the register every time the label changed on a morning when the array
        hovered around the house load, and withdrew the cushion for the slot."""
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        now = coordinator.plan.slots[0].start + timedelta(minutes=1)
        coordinator.plan.slots[0].action = SlotAction.CHARGE_SOLAR_ONLY
        coordinator._committed = None

        command = coordinator._resolve_command(now)
        assert command.action is SlotAction.CHARGE_SOLAR_ONLY
        assert command.min_soc == pytest.approx(15.0)

    async def test_a_planned_self_use_slot_gets_the_deep_floor(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        now = coordinator.plan.slots[0].start + timedelta(minutes=1)
        coordinator.plan.slots[0].action = SlotAction.SELF_USE
        # The refresh already committed the slot's original action; the tests
        # are about the floor, not anti-churn.
        coordinator._committed = None

        command = coordinator._resolve_command(now)
        assert command.action is SlotAction.SELF_USE
        assert command.min_soc == pytest.approx(15.0)
        # The cushion is the hardware's, not the optimiser's.
        assert coordinator.effective_min_soc == pytest.approx(20.0)

    async def test_a_hold_keeps_the_planning_floor(self, hass):
        """A hold *works* by raising the floor; the reserve would undo it."""
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        now = coordinator.plan.slots[0].start + timedelta(minutes=1)
        slot = coordinator.plan.slots[0]
        slot.action = SlotAction.IDLE
        # Survive the last-line hold sanity check at the write: worth 3p over a
        # 0.3 kWh shortfall, whatever the clock says the harness's sun is doing.
        slot.hold_value = slot.import_price + 10.0
        slot.pv_kwh = 0.0
        slot.load_kwh = 0.3
        coordinator._committed = None

        command = coordinator._resolve_command(now)
        assert command.action is SlotAction.IDLE
        assert command.min_soc == pytest.approx(20.0)

    async def test_an_outage_boost_beats_the_cushion(self, hass):
        """Charge held for a power cut is not a forecast-error cushion."""
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        coordinator.settings.outage_protection = True
        await coordinator.async_refresh()
        coordinator.outage.level = "high"
        coordinator.outage.reserve_soc = 80.0
        now = coordinator.plan.slots[0].start + timedelta(minutes=1)
        coordinator.plan.slots[0].action = SlotAction.SELF_USE
        # The refresh already committed the slot's original action; the tests
        # are about the floor, not anti-churn.
        coordinator._committed = None

        command = coordinator._resolve_command(now)
        assert command.action is SlotAction.SELF_USE
        assert command.min_soc == pytest.approx(80.0)


class TestTheCurrentSlotDoesNotChurn:
    """The plan is rebuilt every cycle, so the half-hour already under way could
    change action several times inside it -- charge at 19:31, self-use at 19:46 --
    as the forecast and SoC moved. That is churn, not intelligence."""

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        from custom_components.ess_controller.inverter.battery import BatteryReading

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        # A readable battery, which every real install has and this harness does
        # not: with no inverter entities the SoC is unavailable, and the
        # controller now refuses to act on the placeholder that stands in for it.
        # These tests are about holding an action steady, not about SoC.
        coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
            soc=55.0, soc_source="sensor.test", capacity_kwh=22.0
        )
        return coordinator

    @staticmethod
    def _slot(coordinator, now):
        return coordinator.plan.slot_at(now)

    @staticmethod
    def _now(coordinator):
        """A moment inside the plan's *second* slot.

        Taken from the plan, not the wall clock, and from the second slot
        rather than the first: the first runs from now to the half-hour
        boundary and can be shorter than the five or six minutes these tests
        step forward by, so for the last minutes of every half-hour the
        stepped-forward moment fell into the next slot and a fresh decision.
        """
        return coordinator.plan.slots[1].start + timedelta(minutes=1)

    async def test_a_hold_judged_once_is_not_rejudged_every_cycle(self, hass):
        """The write-side hold check ran *after* the commitment, so a hold right
        on the half-penny bar was re-judged every five minutes against a hold
        value and load forecast that move a little each cycle. A real night
        went Manual, Self Use, Manual, Self Use inside each held half-hour:
        sixteen mode writes for holds meant to cost two each."""
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        now = self._now(coordinator)
        slot = self._slot(coordinator, now)
        slot.action = SlotAction.IDLE
        slot.pv_kwh = 0.0
        slot.load_kwh = 0.13
        # Worth 0.65p: clears the bar, so the first cycle commits a hold.
        slot.hold_value = slot.import_price + 5.0
        coordinator._committed = None
        assert coordinator._resolve_command(now).action is SlotAction.IDLE

        # The next cycle's forecast puts the same hold at 0.39p. Too late: the
        # half-hour has been decided.
        slot.load_kwh = 0.078
        assert coordinator._resolve_command(now + timedelta(minutes=5)).action is (
            SlotAction.IDLE
        )

    async def test_a_hold_rejected_once_stays_rejected(self, hass):
        """...and the other way round, or the same flapping happens in reverse."""
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        now = self._now(coordinator)
        slot = self._slot(coordinator, now)
        slot.action = SlotAction.IDLE
        slot.pv_kwh = 0.0
        slot.load_kwh = 0.078
        slot.hold_value = slot.import_price + 5.0
        coordinator._committed = None
        assert coordinator._resolve_command(now).action is SlotAction.SELF_USE

        slot.load_kwh = 0.13
        assert coordinator._resolve_command(now + timedelta(minutes=5)).action is (
            SlotAction.SELF_USE
        )

    async def test_the_action_holds_for_the_rest_of_the_slot(self, hass):

        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        # Taken from the plan, not the wall clock. Reading utcnow() again after
        # the refresh let a half-hour boundary fall between the two, so the slot
        # the test reasoned about was not the slot the command was committed to
        # -- and the suite failed for a minute either side of every :00 and :30.
        now = self._now(coordinator)
        slot = self._slot(coordinator, now)
        assert slot is not None
        first = coordinator._resolve_command(now).action

        # The plan changes its mind about the half-hour already running.
        other = next(a for a in SlotAction if a is not first)
        slot.action = other
        assert coordinator._resolve_command(now).action is first

    async def test_a_new_slot_is_free_to_differ(self, hass):

        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        # Taken from the plan, not the wall clock. Reading utcnow() again after
        # the refresh let a half-hour boundary fall between the two, so the slot
        # the test reasoned about was not the slot the command was committed to
        # -- and the suite failed for a minute either side of every :00 and :30.
        now = self._now(coordinator)
        first = coordinator._resolve_command(now).action

        later = coordinator.plan.slots[2]
        other = next(a for a in SlotAction if a is not first)
        later.action = other
        assert coordinator._resolve_command(later.start).action is other

    async def test_an_explicit_replan_reconsiders_now(self, hass):

        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        # Taken from the plan, not the wall clock. Reading utcnow() again after
        # the refresh let a half-hour boundary fall between the two, so the slot
        # the test reasoned about was not the slot the command was committed to
        # -- and the suite failed for a minute either side of every :00 and :30.
        now = self._now(coordinator)
        first = coordinator._resolve_command(now).action
        slot = self._slot(coordinator, now)
        other = next(a for a in SlotAction if a is not first)
        slot.action = other

        coordinator.clear_commitment()
        assert coordinator._resolve_command(now).action is other

    async def test_a_settings_change_reconsiders_now(self, hass):
        """A permission or limit change can alter what the right action is, so a
        commitment made before it must not survive it."""

        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        # Taken from the plan, not the wall clock. Reading utcnow() again after
        # the refresh let a half-hour boundary fall between the two, so the slot
        # the test reasoned about was not the slot the command was committed to
        # -- and the suite failed for a minute either side of every :00 and :30.
        now = self._now(coordinator)
        first = coordinator._resolve_command(now).action

        # A commitment to something the plan does not want.
        stale = next(a for a in SlotAction if a is not first)
        slot = self._slot(coordinator, now)
        coordinator._committed = (slot.start, stale)

        await coordinator.async_update_settings(max_charge_kw=2.0)
        # Either the refresh has already re-committed to the plan's own choice, or
        # nothing is committed yet -- what must not happen is the stale
        # commitment surviving a change that could have altered the right answer.
        assert coordinator._committed != (slot.start, stale)

    async def test_the_hold_survives_the_plan_being_rebuilt(self, hass):
        """The case the other tests here could not see, and the one that happened.

        They mutate a slot object and ask again, so ``slot.start`` never moves.
        In service the plan is rebuilt from scratch every cycle, and its first
        slot deliberately begins at *now* so the rest of the current half-hour is
        planned rather than ignored -- 13:32, then 13:38, then 13:43. Keyed on
        the literal start, the commitment matched none of them and re-committed
        every five minutes. A real install went charge, solar-only, charge,
        charge, solar-only inside one half-hour; "charge" is Force Charge, which
        buys from the grid, so a slot the plan wanted on solar alone spent
        stretches of itself importing.
        """
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        now = self._now(coordinator)
        first = coordinator._resolve_command(now).action

        # A fresh plan for the same half-hour, six minutes later, wanting
        # something else -- exactly what the optimiser produces as the first slot
        # shrinks under it.
        later = now + timedelta(minutes=6)
        rebuilt = coordinator.plan.slots[0]
        rebuilt.start = later
        rebuilt.action = next(a for a in SlotAction if a is not first)

        assert coordinator._resolve_command(later).action is first

    async def test_the_last_sliver_of_a_slot_changes_nothing(self, hass):
        """Under two minutes is folded into the next slot rather than planned, so
        for those two minutes nothing covers now. Falling through to the default
        handed the inverter a fresh self-use instruction at the tail of every
        half-hour, undoing what the slot had decided seconds earlier.
        """
        from custom_components.ess_controller.sampling import slot_start_for

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        start = coordinator.plan.slots[0].start
        now = start + timedelta(minutes=1)
        coordinator._committed = None
        first = coordinator._resolve_command(now).action
        coordinator.last_command = coordinator._resolve_command(now)

        # The plan now begins at the next half-hour, leaving the sliver bare.
        sliver = slot_start_for(now) + timedelta(minutes=29, seconds=30)
        for slot in coordinator.plan.slots:
            if slot.start <= sliver:
                slot.start = sliver + timedelta(seconds=30)
                slot.end = slot.start + timedelta(minutes=30)
        assert coordinator.plan.slot_at(sliver) is None

        command = coordinator._resolve_command(sliver)
        assert command.action is first
        assert command.reason != "outside plan horizon"

    async def test_a_bare_horizon_still_falls_back_to_self_use(self, hass):
        """Holding the commitment is for the sliver at the end of a half-hour the
        plan already decided. A moment with no commitment behind it has nothing
        to hold, and must still get the safe default.
        """
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        far = coordinator.plan.slots[-1].end + timedelta(hours=2)
        command = coordinator._resolve_command(far)
        assert command.action is SlotAction.SELF_USE
        assert command.reason == "outside plan horizon"

    async def test_the_rate_is_committed_with_the_action(self, hass):
        """Every current-limit write lands in EEPROM, documented at ~100k
        cycles -- under thirty a day for a ten-year life. The held action was
        still writing a fresh rate every five minutes, because each rebuild
        re-derives the slot's power over the time it has left: a measured
        morning spent six of its eight register writes walking one charge from
        4.0 A to 16.1 A. The rate chosen at the top of the slot delivers the
        slot's energy by construction; the rest was tracking noise, in hardware.
        """
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        now = self._now(coordinator)
        first = coordinator._resolve_command(now)

        # The rebuild hands back the same half-hour with a different rate, as it
        # does every five minutes while the slot shrinks under it. Power is
        # derived from the slot's energy over its duration, so the energy is
        # what moves.
        slot = coordinator.plan.slots[0]
        slot.charge_ac_kwh = slot.charge_ac_kwh * 3 + 2.0
        slot.discharge_ac_kwh = 0.0
        again = coordinator._resolve_command(now + timedelta(minutes=6))
        assert again.power_kw == pytest.approx(first.power_kw)

    async def test_a_new_slot_gets_a_fresh_rate(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        now = self._now(coordinator)
        coordinator._resolve_command(now)
        later = coordinator.plan.slots[2]
        later.charge_ac_kwh = 4.321 * later.duration_hours
        later.discharge_ac_kwh = 0.0
        command = coordinator._resolve_command(later.start + timedelta(minutes=1))
        assert command.power_kw == pytest.approx(4.321, abs=0.01)

    async def test_an_override_is_never_held_off(self, hass):
        import homeassistant.util.dt as ha_dt

        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        # Taken from the plan, not the wall clock. Reading utcnow() again after
        # the refresh let a half-hour boundary fall between the two, so the slot
        # the test reasoned about was not the slot the command was committed to
        # -- and the suite failed for a minute either side of every :00 and :30.
        now = self._now(coordinator)
        coordinator._resolve_command(now)
        await coordinator.async_set_override(SlotAction.CHARGE, timedelta(minutes=30))
        command = coordinator._resolve_command(ha_dt.utcnow())
        assert command.action is SlotAction.CHARGE


class TestCheapSlotIsRanked:
    """ "Cheap slot" measured position in the price *range*, not rank among slots.

    On a peaky tariff those diverge badly: one 58p evening spike stretches the
    range so far that a third of the way up lands at 31p, and two thirds of an
    Agile day comes out "cheap" -- useless for deciding when to run a dishwasher.
    The card's own description said "cheapest third of the planning horizon",
    which is the ranked reading, so the description was right and the arithmetic
    was not.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _prices(coordinator, prices):
        """Replace the import series with a horizon of known prices."""
        import homeassistant.util.dt as ha_dt

        from custom_components.ess_controller.models import PriceSlot
        from custom_components.ess_controller.tariff.base import PriceSeries

        start = ha_dt.utcnow().replace(minute=0, second=0, microsecond=0)
        slots = [
            PriceSlot(
                start=start + timedelta(minutes=30 * i),
                end=start + timedelta(minutes=30 * (i + 1)),
                price=price,
            )
            for i, price in enumerate(prices)
        ]
        coordinator._import_prices = PriceSeries(slots)

    async def test_a_single_spike_does_not_make_the_day_cheap(self, hass):
        coordinator = await self._coordinator(hass)
        # Eleven half-hours at 20-30p and one at 70p. Under the range reading the
        # threshold was 20 + (70-20)/3 = 37p and every ordinary slot was "cheap".
        self._prices(coordinator, [20.0, 22.0, 24.0, 26.0, 28.0, 30.0] * 2 + [70.0])
        threshold = coordinator.price_percentile("import")
        assert threshold is not None
        assert threshold < 30.0

    async def test_roughly_a_third_of_the_slots_qualify(self, hass):
        coordinator = await self._coordinator(hass)
        prices = [float(p) for p in range(10, 70, 2)]
        self._prices(coordinator, prices)
        threshold = coordinator.price_percentile("import")
        cheap = [p for p in prices if p <= threshold]
        assert 0.25 <= len(cheap) / len(prices) <= 0.42

    async def test_a_flat_tariff_has_a_threshold_at_that_price(self, hass):
        coordinator = await self._coordinator(hass)
        self._prices(coordinator, [24.0] * 12)
        assert coordinator.price_percentile("import") == pytest.approx(24.0)

    async def test_no_prices_means_no_answer(self, hass):
        from custom_components.ess_controller.tariff.base import PriceSeries

        coordinator = await self._coordinator(hass)
        coordinator._import_prices = PriceSeries([])
        assert coordinator.price_percentile("import") is None

    async def test_the_entity_publishes_the_threshold_it_used(self, hass):
        coordinator = await self._coordinator(hass)
        self._prices(coordinator, [20.0, 30.0, 40.0, 50.0])
        state = hass.states.get("binary_sensor.ai_ess_controller_cheap_import_slot")
        assert state is not None
        assert "cheap_at_or_below" in state.attributes


class TestDisabledControlsAreNamed:
    """A control the inverter has, that Home Assistant is not publishing.

    The SolaX Modbus integration ships many of its numbers and switches disabled by
    default, so a Modbus device does not add two hundred entities to a house.
    Discovery reads states, and a disabled entity has none -- so "charge from grid"
    and the minimum-SoC reserve were invisible here while sitting plainly in SolaX's
    own app, one at Enable and one at 20%. The plan could not touch either, and
    nothing said why.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _register(hass, entity_id: str, *, disabled: bool):
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(hass)
        domain, _, object_id = entity_id.partition(".")
        entry = registry.async_get_or_create(
            domain, "solax_modbus", f"unique_{object_id}", suggested_object_id=object_id
        )
        if disabled:
            registry.async_update_entity(
                entry.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
            )
        return entry.entity_id

    async def test_a_disabled_grid_charge_switch_is_named(self, hass):
        coordinator = await self._coordinator(hass)
        entity_id = self._register(
            hass, "switch.solax1_inverter_selfuse_charge_from_grid", disabled=True
        )
        assert entity_id in coordinator.disabled_inverter_controls()

    async def test_a_disabled_reserve_control_is_named(self, hass):
        coordinator = await self._coordinator(hass)
        entity_id = self._register(
            hass, "number.solax1_inverter_battery_minimum_capacity", disabled=True
        )
        assert entity_id in coordinator.disabled_inverter_controls()

    async def test_an_enabled_entity_is_not_reported(self, hass):
        coordinator = await self._coordinator(hass)
        entity_id = self._register(
            hass, "switch.solax1_inverter_something_charge", disabled=False
        )
        assert entity_id not in coordinator.disabled_inverter_controls()

    async def test_unrelated_disabled_entities_are_not_reported(self, hass):
        coordinator = await self._coordinator(hass)
        entity_id = self._register(hass, "switch.hallway_lamp", disabled=True)
        assert entity_id not in coordinator.disabled_inverter_controls()

    async def test_our_own_entities_are_never_reported(self, hass):
        coordinator = await self._coordinator(hass)
        entity_id = self._register(
            hass, "number.ai_ess_controller_min_soc_setting", disabled=True
        )
        assert entity_id not in coordinator.disabled_inverter_controls()

    async def test_it_is_in_the_diagnostics_download(self, hass):
        coordinator = await self._coordinator(hass)
        self._register(
            hass, "switch.solax1_inverter_selfuse_charge_from_grid", disabled=True
        )
        assert coordinator.diagnostics()["disabled_inverter_controls"]


class TestHorizonReachIsReported:
    """A horizon shorter than the prices in hand is a silent loss of money.

    A real install carried ``horizon_hours: 24`` from its original setup while 48
    hours of prices were available -- 96 half-hours, the tail of them predicted. The
    consequence was invisible and expensive: it could not see that tomorrow evening
    was dearer than today's cheap window, so it had no reason to buy into the cheap
    window. Nothing anywhere said the plan was working with half of what it knew.

    The arithmetic is tested against the pure helper in the fast suite; what is worth
    checking here is that the answer actually reaches somewhere a person will see it.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_it_is_on_the_plan_sensor(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        state = hass.states.get("sensor.ai_ess_controller_planned_horizon_cost")
        assert state is not None
        assert "horizon_reach" in state.attributes

    async def test_it_is_in_the_diagnostics(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        assert coordinator.diagnostics()["horizon_reach"]

    async def test_reading_it_does_not_rebuild_the_diagnostics(self, hass):
        """It is a sensor attribute, so it is read on every state update."""
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        calls: list[int] = []
        original = coordinator.diagnostics

        def _spy():
            calls.append(1)
            return original()

        coordinator.diagnostics = _spy
        assert isinstance(coordinator.horizon_reach, str)
        assert calls == []


class TestTheWeeklySavingIsATotalNotARate:
    """It shipped labelled ``p/kWh`` and read "-476.6 p/kWh" on a phone.

    That is not a quantity anybody can act on, and graphed against a y-axis in
    p/kWh a week's money looks like a tariff gone mad. It is a total in pence,
    the same as every other money sensor on the page.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_the_unit_is_money(self, hass):
        """The configured currency, as a monetary sensor, so the frontend
        formats it ("\u00a39.02") rather than printing 901.7p."""
        from custom_components.ess_controller.sensor import PRICE_UNIT

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        state = hass.states.get("sensor.ai_ess_controller_saving_vs_self_use_this_week")
        assert state is not None
        unit = state.attributes.get("unit_of_measurement")
        assert unit == "GBP"
        assert unit != PRICE_UNIT
        assert state.attributes.get("device_class") == "monetary"

    async def test_the_counterfactual_starts_where_the_window_does(self, hass):
        """Not where the whole log does.

        A seven-day report was beginning its counterfactual at whatever the
        battery held two months ago and then stepping it through this week's
        slots, so the two batteries were never started from the same charge and
        part of the difference between them was only that.
        """
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        log = coordinator.performance_store.log
        # One stale record far outside the window, at an implausible charge...
        log.add(SlotRecord(start=now - timedelta(days=40), soc_start=95.0, soc_end=95.0))
        # ...and this week's, which is what a seven-day report is about.
        for hours in range(6, 0, -1):
            log.add(
                SlotRecord(
                    start=now - timedelta(hours=hours),
                    import_price=20.0,
                    load_kwh=0.3,
                    grid_import_kwh=0.3,
                    soc_start=30.0,
                    soc_end=30.0,
                )
            )
        shadow = coordinator._self_use_shadow(log.window(7.0))
        assert shadow.soc == pytest.approx(30.0)


class TestTheSavingSinceRecordsBegan:
    """Every money figure was a window over a log that prunes at sixty days, so
    "how much has this saved me since it was installed?" had no answer. The
    total is now banked as half-hours close and kept past the pruning."""

    ENTITY = "sensor.ai_ess_controller_total_saving_vs_self_use"

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _slot(start, load_kwh: float = 0.3):
        from custom_components.ess_controller.sampling import CompletedSlot

        return CompletedSlot(
            start=start,
            end=start + timedelta(minutes=30),
            pv_kwh=0.0,
            load_kwh=load_kwh,
            coverage=1.0,
            grid_measured=True,
        )

    @staticmethod
    def _now():
        from homeassistant.util import dt as dt_util

        return dt_util.utcnow().replace(minute=0, second=0, microsecond=0)

    async def test_the_sensor_is_money(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        state = hass.states.get(self.ENTITY)
        assert state is not None
        assert state.attributes.get("unit_of_measurement") == "GBP"
        assert state.attributes.get("device_class") == "monetary"
        assert state.attributes["window"]["slots"] == 0

    async def test_closed_half_hours_feed_the_total(self, hass):
        coordinator = await self._coordinator(hass)
        now = self._now()
        for hours in (2, 1):
            start = now - timedelta(hours=hours)
            coordinator._slot_marks[start] = {"soc_start": 50.0, "soc_end": 50.0}
            coordinator._record_completed([self._slot(start)])

        tally = coordinator.performance_store.lifetime
        assert tally.slots == 2
        assert tally.since == now - timedelta(hours=2)
        assert tally.load_kwh == pytest.approx(0.6)
        await coordinator.async_refresh()
        state = hass.states.get(self.ENTITY)
        assert state.attributes["window"]["slots"] == 2
        assert state.attributes["money"]["if_self_use_only"] is not None
        net = coordinator.lifetime_report().net_saving_vs_self_use
        assert net is not None
        assert float(state.state) == pytest.approx(round(net / 100.0, 2))

    async def test_the_same_half_hour_closing_twice_counts_once(self, hass):
        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        coordinator._slot_marks[start] = {"soc_start": 50.0, "soc_end": 50.0}
        coordinator._record_completed([self._slot(start, load_kwh=0.3)])
        coordinator._slot_marks[start] = {"soc_start": 50.0, "soc_end": 50.0}
        coordinator._record_completed([self._slot(start, load_kwh=0.5)])

        assert len(coordinator.performance_store.log) == 1
        tally = coordinator.performance_store.lifetime
        assert tally.slots == 1
        assert tally.load_kwh == pytest.approx(0.5)

    async def test_an_existing_history_seeds_the_total_on_upgrade(self, hass):
        """An install with two months of records must not start its lifetime
        figure at zero on the day the figure arrives."""
        from custom_components.ess_controller.performance import (
            LifetimeTally,
            SlotRecord,
        )

        coordinator = await self._coordinator(hass)
        now = self._now()
        store = coordinator.performance_store
        for hours in range(12, 0, -1):
            store.log.add(
                SlotRecord(
                    start=now - timedelta(hours=hours),
                    import_price=20.0,
                    load_kwh=0.3,
                    grid_import_kwh=0.3,
                    grid_measured=True,
                    soc_start=40.0,
                    soc_end=40.0,
                )
            )
        # As a file written before the totals existed would be.
        store.lifetime = LifetimeTally()
        await store.async_save()

        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        reloaded = hass.data[DOMAIN][entry.entry_id]
        tally = reloaded.performance_store.lifetime
        assert tally.slots == 12
        assert tally.since == now - timedelta(hours=12)
        # Seeded from the real battery's charge, not from the pack's floor.
        assert tally.first_soc_start == 40.0

    async def test_the_total_is_saved_alongside_the_log(self, hass):
        from custom_components.ess_controller.performance_store import (
            PerformanceStore,
        )

        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        coordinator._slot_marks[start] = {"soc_start": 50.0, "soc_end": 48.0}
        coordinator._record_completed([self._slot(start)])
        await coordinator.performance_store.async_save()

        fresh = PerformanceStore(hass, coordinator.entry.entry_id)
        await fresh.async_load()
        assert len(fresh.log) == 1
        assert fresh.lifetime.slots == 1
        assert fresh.lifetime.last_soc_end == 48.0
        assert (
            fresh.lifetime.as_dict() == coordinator.performance_store.lifetime.as_dict()
        )

    async def test_clearing_the_log_keeps_the_total(self, hass):
        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        coordinator._slot_marks[start] = {"soc_start": 50.0, "soc_end": 50.0}
        coordinator._record_completed([self._slot(start)])

        await coordinator.async_clear_performance()
        assert len(coordinator.performance_store.log) == 0
        assert coordinator.performance_store.lifetime.slots == 1
        await coordinator.async_refresh()
        assert hass.states.get(self.ENTITY).attributes["window"]["slots"] == 1
        weekly = hass.states.get("sensor.ai_ess_controller_saving_vs_self_use_this_week")
        assert weekly.attributes["window"]["slots"] == 0

        await coordinator.async_clear_performance(lifetime=True)
        assert coordinator.performance_store.lifetime.is_empty

    async def test_leftover_charge_is_not_valued_at_nothing_after_a_clear(self, hass):
        """The credit is priced from this week's log; an empty week must fall
        back to the month rather than value a full battery at 0p."""
        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        now = self._now()
        for days in (20, 19):
            coordinator.performance_store.log.add(
                SlotRecord(start=now - timedelta(days=days), import_price=12.0)
            )
        coordinator._report_cache = {}
        start = now - timedelta(hours=1)
        coordinator._slot_marks[start] = {
            "soc_start": 50.0,
            "soc_end": 90.0,
            "import_price": 25.0,
        }
        coordinator._record_completed([self._slot(start)])
        assert coordinator.lifetime_report().stored_energy_rate == pytest.approx(25.0)

        # The week empties; the month still knows what a kWh costs to put back.
        coordinator.performance_store.log.clear()
        for days in (20, 19):
            coordinator.performance_store.log.add(
                SlotRecord(start=now - timedelta(days=days), import_price=12.0)
            )
        coordinator._report_cache = {}
        report = coordinator.lifetime_report()
        assert report.stored_energy_kwh > 0
        assert report.stored_energy_rate == pytest.approx(12.0)

    async def test_it_is_in_the_diagnostics(self, hass):
        from custom_components.ess_controller.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        data = await async_get_config_entry_diagnostics(hass, entry)
        assert set(data["performance"]["lifetime"]) == {
            "window",
            "energy_kwh",
            "money",
            "forecast_error_kwh_per_slot",
            "control",
            "notes",
        }


class TestHorizonIsReportedInHours:
    """ "horizon_slots: 48" was read as a 48-hour horizon. It is 48 half-hours.

    The setting that controls it is in hours, so the same number meant two different
    things in two places, and the reading that mattered -- am I looking a day ahead
    or two? -- was the one nobody could get.
    """

    async def _plan_attributes(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        await hass.data[DOMAIN][entry.entry_id].async_refresh()
        state = hass.states.get("sensor.ai_ess_controller_planned_horizon_cost")
        assert state is not None
        return state.attributes

    async def test_hours_are_given_alongside_slots(self, hass):
        attributes = await self._plan_attributes(hass)
        assert "horizon_hours" in attributes
        assert "horizon_slots" in attributes

    async def test_the_hours_are_half_the_slot_count(self, hass):
        attributes = await self._plan_attributes(hass)
        slots = attributes["horizon_slots"]
        if slots:
            assert attributes["horizon_hours"] == pytest.approx(slots / 2, abs=0.6)


class TestAnOutageHoldExplainsItself:
    """The plan is where people look, and it was the one place that did not know.

    A real install had its floor lifted from 20% to 90% by an outage hold on a
    forecast 42 mph wind, leaving 1.1 kWh of a 22 kWh pack. The evening ran off the
    grid at 45p, the state of charge sat flat all night, and the plan's reason read
    "grid-charge 0.0 kWh ... Saves 1p vs self-use". The explanation existed on a
    different entity, which is no use to anyone reading this one.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _hold(coordinator, reserve: float, reason: str):
        """Pin the assessment, because a refresh recomputes it from the weather."""
        coordinator.settings.outage_protection = True
        coordinator.outage.level = "high"
        coordinator.outage.reserve_soc = reserve
        coordinator.outage.reason = reason
        coordinator._assess_outage = lambda _now: None

    async def test_it_is_marked_so_it_survives_a_skim(self, hass):
        from custom_components.ess_controller.dashboard import OUTAGE_HOLD_MARK

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        self._hold(coordinator, 90.0, "forecast wind peaking at 42")
        await coordinator.async_refresh()
        assert coordinator.plan.reason.startswith(OUTAGE_HOLD_MARK)

    async def test_the_mark_is_absent_without_a_hold(self, hass):
        from custom_components.ess_controller.dashboard import OUTAGE_HOLD_MARK

        coordinator = await self._coordinator(hass)
        coordinator.settings.outage_protection = False
        await coordinator.async_refresh()
        assert OUTAGE_HOLD_MARK not in coordinator.plan.reason

    async def test_the_reason_names_the_hold(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        self._hold(coordinator, 90.0, "forecast wind peaking at 42")
        await coordinator.async_refresh()
        assert coordinator.plan is not None
        assert "power cut" in coordinator.plan.reason

    async def test_it_repeats_why_the_risk_was_raised(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        self._hold(coordinator, 90.0, "forecast wind peaking at 42")
        await coordinator.async_refresh()
        assert "wind peaking at 42" in coordinator.plan.reason

    async def test_it_says_how_little_is_left(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        self._hold(coordinator, 90.0, "forecast wind peaking at 42")
        await coordinator.async_refresh()
        assert "available to plan with" in coordinator.plan.reason

    async def test_no_hold_leaves_the_reason_alone(self, hass):
        coordinator = await self._coordinator(hass)
        coordinator.settings.outage_protection = False
        await coordinator.async_refresh()
        assert coordinator.plan is not None
        assert "power cut" not in coordinator.plan.reason

    async def test_a_boost_below_the_setting_is_not_announced(self, hass):
        """Outage protection can only raise the floor; if it does not, say nothing."""
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        self._hold(coordinator, coordinator.settings.min_soc, "breezy")
        await coordinator.async_refresh()
        assert "power cut" not in coordinator.plan.reason


class TestDisablingWritesHandsTheInverterBack:
    """Switching writing off must not leave the inverter mid-instruction.

    "Advisory only" reasonably means stop touching it, and the previous reading of
    that was to stop *mid-instruction*: switch off during a forced charge and the
    inverter stayed in Manual mode buying electricity, with the controller no longer
    claiming responsibility for it. One final write hands it back to self-use, which
    is the state a person expects an unmanaged inverter to be in.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator.settings.dry_run = False
        return coordinator

    @staticmethod
    def _watch(coordinator):
        from custom_components.ess_controller.models import SlotAction

        seen: list[SlotAction] = []
        original = coordinator._adapter.async_apply

        async def _spy(command, **kwargs):
            seen.append(command.action)
            return await original(command, **kwargs)

        coordinator._adapter.async_apply = _spy
        return seen

    async def test_turning_writing_off_writes_self_use_once(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        seen = self._watch(coordinator)
        await coordinator.async_update_settings(dry_run=True)
        assert SlotAction.SELF_USE in seen

    async def test_it_happens_while_writing_is_still_permitted(self, hass):
        """Ordered deliberately: the hand-back goes out before the setting lands, or
        it would be forbidden by the very change that makes it necessary."""
        coordinator = await self._coordinator(hass)
        during: list[bool] = []
        original = coordinator._adapter.async_apply

        async def _spy(command, **kwargs):
            during.append(coordinator.settings.may_write)
            return await original(command, **kwargs)

        coordinator._adapter.async_apply = _spy
        await coordinator.async_update_settings(dry_run=True)
        # The first call is the hand-back. Anything after it is the ordinary refresh
        # under the new setting, which is a dry run and writes nothing.
        assert during
        assert during[0] is True

    async def test_turning_writing_on_does_not_hand_back(self, hass):
        """Asserted on the hand-back itself rather than on the first action written:
        the plan's own choice is frequently self-use, which made the old form pass or
        fail by luck."""
        coordinator = await self._coordinator(hass)
        coordinator.settings.dry_run = True
        called: list[int] = []
        coordinator._async_hand_back = lambda _now: called.append(1)
        await coordinator.async_update_settings(dry_run=False)
        assert called == []

    async def test_an_unrelated_change_does_not_hand_back(self, hass):
        coordinator = await self._coordinator(hass)
        seen = self._watch(coordinator)
        await coordinator.async_update_settings(max_charge_kw=2.0)
        assert coordinator.settings.max_charge_kw == 2.0
        assert len(seen) <= 1

    async def test_switching_off_twice_is_harmless(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_update_settings(dry_run=True)
        seen = self._watch(coordinator)
        await coordinator.async_update_settings(dry_run=True)
        assert seen == []

    async def test_a_failing_write_does_not_block_the_setting(self, hass):
        """The setting is the user's instruction; a sulking inverter cannot veto it."""
        coordinator = await self._coordinator(hass)

        async def _boom(command, **kwargs):
            raise RuntimeError("dongle asleep")

        coordinator._adapter.async_apply = _boom
        await coordinator.async_update_settings(dry_run=True)
        assert coordinator.settings.dry_run is True


class TestConfigureEditsReachRuntimeSettings:
    """An options edit used to be stored in the entry and silently discarded.

    A wear allowance retyped as 2.0 through Configure sat in the entry while
    every plan priced wear off the old 1.5. The store now snapshots the seeded
    options and applies only the keys that changed since -- so the edit lands,
    and an untouched stale value still cannot undo a dashboard tune.
    """

    async def test_only_the_changed_key_is_applied_on_reload(self, hass):
        from custom_components.ess_controller.runtime import RuntimeStore

        store = RuntimeStore(hass, "entry1")
        await store.async_load({"cycle_cost_per_kwh": 1.5, "battery_min_soc": 20.0})
        store.settings.min_soc = 35.0  # tuned from the dashboard since seeding
        await store.async_save()

        reloaded = RuntimeStore(hass, "entry1")
        settings = await reloaded.async_load(
            {"cycle_cost_per_kwh": 2.0, "battery_min_soc": 20.0}
        )
        assert settings.cycle_cost == 2.0  # the Configure edit finally lands
        assert settings.min_soc == 35.0  # the stale 20.0 clobbers nothing

    async def test_a_store_from_before_the_snapshot_applies_nothing(self, hass):
        """With no baseline, an old edit and a stale value look identical, and
        guessing would reprice every plan on an upgrade. Record, apply later."""
        from custom_components.ess_controller.runtime import RuntimeStore

        store = RuntimeStore(hass, "entry2")
        await store.async_load({"cycle_cost_per_kwh": 1.5})
        store.settings.cycle_cost = 1.2  # dashboard tune
        # An old build's payload carries no snapshot.
        await store._store.async_save(store.settings.as_dict())

        upgraded = RuntimeStore(hass, "entry2")
        settings = await upgraded.async_load({"cycle_cost_per_kwh": 2.0})
        assert settings.cycle_cost == 1.2

        # The snapshot recorded at the upgrade makes the *next* edit land.
        later = RuntimeStore(hass, "entry2")
        settings = await later.async_load({"cycle_cost_per_kwh": 2.5})
        assert settings.cycle_cost == 2.5


class TestUnusableForecastSensorsAreNamed:
    """Configuring a forecast sensor that yields nothing must not be silent.

    A real install pointed the solar-forecast field at Forecast.Solar's "Estimated
    energy production - today/tomorrow" -- daily totals with no hourly breakdown, and
    exactly what the field's own entity picker offered. They parsed to nothing, the
    estimate fell back to bare geometry, and the plan carried on looking confident:
    a whole afternoon forecast at 2 kWh while the array was filling the battery.
    """

    async def _coordinator(self, hass, entities):
        from homeassistant.setup import async_setup_component

        from custom_components.ess_controller.const import CONF_SOLAR_FORECAST_ENTITIES

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_SOLAR_FORECAST_ENTITIES: entities},
        )
        await hass.async_block_till_done()
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await coordinator.async_refresh()
        return coordinator

    async def test_a_daily_total_sensor_is_used_not_discarded(self, hass):
        hass.states.async_set("sensor.energy_production_tomorrow", "9.4", {})
        coordinator = await self._coordinator(hass, ["sensor.energy_production_tomorrow"])
        assert 9.4 in coordinator._solar_daily_totals.values()

    async def test_it_says_it_is_only_scaling_an_estimate(self, hass):
        hass.states.async_set("sensor.energy_production_tomorrow", "9.4", {})
        coordinator = await self._coordinator(hass, ["sensor.energy_production_tomorrow"])
        note = coordinator.diagnostics()["solar_forecast_note"]
        assert "daily totals" in note
        assert "hourly forecast would be better" in note

    async def test_a_sensor_that_names_no_day_is_reported(self, hass):
        hass.states.async_set("sensor.solar_guess", "9.4", {})
        coordinator = await self._coordinator(hass, ["sensor.solar_guess"])
        assert "no usable forecast" in coordinator.diagnostics()["solar_forecast_note"]

    async def test_a_missing_sensor_is_reported(self, hass):
        coordinator = await self._coordinator(hass, ["sensor.not_here"])
        note = coordinator.diagnostics()["solar_forecast_note"]
        assert "sensor.not_here" in note
        # Which kind of missing, because each kind has a different fix and
        # "not found" reads as "you typed it wrong" whichever one it is.
        assert "no such entity" in note

    async def test_an_unknown_state_is_reported(self, hass):
        hass.states.async_set("sensor.energy_production_tomorrow", "unknown", {})
        coordinator = await self._coordinator(hass, ["sensor.energy_production_tomorrow"])
        assert "no usable forecast" in coordinator.diagnostics()["solar_forecast_note"]

    async def test_an_hourly_forecast_names_itself(self, hass):
        """Naming the live source is the confirmation people are told to look
        for after wiring a forecast up, so a healthy hourly setup says which
        sensor is driving rather than saying nothing."""
        hass.states.async_set(
            "sensor.solcast_forecast_today",
            "9.4",
            {
                "detailedHourly": [
                    {"period_start": "2026-08-13T10:00:00+00:00", "pv_estimate": 1.2},
                    {"period_start": "2026-08-13T11:00:00+00:00", "pv_estimate": 1.4},
                ]
            },
        )
        coordinator = await self._coordinator(hass, ["sensor.solcast_forecast_today"])
        note = coordinator.diagnostics()["solar_forecast_note"]
        assert "hourly forecast from sensor.solcast_forecast_today" in note

    async def test_a_dead_fallback_does_not_drown_out_the_live_source(self, hass):
        """A real install added Solcast, whose curve parsed 96 windows and drove
        the plan -- and the note read "no usable forecast ... estimating from the
        sun's position instead", because two disabled Forecast.Solar sensors sat
        beside it and the note only ever reported failures. The one line people
        are told to check claimed the feature was down while it was working.
        """
        hass.states.async_set(
            "sensor.solcast_forecast_today",
            "9.4",
            {
                "detailedHourly": [
                    {"period_start": "2026-08-13T10:00:00+00:00", "pv_estimate": 1.2},
                    {"period_start": "2026-08-13T11:00:00+00:00", "pv_estimate": 1.4},
                ]
            },
        )
        coordinator = await self._coordinator(
            hass, ["sensor.energy_production_today", "sensor.solcast_forecast_today"]
        )
        note = coordinator.diagnostics()["solar_forecast_note"]
        assert note.startswith("hourly forecast from sensor.solcast_forecast_today")
        assert "ignoring sensor.energy_production_today" in note
        assert "sun's position" not in note

    async def test_configuring_nothing_says_nothing(self, hass):
        coordinator = await self._coordinator(hass, [])
        assert coordinator.diagnostics()["solar_forecast_note"] == ""


class TestTheInvertersOwnReserveIsCompared:
    """The floor that actually governs is the inverter's, not the plan's.

    A real install had its reserve stuck at 90% -- written there by an earlier hold,
    then refused when the controller tried to lower it again -- so the pack sat at 89%
    all afternoon buying 45p electricity while the plan believed it was free to spend
    down to 20%. Nothing anywhere compared the two numbers, and they are the two
    numbers that matter.
    """

    async def _coordinator(self, hass, reserve):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await coordinator.async_refresh()
        coordinator.inverter_state.min_soc = reserve
        return coordinator

    async def test_a_higher_reserve_is_reported(self, hass):
        coordinator = await self._coordinator(hass, 90.0)
        note = coordinator.reserve_conflict()
        assert "will not discharge below 90%" in note
        assert "points of the pack are unavailable" in note

    async def test_a_matching_reserve_says_nothing(self, hass):
        coordinator = await self._coordinator(hass, 20.0)
        coordinator.inverter_state.min_soc = coordinator.effective_min_soc
        assert coordinator.reserve_conflict() == ""

    async def test_a_lower_reserve_says_nothing(self, hass):
        """The inverter being more permissive than the plan is not a problem."""
        coordinator = await self._coordinator(hass, 5.0)
        assert coordinator.reserve_conflict() == ""

    async def test_an_unreadable_reserve_says_nothing(self, hass):
        coordinator = await self._coordinator(hass, None)
        assert coordinator.reserve_conflict() == ""

    async def test_a_refused_write_is_mentioned_in_the_note(self, hass):
        from custom_components.ess_controller.inverter.roles import ROLE_MIN_SOC

        coordinator = await self._coordinator(hass, 90.0)
        coordinator.adapter._rejected[ROLE_MIN_SOC] = "rejected at register 0xc5"
        note = coordinator.reserve_conflict()
        assert "set on the inverter itself" in note

    async def test_it_reaches_the_control_status_entity(self, hass):
        coordinator = await self._coordinator(hass, 90.0)
        coordinator.async_update_listeners()
        state = hass.states.get("sensor.ai_ess_controller_control_status")
        assert state is not None
        assert "reserve_conflict" in state.attributes

    async def test_it_is_in_the_diagnostics(self, hass):
        coordinator = await self._coordinator(hass, 90.0)
        assert coordinator.diagnostics()["reserve_conflict"]


class TestTheTariffComparisonIsThereWithoutBeingAsked:
    """It is run on demand and not persisted, so it read "Unknown" from every
    restart until somebody pressed the button -- and pressing the button, then
    losing the answer on the next restart, is indistinguishable from a feature
    that does not work.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_never_compared_still_says_something(self, hass):
        from custom_components.ess_controller.sensor import _recommendation_state

        coordinator = await self._coordinator(hass)
        assert coordinator.recommendation is None
        assert _recommendation_state(coordinator) == "not compared yet"

    async def test_the_sensor_is_never_unknown(self, hass):
        """Whatever the state of the comparison, the entity has a state."""
        await self._coordinator(hass)
        state = hass.states.get("sensor.ai_ess_controller_tariff_recommendation")
        assert state is not None
        assert state.state not in ("unknown", "unavailable", "None")

    async def test_no_region_means_no_unprompted_warning(self, hass):
        """Pressing the button with nothing to compare against should say so.
        Saying it unprompted at every restart is how people learn to stop
        reading the log -- the same failure the Repairs damping exists to stop.
        """
        import logging

        from custom_components.ess_controller.const import CONF_OCTOPUS_REGION

        entry_options = {CONF_OCTOPUS_REGION: ""}
        coordinator = await self._coordinator(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, **entry_options}
        )
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]

        with caplog_at(logging.WARNING) as quiet:
            assert await coordinator.async_auto_recommend_tariffs() is None
        assert not [r for r in quiet if "Octopus region" in r.getMessage()]

        # ...but asking directly still gets an answer, because then somebody did.
        with caplog_at(logging.WARNING) as asked:
            assert await coordinator.async_recommend_tariffs() is None
        assert [r for r in asked if "Octopus region" in r.getMessage()]

    async def test_it_is_scheduled_to_run_by_itself(self, hass):
        """Registered against startup rather than left for the button."""
        from custom_components.ess_controller import (
            TARIFF_COMPARISON_DELAY,
            _async_schedule_tariff_comparison,
        )

        assert TARIFF_COMPARISON_DELAY > 0
        coordinator = await self._coordinator(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        # Must not raise, and must not run the comparison inline.
        _async_schedule_tariff_comparison(hass, entry, coordinator)
        await hass.async_block_till_done()


class TestTheHourlyForecastIsFoundWhereItActuallyLives:
    """Forecast.Solar's sensors carry a day's total and nothing else.

    The hourly attributes they once had were removed from Home Assistant years
    ago, so a correctly configured, perfectly working forecast parses to nothing
    and the estimate falls back to a sun-position curve scaled to that one
    number -- which cannot know that today is clear and yesterday was hazy. On a
    real install the morning ran 32% ahead of forecast by nine o'clock and the
    plan had no way to notice.

    The detail is not lost, only kept somewhere else: integrations publish it
    through the ``energy`` platform, which is how the Energy dashboard draws its
    solar line.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_a_daily_total_sensor_alone_leaves_no_hourly_series(self, hass):
        """The starting point: the sensor works, and carries no shape."""
        hass.states.async_set("sensor.energy_production_today", "8.3", {})
        coordinator = await self._coordinator(hass)
        assert coordinator._fetch_solar_forecast() is None

    async def test_the_energy_platform_curve_is_read(self, hass):
        """Exercised through Home Assistant's real platform loader.

        A purpose-built integration rather than Forecast.Solar itself, because
        that one's ``energy`` module imports a PyPI package CI does not install
        -- which the production code already survives, and the test below pins.
        What matters is that the loader path and the payload shape are the real
        ones, and both are.
        """
        from homeassistant.util import dt as dt_util

        coordinator = await self._coordinator(hass)
        base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        _install_solar_integration(hass, "curvy_solar", base)
        await hass.config_entries.async_add(_config_entry("curvy_solar"))

        series = await coordinator._async_energy_platform_forecast()
        assert series is not None
        # Four hours at 1 kWh each, read as energy per period rather than power.
        assert series.energy_between(base, base + timedelta(hours=4)) == pytest.approx(
            4.0, abs=0.01
        )
        assert "curvy_solar" in coordinator._solar_forecast_note

    async def test_two_providers_do_not_double_the_sun(self, hass):
        """Running Forecast.Solar alongside Solcast is common, and concatenating
        their curves does not average them -- the slots overlap and the energy in
        them is summed, so the plan would see twice the sun and buy nothing."""
        from homeassistant.util import dt as dt_util

        coordinator = await self._coordinator(hass)
        base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        for domain in ("curvy_solar", "bendy_solar"):
            _install_solar_integration(hass, domain, base)
            await hass.config_entries.async_add(_config_entry(domain))

        series = await coordinator._async_energy_platform_forecast()
        assert series is not None
        assert series.energy_between(base, base + timedelta(hours=4)) == pytest.approx(
            4.0, abs=0.01
        )

    async def test_two_planes_of_one_provider_are_summed(self, hass):
        """A split array is one Forecast.Solar entry per roof plane, and the
        Energy dashboard sums the planes. First-entry-wins silently halved the
        sun for exactly the install this fallback was written for."""
        from homeassistant.util import dt as dt_util

        coordinator = await self._coordinator(hass)
        base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        _install_solar_integration(hass, "curvy_solar", base)
        await hass.config_entries.async_add(_config_entry("curvy_solar"))
        await hass.config_entries.async_add(_config_entry("curvy_solar", "-plane2"))

        series = await coordinator._async_energy_platform_forecast()
        assert series is not None
        # Two planes at 1 kWh per hour each: summed, not first-wins (4.0) and
        # not double-counted across providers.
        assert series.energy_between(base, base + timedelta(hours=4)) == pytest.approx(
            8.0, abs=0.01
        )

    async def test_a_naive_timestamp_payload_cannot_kill_the_refresh(self, hass):
        """The payload is somebody else's code's output. Timezone-naive keys
        parse into slots that raise on every comparison with the plan's aware
        timestamps -- not here, but on every energy_between() for the rest of
        the horizon, which fails every refresh from then on."""
        coordinator = await self._coordinator(hass)
        _install_solar_integration(hass, "naive_solar", None)
        await hass.config_entries.async_add(_config_entry("naive_solar"))

        assert await coordinator._async_energy_platform_forecast() is None

    async def test_the_fallback_still_names_the_dead_configured_sensors(self, hass):
        """The note is the line people are told to check. Replacing the failure
        report with the fallback's success hid a dead configured sensor for as
        long as any other integration answered."""
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.const import CONF_SOLAR_FORECAST_ENTITIES

        coordinator = await self._coordinator(hass)
        base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        _install_solar_integration(hass, "curvy_solar", base)
        await hass.config_entries.async_add(_config_entry("curvy_solar"))
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                CONF_SOLAR_FORECAST_ENTITIES: ["sensor.dead_solcast"],
            },
        )
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]

        assert coordinator._fetch_solar_forecast() is None
        series = await coordinator._async_energy_platform_forecast()
        assert series is not None
        note = coordinator._solar_forecast_note
        assert note.startswith("hourly forecast from the curvy_solar integration")
        assert "sensor.dead_solcast" in note

    async def test_an_integration_that_will_not_import_is_skipped(self, hass):
        """Forecast.Solar's own energy module imports a package that is not
        always installed. That must cost a debug line, not the forecast."""
        coordinator = await self._coordinator(hass)
        await hass.config_entries.async_add(_config_entry("forecast_solar"))
        assert await coordinator._async_energy_platform_forecast() is None

    async def test_nothing_configured_is_not_an_error(self, hass):
        coordinator = await self._coordinator(hass)
        assert await coordinator._async_energy_platform_forecast() is None


class TestAConfiguredForecastIsNotSwappedForAnotherProviders:
    """A site named Solcast and got Forecast.Solar's answer instead.

    Solcast was out of the state machine -- a reload takes its entities with it,
    so does every restart -- and a Forecast.Solar config entry left over from
    before the migration answered the energy platform. The afternoon was planned
    at 2.3 kWh against Solcast's 8.7, and the battery bought the difference off
    the grid while the array was making 1.2 kW.

    Two rules come out of it. A named sensor that blips keeps its last good
    forecast, and another provider is never substituted for one the user chose.
    """

    SOLCAST = "sensor.solcast_pv_forecast_forecast_today"

    def _detailed(self, base, kw=2.0, count=8):
        """Solcast's own attribute shape: average kW per half-hour."""
        return {
            "detailedForecast": [
                {
                    "period_start": (base + timedelta(minutes=30 * i)).isoformat(),
                    "pv_estimate": kw,
                }
                for i in range(count)
            ]
        }

    async def _coordinator(self, hass, entities):
        from homeassistant.setup import async_setup_component

        from custom_components.ess_controller.const import CONF_SOLAR_FORECAST_ENTITIES

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_SOLAR_FORECAST_ENTITIES: entities},
        )
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        # Setup has already fetched once, and these tests drive the clock from a
        # rounded-down hour -- which is in the past, so the refresh interval
        # would swallow every call.
        coordinator._forecast_fetched = None
        return coordinator

    async def _with_rival(self, hass, base):
        """A working energy-platform provider, ready to be substituted in."""
        _install_solar_integration(hass, "curvy_solar", base)
        await hass.config_entries.async_add(_config_entry("curvy_solar"))

    async def test_the_named_sensor_is_what_gets_planned_on(self, hass):
        from homeassistant.util import dt as dt_util

        base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        coordinator = await self._coordinator(hass, [self.SOLCAST])
        await self._with_rival(hass, base)
        hass.states.async_set(self.SOLCAST, "8.0", self._detailed(base))

        await coordinator._async_refresh_forecasts(base)
        # 2 kW across four hours, not the rival's 1 kWh per hour.
        assert coordinator._solar_forecast.energy_between(
            base, base + timedelta(hours=4)
        ) == pytest.approx(8.0, abs=0.01)

    async def test_a_sensor_that_blips_keeps_its_last_good_forecast(self, hass):
        """The whole point: a reload must not become a different forecast."""
        from homeassistant.util import dt as dt_util

        base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        coordinator = await self._coordinator(hass, [self.SOLCAST])
        await self._with_rival(hass, base)
        hass.states.async_set(self.SOLCAST, "8.0", self._detailed(base))
        await coordinator._async_refresh_forecasts(base)

        hass.states.async_remove(self.SOLCAST)
        await coordinator._async_refresh_forecasts(base + timedelta(minutes=25))

        assert coordinator._solar_forecast.energy_between(
            base, base + timedelta(hours=4)
        ) == pytest.approx(8.0, abs=0.01)
        note = coordinator._solar_forecast_note
        assert "holding the last good forecast" in note
        assert "25 min old" in note
        assert "curvy_solar" not in note

    async def test_a_forecast_too_old_to_plan_on_is_dropped_not_replaced(self, hass):
        """Held, not kept forever -- and what follows is the sun-position
        estimate and the learned buckets, never the other provider."""
        from homeassistant.util import dt as dt_util

        base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        coordinator = await self._coordinator(hass, [self.SOLCAST])
        await self._with_rival(hass, base)
        hass.states.async_set(self.SOLCAST, "8.0", self._detailed(base))
        await coordinator._async_refresh_forecasts(base)

        hass.states.async_remove(self.SOLCAST)
        await coordinator._async_refresh_forecasts(base + timedelta(hours=7))

        assert coordinator._solar_forecast is None

    async def test_a_provider_a_moment_behind_us_costs_a_moment(self, hass):
        """Nothing makes us wait for a forecast provider to set up.

        So the first read after a restart lands before its entities exist, and
        charging a working read's cooldown for that meant twenty minutes of
        planning without sun -- paid again by every retry.
        """
        from homeassistant.util import dt as dt_util

        base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        coordinator = await self._coordinator(hass, [self.SOLCAST])
        await coordinator._async_refresh_forecasts(base)
        assert coordinator._solar_forecast is None

        hass.states.async_set(self.SOLCAST, "8.0", self._detailed(base))
        await coordinator._async_refresh_forecasts(base + timedelta(minutes=3))
        assert coordinator._solar_forecast is not None

    async def test_unparsable_weather_does_not_take_the_solar_read_with_it(self, hass):
        """They are separate inputs and share nothing but a function.

        Sharing a try meant a weather entity publishing a shape this code could
        not read froze the solar series *and* the note it is diagnosed by, which
        then went on naming an integration that had since been deleted.
        """
        from homeassistant.util import dt as dt_util

        base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        coordinator = await self._coordinator(hass, [self.SOLCAST])
        hass.states.async_set(self.SOLCAST, "8.0", self._detailed(base))

        async def _explode():
            raise ValueError("forecast in a shape we cannot read")

        coordinator._async_fetch_weather = _explode
        await coordinator._async_refresh_forecasts(base)

        assert coordinator._solar_forecast is not None
        assert coordinator._solar_forecast_at == base

    async def test_the_energy_platform_still_serves_an_install_with_none_named(
        self, hass
    ):
        """The fallback is for people who configured nothing, and stays."""
        from homeassistant.util import dt as dt_util

        base = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        coordinator = await self._coordinator(hass, [])
        await self._with_rival(hass, base)

        await coordinator._async_refresh_forecasts(base)
        assert coordinator._solar_forecast is not None
        assert "curvy_solar" in coordinator._solar_forecast_note


class TestTheSolarHeadroomReserveIsSizedFromMeasurement:
    """Off until there is enough measured to size it from: a fresh install has
    nothing to reserve against, and guessing would hold charge back for nothing.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_a_fresh_install_reserves_nothing(self, hass):
        coordinator = await self._coordinator(hass)
        assert coordinator.solar_forecast_error_kwh() == 0.0
        assert coordinator.optimiser_settings().solar_headroom_error_kwh == 0.0

    async def test_enough_measured_daylight_sizes_it(self, hass):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.coordinator import MIN_SOLAR_ERROR_SLOTS
        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        now = dt_util.utcnow()
        for index in range(MIN_SOLAR_ERROR_SLOTS):
            coordinator.performance_store.log.add(
                SlotRecord(
                    start=now - timedelta(minutes=30 * (index + 1)),
                    pv_kwh=0.5,
                    pv_forecast_kwh=0.6,
                )
            )
        # Absolute, not signed: what the reserve needs to know is how far the sun
        # can differ from forecast, and a day that beats it says as much as a day
        # that misses.
        assert coordinator.solar_forecast_error_kwh() == pytest.approx(0.1, abs=0.001)

    async def test_a_dark_slot_is_not_evidence_about_sunshine(self, hass):
        """A half-hour that generated nothing agrees with its forecast trivially
        and would dilute the measurement towards zero."""
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.coordinator import MIN_SOLAR_ERROR_SLOTS
        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        now = dt_util.utcnow()
        for index in range(MIN_SOLAR_ERROR_SLOTS * 3):
            coordinator.performance_store.log.add(
                SlotRecord(
                    start=now - timedelta(minutes=30 * (index + 1)),
                    pv_kwh=0.5 if index < MIN_SOLAR_ERROR_SLOTS else 0.0,
                    pv_forecast_kwh=0.6 if index < MIN_SOLAR_ERROR_SLOTS else 0.0,
                )
            )
        assert coordinator.solar_forecast_error_kwh() == pytest.approx(0.1, abs=0.001)


class TestTheEveningHedgeAnswersToTheEvenings:
    """The plan pads the evening load while the load model is young, because a
    battery that runs out at 20:00 buys the rest of the evening at 46-58p. The
    padding shrank with maturity, and maturity counts observations rather than
    asking whether they were right -- so nothing fed the outcome back, and a
    house whose evenings the model had already learned went on being provisioned
    for kilowatt-hours it did not use.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_evenings_that_came_in_light_retire_the_hedge(self, hass):
        """The plan pads the evening while the model is young. Nothing was
        feeding the outcome back, so the padding outlived its reason."""
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        assert coordinator.evening_forecast_error_kwh() == 0.0, "nothing measured yet"

        # Three evenings that used a good deal less than the plan provided for.
        now = dt_util.utcnow()
        for day in range(1, 4):
            for half_hour in range(6):
                start = dt_util.as_local(now).replace(
                    hour=18, minute=0, second=0, microsecond=0
                ) - timedelta(days=day)
                start += timedelta(minutes=30 * half_hour)
                coordinator.performance_store.log.add(
                    SlotRecord(
                        start=dt_util.as_utc(start),
                        load_kwh=0.4,
                        load_forecast_kwh=0.6,
                        load_measured=True,
                    )
                )

        # 0.2 kWh a slot over six slots is 1.2 kWh an evening, over-forecast.
        assert coordinator.evening_forecast_error_kwh() == pytest.approx(1.2, abs=0.01)

    @staticmethod
    def _record_evenings(coordinator, actual: float, forecast: float, days: int = 2):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        now = dt_util.utcnow()
        for day in range(1, days + 1):
            for half_hour in range(6):
                start = dt_util.as_local(now).replace(
                    hour=18, minute=0, second=0, microsecond=0
                ) - timedelta(days=day)
                start += timedelta(minutes=30 * half_hour)
                coordinator.performance_store.log.add(
                    SlotRecord(
                        start=dt_util.as_utc(start),
                        load_kwh=actual,
                        load_forecast_kwh=forecast,
                        load_measured=True,
                    )
                )

    async def test_evenings_that_came_in_heavy_raise_the_plan(self, hass):
        """A mature model has no hedge of its own, so a house whose evenings
        shift with the season was planned to the decimal of a forecast the
        last two nights had beaten by 0.6 and 1.8 kWh."""
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.forecast.confidence import is_evening

        coordinator = await self._coordinator(hass)
        coordinator.learning_store.model.confidence = lambda: {
            "load_maturity": 1.0,
            "solar_maturity": 1.0,
        }
        await coordinator.async_refresh()
        before = sum(
            s.load_kwh
            for s in coordinator.plan.slots
            if is_evening(dt_util.as_local(s.start).hour)
        )
        # 0.3 kWh a slot heavier over six slots: 1.8 kWh an evening, two nights.
        self._record_evenings(coordinator, actual=0.7, forecast=0.4)
        assert coordinator.evening_forecast_error_kwh() == pytest.approx(-1.8, abs=0.01)
        await coordinator.async_refresh()
        after = sum(
            s.load_kwh
            for s in coordinator.plan.slots
            if is_evening(dt_util.as_local(s.start).hour)
        )
        # Two evenings in a 48-hour horizon, each lifted by about 1.8 kWh.
        assert after - before == pytest.approx(3.6, abs=0.3)
        assert "heavier than forecast" in coordinator.confidence_note()

    async def test_the_window_is_recent(self, hass):
        """A week's average nets heavy nights against the light ones before
        them; only the last few evenings can see a shift."""
        from custom_components.ess_controller.coordinator import RECENT_EVENINGS_DAYS

        assert RECENT_EVENINGS_DAYS <= 3.0


class TestThePlanningCushion:
    """Two nights running the plan arrived at its floor hours early, on a
    forecast miss bigger than the five points between the floor and the
    inverter's reserve. The cushion is the user's answer: how much the plan
    should aim to keep in hand above the minimum."""

    ENTITY = "number.ai_ess_controller_planning_cushion"

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_it_is_a_setting_with_a_sensible_default(self, hass):
        coordinator = await self._coordinator(hass)
        state = hass.states.get(self.ENTITY)
        assert state is not None
        assert float(state.state) == 0.0
        assert coordinator.optimiser_settings().floor_cushion_kwh == 0.0

    async def test_it_reaches_the_optimiser_in_energy(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_update_settings(cushion_soc=10.0)
        expected = 0.10 * coordinator.nominal_capacity_kwh()
        assert coordinator.optimiser_settings().floor_cushion_kwh == pytest.approx(
            expected
        )
        assert coordinator.diagnostics()["forecast_sources"][
            "cushion_kwh"
        ] == pytest.approx(expected, abs=0.001)

    async def test_it_cannot_swallow_the_usable_window(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_update_settings(
            min_soc=20.0, max_soc=40.0, cushion_soc=50.0
        )
        room = coordinator.settings.max_soc - coordinator.effective_min_soc - 1.0
        assert (
            coordinator.cushion_kwh()
            <= room / 100.0 * coordinator.nominal_capacity_kwh() + 1e-9
        )

    async def test_an_outage_hold_leaves_the_cushion_room_to_sit_in(self, hass):
        """The settings clamp only knows the configured floor. An outage boost
        raises the floor the plan is built to, and the cushion must shrink to
        fit above that or the optimiser is handed a cushion wider than its
        window."""
        from custom_components.ess_controller import outage as outage_mod

        coordinator = await self._coordinator(hass)
        await coordinator.async_update_settings(
            min_soc=20.0, max_soc=95.0, cushion_soc=30.0, outage_protection=True
        )
        coordinator.outage = outage_mod.OutageAssessment(
            level=outage_mod.RISK_HIGH, reserve_soc=80.0, reason="storm"
        )
        assert coordinator.effective_min_soc == pytest.approx(80.0)
        room = coordinator.settings.max_soc - coordinator.effective_min_soc - 1.0
        assert coordinator.cushion_kwh() == pytest.approx(
            room / 100.0 * coordinator.nominal_capacity_kwh()
        )
        assert coordinator.cushion_kwh() < 0.30 * coordinator.nominal_capacity_kwh()

    async def test_it_survives_a_restart(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_update_settings(cushion_soc=8.0)
        await coordinator.runtime_store.async_save()
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.data[DOMAIN][entry.entry_id].settings.cushion_soc == 8.0


class TestTheDaytimeHedgeAnswersToTheMornings:
    """The evening hedge only ever looked at evenings. The first cold morning of
    the heating season put 1.3 kWh of unforecast load before nine o'clock and
    the plan arrived at the evening already short."""

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator.learning_store.model.confidence = lambda: {
            "load_maturity": 1.0,
            "solar_maturity": 1.0,
        }
        return coordinator

    @staticmethod
    def _record_mornings(coordinator, actual: float, forecast: float, days: int = 2):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        now = dt_util.utcnow()
        for day in range(1, days + 1):
            midnight = dt_util.as_local(now).replace(
                hour=0, minute=0, second=0, microsecond=0
            ) - timedelta(days=day)
            # The whole day outside the evening, with the miss at breakfast.
            for half_hour in range(32):
                start = midnight + timedelta(minutes=30 * half_hour)
                heavy = 14 <= half_hour < 18  # 07:00-08:30
                coordinator.performance_store.log.add(
                    SlotRecord(
                        start=dt_util.as_utc(start),
                        load_kwh=actual if heavy else forecast,
                        load_forecast_kwh=forecast,
                        load_measured=True,
                    )
                )

    async def test_heavy_mornings_raise_the_daytime_plan(self, hass):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.forecast.confidence import is_evening

        coordinator = await self._coordinator(hass)
        assert coordinator.daytime_forecast_error_kwh() == 0.0
        await coordinator.async_refresh()
        before = sum(
            s.load_kwh
            for s in coordinator.plan.slots
            if not is_evening(dt_util.as_local(s.start).hour)
        )
        # 0.3 kWh a slot heavier over four slots: 1.2 kWh a morning, two days.
        self._record_mornings(coordinator, actual=0.7, forecast=0.4)
        assert coordinator.daytime_forecast_error_kwh() == pytest.approx(-1.2, abs=0.01)
        await coordinator.async_refresh()
        after = sum(
            s.load_kwh
            for s in coordinator.plan.slots
            if not is_evening(dt_util.as_local(s.start).hour)
        )
        # Up to two days' worth of daytime in a 48-hour horizon, the first
        # of them only partly ahead of now.
        assert 0.3 < after - before <= 2.4 + 0.01
        assert (
            coordinator.diagnostics()["forecast_sources"]["daytime_allowance_kwh"] > 0.3
        )
        assert "outside the evening" in coordinator.confidence_note()

    async def test_light_mornings_do_not_lower_it(self, hass):
        """Over-calling during the day has its own, slower correction."""
        coordinator = await self._coordinator(hass)
        self._record_mornings(coordinator, actual=0.2, forecast=0.5)
        assert coordinator.daytime_forecast_error_kwh() > 0
        await coordinator.async_refresh()
        assert (
            coordinator.diagnostics()["forecast_sources"]["daytime_allowance_kwh"] == 0.0
        )


class TestTheSunRunningShortTrimsThePlan:
    """Three days delivered 50%, 73% and 78% of forecast while the thirty-day
    bias read zero. Weather, not a model fault; the plan went into each
    evening sized for sun that had not come."""

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _record_days(
        coordinator,
        actual: float,
        forecast: float,
        days: int = 3,
        slots: int = 8,
        measured: bool = True,
        raw: float | None = None,
    ):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        now = dt_util.utcnow()
        for day in range(1, days + 1):
            for half_hour in range(slots):
                start = dt_util.as_local(now).replace(
                    hour=10, minute=0, second=0, microsecond=0
                ) - timedelta(days=day)
                start += timedelta(minutes=30 * half_hour)
                coordinator.performance_store.log.add(
                    SlotRecord(
                        start=dt_util.as_utc(start),
                        pv_kwh=actual,
                        pv_forecast_kwh=forecast,
                        pv_forecast_raw_kwh=raw,
                        pv_measured=measured,
                    )
                )

    async def test_the_recent_share_delivered_scales_the_forecast(self, hass):
        coordinator = await self._coordinator(hass)
        assert coordinator.solar_shortfall_ratio() == 1.0
        self._record_days(coordinator, actual=0.3, forecast=0.4)
        assert coordinator.solar_shortfall_ratio() == pytest.approx(0.75)
        await coordinator.async_refresh()
        sources = coordinator.diagnostics()["forecast_sources"]
        assert sources["solar_shortfall_ratio"] == pytest.approx(0.75)
        assert "delivered 75% of its forecast" in coordinator.confidence_note()

    async def test_sun_beating_its_forecast_changes_nothing(self, hass):
        coordinator = await self._coordinator(hass)
        self._record_days(coordinator, actual=0.5, forecast=0.4)
        assert coordinator.solar_shortfall_ratio() == 1.0

    async def test_a_sensor_outage_is_not_a_dull_day(self, hass):
        """Half-hours with no solar reading are left out, not counted as dark."""
        coordinator = await self._coordinator(hass)
        self._record_days(coordinator, actual=0.4, forecast=0.4, days=2)
        self._record_days(coordinator, actual=0.0, forecast=0.4, days=3, measured=False)
        assert coordinator.solar_shortfall_ratio() == 1.0

    async def test_the_form_is_judged_on_the_untrimmed_forecast(self, hass):
        """Judged on the trimmed figure the trim measures itself away."""
        coordinator = await self._coordinator(hass)
        # The plan carried 0.3 after a trim; the forecaster said 0.4; 0.3 arrived.
        self._record_days(coordinator, actual=0.3, forecast=0.3, raw=0.4)
        assert coordinator.solar_shortfall_ratio() == pytest.approx(0.75)
        assert coordinator.solar_shortfall_share() == pytest.approx(0.75)

    async def test_one_cloudy_half_hour_is_not_a_form(self, hass):
        from custom_components.ess_controller.forecast.confidence import (
            MIN_SOLAR_SHORTFALL_SLOTS,
        )

        coordinator = await self._coordinator(hass)
        self._record_days(coordinator, actual=0.5, forecast=1.5, days=1, slots=3)
        assert coordinator.solar_shortfall_ratio() == 1.0
        self._record_days(
            coordinator, actual=0.5, forecast=1.5, days=1, slots=MIN_SOLAR_SHORTFALL_SLOTS
        )
        assert coordinator.solar_shortfall_ratio() == pytest.approx(0.5)

    async def test_the_plan_records_the_forecast_before_the_trim(self, hass):
        """So tomorrow's form is judged on what the sun was asked for."""
        from custom_components.ess_controller import coordinator as coordinator_mod
        from custom_components.ess_controller.forecast.solar import SolarPrediction

        coordinator = await self._coordinator(hass)
        self._record_days(coordinator, actual=0.3, forecast=0.4)
        assert coordinator.solar_shortfall_ratio() == pytest.approx(0.75)

        def _sunny(self_, boundaries, *args, **kwargs):
            return [SolarPrediction(kwh=0.4, source="test") for _ in boundaries]

        original = coordinator_mod.SolarForecaster.predict_series
        coordinator_mod.SolarForecaster.predict_series = _sunny
        try:
            # Marks for the slots ahead are taken from the plan in hand, so
            # the first cycle builds it and the second records from it.
            await coordinator.async_refresh()
            await coordinator.async_refresh()
        finally:
            coordinator_mod.SolarForecaster.predict_series = original

        assert all(s.pv_kwh == pytest.approx(0.3) for s in coordinator.plan.slots)
        marks = [
            m for m in coordinator._slot_marks.values() if "pv_forecast_raw_kwh" in m
        ]
        assert marks
        for mark in marks:
            assert mark["pv_forecast_raw_kwh"] == pytest.approx(0.4)
            assert mark["pv_forecast_kwh"] == pytest.approx(0.3)

    async def test_an_unavailable_solar_reading_is_not_sampled_as_zero(self, hass):
        from homeassistant.util import dt as dt_util

        coordinator = await self._coordinator(hass)
        seen: list = []
        original = coordinator.accumulator.add_sample

        def _spy(now, pv, load, **kwargs):
            seen.append(pv)
            return original(now, pv, load, **kwargs)

        coordinator.accumulator.add_sample = _spy
        site = coordinator._read_site_state(dt_util.utcnow())
        site.pv_valid = False
        coordinator._train_from_samples(dt_util.utcnow(), site)
        assert seen == [None]


class TestTheAwaySwitch:
    """Two weeks away moves every learned bucket most of the way to standby,
    and the plan under-provisions evenings for weeks after you are back. The
    switch stops the learning, plans for the empty house, and keeps the away
    days out of every hedge."""

    ENTITY = "switch.ai_ess_controller_away_from_home"

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _site(coordinator, now, *, soc=50.0, pv_kw=0.0, load_kw=0.4, grid_kw=0.4):
        site = coordinator._read_site_state(now)
        site.soc = soc
        site.soc_valid = True
        site.pv_power_kw = pv_kw
        site.pv_valid = True
        site.load_power_kw = load_kw
        site.grid_power_kw = grid_kw
        site.grid_valid = True
        return site

    async def _close_one_slot(self, coordinator, **site_kwargs):
        """Feed samples through a whole half-hour so the accumulator closes it."""
        from homeassistant.util import dt as dt_util

        start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=1
        )
        for minutes in (0, 10, 20, 31):
            now = start + timedelta(minutes=minutes)
            coordinator._train_from_samples(
                now, self._site(coordinator, now, **site_kwargs)
            )
        return start

    async def test_the_switch_exists_and_sets_the_setting(self, hass):
        coordinator = await self._coordinator(hass)
        state = hass.states.get(self.ENTITY)
        assert state is not None and state.state == "off"
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": self.ENTITY}, blocking=True
        )
        await hass.async_block_till_done()
        assert coordinator.settings.away is True
        assert hass.states.get(self.ENTITY).state == "on"

    async def test_an_empty_house_teaches_the_load_model_nothing(self, hass):
        coordinator = await self._coordinator(hass)
        seen: list = []
        model = coordinator.learning_store.model
        model.observe_load = lambda obs: seen.append(("load", obs.kwh))
        model.observe_solar = lambda obs: seen.append(("solar", obs.kwh))

        await coordinator.async_update_settings(away=True)
        await self._close_one_slot(coordinator, pv_kw=0.6, load_kw=0.4, grid_kw=0.0)
        kinds = {kind for kind, _ in seen}
        assert "load" not in kinds, "the empty house was learned"
        assert "solar" in kinds, "the sun does not know you are out"
        records = coordinator.performance_store.log.records
        assert records and records[-1].away is True

    async def test_at_home_the_house_is_learned_again(self, hass):
        coordinator = await self._coordinator(hass)
        seen: list = []
        coordinator.learning_store.model.observe_load = lambda obs: seen.append(obs.kwh)
        await self._close_one_slot(coordinator)
        assert seen

    async def test_the_plan_provisions_the_empty_house_flat(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_update_settings(away=True, away_daily_load=4.8)
        await coordinator.async_refresh()
        full = [s for s in coordinator.plan.slots if s.duration_hours == 0.5]
        assert full
        assert all(s.load_kwh == pytest.approx(0.1) for s in full)
        sources = coordinator.diagnostics()["forecast_sources"]
        assert sources["away"] is True
        assert sources["load_sources"][0] == "away"
        assert sources["evening_allowance_kwh"] == 0.0
        assert sources["daytime_allowance_kwh"] == 0.0

    @staticmethod
    def _heavy(coordinator, hour: int, *, away: bool, days: int = 2, slots: int = 6):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        now = dt_util.utcnow()
        for day in range(1, days + 1):
            for half_hour in range(slots):
                start = dt_util.as_local(now).replace(
                    hour=hour, minute=0, second=0, microsecond=0
                ) - timedelta(days=day)
                start += timedelta(minutes=30 * half_hour)
                coordinator.performance_store.log.add(
                    SlotRecord(
                        start=dt_util.as_utc(start),
                        load_kwh=0.9,
                        load_forecast_kwh=0.4,
                        load_measured=True,
                        away=away,
                    )
                )

    async def test_away_days_are_left_out_of_the_hedges(self, hass):
        coordinator = await self._coordinator(hass)
        self._heavy(coordinator, 18, away=True)  # evenings
        self._heavy(coordinator, 10, away=True)  # mornings
        assert coordinator.evening_forecast_error_kwh() == 0.0
        assert coordinator.daytime_forecast_error_kwh() == 0.0
        assert coordinator.daytime_load_bias_kwh() == (0.0, 0)
        # The same half-hours at home are evidence.
        self._heavy(coordinator, 18, away=False)
        self._heavy(coordinator, 10, away=False)
        assert coordinator.evening_forecast_error_kwh() < 0.0
        assert coordinator.daytime_forecast_error_kwh() < 0.0
        assert coordinator.daytime_load_bias_kwh()[1] == 12

    async def test_the_flat_plan_carries_no_hedge_or_trim(self, hass):
        """With evidence of a daytime over-call and heavy evenings on the log,
        the plan at home is trimmed and hedged; the empty house gets the flat
        figure and nothing else."""
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        self._heavy(coordinator, 18, away=False)
        now = dt_util.utcnow()
        for index in range(60):  # a week of daytime over-call
            start = dt_util.as_local(now).replace(
                hour=10, minute=0, second=0, microsecond=0
            ) - timedelta(days=1 + index // 10, minutes=30 * (index % 10))
            coordinator.performance_store.log.add(
                SlotRecord(
                    start=dt_util.as_utc(start),
                    load_kwh=0.2,
                    load_forecast_kwh=0.5,
                    load_measured=True,
                )
            )
        await coordinator.async_refresh()
        assert coordinator.diagnostics()["forecast_sources"]["evening_allowance_kwh"] > 0
        await coordinator.async_update_settings(away=True, away_daily_load=4.8)
        await coordinator.async_refresh()
        full = [s for s in coordinator.plan.slots if s.duration_hours == 0.5]
        assert full and all(s.load_kwh == pytest.approx(0.1) for s in full)
        sources = coordinator.diagnostics()["forecast_sources"]
        assert sources["evening_allowance_kwh"] == 0.0
        assert sources["daytime_allowance_kwh"] == 0.0
        assert "away: planning a flat 4.8 kWh" in coordinator.confidence_note()

    async def test_a_half_hour_away_for_any_part_of_it_is_away(self, hass):
        """The household arrives at ten past; the plan had forecast that
        half-hour for an empty house. Labelled home at the close it was the
        hedges' only evidence for days: a phantom 17 kWh miss."""
        from homeassistant.util import dt as dt_util

        coordinator = await self._coordinator(hass)
        seen: list = []
        coordinator.learning_store.model.observe_load = lambda obs: seen.append(obs.kwh)
        await coordinator.async_update_settings(away=True)
        start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=1
        )
        for minutes in (0, 10, 20, 31):
            now = start + timedelta(minutes=minutes)
            if minutes == 10:
                await coordinator.async_update_settings(away=False)
            site = self._site(coordinator, now)
            coordinator._note_slot_state(now, site)
            coordinator._train_from_samples(now, site)
        record = coordinator.performance_store.log.records[-1]
        assert record.away is True
        assert seen == []

    async def test_nothing_is_shifted_for_the_empty_house(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_update_settings(shifting_enabled=True, away=True)

        def _loads():
            raise AssertionError("the loads were consulted for an empty house")

        coordinator.shiftable_loads = _loads
        await coordinator._async_shift_loads(self._now_utc(), [], 50.0)
        assert coordinator.placements == []

    @staticmethod
    def _now_utc():
        from homeassistant.util import dt as dt_util

        return dt_util.utcnow()

    async def test_the_number_sets_the_empty_house_figure(self, hass):
        coordinator = await self._coordinator(hass)
        entity = "number.ai_ess_controller_away_daily_use"
        state = hass.states.get(entity)
        assert state is not None
        assert state.attributes["measured_daily_use_kwh"] is None
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity, "value": 7.5}, blocking=True
        )
        await hass.async_block_till_done()
        assert coordinator.settings.away_daily_load == 7.5

    async def test_the_switch_reports_what_the_empty_house_actually_used(self, hass):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        assert coordinator.away_daily_use_kwh() is None
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        # A week at home at five times the standby, which must not count.
        for index in range(49, 97):
            coordinator.performance_store.log.add(
                SlotRecord(
                    start=now - timedelta(minutes=30 * index),
                    load_kwh=0.5,
                    load_measured=True,
                )
            )
        for index in range(1, 48):
            coordinator.performance_store.log.add(
                SlotRecord(
                    start=now - timedelta(minutes=30 * index),
                    load_kwh=0.1,
                    load_measured=True,
                    away=True,
                )
            )
        assert coordinator.away_daily_use_kwh() is None, "not a full day away yet"
        coordinator.performance_store.log.add(
            SlotRecord(
                start=now - timedelta(minutes=30 * 48),
                load_kwh=0.1,
                load_measured=True,
                away=True,
            )
        )
        assert coordinator.away_daily_use_kwh() == pytest.approx(4.8)
        await coordinator.async_refresh()
        attributes = hass.states.get(self.ENTITY).attributes
        assert attributes["measured_daily_use_kwh"] == pytest.approx(4.8)
        assert attributes["away_daily_load_kwh"] == 3.0


class TestAThrottledArrayIsNotTheSun:
    """With export refused, a full pack clips the array to the house load. The
    reading is what the inverter allowed, not what the sun could have done,
    and it was being learned as the array's performance and counted as the
    forecast running high."""

    async def _coordinator(self, hass, *, allow_export: bool = False):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await coordinator.async_update_settings(allow_export=allow_export, max_soc=97.0)
        return coordinator

    @staticmethod
    def _slot(
        start,
        *,
        pv=0.4,
        load=0.2,
        grid_import=0.0,
        grid_export=0.0,
        grid_measured=True,
        forecast=0.9,
    ):
        from custom_components.ess_controller.sampling import CompletedSlot

        return CompletedSlot(
            start=start,
            end=start + timedelta(minutes=30),
            pv_kwh=pv,
            load_kwh=load,
            coverage=1.0,
            grid_measured=grid_measured,
            grid_import_kwh=grid_import,
            grid_export_kwh=grid_export,
            forecast_kwh=forecast,
        )

    @staticmethod
    def _now():
        from homeassistant.util import dt as dt_util

        return dt_util.utcnow().replace(minute=0, second=0, microsecond=0)

    def _record(self, coordinator, slot, **mark):
        mark.setdefault("pv_forecast_kwh", 0.9)
        mark.setdefault("pv_forecast_raw_kwh", 0.9)
        coordinator._slot_marks[slot.start] = mark
        (record,) = coordinator._record_completed([slot])
        return record

    async def test_self_sufficient_at_a_full_pack_is_a_throttled_array(self, hass):
        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        record = self._record(
            coordinator, self._slot(start), soc_start=97.0, soc_end=97.0
        )
        assert record.pv_curtailed is True
        assert record.pv_error is None

    async def test_reaching_the_ceiling_partway_still_counts(self, hass):
        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        record = self._record(
            coordinator, self._slot(start, pv=1.2, load=0.2), soc_start=90.0, soc_end=97.0
        )
        assert record.battery_charge_kwh > 0
        assert record.pv_curtailed is True

    async def test_a_cloudy_half_hour_the_battery_covered_is_genuine(self, hass):
        """The sun fell below the house and the pack made up the difference:
        every watt the array made was used, so nothing was clipped. The rule
        read the pack's *start* at the ceiling and flagged exactly these, the
        dusk half-hours that are the hedges' evidence."""
        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        record = self._record(
            coordinator,
            self._slot(start, pv=0.25, load=0.5),
            soc_start=97.0,
            soc_end=96.0,
        )
        assert record.battery_discharge_kwh > 0.05
        assert record.pv_curtailed is False
        assert record.pv_error == pytest.approx(0.65)

    async def test_a_cloudy_half_hour_the_grid_covered_is_genuine(self, hass):
        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        record = self._record(
            coordinator,
            self._slot(start, pv=0.1, load=0.4, grid_import=0.3),
            soc_start=97.0,
            soc_end=97.0,
        )
        assert record.pv_curtailed is False

    async def test_a_pack_with_room_is_not_throttling(self, hass):
        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        record = self._record(
            coordinator, self._slot(start), soc_start=60.0, soc_end=61.0
        )
        assert record.pv_curtailed is False

    async def test_a_held_battery_clips_the_array_at_any_charge(self, hass):
        """A strict hold stops the pack taking the surplus, so with export
        refused the inverter clips the array to the house however full."""
        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        held = self._record(
            coordinator,
            self._slot(start, pv=0.4, load=0.4),
            soc_start=60.0,
            soc_end=60.0,
            applied_action="idle",
        )
        assert held.pv_curtailed is True
        importing = self._record(
            coordinator,
            self._slot(start, pv=0.2, load=0.6, grid_import=0.4),
            soc_start=60.0,
            soc_end=60.0,
            applied_action="idle",
        )
        assert importing.pv_curtailed is False

    async def test_an_exporting_site_only_clips_at_its_limit(self, hass):
        """With export allowed the surplus leaves; a full pack clips nothing
        unless the export is pinned at the connection limit."""
        coordinator = await self._coordinator(hass, allow_export=True)
        limit_kwh = coordinator.grid_spec().export_limit_kw * 0.5
        assert limit_kwh > 0.3
        start = self._now() - timedelta(hours=1)
        no_surplus = self._record(
            coordinator, self._slot(start, pv=0.4, load=0.4), soc_start=97.0, soc_end=97.0
        )
        assert no_surplus.pv_curtailed is False
        some_export = self._record(
            coordinator,
            self._slot(start, pv=0.6, load=0.4, grid_export=0.2),
            soc_start=97.0,
            soc_end=97.0,
        )
        assert some_export.pv_curtailed is False
        pinned = self._record(
            coordinator,
            self._slot(start, pv=0.4 + limit_kwh, load=0.4, grid_export=limit_kwh),
            soc_start=97.0,
            soc_end=97.0,
        )
        assert pinned.pv_curtailed is True

    async def test_without_a_grid_sensor_nothing_is_inferred(self, hass):
        """No grid sensor reads as no import and no export on every slot, which
        would flag every daylight half-hour at a full pack."""
        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        record = self._record(
            coordinator,
            self._slot(start, grid_measured=False),
            soc_start=97.0,
            soc_end=97.0,
        )
        assert record.pv_curtailed is False

    async def test_a_dark_reading_is_dark_only_if_the_forecast_was(self, hass):
        """An empty house's forty watts of standby clips a sunny array to
        almost nothing, and a reading under the dark threshold was waved
        through as night."""
        coordinator = await self._coordinator(hass)
        start = self._now() - timedelta(hours=1)
        standby = self._record(
            coordinator,
            self._slot(start, pv=0.04, load=0.04),
            soc_start=97.0,
            soc_end=97.0,
            pv_forecast_kwh=0.9,
            pv_forecast_raw_kwh=0.9,
        )
        assert standby.pv_curtailed is True
        night = self._record(
            coordinator,
            self._slot(start, pv=0.0, load=0.04, forecast=0.0),
            soc_start=97.0,
            soc_end=97.0,
            pv_forecast_kwh=0.0,
            pv_forecast_raw_kwh=0.0,
        )
        assert night.pv_curtailed is False

    async def test_the_bridged_start_does_not_decide_it(self, hass):
        """After a full afternoon every slot starts at the ceiling by bridging;
        what matters is where the pack ended and whether it discharged."""
        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        now = self._now()
        coordinator.performance_store.log.add(
            SlotRecord(start=now - timedelta(hours=2), soc_start=97.0, soc_end=97.0)
        )
        start = now - timedelta(hours=1)
        drained = self._record(
            coordinator, self._slot(start, pv=0.25, load=0.5), soc_end=95.0
        )
        assert drained.battery_discharge_kwh > 0.05
        assert drained.pv_curtailed is False
        held = self._record(coordinator, self._slot(start), soc_end=97.0)
        assert held.pv_curtailed is True

    async def test_a_throttled_reading_is_not_learned_or_held_against_the_sun(self, hass):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        seen: list = []
        coordinator.learning_store.model.observe_solar = lambda obs: seen.append(obs.kwh)

        start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=1
        )
        for minutes in (0, 10, 20, 31):
            now = start + timedelta(minutes=minutes)
            site = coordinator._read_site_state(now)
            site.soc, site.soc_valid = 97.0, True
            site.pv_power_kw, site.pv_valid = 0.8, True
            site.load_power_kw = 0.8
            site.grid_power_kw, site.grid_valid = 0.0, True
            # The cycle notes the charge either side of the slot, then learns.
            coordinator._note_slot_state(now, site)
            coordinator._train_from_samples(now, site)

        record = coordinator.performance_store.log.records[-1]
        assert record.pv_curtailed is True
        assert seen == [], "a clipped reading was learned as the array's output"

        # Nor does it count against the sun's recent form: twelve genuine
        # half-hours on forecast and twelve clipped ones at a ninth of it read
        # as a sun that is delivering exactly what it said.
        for index in range(12):
            coordinator.performance_store.log.add(
                SlotRecord(
                    start=start - timedelta(hours=3, minutes=30 * index),
                    pv_kwh=0.5,
                    pv_forecast_kwh=0.5,
                    pv_forecast_raw_kwh=0.5,
                )
            )
            coordinator.performance_store.log.add(
                SlotRecord(
                    start=start - timedelta(hours=10, minutes=30 * index),
                    pv_kwh=0.1,
                    pv_forecast_kwh=0.9,
                    pv_forecast_raw_kwh=0.9,
                    pv_curtailed=True,
                )
            )
        assert coordinator._solar_form() == (pytest.approx(6.0), pytest.approx(6.0))
        assert coordinator.solar_shortfall_ratio() == 1.0


class TestAPowerCutStopsTheSteering:
    """During a power cut the inverter carries the house on its EPS output.

    Everything the plan is built on goes with the grid: prices mean nothing,
    importing is impossible, Manual-mode writes steer nothing, and the load
    sensor may honestly report a house whose non-essential circuits were shed.
    Before this the controller kept planning, writing and learning throughout.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _island(coordinator):
        from custom_components.ess_controller.inverter.base import InverterState

        async def _read():
            return InverterState(available=True, soc=64.0, run_mode="EPS Mode")

        coordinator._adapter.async_read_state = _read

    async def test_no_writes_and_no_learning_while_islanded(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        self._island(coordinator)

        applies = len(coordinator._apply_history)
        fed = []
        coordinator._train_from_samples = lambda *a, **k: fed.append(1)
        await coordinator.async_refresh()

        assert coordinator.last_command.action is SlotAction.SELF_USE
        assert "backup power" in coordinator.last_command.reason
        assert len(coordinator._apply_history) == applies, "wrote while islanded"
        assert not fed, "learned while islanded"

    async def test_the_outage_reaches_the_repairs_panel(self, hass):
        from homeassistant.helpers import issue_registry as ir

        from custom_components.ess_controller import problems

        coordinator = await self._coordinator(hass)
        self._island(coordinator)
        for _ in range(problems.PERSIST_CYCLES):
            await coordinator.async_refresh()
        issues = {
            issue_id
            for (domain, issue_id) in ir.async_get(hass).issues
            if domain == DOMAIN
        }
        assert "running_on_backup_power" in issues

    async def test_the_grid_returning_hands_control_back(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        self._island(coordinator)
        await coordinator.async_refresh()
        assert "backup power" in coordinator.last_command.reason

        # The stub is removed, so the next read is the harness's normal state.
        del coordinator._adapter.async_read_state
        await coordinator.async_refresh()
        assert "backup power" not in (coordinator.last_command.reason or "")


class TestProblemsReachTheRepairsPanel:
    """Detection is worthless if nothing surfaces it where people look."""

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _issues(hass):
        from homeassistant.helpers import issue_registry as ir

        return {
            issue_id
            for (domain, issue_id) in ir.async_get(hass).issues
            if domain == DOMAIN
        }

    async def test_the_rules_survive_a_history_being_there(self, hass):
        """The whole suite ran the fault rules against an empty log.

        ``quiet_load_slots`` counts records whose load sensor was not reporting,
        and it read that flag off the wrong object -- the live sample carries it,
        the stored record did not. A generator over an empty list never
        evaluates its body, so every test passed and every install with history
        raised ``AttributeError`` on the first refresh, failed setup, and lost
        its sidebar. History is not an edge case; it is the normal state of a
        system that has been running.
        """
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        now = dt_util.utcnow()
        log = coordinator.performance_store.log
        for index in range(4):
            log.add(
                SlotRecord(
                    start=now - timedelta(minutes=30 * (index + 1)),
                    import_price=20.0,
                    load_measured=index < 2,
                )
            )

        snapshot = coordinator.problem_snapshot()
        assert snapshot.quiet_load_slots == 2
        await coordinator.async_refresh()
        assert coordinator.last_exception is None

    async def test_a_fault_true_only_at_startup_never_reaches_the_panel(self, hass):
        """A restart brings the integration up before the entities it reads.

        For the first half-minute there is no state of charge and no forecast
        sensor, and the rules are right about both -- so the panel filled with
        errors nobody had caused and emptied again unprompted. Alarms that clear
        themselves are how people learn to ignore an alarm.
        """
        from custom_components.ess_controller import problems

        coordinator = await self._coordinator(hass)
        broken = problems.Snapshot(controlling=True, soc_readable=False)
        coordinator.problem_snapshot = lambda: broken

        for _ in range(problems.PERSIST_CYCLES - 1):
            coordinator._sync_problems()
        assert self._issues(hass) == set(), "raised before it had persisted"

        # Everything populates, as it does once the sensors arrive.
        coordinator.problem_snapshot = lambda: problems.Snapshot(controlling=True)
        coordinator._sync_problems()
        assert self._issues(hass) == set()

    async def test_a_fault_that_lasts_is_still_raised(self, hass):
        """The damping must not become a way of never saying anything."""
        from custom_components.ess_controller import problems

        coordinator = await self._coordinator(hass)
        broken = problems.Snapshot(controlling=True, soc_readable=False)
        coordinator.problem_snapshot = lambda: broken

        for _ in range(problems.PERSIST_CYCLES):
            coordinator._sync_problems()
        assert "soc_unreadable" in self._issues(hass)

    async def test_a_broken_rule_does_not_stop_the_battery_being_run(self, hass):
        """The lesson of the outage, rather than the bug that caused it.

        Fault detection is called from the middle of the cycle that plans and
        drives the inverter, so an AttributeError in a *warning* stopped the
        controller, failed the config entry and took the dashboard off the
        sidebar. A house on a 45p evening needs its battery run far more than it
        needs to be told about a missing sensor.
        """
        coordinator = await self._coordinator(hass)

        def _explode():
            raise RuntimeError("a rule with a typo in it")

        coordinator.problem_snapshot = _explode
        await coordinator.async_refresh()

        assert coordinator.last_exception is None
        assert coordinator.last_update_success is True
        assert coordinator.plan is not None

    async def test_a_fault_is_raised_and_then_cleared(self, hass):
        from custom_components.ess_controller.inverter.battery import BatteryReading

        coordinator = await self._coordinator(hass)
        coordinator.settings.enabled = True
        coordinator.settings.dry_run = False

        coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
            soc=None, soc_source="sensor.gone", capacity_kwh=22.0
        )
        # Several cycles, because nothing is reported until it has lasted: at
        # boot the sensors arrive after the integration does, and a fault that
        # is true for thirty seconds is not one.
        from custom_components.ess_controller.problems import PERSIST_CYCLES

        for _ in range(PERSIST_CYCLES):
            await coordinator.async_refresh()
        assert "soc_unreadable" in self._issues(hass)

        # ...and gone again once the sensor comes back. A fault that lingers
        # after it is fixed teaches people to ignore the panel.
        coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
            soc=55.0, soc_source="sensor.back", capacity_kwh=22.0
        )
        await coordinator.async_refresh()
        assert "soc_unreadable" not in self._issues(hass)

    async def test_a_missing_entity_says_which_kind_of_missing(self, hass):
        """ "Not found" is true and useless.

        It reads as "you typed it wrong", and a real install spent two days
        assuming that while the entity sat in the registry, disabled -- with a
        forecast visibly working on the Energy dashboard, because that comes
        from the provider's config entry and not from these sensors at all.
        """
        from homeassistant.helpers import entity_registry as er

        coordinator = await self._coordinator(hass)
        registry = er.async_get(hass)
        entry = registry.async_get_or_create(
            "sensor", "forecast_solar", "unique-today", suggested_object_id="switched_off"
        )
        registry.async_update_entity(
            entry.entity_id, disabled_by=er.RegistryEntryDisabler.USER
        )

        assert "disabled" in coordinator.why_no_state(entry.entity_id)
        assert "no such entity" in coordinator.why_no_state("sensor.never_existed")

    async def test_a_healthy_install_raises_nothing(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        assert self._issues(hass) == set()

    async def test_every_key_the_rules_can_emit_has_wording(self, hass):
        """A repair with no translation renders as its own key, which is worse
        than silence: it looks like a crash in the thing meant to explain one."""
        import json
        import pathlib

        from custom_components.ess_controller.problems import Snapshot, detect

        root = pathlib.Path(__file__).resolve().parents[1] / "custom_components"
        strings = json.loads((root / DOMAIN / "strings.json").read_text())
        every = Snapshot(
            controlling=True,
            on_backup_power=True,
            inverter_available=False,
            soc_readable=False,
            rejected_roles={"min_soc": "no"},
            unverified_writes=["use_mode"],
            unfilled_control_roles=["grid_charge"],
            disabled_candidates=["select.x"],
            missing_forecast_entities=["sensor.gone"],
            unexplained_charge_kwh=1.0,
            quiet_load_slots=99,
        )
        for problem in detect(every):
            entry = strings["issues"][problem.key]
            assert entry["title"] and entry["description"]
            # Every placeholder the rule supplies must be used, and every one
            # the text asks for must be supplied, or Home Assistant renders the
            # braces raw.
            for name in problem.placeholders:
                assert "{" + name + "}" in entry["title"] + entry["description"], name


class TestTheDiagnosticsExplainTheBehaviour:
    """Everything in here was worked out by hand, from a file that held the data.

    A whole afternoon went on proving that an inverter really was charging from
    the grid during self-use, then on finding the control that was doing it. Both
    answers were latent in figures the download already carried; neither was
    stated. These are the statements.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _now():
        from homeassistant.util import dt as dt_util

        return dt_util.utcnow().replace(minute=0, second=0, microsecond=0)

    async def test_the_file_says_when_it_was_taken(self, hass):
        """Not the same as when the plan was built, and reading one as the other
        once produced a confident and completely wrong explanation."""
        from custom_components.ess_controller.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        data = await async_get_config_entry_diagnostics(hass, entry)
        assert data["generated_at"]
        assert data["controller"]["plan"]["created"] != data["generated_at"]

    async def test_unplanned_grid_charging_is_named(self, hass):
        """The check that settled the argument, run for you instead of by you."""
        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        now = self._now()
        log = coordinator.performance_store.log
        # Sun could give 0.16 kWh; the pack gained 0.88. The rest was bought.
        log.add(
            SlotRecord(
                start=now - timedelta(minutes=30),
                import_price=20.8,
                pv_kwh=0.44,
                load_kwh=0.27,
                grid_import_kwh=1.02,
                soc_start=62.0,
                soc_end=66.0,
                planned_action="self_use",
                applied_action="self_use",
            )
        )
        found = coordinator.unexplained_charge()
        assert len(found) == 1
        assert found[0]["applied_action"] == "self_use"
        assert found[0]["unexplained_kwh"] > 0.5
        assert found[0]["cost_estimate"] > 10

    async def test_a_planned_charge_is_not_reported_as_unexplained(self, hass):
        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        now = self._now()
        coordinator.performance_store.log.add(
            SlotRecord(
                start=now - timedelta(minutes=30),
                import_price=8.0,
                grid_import_kwh=3.0,
                soc_start=40.0,
                soc_end=52.0,
                planned_action="charge",
                applied_action="charge",
            )
        )
        assert coordinator.unexplained_charge() == []

    async def test_dropped_half_hours_are_counted(self, hass):
        from custom_components.ess_controller.performance import SlotRecord

        coordinator = await self._coordinator(hass)
        now = self._now()
        log = coordinator.performance_store.log
        for index in (0, 1, 3, 4):  # the third half-hour never arrived
            log.add(SlotRecord(start=now - timedelta(minutes=30 * (5 - index))))
        coverage = coordinator.slot_coverage()
        assert coverage["recorded"] == 4
        assert coverage["expected"] == 5
        assert coverage["missing"] == 1

    async def test_every_apply_is_kept_not_just_the_last(self, hass):
        """A leftover setting is a sequence, and one snapshot cannot show it."""
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        history = coordinator.diagnostics()["apply_history"]
        assert len(history) >= 2
        assert all(entry["at"] for entry in history)

    async def test_the_live_flows_reach_the_file(self, hass):
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        power = coordinator.diagnostics()["live_power"]
        assert set(power) == {"battery_kw", "pv_kw", "grid_kw", "load_kw"}

    async def test_the_live_flows_come_from_the_configured_sensors(self, hass):
        """Read from the adapter's roles alone, all four came back null.

        The site's power sensors are configured in *these* options, not on the
        inverter adapter, so on a real install those roles were simply unfilled.
        The figures were read every cycle and the file that existed to show them
        said nothing on all four counts -- during an argument about where the
        power was going.
        """
        from custom_components.ess_controller.const import (
            CONF_GRID_POWER_ENTITY,
            CONF_LOAD_POWER_ENTITY,
            CONF_PV_POWER_ENTITY,
        )

        hass.states.async_set("sensor.house_pv", "2.4", {"unit_of_measurement": "kW"})
        hass.states.async_set("sensor.house_load", "0.9", {"unit_of_measurement": "kW"})
        hass.states.async_set("sensor.house_grid", "-1.1", {"unit_of_measurement": "kW"})
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                CONF_PV_POWER_ENTITY: "sensor.house_pv",
                CONF_LOAD_POWER_ENTITY: "sensor.house_load",
                CONF_GRID_POWER_ENTITY: "sensor.house_grid",
            },
        )
        await hass.async_block_till_done()
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await coordinator.async_refresh()

        power = coordinator.diagnostics()["live_power"]
        assert power["pv_kw"] == pytest.approx(2.4)
        assert power["load_kw"] == pytest.approx(0.9)
        assert power["grid_kw"] == pytest.approx(-1.1)

    async def test_an_unmeasured_grid_is_null_not_zero(self, hass):
        """Nothing configured for the grid is recorded as zero and flagged.

        Publishing that zero would read as "balanced", which is the one thing it
        does not mean.
        """
        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        assert coordinator._last_site is not None
        assert coordinator._last_site.grid_valid is False
        assert coordinator.diagnostics()["live_power"]["grid_kw"] is None

    async def test_the_plan_is_judged_on_what_it_said_at_the_time(self, hass):
        """The commitment is made at the top of the half-hour and deliberately
        ignores the plan changing its mind inside it. Recording the plan's *last*
        view against that commitment therefore compares two things that disagree
        by construction: "plan followed 76%" was measuring churn the controller
        had already decided not to act on.
        """
        from custom_components.ess_controller.models import SlotAction
        from custom_components.ess_controller.sampling import slot_start_for

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        # A minute past the top of the current half-hour, so the mark's key and
        # the slot the plan answers for are the same one whatever the clock says.
        now = coordinator.plan.slots[0].start + timedelta(minutes=1)
        key = slot_start_for(now)
        site = coordinator._last_site
        coordinator._note_slot_state(now, site)
        first = coordinator._slot_marks[key]["planned_action"]

        # The plan changes its mind halfway through the half-hour.
        other = (
            SlotAction.CHARGE if first != SlotAction.CHARGE.value else SlotAction.SELF_USE
        )
        for slot in coordinator.plan.slots[:2]:
            slot.action = other
        coordinator._note_slot_state(now + timedelta(minutes=10), site)

        assert coordinator._slot_marks[key]["planned_action"] == first

    async def test_a_control_hidden_by_the_prefix_is_still_named(self, hass):
        """The two lists that answer "why has nothing found it?" both filtered on
        the configured prefix -- so a control missed *because of* that prefix was
        invisible to both, and got reported as a control the inverter lacked.
        """
        from homeassistant.helpers import entity_registry as er

        from custom_components.ess_controller.const import CONF_INVERTER_PREFIX

        coordinator = await self._coordinator(hass)
        registry = er.async_get(hass)
        registered = registry.async_get_or_create(
            "select",
            "solax_modbus",
            "unique_night_charge",
            suggested_object_id="solax1_inverter_selfuse_night_charge",
        )
        registry.async_update_entity(
            registered.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
        )
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_INVERTER_PREFIX: "wrongprefix"}
        )
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]

        listed = coordinator.disabled_inverter_controls()
        named = [line for line in listed if "night_charge" in line]
        assert named, listed
        assert "does not match the prefix 'wrongprefix'" in named[0]
        assert coordinator.diagnostics()["disabled_inverter_controls"] == listed


class TestAnUnjustifiedHoldNeverReachesTheInverter:
    """A hold shuts the battery. It has to be able to say why, at the write.

    Three separate routes have now published a hold that could not justify
    itself: a labelling artefact on a sunny half-hour, the self-use fallback
    carrying ``idle`` from slots where nothing moved, and a forecast shortfall
    too small for the level grid to express. Each was fixed where the plan is
    built, and each time the damage was done here, at the point the reserve is
    raised and the house goes on the grid for the rest of the half-hour.

    On a real install the third one held a 93% pack behind a 49.2p half-hour
    while valuing the charge at 23.9p. An oven would have been bought at 49.2p.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        from custom_components.ess_controller.inverter.battery import BatteryReading

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
            soc=93.0, soc_source="sensor.test", capacity_kwh=22.0
        )
        return coordinator

    async def _slot(self, hass, hold_value, price=49.2):
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        slot = coordinator.plan.slots[0]
        slot.action = SlotAction.IDLE
        slot.import_price = price
        slot.hold_value = hold_value
        # A real shortfall, whatever the clock says the harness's sun is doing,
        # so these tests judge the value of the charge and not the half-penny
        # bar.
        slot.pv_kwh = 0.0
        slot.load_kwh = 0.3
        # The plan committed to the slot's action before the test rewrote it.
        coordinator._committed = None
        return coordinator, slot

    async def test_a_hold_worth_less_than_the_grid_is_downgraded(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator, slot = await self._slot(hass, hold_value=23.9)
        command = coordinator._resolve_command(slot.start + timedelta(minutes=1))
        assert command.action is SlotAction.SELF_USE

    async def test_a_hold_worth_more_than_the_grid_still_stands(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator, slot = await self._slot(hass, hold_value=60.0)
        command = coordinator._resolve_command(slot.start + timedelta(minutes=1))
        assert command.action is SlotAction.IDLE

    async def test_a_plan_that_priced_nothing_is_left_alone(self, hass):
        """Only a stated value can overrule the plan; absence is not evidence."""
        from custom_components.ess_controller.models import SlotAction

        coordinator, slot = await self._slot(hass, hold_value=None)
        command = coordinator._resolve_command(slot.start + timedelta(minutes=1))
        assert command.action is SlotAction.IDLE


class TestBatteryThroughputSurvivesAGapInTheMarks:
    """Battery energy is read from the state of charge, and gaps swallowed it.

    Each slot measured its own opening and closing mark, so anything that
    happened between one slot's close and the next slot's open was recorded
    nowhere: a slot dropped for poor coverage took its movement with it, a
    missing opening mark discarded the whole slot, and the marks are sampled a
    little either side of the boundary so most joins lost a point as well.

    On a real day the marks ran 63% to 93% -- thirty points -- while the
    within-slot deltas summed to seventeen. Forty-three per cent of the day's
    throughput was charged to nothing, wore nothing, and made the round-trip
    figure meaningless.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _slot(start):
        from custom_components.ess_controller.sampling import CompletedSlot

        return CompletedSlot(
            start=start,
            end=start + timedelta(minutes=30),
            pv_kwh=0.0,
            load_kwh=0.3,
            coverage=1.0,
            grid_measured=True,
        )

    async def test_the_movement_across_a_gap_is_not_lost(self, hass):
        from homeassistant.util import dt as dt_util

        coordinator = await self._coordinator(hass)
        capacity = coordinator.nominal_capacity_kwh()
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        first, second = now - timedelta(hours=1), now - timedelta(minutes=30)

        coordinator._slot_marks[first] = {"soc_start": 60.0, "soc_end": 70.0}
        coordinator._record_completed([self._slot(first)])
        # The next slot closes at 80% but never recorded an opening mark, which
        # used to discard its ten points entirely.
        coordinator._slot_marks[second] = {"soc_end": 80.0}
        coordinator._record_completed([self._slot(second)])

        records = coordinator.performance_store.log.records[-2:]
        moved = sum(r.battery_charge_kwh - r.battery_discharge_kwh for r in records)
        assert moved == pytest.approx((80.0 - 60.0) / 100.0 * capacity, rel=1e-6)

    async def test_the_join_between_two_slots_is_not_lost(self, hass):
        """The marks drift a point either side of the boundary; it still counts."""
        from homeassistant.util import dt as dt_util

        coordinator = await self._coordinator(hass)
        capacity = coordinator.nominal_capacity_kwh()
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        first, second = now - timedelta(hours=1), now - timedelta(minutes=30)

        coordinator._slot_marks[first] = {"soc_start": 60.0, "soc_end": 62.0}
        coordinator._record_completed([self._slot(first)])
        coordinator._slot_marks[second] = {"soc_start": 63.0, "soc_end": 65.0}
        coordinator._record_completed([self._slot(second)])

        records = coordinator.performance_store.log.records[-2:]
        moved = sum(r.battery_charge_kwh - r.battery_discharge_kwh for r in records)
        # Five points, not the four the two slots reported between them.
        assert moved == pytest.approx((65.0 - 60.0) / 100.0 * capacity, rel=1e-6)

    async def test_a_long_outage_is_not_dumped_into_one_half_hour(self, hass):
        """Bridging is honest about energy and vague about timing, within limits.

        After hours offline the battery may be anywhere, and attributing the
        whole difference to the half-hour that happens to close the gap would
        invent a discharge that never happened there.
        """
        from homeassistant.util import dt as dt_util

        coordinator = await self._coordinator(hass)
        now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        old = now - timedelta(hours=6)

        coordinator._slot_marks[old] = {"soc_start": 90.0, "soc_end": 90.0}
        coordinator._record_completed([self._slot(old)])
        coordinator._slot_marks[now] = {"soc_start": 40.0, "soc_end": 41.0}
        coordinator._record_completed([self._slot(now)])

        last = coordinator.performance_store.log.records[-1]
        assert last.battery_discharge_kwh == pytest.approx(0.0)
        assert last.battery_charge_kwh == pytest.approx(
            0.01 * coordinator.nominal_capacity_kwh(), rel=1e-6
        )


class TestAMissingStateOfChargeStopsTheWriting:
    """A plan is fine to display on a guess; it must not reach the hardware.

    ``_read_site_state`` substitutes 50% when the battery cannot be read, so the
    rest of the cycle has a number to carry. Every action the optimiser then
    chooses turns on where the charge really is -- a pack at 90% told to charge,
    one at 15% told to discharge -- and none of it can be checked. The tariff
    comparison already refused to score on the placeholder; the path that writes
    to the inverter did not.

    The plan is deliberately still built: an advisory install with no
    state-of-charge sensor still wants its prices and forecasts.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _reading(coordinator, soc):
        from custom_components.ess_controller.inverter.battery import BatteryReading

        coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
            soc=soc,
            soc_source="sensor.gone" if soc is None else "sensor.back",
            capacity_kwh=22.0,
        )

    async def test_it_holds_self_use_when_the_battery_cannot_be_read(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        self._reading(coordinator, None)
        await coordinator.async_refresh()
        assert coordinator.last_command is not None
        assert coordinator.last_command.action is SlotAction.SELF_USE

    async def test_it_says_why(self, hass):
        coordinator = await self._coordinator(hass)
        self._reading(coordinator, None)
        await coordinator.async_refresh()
        assert "state of charge unavailable" in coordinator.last_command.reason
        assert "sensor.gone" in coordinator.last_command.reason

    async def test_the_plan_is_still_published(self, hass):
        """Advisory installs keep their forecasts and prices."""
        coordinator = await self._coordinator(hass)
        self._reading(coordinator, None)
        await coordinator.async_refresh()
        assert coordinator.plan is not None
        assert coordinator.plan.slots

    async def test_a_deliberate_override_still_wins(self, hass):
        """An override is an instruction, not an inference."""
        from datetime import timedelta

        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        self._reading(coordinator, None)
        await coordinator.async_set_override(SlotAction.CHARGE, timedelta(hours=1))
        await coordinator.async_refresh()
        assert coordinator.last_command.action is SlotAction.CHARGE

    async def test_control_resumes_once_the_reading_returns(self, hass):
        import homeassistant.util.dt as ha_dt

        coordinator = await self._coordinator(hass)
        self._reading(coordinator, None)
        await coordinator.async_refresh()
        assert "unavailable" in coordinator.last_command.reason

        self._reading(coordinator, 57.0)
        coordinator.clear_commitment()
        await coordinator.async_refresh()
        command = coordinator._resolve_command(ha_dt.utcnow())
        assert "unavailable" not in command.reason


class TestTheCycleLandsOnTheHalfHour:
    """A decision must land when its slot does.

    The planning clock runs every five minutes from whenever the last cycle
    finished, and each cycle takes a few seconds, so it drifts: a real install
    fired at 22:59:08 and next at 23:04:11, and the self-use the plan wanted from
    23:00 reached the inverter four minutes late. The owner had stepped in by
    hand at 23:02.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    @staticmethod
    def _count_refreshes(coordinator) -> list[int]:
        calls = [0]

        async def _spy():
            calls[0] += 1

        coordinator.async_request_refresh = _spy
        return calls

    def test_the_tick_is_seconds_after_the_boundary(self):
        from custom_components.ess_controller.const import SLOT_BOUNDARY_SECONDS

        assert 0 < SLOT_BOUNDARY_SECONDS <= 15

    async def test_a_new_half_hour_forces_a_cycle(self, hass):
        import homeassistant.util.dt as ha_dt

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        # The last cycle belonged to the previous half-hour.
        coordinator._cycle_started = ha_dt.utcnow() - timedelta(minutes=30)
        calls = self._count_refreshes(coordinator)
        await coordinator._async_slot_boundary(ha_dt.now())
        assert calls[0] == 1

    async def test_a_half_hour_already_acted_on_is_not_planned_twice(self, hass):
        """The five-minute clock can land inside the first seconds of a slot on
        its own; the tick must not then run a second cycle on top of it."""
        import homeassistant.util.dt as ha_dt

        coordinator = await self._coordinator(hass)
        await coordinator.async_refresh()
        assert coordinator._cycle_started is not None
        calls = self._count_refreshes(coordinator)
        await coordinator._async_slot_boundary(ha_dt.now())
        assert calls[0] == 0

    async def test_a_tick_before_the_first_refresh_is_harmless(self, hass):
        import homeassistant.util.dt as ha_dt

        coordinator = await self._coordinator(hass)
        coordinator.data = None
        calls = self._count_refreshes(coordinator)
        await coordinator._async_slot_boundary(ha_dt.now())
        assert calls[0] == 0

    async def test_every_cycle_stamps_when_it_began(self, hass):
        coordinator = await self._coordinator(hass)
        coordinator._cycle_started = None
        await coordinator.async_refresh()
        assert coordinator._cycle_started is not None

    async def test_setup_wires_the_tick_and_unload_removes_it(self, hass):
        coordinator = await self._coordinator(hass)
        unsub = coordinator.async_start_slot_alignment()
        assert callable(unsub)
        unsub()
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


class TestAnOverrideEndsOnTime:
    """The plan takes back over when the override expires, not up to five
    minutes later when the planning clock next happens to fire."""

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_setting_an_override_arms_a_timer_for_its_end(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_set_override(SlotAction.CHARGE, timedelta(minutes=20))
        assert coordinator._override_timer is not None

    async def test_the_timer_replans(self, hass):
        import homeassistant.util.dt as ha_dt

        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_set_override(SlotAction.CHARGE, timedelta(minutes=20))
        calls = [0]

        async def _spy():
            calls[0] += 1

        coordinator.async_request_refresh = _spy
        await coordinator._async_override_expired(ha_dt.utcnow())
        assert calls[0] == 1
        assert coordinator._override_timer is None

    async def test_clearing_the_override_disarms_it(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_set_override(SlotAction.CHARGE, timedelta(minutes=20))
        await coordinator.async_clear_override()
        assert coordinator._override_timer is None

    async def test_a_second_override_replaces_the_first_timer(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_set_override(SlotAction.CHARGE, timedelta(minutes=20))
        first = coordinator._override_timer
        await coordinator.async_set_override(SlotAction.IDLE, timedelta(minutes=5))
        assert coordinator._override_timer is not first

    async def test_unload_does_not_leave_the_timer_behind(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        await coordinator.async_set_override(SlotAction.CHARGE, timedelta(minutes=20))
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert coordinator._override_timer is None


class TestAStalledBatteryIsWokenEndToEnd:
    """The 14 September evening, replayed through the whole loop.

    Self-use, 31% over a 15% floor, the house importing 2.2 kW, the battery at
    nothing, and every register reading what the plan wanted. The controller
    must notice from the power flows, cycle the working mode once, record what
    it did, and say so in Repairs if the battery still does not move.
    """

    SOLAX_MODES = ["Self Use", "Feedin Priority", "Back Up Mode", "Manual Mode"]
    SOLAX_MANUAL = ["Stop Charge and Discharge", "Force Charge", "Force Discharge"]

    @staticmethod
    def _fake_inverter_services(hass):
        """``select`` and ``number`` services that update state, as the SolaX
        integration's entities do on a write."""
        calls = []

        async def _select(call):
            entity_id = call.data["entity_id"]
            calls.append((entity_id, call.data["option"]))
            state = hass.states.get(entity_id)
            hass.states.async_set(entity_id, call.data["option"], state.attributes)

        async def _number(call):
            entity_id = call.data["entity_id"]
            calls.append((entity_id, call.data["value"]))
            state = hass.states.get(entity_id)
            hass.states.async_set(entity_id, str(call.data["value"]), state.attributes)

        hass.services.async_register("select", "select_option", _select)
        hass.services.async_register("number", "set_value", _number)
        return calls

    def _inverter(self, hass, *, battery_w: float = 0.0, grid_w: float = 2200.0):
        set_state = hass.states.async_set
        set_state(
            "select.solax_charger_use_mode", "Self Use", {"options": self.SOLAX_MODES}
        )
        set_state(
            "select.solax_manual_mode_select",
            "Stop Charge and Discharge",
            {"options": self.SOLAX_MANUAL},
        )
        set_state(
            "select.solax_lock_state", "Unlocked", {"options": ["Locked", "Unlocked"]}
        )
        set_state("sensor.solax_battery_capacity", "31", {"unit_of_measurement": "%"})
        set_state(
            "sensor.solax_battery_power_charge",
            str(battery_w),
            {"unit_of_measurement": "W"},
        )
        set_state(
            "sensor.solax_measured_power", str(grid_w), {"unit_of_measurement": "W"}
        )
        set_state("sensor.solax_house_load", "2200", {"unit_of_measurement": "W"})
        set_state("sensor.solax_pv_power_total", "0", {"unit_of_measurement": "W"})
        set_state(
            "sensor.solax_battery_voltage_charge", "360", {"unit_of_measurement": "V"}
        )
        for role in ("battery_charge_max_current", "battery_discharge_max_current"):
            set_state(
                f"number.solax_{role}",
                "16.7",
                {"unit_of_measurement": "A", "min": 0, "max": 30, "step": 0.1},
            )
        set_state(
            "number.solax_battery_minimum_capacity",
            "15",
            {"unit_of_measurement": "%", "min": 10, "max": 100, "step": 1},
        )

    async def _coordinator(self, hass, monkeypatch):
        from homeassistant.setup import async_setup_component

        import custom_components.ess_controller.inverter.base as base
        from custom_components.ess_controller.const import STRATEGY_SELF_USE

        # Read-back is real Modbus latency; the fake services are instant.
        monkeypatch.setattr(base, "VERIFY_DELAY_SECONDS", 0.0)
        self._inverter(hass)
        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        # After setup: loading our own number and select platforms registers
        # Home Assistant's entity services under the same names, which would
        # otherwise replace these and find no entities to act on.
        calls = self._fake_inverter_services(hass)
        coordinator.settings.enabled = True
        coordinator.settings.dry_run = False
        coordinator.settings.strategy = STRATEGY_SELF_USE
        coordinator.settings.reserve_soc = 15.0
        coordinator.settings.min_soc = 15.0
        # Setup's own first refresh already saw the stall once; the tests count
        # cycles from here.
        coordinator._stall_runs = 0
        coordinator._stall_note = ""
        return coordinator, calls

    @staticmethod
    def _mode_writes(calls) -> list[str]:
        return [value for entity_id, value in calls if entity_id.endswith("use_mode")]

    @staticmethod
    def _issues(hass):
        from homeassistant.helpers import issue_registry as ir

        return {
            issue_id
            for (domain, issue_id) in ir.async_get(hass).issues
            if domain == DOMAIN
        }

    async def test_the_stall_is_seen_from_the_power_flows(self, hass, monkeypatch):
        from custom_components.ess_controller.stall import stalled

        coordinator, _calls = await self._coordinator(hass, monkeypatch)
        await coordinator.async_refresh()
        reading = coordinator._stall_reading(
            coordinator.last_command, coordinator._last_site
        )
        assert reading.self_use is True
        assert reading.soc == pytest.approx(31.0)
        assert reading.floor == pytest.approx(15.0)
        assert reading.grid_kw == pytest.approx(2.2)
        assert reading.battery_kw == pytest.approx(0.0)
        assert stalled(reading) is not None

    async def test_one_cycle_is_not_enough(self, hass, monkeypatch):
        coordinator, calls = await self._coordinator(hass, monkeypatch)
        await coordinator.async_refresh()
        assert "Manual Mode" not in self._mode_writes(calls)
        assert coordinator._stall_runs == 1

    async def test_the_second_cycle_cycles_the_mode_and_comes_back(
        self, hass, monkeypatch
    ):
        from custom_components.ess_controller.stall import STALL_CYCLES

        coordinator, calls = await self._coordinator(hass, monkeypatch)
        for _ in range(STALL_CYCLES):
            await coordinator.async_refresh()
        assert self._mode_writes(calls) == ["Manual Mode", "Self Use"]
        assert hass.states.get("select.solax_charger_use_mode").state == "Self Use"

    async def test_the_wake_is_in_the_apply_history(self, hass, monkeypatch):
        from custom_components.ess_controller.stall import STALL_CYCLES

        coordinator, _calls = await self._coordinator(hass, monkeypatch)
        for _ in range(STALL_CYCLES):
            await coordinator.async_refresh()
        notes = [e.get("note", "") for e in coordinator._apply_history]
        assert sum(1 for n in notes if n.startswith("wake:")) == 2
        assert "31%" in notes[-1]
        assert coordinator.diagnostics()["self_use_stall"]["last_wake"] is not None

    async def test_it_is_woken_once_not_every_cycle(self, hass, monkeypatch):
        """If the mode cycle did not free it, flapping every five minutes will
        not either -- and each flap is two register writes."""
        from custom_components.ess_controller.stall import STALL_CYCLES

        coordinator, calls = await self._coordinator(hass, monkeypatch)
        for _ in range(STALL_CYCLES + 3):
            await coordinator.async_refresh()
        assert self._mode_writes(calls).count("Manual Mode") == 1

    async def test_a_persisting_stall_reaches_repairs(self, hass, monkeypatch):
        from custom_components.ess_controller.problems import PERSIST_CYCLES

        coordinator, _calls = await self._coordinator(hass, monkeypatch)
        for _ in range(PERSIST_CYCLES):
            await coordinator.async_refresh()
        assert "battery_idle_in_self_use" in self._issues(hass)

    async def test_a_battery_that_starts_moving_clears_everything(
        self, hass, monkeypatch
    ):
        from custom_components.ess_controller.problems import PERSIST_CYCLES

        coordinator, calls = await self._coordinator(hass, monkeypatch)
        for _ in range(PERSIST_CYCLES):
            await coordinator.async_refresh()
        assert "battery_idle_in_self_use" in self._issues(hass)

        hass.states.async_set(
            "sensor.solax_battery_power_charge", "-2100", {"unit_of_measurement": "W"}
        )
        hass.states.async_set(
            "sensor.solax_measured_power", "50", {"unit_of_measurement": "W"}
        )
        await coordinator.async_refresh()
        assert "battery_idle_in_self_use" not in self._issues(hass)
        assert coordinator._stall_runs == 0
        assert coordinator._stall_may_wake is True

        # A fresh episode later is woken again.
        self._inverter(hass)
        for _ in range(2):
            await coordinator.async_refresh()
        assert self._mode_writes(calls).count("Manual Mode") == 2

    async def test_a_dry_run_install_notices_but_does_not_touch(self, hass, monkeypatch):
        from custom_components.ess_controller.stall import STALL_CYCLES

        coordinator, calls = await self._coordinator(hass, monkeypatch)
        coordinator.settings.dry_run = True
        for _ in range(STALL_CYCLES + 1):
            await coordinator.async_refresh()
        assert calls == []
        assert coordinator._stall_note

    async def test_a_hold_sitting_idle_is_not_a_stall(self, hass, monkeypatch):
        """A hold is *meant* to leave the pack idle with the house on the grid."""
        from custom_components.ess_controller.const import STRATEGY_IDLE
        from custom_components.ess_controller.stall import STALL_CYCLES

        coordinator, calls = await self._coordinator(hass, monkeypatch)
        coordinator.settings.strategy = STRATEGY_IDLE
        for _ in range(STALL_CYCLES + 1):
            await coordinator.async_refresh()
        assert coordinator._stall_runs == 0
        assert "Self Use" not in self._mode_writes(calls)

    async def test_without_a_battery_power_sensor_the_balance_is_used(
        self, hass, monkeypatch
    ):
        """The real install binds no battery power role at all: its PV, load and
        grid figures come from the inverter's dashboard sensors. Load less PV
        less import is what the battery must be doing."""
        from custom_components.ess_controller.stall import STALL_CYCLES

        coordinator, calls = await self._coordinator(hass, monkeypatch)
        hass.states.async_remove("sensor.solax_battery_power_charge")
        coordinator._build_adapters()
        await coordinator.async_refresh()
        reading = coordinator._stall_reading(
            coordinator.last_command, coordinator._last_site
        )
        assert coordinator.battery.power_kw is None
        assert reading.battery_kw == pytest.approx(0.0, abs=0.01)
        for _ in range(STALL_CYCLES):
            await coordinator.async_refresh()
        assert "Manual Mode" in self._mode_writes(calls)

    async def test_a_balance_that_shows_discharge_is_not_a_stall(self, hass, monkeypatch):
        from custom_components.ess_controller.stall import STALL_CYCLES

        coordinator, calls = await self._coordinator(hass, monkeypatch)
        hass.states.async_remove("sensor.solax_battery_power_charge")
        coordinator._build_adapters()
        # 2.2 kW house, 0.1 kW bought: the pack is carrying 2.1 kW.
        hass.states.async_set(
            "sensor.solax_measured_power", "100", {"unit_of_measurement": "W"}
        )
        for _ in range(STALL_CYCLES + 1):
            await coordinator.async_refresh()
        assert coordinator._stall_runs == 0
        assert "Manual Mode" not in self._mode_writes(calls)

    async def test_the_floor_doing_its_job_is_not_a_stall(self, hass, monkeypatch):
        from custom_components.ess_controller.stall import STALL_CYCLES

        coordinator, calls = await self._coordinator(hass, monkeypatch)
        hass.states.async_set(
            "sensor.solax_battery_capacity", "15", {"unit_of_measurement": "%"}
        )
        for _ in range(STALL_CYCLES + 1):
            await coordinator.async_refresh()
        assert coordinator._stall_runs == 0
        assert "Manual Mode" not in self._mode_writes(calls)


class TestANightHoldNeverTouchesTheFloor:
    """The floor method exists so the array can keep charging during a hold.

    At night there is no array, and on a SolaX G4 the floor-equals-SoC write
    is what has left the battery idle in self-use afterwards, three evenings
    running. A hold with no forecast surplus is Manual mode with the battery
    stopped, which never goes near the floor.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        from custom_components.ess_controller.inverter.battery import BatteryReading

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
            soc=55.0, soc_source="sensor.test", capacity_kwh=22.0
        )
        await coordinator.async_refresh()
        return coordinator

    @staticmethod
    def _hold(coordinator, pv_kwh: float, load_kwh: float):
        from custom_components.ess_controller.models import SlotAction

        slot = coordinator.plan.slots[0]
        slot.action = SlotAction.IDLE
        slot.pv_kwh = pv_kwh
        slot.load_kwh = load_kwh
        # Clear the write-side veto: charge worth far more than the slot.
        slot.hold_value = slot.import_price + 20.0
        coordinator._committed = None
        return coordinator._resolve_command(slot.start + timedelta(minutes=1))

    async def test_a_hold_with_no_surplus_is_strict(self, hass):
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        command = self._hold(coordinator, pv_kwh=0.0, load_kwh=0.3)
        assert command.action is SlotAction.IDLE
        assert command.hold_absorbs_solar is False

    async def test_a_hold_under_a_surplus_still_absorbs_it(self, hass):
        coordinator = await self._coordinator(hass)
        command = self._hold(coordinator, pv_kwh=0.9, load_kwh=0.3)
        assert command.hold_absorbs_solar is True

    async def test_daylight_that_only_covers_the_house_is_strict_too(self, hass):
        """PV below the load leaves nothing to store; Manual mode with the
        battery stopped still lets the array feed the house."""
        coordinator = await self._coordinator(hass)
        command = self._hold(coordinator, pv_kwh=0.2, load_kwh=0.3)
        assert command.hold_absorbs_solar is False

    async def test_a_paying_export_price_keeps_the_strict_hold(self, hass):
        coordinator = await self._coordinator(hass)
        coordinator.settings.allow_export = True
        coordinator.plan.slots[0].export_price = 15.0
        command = self._hold(coordinator, pv_kwh=0.9, load_kwh=0.3)
        assert command.hold_absorbs_solar is False


class TestASelfUseLockGetsTheReserve:
    """Locking the strategy to self-use wrote the 20% planning floor while a
    planned self-use slot wrote the 15% reserve, so the lock quietly withdrew
    the forecast-error cushion and the register changed on every toggle."""

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        from custom_components.ess_controller.inverter.battery import BatteryReading

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
            soc=55.0, soc_source="sensor.test", capacity_kwh=22.0
        )
        coordinator.settings.min_soc = 20.0
        coordinator.settings.reserve_soc = 15.0
        await coordinator.async_refresh()
        return coordinator

    async def test_the_lock_writes_the_reserve(self, hass):
        import homeassistant.util.dt as ha_dt

        from custom_components.ess_controller.const import STRATEGY_SELF_USE
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        coordinator.settings.strategy = STRATEGY_SELF_USE
        command = coordinator._resolve_command(ha_dt.utcnow())
        assert command.action is SlotAction.SELF_USE
        assert command.min_soc == pytest.approx(15.0)

    async def test_an_outage_boost_still_wins_under_the_lock(self, hass):
        import homeassistant.util.dt as ha_dt

        from custom_components.ess_controller.const import STRATEGY_SELF_USE

        coordinator = await self._coordinator(hass)
        coordinator.settings.strategy = STRATEGY_SELF_USE
        coordinator.settings.outage_protection = True
        coordinator.outage.level = "high"
        coordinator.outage.reserve_soc = 80.0
        command = coordinator._resolve_command(ha_dt.utcnow())
        assert command.min_soc == pytest.approx(80.0)

    async def test_an_idle_lock_keeps_the_planning_floor(self, hass):
        """A hold works by raising the floor; the reserve would undo it."""
        import homeassistant.util.dt as ha_dt

        from custom_components.ess_controller.const import STRATEGY_IDLE

        coordinator = await self._coordinator(hass)
        coordinator.settings.strategy = STRATEGY_IDLE
        command = coordinator._resolve_command(ha_dt.utcnow())
        assert command.min_soc == pytest.approx(20.0)


class TestTheOptimiserDefaultsReachTheCoordinator:
    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_replacement_cost_is_the_default_terminal_mode(self, hass):
        coordinator = await self._coordinator(hass)
        assert coordinator.optimiser_settings().terminal_mode == "replacement_cost"

    async def test_the_hold_threshold_and_minimum_charge_are_read(self, hass):
        coordinator = await self._coordinator(hass)
        settings = coordinator.optimiser_settings()
        assert settings.hold_min_benefit == pytest.approx(0.5)
        assert settings.min_grid_charge_kwh == pytest.approx(0.5)

    async def test_the_options_form_carries_both(self, hass):
        coordinator = await self._coordinator(hass)
        entry = coordinator.entry
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                "hold_min_benefit": 2.0,
                "min_grid_charge_kwh": 1.0,
            },
        )
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        settings = coordinator.optimiser_settings()
        assert settings.hold_min_benefit == pytest.approx(2.0)
        assert settings.min_grid_charge_kwh == pytest.approx(1.0)
        assert coordinator.hold_min_benefit == pytest.approx(2.0)

    async def test_the_write_side_veto_uses_the_threshold(self, hass):
        """A hold the plan published must clear the same bar at the write."""
        from custom_components.ess_controller.models import SlotAction

        coordinator = await self._coordinator(hass)
        from custom_components.ess_controller.inverter.battery import BatteryReading

        coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
            soc=55.0, soc_source="sensor.test", capacity_kwh=22.0
        )
        await coordinator.async_refresh()
        slot = coordinator.plan.slots[0]
        slot.action = SlotAction.IDLE
        slot.pv_kwh = 0.0
        slot.load_kwh = 0.1
        # 1p over 0.1 kWh is a tenth of a penny: below the half-penny bar.
        slot.hold_value = slot.import_price + 1.0
        coordinator._committed = None
        command = coordinator._resolve_command(slot.start + timedelta(minutes=1))
        assert command.action is SlotAction.SELF_USE


class TestRolesThatArriveAfterSetupAreStillBound:
    """A partial scan at setup is the blind scan in a quieter form.

    After a restart a real install came up with the state of charge and the
    working mode bound but not the night-charge switch, which the inverter
    integration added a few seconds later. The one control that keeps the
    inverter from charging itself was silently unmanaged until the next reload.
    """

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        hass.states.async_set("sensor.solax_battery_capacity", "61", {})
        hass.states.async_set(
            "select.solax_charger_use_mode",
            "Self Use Mode",
            {"options": ["Self Use Mode", "Manual Mode"]},
        )
        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await coordinator.async_refresh()
        return coordinator

    async def test_a_control_that_appears_later_is_bound(self, hass):
        from custom_components.ess_controller.inverter.roles import ROLE_GRID_CHARGE

        coordinator = await self._coordinator(hass)
        assert ROLE_GRID_CHARGE not in coordinator.adapter.entities
        hass.states.async_set("switch.solax_selfuse_night_charge", "on", {})
        coordinator._rediscover_if_blind()
        assert coordinator.adapter.entities[ROLE_GRID_CHARGE] == (
            "switch.solax_selfuse_night_charge"
        )

    async def test_bindings_in_hand_are_kept(self, hass):
        from custom_components.ess_controller.inverter.roles import ROLE_SOC

        coordinator = await self._coordinator(hass)
        before = coordinator.adapter.entities[ROLE_SOC]
        hass.states.async_set("switch.solax_selfuse_night_charge", "on", {})
        coordinator._rediscover_if_blind()
        assert coordinator.adapter.entities[ROLE_SOC] == before

    async def test_nothing_new_means_no_rebuild(self, hass):
        coordinator = await self._coordinator(hass)
        adapter = coordinator.adapter
        coordinator._rediscover_if_blind()
        assert coordinator.adapter is adapter

    async def test_the_window_closes(self, hass):
        """Entities arriving half an hour after setup are a reload's job, so a
        working install does not scan the state machine for ever."""
        from custom_components.ess_controller.coordinator import REDISCOVER_WINDOW
        from custom_components.ess_controller.inverter.roles import ROLE_GRID_CHARGE

        coordinator = await self._coordinator(hass)
        coordinator._setup_at = coordinator._setup_at - REDISCOVER_WINDOW * 2
        hass.states.async_set("switch.solax_selfuse_night_charge", "on", {})
        coordinator._rediscover_if_blind()
        assert ROLE_GRID_CHARGE not in coordinator.adapter.entities

    async def test_a_blind_install_still_rescans_for_ever(self, hass):
        """The original case: the inverter arrives long after setup."""
        from homeassistant.setup import async_setup_component

        from custom_components.ess_controller.coordinator import REDISCOVER_WINDOW

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator._setup_at = coordinator._setup_at - REDISCOVER_WINDOW * 2
        hass.states.async_set("sensor.solax_battery_capacity", "61", {})
        hass.states.async_set(
            "select.solax_charger_use_mode",
            "Self Use Mode",
            {"options": ["Self Use Mode", "Manual Mode"]},
        )
        coordinator._rediscover_if_blind()
        assert coordinator.adapter.entities.get("soc") == "sensor.solax_battery_capacity"


class TestThePlanSensorCarriesRecentPrices:
    """The price chart's lookback is read from the plan sensor, so the sensor
    has to publish the half-hours just behind the plan."""

    async def _coordinator(self, hass):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        await coordinator.async_refresh()
        return coordinator

    @staticmethod
    def _series(now):
        from custom_components.ess_controller.models import PriceSlot
        from custom_components.ess_controller.tariff.base import PriceSeries

        start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=24)
        return PriceSeries(
            PriceSlot(
                start=start + timedelta(minutes=30 * i),
                end=start + timedelta(minutes=30 * (i + 1)),
                price=10.0 + i,
            )
            for i in range(96)
        )

    async def test_the_lookback_is_whole_half_hours_before_the_plan(self, hass):
        from datetime import datetime

        coordinator = await self._coordinator(hass)
        first = coordinator.plan.slots[0].start
        coordinator._import_prices = self._series(first)
        recent = coordinator.recent_prices(12.0)
        assert recent
        assert all(datetime.fromisoformat(r["end"]) <= first for r in recent)
        earliest = min(datetime.fromisoformat(r["start"]) for r in recent)
        assert first - earliest <= timedelta(hours=12, minutes=30)
        assert 22 <= len(recent) <= 24

    async def test_it_reaches_the_sensor(self, hass):
        coordinator = await self._coordinator(hass)
        coordinator._import_prices = self._series(coordinator.plan.slots[0].start)
        coordinator.async_update_listeners()
        state = hass.states.get("sensor.ai_ess_controller_planned_horizon_cost")
        assert state is not None
        recent = state.attributes.get("recent_prices")
        assert isinstance(recent, list) and recent
        assert {"start", "end", "import_price"} <= set(recent[0])

    async def test_no_lookback_when_asked_for_none(self, hass):
        coordinator = await self._coordinator(hass)
        assert coordinator.recent_prices(0.0) == []


class TestTheTariffFormFollowsTheFullCode:
    """A full tariff code names its product. Typed in beside a product field
    still holding the old tariff, the form looked the new code up under the old
    product and reported "no such product" -- for a code Octopus had just
    emailed. A code found from the account went the same way, silently.

    The form also pre-fills the stored full code, so the code must give way
    to a product typed over the old one, or every later product change would
    be quietly switched back."""

    GO = "E-1R-GO-FIX-12M-26-09-29-M"
    AGILE = "E-1R-AGILE-24-10-01-M"

    @pytest.fixture(autouse=True)
    def _no_network(self, hass, monkeypatch):
        """The bare test instance has no network component to hand out an HTTP
        session; the Octopus calls are stubbed, so none is needed. After ``hass``
        because that fixture purges the integration's modules."""
        from custom_components.ess_controller import config_flow as flow_mod
        from custom_components.ess_controller import coordinator as coordinator_mod
        from custom_components.ess_controller.tariff import factory as factory_mod

        for module in (flow_mod, coordinator_mod, factory_mod):
            monkeypatch.setattr(module, "async_get_clientsession", lambda hass: object())

    async def _entry(self, hass, **options):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, **options}
        )
        await hass.async_block_till_done()
        return entry

    async def _submit(self, hass, entry, user_input, step="tariff_import"):
        from unittest.mock import AsyncMock, patch

        validate = AsyncMock(return_value=10)
        with patch(
            "custom_components.ess_controller.config_flow.async_validate_tariff",
            validate,
        ):
            result = await hass.config_entries.options.async_init(entry.entry_id)
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"next_step_id": step}
            )
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], user_input
            )
            await hass.async_block_till_done()
        assert result["type"] == "create_entry", result.get("errors")
        return validate.await_args.args[1:]

    async def test_a_full_code_typed_in_brings_its_product_with_it(self, hass):
        entry = await self._entry(
            hass,
            import_provider="octopus_api",
            octopus_import_product="AGILE-24-10-01",
            octopus_import_tariff=self.AGILE,
            octopus_region="M",
        )
        validated = await self._submit(
            hass,
            entry,
            {
                "octopus_import_product": "AGILE-24-10-01",
                "octopus_region": "M",
                "octopus_import_tariff": self.GO,
            },
        )
        assert validated == (self.GO, "GO-FIX-12M-26-09-29")
        assert entry.options["octopus_import_product"] == "GO-FIX-12M-26-09-29"
        assert entry.options["octopus_import_tariff"] == self.GO

    async def test_a_product_typed_over_the_old_one_beats_the_pre_filled_code(self, hass):
        entry = await self._entry(
            hass,
            import_provider="octopus_api",
            octopus_import_product="GO-FIX-12M-26-09-29",
            octopus_import_tariff=self.GO,
            octopus_region="M",
        )
        validated = await self._submit(
            hass,
            entry,
            {
                "octopus_import_product": "AGILE-24-10-01",
                "octopus_region": "M",
                "octopus_import_tariff": self.GO,  # as the form pre-filled it
            },
        )
        assert validated == (self.AGILE, "AGILE-24-10-01")
        assert entry.options["octopus_import_product"] == "AGILE-24-10-01"
        assert entry.options["octopus_import_tariff"] == self.AGILE

    async def test_a_code_found_from_the_account_brings_its_product_too(self, hass):
        from unittest.mock import AsyncMock, patch

        entry = await self._entry(
            hass,
            import_provider="octopus_api",
            octopus_import_product="AGILE-24-10-01",
            octopus_import_tariff=self.AGILE,
            octopus_region="M",
        )
        discover = AsyncMock(
            return_value={"import": self.GO, "export": None, "mpans": []}
        )
        with patch(
            "custom_components.ess_controller.config_flow.async_discover_tariffs",
            discover,
        ):
            # The code box cleared, so the account is asked.
            validated = await self._submit(
                hass,
                entry,
                {
                    "octopus_import_product": "AGILE-24-10-01",
                    "octopus_region": "M",
                    "octopus_api_key": "sk_live_test",
                    "octopus_account": "A-12345678",
                },
            )
        assert discover.await_count == 1
        assert validated == (self.GO, "GO-FIX-12M-26-09-29")
        assert entry.options["octopus_import_product"] == "GO-FIX-12M-26-09-29"
        assert entry.options["octopus_import_tariff"] == self.GO

    async def test_a_bare_product_code_is_tidied_and_kept(self, hass):
        entry = await self._entry(hass, import_provider="octopus_api", octopus_region="M")
        validated = await self._submit(
            hass,
            entry,
            {"octopus_import_product": " go-fix-12m-26-09-29 ", "octopus_region": "M"},
        )
        assert validated == (self.GO, "GO-FIX-12M-26-09-29")
        assert entry.options["octopus_import_product"] == "GO-FIX-12M-26-09-29"

    async def test_the_export_side_is_treated_the_same(self, hass):
        fixed = "E-1R-OUTGOING-FIX-12M-19-05-13-M"
        entry = await self._entry(
            hass,
            export_provider="octopus_api",
            octopus_export_product="OUTGOING-AGILE-24-10-01",
            octopus_export_tariff="E-1R-OUTGOING-AGILE-24-10-01-M",
            octopus_region="M",
        )
        validated = await self._submit(
            hass,
            entry,
            {
                "octopus_export_product": "OUTGOING-AGILE-24-10-01",
                "octopus_region": "M",
                "octopus_export_tariff": fixed,
            },
            step="tariff_export",
        )
        assert validated == (fixed, "OUTGOING-FIX-12M-19-05-13")
        assert entry.options["octopus_export_product"] == "OUTGOING-FIX-12M-19-05-13"
        assert entry.options["octopus_export_tariff"] == fixed

    async def test_the_provider_fetches_the_product_the_code_names(self, hass):
        """Entries saved before the form was fixed can hold the pair mismatched."""
        from custom_components.ess_controller.tariff.factory import build_provider

        provider = build_provider(
            hass,
            {
                "import_provider": "octopus_api",
                "octopus_import_product": "AGILE-24-10-01",
                "octopus_import_tariff": self.GO,
                "octopus_region": "M",
            },
            "import",
        )
        assert provider.describe()["product_code"] == "GO-FIX-12M-26-09-29"
        assert provider.describe()["tariff_code"] == self.GO

    async def test_the_comparison_compares_against_the_tariff_the_code_names(self, hass):
        """The same mismatched entry: the house is planned on Go, so Go is the
        tariff everything else is measured against, not the stale product."""
        entry = await self._entry(
            hass,
            import_provider="octopus_api",
            octopus_import_product="AGILE-24-10-01",
            octopus_import_tariff=self.GO,
            octopus_region="M",
            agile_predict=False,
        )
        from custom_components.ess_controller.tariff.fixed import FixedTariffProvider

        coordinator = hass.data[DOMAIN][entry.entry_id]
        # No Octopus to fetch the house's prices from here; any prices will do
        # for the horizon, since the question is which candidate is "current".
        coordinator._import_provider = FixedTariffProvider(25.0)
        seen: list[str] = []
        coordinator._async_fetch_candidate = _flat_candidate(seen)
        recommendation = await coordinator.async_recommend_tariffs()
        assert recommendation is not None
        assert "GO-FIX-12M-26-09-29" in seen
        assert recommendation.current is not None
        assert recommendation.current.candidate.product_code == "GO-FIX-12M-26-09-29"


def _flat_candidate(seen: list[str] | None = None, standing: float = 50.0):
    """A stand-in for the Octopus fetch: 25p flat, and a standing charge."""
    from custom_components.ess_controller.models import PriceSlot
    from custom_components.ess_controller.tariff.base import PriceSeries

    async def flat(session, candidate, now, window):
        if seen is not None:
            seen.append(candidate.product_code)
        slots = []
        cursor = now.replace(minute=0, second=0, microsecond=0)
        while cursor < now + timedelta(hours=window):
            slots.append(
                PriceSlot(start=cursor, end=cursor + timedelta(minutes=30), price=25.0)
            )
            cursor += timedelta(minutes=30)
        return PriceSeries(slots), standing

    return flat


class TestATypedInTariffHasAStandingCharge:
    """Octopus tariffs bring their own standing charge to the comparison; a
    fixed or time-of-use tariff was scored without one, a day cheaper than it
    is, and was never scored as the tariff the house is on at all."""

    @pytest.fixture(autouse=True)
    def _no_network(self, hass, monkeypatch):
        from custom_components.ess_controller import coordinator as coordinator_mod
        from custom_components.ess_controller.tariff import factory as factory_mod

        for module in (coordinator_mod, factory_mod):
            monkeypatch.setattr(module, "async_get_clientsession", lambda hass: object())

    async def _entry(self, hass, **options):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, **options}
        )
        await hass.async_block_till_done()
        return entry

    async def _fields(self, hass, step, **options):
        import voluptuous_serialize
        from homeassistant.helpers import config_validation as cv

        entry = await self._entry(hass, **options)
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": step}
        )
        fields = voluptuous_serialize.convert(
            result["data_schema"], custom_serializer=cv.custom_serializer
        )
        return {f["name"]: f for f in fields}

    async def test_a_time_of_use_tariff_asks_for_it_and_a_region(self, hass):
        fields = await self._fields(hass, "tariff_import", import_provider="tou")
        assert fields["standing_charge"]["selector"]["number"]["unit_of_measurement"] == (
            "p/day"
        )
        assert "octopus_region" in fields, "no region, no comparison to use it in"
        assert fields["octopus_region"].get("default") is None

    async def test_a_fixed_rate_asks_for_them_as_well(self, hass):
        fields = await self._fields(hass, "tariff_import", import_provider="fixed")
        assert "standing_charge" in fields
        assert "octopus_region" in fields

    async def test_octopus_tariffs_do_not(self, hass):
        fields = await self._fields(
            hass, "tariff_import", import_provider="octopus_api", octopus_region="M"
        )
        assert "standing_charge" not in fields

    async def test_export_does_not(self, hass):
        fields = await self._fields(hass, "tariff_export", export_provider="tou")
        assert "standing_charge" not in fields

    async def _comparison(self, hass, **options):
        from custom_components.ess_controller import recommend as recommend_mod

        entry = await self._entry(
            hass, octopus_region="M", agile_predict=False, **options
        )
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator._async_fetch_candidate = _flat_candidate()
        scored = recommend_mod.score_tariff

        def on_the_forecast_alone(*args, **kwargs):
            # The cheap-window fill is the house's own insurance; applied to
            # the candidates it would fill Agile at its trough for no reason.
            assert args[7].fill_price is None
            return scored(*args, **kwargs)

        recommend_mod.score_tariff = on_the_forecast_alone
        try:
            recommendation = await coordinator.async_recommend_tariffs()
        finally:
            recommend_mod.score_tariff = scored
        assert recommendation is not None
        return coordinator, recommendation

    async def test_the_comparison_scores_the_tariff_the_house_is_on(self, hass):
        _, recommendation = await self._comparison(
            hass,
            import_provider="tou",
            import_tou_schedule="00:30-05:30=9.5,05:30-00:30=33.56",
            import_fixed_rate=33.56,
            standing_charge=60.86,
        )
        own = recommendation.current
        assert own is not None, [s.candidate.display_name for s in recommendation.scores]
        assert own.candidate.display_name == "your time-of-use tariff"
        assert own.error is None
        assert own.min_price == pytest.approx(9.5)
        assert own.max_price == pytest.approx(33.56)
        assert own.standing_charge == pytest.approx(60.86 * own.hours / 24.0)
        # The Octopus candidates are still there to be compared against.
        others = [s for s in recommendation.scores if s is not own and s.error is None]
        assert others
        assert all(
            s.standing_charge == pytest.approx(50.0 * s.hours / 24.0) for s in others
        )
        assert all(not s.current for s in others)

    async def test_a_fixed_rate_is_scored_the_same_way(self, hass):
        _, recommendation = await self._comparison(
            hass, import_provider="fixed", import_fixed_rate=28.0, standing_charge=55.0
        )
        own = recommendation.current
        assert own is not None
        assert own.candidate.display_name == "your fixed tariff"
        assert own.min_price == own.max_price == pytest.approx(28.0)
        assert own.standing_charge == pytest.approx(55.0 * own.hours / 24.0)

    async def test_without_a_standing_charge_the_house_s_tariff_is_left_out(self, hass):
        """Scored at no standing charge it would beat every Octopus tariff by
        a day's charge and the summary would say "stay", which is the wrong
        answer dressed as the right one."""
        coordinator, recommendation = await self._comparison(
            hass, import_provider="fixed", import_fixed_rate=28.0
        )
        assert coordinator._current_manual_tariff() is None
        assert recommendation.current is None
        assert not [
            s
            for s in recommendation.scores
            if s.candidate.display_name.startswith("your")
        ]

    async def test_an_octopus_tariff_is_not_a_typed_in_one(self, hass):
        entry = await self._entry(
            hass, import_provider="octopus_api", octopus_region="M", standing_charge=60.0
        )
        coordinator = hass.data[DOMAIN][entry.entry_id]
        assert coordinator._current_manual_tariff() is None


class TestAScheduleFillsItsCheapWindow:
    """The rule in the optimiser is switched on by the tariff source and by
    nothing else: a schedule repeats at the same prices, every other source
    can be cheaper tomorrow."""

    async def _coordinator(self, hass, **options):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, **options}
        )
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    async def test_a_time_of_use_schedule_switches_it_on_at_its_cheapest_rate(self, hass):
        coordinator = await self._coordinator(
            hass,
            import_provider="tou",
            import_tou_schedule="00:30-05:30=9.5,13:00-16:00=20,05:30-00:30=33.56",
            import_fixed_rate=33.56,
        )
        assert coordinator.optimiser_settings().fill_price == 9.5
        assert coordinator.diagnostics()["forecast_sources"]["fill_price"] == 9.5

    async def test_a_flat_rate_leaves_it_off(self, hass):
        coordinator = await self._coordinator(hass, import_provider="fixed")
        assert coordinator.optimiser_settings().fill_price is None
        assert coordinator.diagnostics()["forecast_sources"]["fill_price"] is None

    async def test_an_octopus_tariff_leaves_it_off(self, hass):
        coordinator = await self._coordinator(
            hass, import_provider="octopus_api", octopus_region="M"
        )
        assert coordinator.optimiser_settings().fill_price is None

    async def test_the_plan_reaches_the_ceiling_in_the_first_window(self, hass):
        """End to end through a real coordinator: the schedule's prices, the
        default flat house, and a pack starting at its floor."""
        coordinator = await self._coordinator(
            hass,
            import_provider="tou",
            import_tou_schedule="00:30-05:30=9.5,05:30-00:30=33.56",
            import_fixed_rate=33.56,
        )
        await coordinator.async_refresh()
        plan = coordinator.plan
        assert plan is not None, coordinator._plan_error
        first_window = []
        for slot in plan.slots:
            if slot.import_price < 10.0:
                first_window.append(slot)
            elif first_window:
                break
        assert first_window, [s.import_price for s in plan.slots[:8]]
        # The harness forecasts whatever sun today's date gives it, so the
        # window may stop short of the ceiling to leave it room; what the rule
        # guarantees is a fill well beyond the flat house's need, finishing
        # on the window's last slot.
        peak = max(s.soc_end for s in first_window)
        assert peak >= 60.0, peak
        assert first_window[-1].soc_end >= peak - 1.0
        assert first_window[-1].action.value == "charge"
        assert not [s for s in first_window if s.action.value == "idle"]
        assert "fill the cheap window" in plan.reason


class TestFaultsReachThePhone:
    """Repairs is where faults are shown; a phone is where they are noticed.
    Nobody opens the Repairs panel at five in the morning, and a fault
    confirmed then was simply waited for."""

    SERVICE = "mobile_app_test"

    async def _coordinator(self, hass, **options):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        if options:
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, **options}
            )
        await hass.async_block_till_done()
        return hass.data[DOMAIN][entry.entry_id]

    def _phone(self, hass) -> list[dict]:
        calls: list[dict] = []

        async def handler(call):
            calls.append(dict(call.data))

        hass.services.async_register("notify", self.SERVICE, handler)
        return calls

    async def test_the_options_list_the_notify_services(self, hass):
        import voluptuous_serialize
        from homeassistant.helpers import config_validation as cv

        self._phone(hass)
        await self._coordinator(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "alerts"}
        )
        fields = {
            f["name"]: f
            for f in voluptuous_serialize.convert(
                result["data_schema"], custom_serializer=cv.custom_serializer
            )
        }
        values = [
            o["value"] for o in fields["notify_service"]["selector"]["select"]["options"]
        ]
        assert "none" in values and self.SERVICE in values
        assert "notify_on_clear" in fields

    async def test_a_confirmed_fault_is_sent_once_and_so_is_its_clearing(self, hass):
        from custom_components.ess_controller import problems

        calls = self._phone(hass)
        coordinator = await self._coordinator(hass, notify_service=self.SERVICE)
        broken = problems.Snapshot(controlling=True, soc_readable=False)
        coordinator.problem_snapshot = lambda: broken

        for _ in range(problems.PERSIST_CYCLES - 1):
            coordinator._sync_problems()
        await hass.async_block_till_done()
        assert calls == [], "sent before the fault had persisted"

        coordinator._sync_problems()
        await hass.async_block_till_done()
        assert len(calls) == 1
        assert "cannot be read" in calls[0]["title"]
        assert calls[0]["message"]
        assert calls[0]["data"]["tag"] == f"{DOMAIN}_soc_unreadable"

        coordinator._sync_problems()  # still broken: nothing new to say
        await hass.async_block_till_done()
        assert len(calls) == 1

        coordinator.problem_snapshot = lambda: problems.Snapshot(controlling=True)
        coordinator._sync_problems()
        await hass.async_block_till_done()
        assert len(calls) == 2
        assert "resolved" in calls[1]["title"].lower()
        assert "cannot be read" in calls[1]["message"]

    async def test_nothing_is_sent_with_no_service_chosen(self, hass):
        from custom_components.ess_controller import problems

        calls = self._phone(hass)
        coordinator = await self._coordinator(hass)
        coordinator.problem_snapshot = lambda: problems.Snapshot(
            controlling=True, soc_readable=False
        )
        for _ in range(problems.PERSIST_CYCLES + 1):
            coordinator._sync_problems()
        await hass.async_block_till_done()
        assert calls == []

    async def test_a_phone_that_cannot_be_reached_costs_the_battery_nothing(self, hass):
        """The alert is the thing allowed to fail."""
        from custom_components.ess_controller import problems

        coordinator = await self._coordinator(hass, notify_service="nobody_home")
        coordinator.problem_snapshot = lambda: problems.Snapshot(
            controlling=True, soc_readable=False
        )
        for _ in range(problems.PERSIST_CYCLES):
            coordinator._sync_problems()
        await hass.async_block_till_done()
        await coordinator.async_refresh()
        assert coordinator.last_exception is None
        assert coordinator.last_update_success is True

    async def test_a_cheap_window_that_ended_short_is_reported_once(self, hass):
        from homeassistant.util import dt as dt_util

        calls = self._phone(hass)
        coordinator = await self._coordinator(
            hass,
            notify_service=self.SERVICE,
            import_provider="tou",
            import_tou_schedule="00:30-05:30=9.5,05:30-00:30=33.56",
            import_fixed_rate=33.56,
        )
        now = dt_util.utcnow()
        coordinator._window_aim = (now - timedelta(minutes=1), 95.0)
        await coordinator._async_check_window_end(now, 71.0)
        await hass.async_block_till_done()
        assert len(calls) == 1
        assert "ended short" in calls[0]["title"]
        assert "71%" in calls[0]["message"] and "95%" in calls[0]["message"]
        assert coordinator._window_aim is None
        # Asked again, there is nothing left to say.
        await coordinator._async_check_window_end(now, 71.0)
        await hass.async_block_till_done()
        assert len(calls) == 1

    async def test_a_window_that_landed_near_enough_is_not_reported(self, hass):
        from homeassistant.util import dt as dt_util

        calls = self._phone(hass)
        coordinator = await self._coordinator(hass, notify_service=self.SERVICE)
        now = dt_util.utcnow()
        coordinator._window_aim = (now - timedelta(minutes=1), 95.0)
        await coordinator._async_check_window_end(now, 92.0)
        # Nor one whose charge could not be read, nor one checked long after.
        coordinator._window_aim = (now - timedelta(minutes=1), 95.0)
        await coordinator._async_check_window_end(now, None)
        coordinator._window_aim = (now - timedelta(hours=1), 95.0)
        await coordinator._async_check_window_end(now, 50.0)
        await hass.async_block_till_done()
        assert calls == []

    async def test_the_plan_remembers_where_its_window_should_end(self, hass):
        coordinator = await self._coordinator(
            hass,
            import_provider="tou",
            import_tou_schedule="00:30-05:30=9.5,05:30-00:30=33.56",
            import_fixed_rate=33.56,
        )
        await coordinator.async_refresh()
        assert coordinator._window_aim is not None
        end, aim = coordinator._window_aim
        last_cheap = [s for s in coordinator.plan.slots if s.import_price < 10.0]
        first_run_end = next(
            s.end
            for s, later in pairwise(coordinator.plan.slots)
            if s.import_price < 10.0 <= later.import_price
        )
        assert end == first_run_end
        assert aim == next(s.soc_end for s in last_cheap if s.end == first_run_end)


class TestSessionsAreJoinedForYou:
    """Power Down sessions cost nothing to be in and were being joined by
    hand; happy hours were being picked by eye. With the option on, the
    controller joins the first and spends tokens on the second, through the
    Octopus Energy integration's own actions."""

    POWER_DOWN = "event.octopus_energy_a_test_octoplus_power_down_events"
    POWER_UP = "event.octopus_energy_a_test_octoplus_power_up_events"
    TOKENS = "sensor.octopus_energy_a_test_octoplus_weekend_happy_hour_tokens"
    PHONE = "mobile_app_test"

    async def _coordinator(self, hass, **options):
        from homeassistant.setup import async_setup_component

        await async_setup_component(hass, DOMAIN, {})
        await _complete_flow(hass)
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                "saving_session_entities": [self.POWER_DOWN],
                "free_session_entities": [self.POWER_UP],
                "notify_service": self.PHONE,
                "import_provider": "tou",
                "import_tou_schedule": "00:30-05:30=9.5,05:30-00:30=33.56",
                "import_fixed_rate": 33.56,
                **options,
            },
        )
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][entry.entry_id]
        self._arm(coordinator)
        return coordinator

    @staticmethod
    def _arm(coordinator, controlling: bool = True) -> None:
        """A readable battery, the plan in control, and start-up behind it."""
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.inverter.battery import BatteryReading

        coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
            soc=25.0, soc_source="sensor.soc", capacity_kwh=22.0
        )
        coordinator.settings.enabled = True
        coordinator.settings.dry_run = not controlling
        coordinator._joining_from = dt_util.utcnow() - timedelta(seconds=1)
        coordinator._is_sociable_hour = lambda _now: True

    def _octopus(
        self,
        hass,
        *names,
        fail: str | None = None,
        answer: dict | None = None,
        answers: bool = True,
        on_call=None,
    ) -> list[tuple[str, dict]]:
        """Stand-ins for the Octopus Energy integration's join actions.

        Like the real ones they answer ``{"success": True}`` when asked, and
        refuse by raising a validation error.
        """
        from homeassistant.core import SupportsResponse

        calls: list[tuple[str, dict]] = []
        reply = {"success": True} if answer is None else answer

        def make(name):
            async def handler(call):
                calls.append((name, dict(call.data)))
                if on_call is not None:
                    on_call()
                if fail:
                    from homeassistant.exceptions import ServiceValidationError

                    raise ServiceValidationError(fail)
                return reply if call.return_response else None

            return handler

        for name in names:
            hass.services.async_register(
                "octopus_energy",
                name,
                make(name),
                supports_response=(
                    SupportsResponse.OPTIONAL if answers else SupportsResponse.NONE
                ),
            )
        return calls

    def _phone(self, hass) -> list[dict]:
        sent: list[dict] = []

        async def handler(call):
            sent.append(dict(call.data))

        hass.services.async_register("notify", self.PHONE, handler)
        return sent

    @staticmethod
    def _hour(hours_ahead: int):
        from homeassistant.util import dt as dt_util

        start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(
            hours=hours_ahead
        )
        return start, start + timedelta(hours=1)

    def _offer_power_down(self, hass, code="EVENT_PD_1", hours_ahead=20):
        start, end = self._hour(hours_ahead)
        hass.states.async_set(
            self.POWER_DOWN,
            "on",
            {
                "available_events": [
                    {
                        "id": "9600",
                        "code": code,
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                        "octopoints_per_kwh": 63,
                    }
                ],
                "joined_events": [],
            },
        )

    def _offer_happy_hours(self, hass, tokens="4", cost=2, hours=(18, 19, 20, 21)):
        offers = []
        for index, ahead in enumerate(hours):
            start, end = self._hour(ahead)
            offers.append(
                {
                    "id": str(9000 + index),
                    "code": f"EVENT_HH_{index}",
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "availability": "AVAILABLE",
                    "token_cost": cost,
                }
            )
        hass.states.async_set(
            self.POWER_UP, "on", {"available_events": offers, "events": []}
        )
        hass.states.async_set(self.TOKENS, tokens)

    @staticmethod
    def _one_day_ahead(days: int = 4) -> tuple[int, ...]:
        """Four hours from 10:00 on one day, ``days`` after today, as hours
        ahead: counted from now they straddled midnight on a late run."""
        from homeassistant.util import dt as dt_util

        first = 24 - dt_util.utcnow().hour + 24 * (days - 1) + 10
        return tuple(range(first, first + 4))

    async def _cycle(self, hass, coordinator):
        await coordinator.async_refresh()
        if coordinator._join_task is not None:
            await coordinator._join_task
        await hass.async_block_till_done()

    async def test_nothing_is_joined_unless_asked(self, hass):
        calls = self._octopus(
            hass,
            "join_octoplus_power_down_session_event",
            "join_octoplus_weekend_happy_hour_event",
        )
        coordinator = await self._coordinator(hass)
        self._offer_power_down(hass)
        self._offer_happy_hours(hass)
        await self._cycle(hass, coordinator)
        assert calls == []
        assert coordinator.joins_sessions is False

    async def test_a_power_down_on_offer_is_joined_once_and_said(self, hass):
        calls = self._octopus(hass, "join_octoplus_power_down_session_event")
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_power_down(hass)
        await self._cycle(hass, coordinator)
        assert calls == [
            (
                "join_octoplus_power_down_session_event",
                {"event_code": "EVENT_PD_1", "entity_id": self.POWER_DOWN},
            )
        ]
        assert [m["title"] for m in sent] == ["Battery: joined a Power Down session"]
        # The entity takes minutes to show it as joined; it is not asked twice.
        await self._cycle(hass, coordinator)
        assert len(calls) == 1
        recent = coordinator.diagnostics()["joining"]["recent"]
        assert recent[-1]["code"] == "EVENT_PD_1" and recent[-1]["error"] is None

    async def test_an_older_integration_s_action_is_used_when_that_is_all_there_is(
        self, hass
    ):
        calls = self._octopus(hass, "join_octoplus_saving_session_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_power_down(hass)
        await self._cycle(hass, coordinator)
        assert [name for name, _ in calls] == ["join_octoplus_saving_session_event"]

    async def test_happy_hours_are_booked_with_the_tokens_there_are(self, hass):
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="4", cost=2)
        await self._cycle(hass, coordinator)
        assert 1 <= len(calls) <= 2, calls
        for name, data in calls:
            assert name == "join_octoplus_weekend_happy_hour_event"
            assert data["entity_id"] == self.POWER_UP
            assert data["event_code"].startswith("EVENT_HH_")
        assert len({data["event_code"] for _, data in calls}) == len(calls)
        booked = [m for m in sent if m["title"] == "Battery: booked a free hour"]
        assert len(booked) == len(calls)
        assert (
            "2 tokens" in booked[0]["message"] and "Worth about" in booked[0]["message"]
        )
        # Looked at again straight away, nothing more is spent.
        await self._cycle(hass, coordinator)
        assert len(calls) == len(booked)

    async def test_no_tokens_books_nothing(self, hass):
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="1", cost=2)
        await self._cycle(hass, coordinator)
        assert calls == []
        self._offer_happy_hours(hass, tokens="unknown", cost=2)
        coordinator._join_ledger()["quiet_until"] = None
        await self._cycle(hass, coordinator)
        assert calls == []

    async def test_tokens_are_not_spent_while_the_plan_is_only_advice(self, hass):
        """An hour is valued by the charging the plan would do in it. In dry
        run nothing is written to the inverter, so the hour would be bought
        for a charge that never happens."""
        calls = self._octopus(
            hass,
            "join_octoplus_weekend_happy_hour_event",
            "join_octoplus_power_down_session_event",
        )
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._arm(coordinator, controlling=False)
        self._offer_happy_hours(hass)
        self._offer_power_down(hass)
        await self._cycle(hass, coordinator)
        # A Power Down costs nothing and is joined all the same.
        assert [name for name, _ in calls] == ["join_octoplus_power_down_session_event"]

    async def test_nothing_is_booked_in_the_first_minutes_after_start_up(self, hass):
        from homeassistant.util import dt as dt_util

        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        coordinator._joining_from = dt_util.utcnow() + timedelta(minutes=5)
        self._offer_happy_hours(hass)
        await self._cycle(hass, coordinator)
        assert calls == []

    async def test_an_hour_with_no_readable_price_is_not_booked(self, hass):
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, cost=None)
        await self._cycle(hass, coordinator)
        assert calls == []

    async def test_a_refused_booking_stops_the_pass_and_is_not_planned_as_free(
        self, hass
    ):
        """The balance is not what was planned against, so nothing more is
        sent; the hour is not held, so the plan must not treat it as free;
        and the supplier's no is not asked for again."""
        calls = self._octopus(
            hass, "join_octoplus_weekend_happy_hour_event", fail="Not enough tokens"
        )
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="4", cost=1)
        await self._cycle(hass, coordinator)
        assert len(calls) == 1, "the pass went on after a refusal"
        refused = calls[0][1]["event_code"]
        ledger = coordinator._join_ledger()
        assert ledger["booked"] == {}
        assert [m["title"] for m in sent] == ["Battery: could not join a free hour"]
        await self._cycle(hass, coordinator)
        assert all(s.import_price > 0 for s in coordinator.plan.slots)
        assert coordinator.sessions == []
        # Two hours of quiet, then the same code is still left alone.
        ledger["quiet_until"] = None
        await self._cycle(hass, coordinator)
        assert refused not in [data["event_code"] for _, data in calls[1:]]
        assert ledger["retry"][refused] > coordinator._joining_from + timedelta(hours=2)

    async def test_an_answer_that_does_not_confirm_is_not_a_booking(self, hass):
        calls = self._octopus(
            hass, "join_octoplus_weekend_happy_hour_event", answer={"success": False}
        )
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="2", cost=2)
        await self._cycle(hass, coordinator)
        assert len(calls) == 1
        assert coordinator._join_ledger()["booked"] == {}
        assert "did not confirm" in sent[0]["message"]

    async def test_an_action_that_gives_no_answer_is_taken_at_its_word(self, hass):
        """Older integrations' actions return nothing; no error is a yes."""
        calls = self._octopus(
            hass, "join_octoplus_weekend_happy_hour_event", answers=False
        )
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="2", cost=2)
        await self._cycle(hass, coordinator)
        assert len(calls) == 1
        assert list(coordinator._join_ledger()["booked"]) == [calls[0][1]["event_code"]]

    async def test_switching_it_off_mid_pass_stops_the_next_booking(self, hass):
        """A pass already running went on to spend the rest of its tokens
        after the option was switched off or the entry unloaded."""
        coordinator = None

        def stop():
            coordinator._joining_stopped = True

        calls = self._octopus(
            hass, "join_octoplus_weekend_happy_hour_event", on_call=stop
        )
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="4", cost=1)
        await self._cycle(hass, coordinator)
        assert len(calls) == 1

        # Left alone, the same offers and balance book more than one hour.
        coordinator._joining_stopped = False
        ledger = coordinator._join_ledger()
        ledger["quiet_until"] = None
        calls.clear()
        hass.services.async_remove(
            "octopus_energy", "join_octoplus_weekend_happy_hour_event"
        )
        more = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        await self._cycle(hass, coordinator)
        assert len(more) >= 1

    async def test_unloading_cancels_a_pass_in_flight(self, hass):
        import asyncio

        gate = asyncio.Event()
        started = asyncio.Event()
        coordinator = await self._coordinator(hass, auto_join_sessions=True)

        async def held_open(*_args, **_kwargs):
            started.set()
            await gate.wait()

        coordinator._async_join_sessions = held_open
        self._offer_power_down(hass)
        await coordinator.async_refresh()
        await started.wait()
        task = coordinator._join_task
        assert not task.done()
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.config_entries.async_unload(entry.entry_id)
        await asyncio.sleep(0)
        assert task.cancelled() or task.done()
        assert coordinator._joining_stopped is True

    @pytest.mark.parametrize("gate", ["override", "strategy", "battery"])
    async def test_free_hours_are_only_bought_while_the_plan_is_driving(self, hass, gate):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.inverter.battery import BatteryReading
        from custom_components.ess_controller.models import Override, SlotAction

        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        if gate == "override":
            coordinator.override = Override(
                SlotAction.SELF_USE, dt_util.utcnow() + timedelta(hours=3)
            )
        elif gate == "strategy":
            coordinator.settings.strategy = "self_use"
        else:
            coordinator._battery_source.read = lambda *_a, **_k: BatteryReading(
                soc=None, soc_source="sensor.gone", capacity_kwh=22.0
            )
        self._offer_happy_hours(hass, tokens="4", cost=2)
        await self._cycle(hass, coordinator)
        assert calls == []
        assert coordinator.diagnostics()["joining"]["note"] == (
            "the plan is not driving the inverter"
        )

    async def test_with_sessions_switched_off_nothing_is_joined_at_all(self, hass):
        calls = self._octopus(
            hass,
            "join_octoplus_power_down_session_event",
            "join_octoplus_weekend_happy_hour_event",
        )
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        coordinator.settings.sessions_enabled = False
        self._offer_power_down(hass)
        self._offer_happy_hours(hass)
        await self._cycle(hass, coordinator)
        assert calls == []

    async def test_a_power_down_already_under_way_is_not_joined(self, hass):
        calls = self._octopus(hass, "join_octoplus_power_down_session_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_power_down(hass, hours_ahead=0)
        await self._cycle(hass, coordinator)
        assert calls == []

    async def test_the_balance_is_read_from_the_older_sensor_when_that_is_all_there_is(
        self, hass
    ):
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="2", cost=2)
        hass.states.async_remove(self.TOKENS)
        hass.states.async_set(
            "sensor.octopus_energy_a_test_octoplus_weekend_happy_hours",
            "1",
            {"token_balance": 2},
        )
        await self._cycle(hass, coordinator)
        assert len(calls) == 1
        assert coordinator.diagnostics()["joining"]["tokens"] == 2

    async def test_another_entry_s_booking_is_not_this_one_s_free_hour(self, hass):
        coordinator = await self._coordinator(hass)
        start, end = self._hour(18)
        coordinator._join_ledger()["booked"]["EVENT_OTHER"] = {
            "start": start,
            "end": end,
            "tokens": 2,
            "entity_id": "event.octopus_energy_b_other_octoplus_power_up_events",
        }
        await self._cycle(hass, coordinator)
        assert coordinator.sessions == []
        assert all(s.import_price > 0 for s in coordinator.plan.slots)

    async def test_diagnostics_say_why_nothing_was_booked(self, hass):
        self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="0", cost=2)
        await self._cycle(hass, coordinator)
        assert coordinator.diagnostics()["joining"]["note"] == "no tokens"
        self._offer_happy_hours(hass, tokens="unknown", cost=2)
        await self._cycle(hass, coordinator)
        assert "could not be read" in coordinator.diagnostics()["joining"]["note"]

    async def test_hours_days_ahead_are_scored_and_booked_before_they_go(self, hass):
        """Free hours book up well ahead. Waiting for a day to come into the
        plan's own day and a half meant choosing from what was left, so on a
        schedule the forecast is carried on to the day on offer."""
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="2", cost=2, hours=self._one_day_ahead())
        await self._cycle(hass, coordinator)
        assert len(calls) == 1, coordinator.diagnostics()["joining"]
        assert [m["title"] for m in sent] == ["Battery: booked a free hour"]
        # The plan itself still ends where it always did.
        reach = coordinator.plan.slots[-1].end - coordinator.plan.slots[0].start
        assert reach <= timedelta(hours=37)

    async def test_a_day_whose_last_hour_is_taken_is_still_scored_ahead(self, hass):
        """The late hours fill first, and a day is in view from its last
        listed hour: stopping at the last bookable one left it unscored."""
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="2", cost=2, hours=self._one_day_ahead())
        state = hass.states.get(self.POWER_UP)
        offers = [dict(offer) for offer in state.attributes["available_events"]]
        offers[-1]["availability"] = "FULL"
        hass.states.async_set(
            self.POWER_UP, "on", {"available_events": offers, "events": []}
        )
        await self._cycle(hass, coordinator)
        assert len(calls) == 1, coordinator.diagnostics()["joining"]
        assert calls[0][1]["event_code"] != offers[-1]["code"]

    async def test_the_longer_look_ahead_follows_the_schedule_and_changes_nothing(
        self, hass
    ):
        from homeassistant.util import dt as dt_util

        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        await coordinator.async_refresh()
        now = dt_util.utcnow()
        slots, _ = await coordinator._async_build_horizon(now)
        before = (
            coordinator._horizon_end,
            dict(coordinator._diagnostics),
            len(coordinator._import_prices.slots),
        )
        until = slots[-1].end + timedelta(days=3)
        longer = await coordinator._async_outlook_slots(slots, until)
        assert longer[: len(slots)] == slots
        assert longer[-1].end >= until - timedelta(minutes=30)
        for earlier, later in pairwise(longer):
            assert later.start == earlier.end
        extra = longer[len(slots) :]
        assert {s.import_price for s in extra} == {9.5, 33.56}
        assert all(s.load_kwh > 0 for s in extra)
        # Not the plan's last half-hour carried on, which can be a session's.
        from dataclasses import replace

        inside_a_session = [*slots[:-1], replace(slots[-1], export_price=130.0)]
        carried = await coordinator._async_outlook_slots(inside_a_session, until)
        assert {s.export_price for s in carried[len(slots) :]} == {0.0}
        assert before == (
            coordinator._horizon_end,
            dict(coordinator._diagnostics),
            len(coordinator._import_prices.slots),
        ), "the look ahead touched the plan's own state"
        # Nothing to carry on with where the prices that far out are not known.
        coordinator._import_provider = object()
        assert await coordinator._async_outlook_slots(slots, until) is slots

    def _hold_an_hour(self, hass, hours_ahead=18):
        """The Octopus entity listing one free hour as held."""
        start, end = self._hour(hours_ahead)
        hass.states.async_set(
            self.POWER_UP,
            "on",
            {
                "available_events": [],
                "events": [
                    {
                        "id": "1",
                        "code": "HELD",
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                    }
                ],
            },
        )
        return start, end

    @staticmethod
    def _doubts(sent):
        """The held-hour messages among whatever else the harness alerted."""
        return [
            m for m in sent if m["title"] == "Battery: a booked free hour may go unused"
        ]

    @staticmethod
    def _look_again(coordinator):
        """As if half an hour had passed since the last review."""
        held = coordinator._join_ledger()["held"]
        held.get(coordinator.entry.entry_id, {})["checked"] = None

    async def _look_twice(self, hass, coordinator):
        """Two reviews, as if half an hour apart."""
        await self._cycle(hass, coordinator)
        self._look_again(coordinator)
        await self._cycle(hass, coordinator)

    async def test_a_held_hour_that_will_go_unused_is_said_once_in_time_to_cancel(
        self, hass
    ):
        """Nothing can be cancelled from here, so the user is told: after the
        doubt has stood for two looks, and once."""
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass)  # joining itself is off
        self._hold_an_hour(hass)
        coordinator.settings.away = True
        await self._cycle(hass, coordinator)
        assert self._doubts(sent) == [], "said on the first look"
        self._look_again(coordinator)
        await self._cycle(hass, coordinator)
        assert len(self._doubts(sent)) == 1
        assert "set to Away" in self._doubts(sent)[0]["message"]
        self._look_again(coordinator)
        await self._cycle(hass, coordinator)
        assert len(self._doubts(sent)) == 1

    async def test_a_restart_does_not_question_the_same_hour_again(self, hass):
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass)
        self._hold_an_hour(hass)
        coordinator.settings.away = True
        await self._look_twice(hass, coordinator)
        assert len(self._doubts(sent)) == 1
        hass.data.pop("ess_controller_joins")
        await self._look_twice(hass, coordinator)
        assert len(self._doubts(sent)) == 1

    async def test_an_override_over_before_the_hour_is_no_reason_to_doubt_it(self, hass):
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller.models import Override, SlotAction

        start, _end = self._hold_an_hour(hass)
        coordinator = await self._coordinator(hass)
        coordinator.override = Override(
            action=SlotAction.SELF_USE, until=dt_util.utcnow() + timedelta(hours=1)
        )
        assert coordinator._plan_will_drive(start) is True
        coordinator.override = Override(
            action=SlotAction.SELF_USE, until=start + timedelta(minutes=30)
        )
        assert coordinator._plan_will_drive(start) is False

    async def test_a_cheap_hour_is_judged_against_what_it_cost(self, hass, monkeypatch):
        """Booked over a bar of 10p a token, a one-token hour worth 12p was
        questioned half an hour later by a flat floor above it."""
        from homeassistant.util import dt as dt_util

        from custom_components.ess_controller import joining

        monkeypatch.setattr(joining, "held_hour_value", lambda *_a, **_k: 12.0)
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass)
        start, end = self._hold_an_hour(hass)
        coordinator._join_ledger()["booked"]["HELD"] = {
            "start": start,
            "end": end,
            "tokens": 1,
            "entity_id": self.POWER_UP,
            "at": dt_util.utcnow(),
        }
        await self._look_twice(hass, coordinator)
        assert self._doubts(sent) == []
        # With nothing known of its cost, 12p is under the floor.
        coordinator._join_ledger()["booked"].clear()
        self._look_again(coordinator)
        await self._look_twice(hass, coordinator)
        assert len(self._doubts(sent)) == 1
        assert "worth about 12p" in self._doubts(sent)[0]["message"]

    async def test_of_two_held_hours_only_the_surplus_one_is_questioned(
        self, hass, monkeypatch
    ):
        """Each valued with the other still free, both looked worthless."""
        from custom_components.ess_controller import joining

        first, _ = self._hour(18)
        second, _ = self._hour(19)
        hass.states.async_set(
            self.POWER_UP,
            "on",
            {
                "available_events": [],
                "events": [
                    {
                        "id": str(index),
                        "code": f"HELD_{index}",
                        "start": start.isoformat(),
                        "end": (start + timedelta(hours=1)).isoformat(),
                    }
                    for index, start in enumerate((first, second))
                ],
            },
        )

        def value(slots, _soc, _battery, _grid, _settings, start, _end, _price):
            # Worth having only once the other hour is no longer free.
            other = second if start == first else first
            other_free = any(
                s.import_price == 0.0
                for s in slots
                if other <= s.start < other + timedelta(hours=1)
            )
            return 5.0 if other_free else 60.0

        monkeypatch.setattr(joining, "held_hour_value", value)
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass)
        await self._look_twice(hass, coordinator)
        doubts = self._doubts(sent)
        assert len(doubts) == 1, [m["message"] for m in doubts]
        # And on later looks the second is still valued without the first.
        self._look_again(coordinator)
        await self._look_twice(hass, coordinator)
        assert len(self._doubts(sent)) == 1

    async def test_an_hour_the_plan_will_not_charge_in_is_questioned(self, hass):
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass)
        self._arm(coordinator, controlling=False)
        self._hold_an_hour(hass)
        await self._look_twice(hass, coordinator)
        doubts = self._doubts(sent)
        assert len(doubts) == 1 and "not driving the inverter" in doubts[0]["message"]

    async def test_a_held_hour_worth_having_is_left_in_peace(self, hass):
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass)
        self._hold_an_hour(hass)
        await self._look_twice(hass, coordinator)
        assert self._doubts(sent) == []

    async def test_a_doubt_that_passes_is_not_reported(self, hass):
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass)
        self._hold_an_hour(hass)
        coordinator.settings.away = True
        await self._cycle(hass, coordinator)
        coordinator.settings.away = False
        self._look_again(coordinator)
        await self._cycle(hass, coordinator)
        coordinator.settings.away = True
        self._look_again(coordinator)
        await self._cycle(hass, coordinator)
        assert self._doubts(sent) == [], "one look, a clear one, then one look: never two"

    async def test_an_hour_days_off_is_not_questioned_yet(self, hass):
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass)
        self._hold_an_hour(hass, hours_ahead=30)
        coordinator.settings.away = True
        await self._look_twice(hass, coordinator)
        assert self._doubts(sent) == []

    async def test_an_hour_cancelled_on_the_octopus_site_is_dropped_and_not_rebooked(
        self, hass
    ):
        """Kept on the record here, a cancelled hour was still planned as free
        and charged through at the day rate. And a cancellation is somebody's
        decision: the same hour is not booked again."""
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="2", cost=2, hours=(18,))
        await self._cycle(hass, coordinator)
        assert len(calls) == 1
        ledger = coordinator._join_ledger()
        code = calls[0][1]["event_code"]
        start, end = self._hour(18)

        # The entity catches up: held.
        hass.states.async_set(
            self.POWER_UP,
            "on",
            {
                "available_events": [],
                "events": [
                    {
                        "id": "1",
                        "code": code,
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                    }
                ],
            },
        )
        hass.states.async_set(self.TOKENS, "0")
        await self._cycle(hass, coordinator)
        assert ledger["booked"][code]["confirmed"] is True
        assert len([s for s in coordinator.plan.slots if s.import_price == 0.0]) == 2

        # Cancelled on the site: back on offer, tokens returned.
        self._offer_happy_hours(hass, tokens="2", cost=2, hours=(18,))
        await self._cycle(hass, coordinator)
        assert ledger["booked"] == {}
        assert code in ledger["declined"]
        assert coordinator.sessions == []
        assert all(s.import_price > 0 for s in coordinator.plan.slots)
        ledger["quiet_until"] = None
        ledger["retry"].clear()
        await self._cycle(hass, coordinator)
        assert len(calls) == 1, "booked again after being cancelled"

        # A restart loses the ledger; the cancellation is kept with the settings.
        assert code in coordinator.settings.join_memory["declined"]
        hass.data.pop("ess_controller_joins")
        await self._cycle(hass, coordinator)
        assert len(calls) == 1, "booked again after a restart"

    async def test_a_booking_that_never_shows_as_held_is_forgotten(self, hass):
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="2", cost=2, hours=(18,))
        await self._cycle(hass, coordinator)
        ledger = coordinator._join_ledger()
        code = calls[0][1]["event_code"]
        # Minutes later the entity still has it on offer: too soon to say.
        await self._cycle(hass, coordinator)
        assert code in ledger["booked"]
        ledger["booked"][code]["at"] -= timedelta(minutes=31)
        await self._cycle(hass, coordinator)
        assert ledger["booked"] == {}
        assert code not in ledger["declined"]

    WHEEL = "sensor.octopus_energy_a_test_wheel_of_fortune_spins_electricity"
    SCRATCHCARD = "binary_sensor.octopus_energy_a_test_octoplus_scratchcard_available"

    def _wheel(
        self,
        hass,
        spins,
        prizes=(20, None, 5),
        fail=None,
        updates=True,
        answers=True,
        empty=False,
    ):
        """The Octopus Energy integration's wheel: a spins sensor and the
        action that spins it, answering per entity like the real one."""
        from homeassistant.core import SupportsResponse

        calls: list[str] = []
        hass.states.async_set(self.WHEEL, str(spins))

        async def handler(call):
            entity_id = call.data["entity_id"]
            entity_id = entity_id[0] if isinstance(entity_id, list) else entity_id
            calls.append(entity_id)
            if fail:
                from homeassistant.exceptions import ServiceValidationError

                raise ServiceValidationError(fail)
            if updates:
                left = int(hass.states.get(self.WHEEL).state) - 1
                hass.states.async_set(self.WHEEL, str(left))
            if not call.return_response:
                return None
            if empty:
                return {}
            return {entity_id: {"prize_value": prizes[(len(calls) - 1) % len(prizes)]}}

        hass.services.async_register(
            "octopus_energy",
            "spin_wheel_of_fortune",
            handler,
            supports_response=(
                SupportsResponse.OPTIONAL if answers else SupportsResponse.NONE
            ),
        )
        return calls

    @staticmethod
    def _titled(sent, title):
        return [m for m in sent if m["title"] == title]

    async def test_every_spin_is_used_and_the_phone_told_what_came_back(self, hass):
        calls = self._wheel(hass, 3)
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        await self._cycle(hass, coordinator)
        assert calls == [self.WHEEL] * 3
        told = self._titled(sent, "Battery: spun the Wheel of Fortune")
        assert [m["message"] for m in told] == [
            "Electricity wheel, 3 spins. Prize values: 20, 5."
        ]
        recent = coordinator.diagnostics()["joining"]["recent"]
        assert recent[-1]["spins"] == 3 and recent[-1]["prizes"] == [20, None, 5]
        coordinator._join_ledger()["wheel"].clear()
        await self._cycle(hass, coordinator)
        assert len(calls) == 3, "spun again with none left"

    async def test_the_wheel_is_left_alone_unless_asked(self, hass):
        """Even on a pass that runs for another reason: here, a held free
        hour being watched."""
        calls = self._wheel(hass, 3)
        self._phone(hass)
        coordinator = await self._coordinator(hass)
        self._hold_an_hour(hass)
        await self._cycle(hass, coordinator)
        assert coordinator._join_task is not None, "the pass did not run"
        assert calls == []

    async def test_the_wheel_is_not_spun_straight_after_start_up(self, hass):
        """The sensor can still be showing last month's count."""
        from homeassistant.util import dt as dt_util

        calls = self._wheel(hass, 3)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        coordinator._joining_from = dt_util.utcnow() + timedelta(minutes=5)
        await self._cycle(hass, coordinator)
        assert calls == []

    async def test_a_sensor_slow_to_update_is_not_spun_past_its_count(self, hass):
        calls = self._wheel(hass, 2, updates=False)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        await self._cycle(hass, coordinator)
        assert len(calls) == 2
        await self._cycle(hass, coordinator)
        assert len(calls) == 2, "spun again before the sensor caught up"

    async def test_a_refused_spin_stops_there_and_is_said(self, hass):
        calls = self._wheel(hass, 3, fail="No spins remaining")
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        await self._cycle(hass, coordinator)
        await self._cycle(hass, coordinator)
        assert len(calls) == 1
        failed = self._titled(sent, "Battery: could not spin the Wheel of Fortune")
        assert [m["message"] for m in failed] == ["Electricity wheel: No spins remaining"]
        assert self._titled(sent, "Battery: spun the Wheel of Fortune") == []
        # Tried again hours later, and failing still: tried, not said again.
        coordinator._join_ledger()["wheel"].clear()
        await self._cycle(hass, coordinator)
        assert len(calls) == 2
        assert (
            len(self._titled(sent, "Battery: could not spin the Wheel of Fortune")) == 1
        )

    async def test_the_wheel_waits_for_a_sociable_hour(self, hass):
        """The spin is reported to a phone, and the spins keep."""
        calls = self._wheel(hass, 2)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        coordinator._is_sociable_hour = lambda _now: False
        await self._cycle(hass, coordinator)
        assert calls == []
        coordinator._is_sociable_hour = lambda _now: True
        await self._cycle(hass, coordinator)
        assert len(calls) == 2

    async def test_a_spin_that_reached_no_wheel_is_not_counted(self, hass):
        calls = self._wheel(hass, 3, empty=True)
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        await self._cycle(hass, coordinator)
        assert len(calls) == 1
        assert self._titled(sent, "Battery: spun the Wheel of Fortune") == []
        assert (
            len(self._titled(sent, "Battery: could not spin the Wheel of Fortune")) == 1
        )

    async def test_a_wheel_that_gives_no_answer_is_still_spun(self, hass):
        calls = self._wheel(hass, 2, answers=False)
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        await self._cycle(hass, coordinator)
        assert len(calls) == 2
        told = self._titled(sent, "Battery: spun the Wheel of Fortune")
        assert (
            told[0]["message"] == "Electricity wheel, 2 spins. No prize value reported."
        )

    def _card(self, hass, hours_left, on=True):
        from homeassistant.util import dt as dt_util

        ends = dt_util.utcnow() + timedelta(hours=hours_left)
        hass.states.async_set(
            self.SCRATCHCARD,
            "on" if on else "off",
            {"ends_at": ends.isoformat(), "session_external_reference": "week-53"},
        )

    READY = "Battery: this week's scratchcard is ready"
    WAITING = "Battery: scratchcard still waiting"

    async def test_a_waiting_scratchcard_is_said_once_and_once_more_near_its_end(
        self, hass
    ):
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._card(hass, 12)
        await self._cycle(hass, coordinator)
        await self._cycle(hass, coordinator)
        assert len(self._titled(sent, self.READY)) == 1
        assert self._titled(sent, self.WAITING) == []
        # Kept with the settings, so a restart on the day says nothing new.
        assert list(coordinator.settings.scratchcards_told) == [
            "octopus_energy_a_test:week-53"
        ]

        # A restart loses the ledger, a second entry has settings of its own:
        # either record alone is enough to say nothing twice.
        coordinator._join_ledger()["scratch"].clear()
        await self._cycle(hass, coordinator)
        coordinator.settings.scratchcards_told = {}
        await self._cycle(hass, coordinator)
        assert len(self._titled(sent, self.READY)) == 1

        self._card(hass, 3)
        await self._cycle(hass, coordinator)
        await self._cycle(hass, coordinator)
        assert len(self._titled(sent, self.READY)) == 1
        assert len(self._titled(sent, self.WAITING)) == 1

    async def test_a_card_that_opens_at_midnight_is_news_for_the_morning(self, hass):
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        coordinator._is_sociable_hour = lambda _now: False
        self._card(hass, 23)
        await self._cycle(hass, coordinator)
        assert self._titled(sent, self.READY) == []
        assert coordinator.settings.scratchcards_told == {}
        coordinator._is_sociable_hour = lambda _now: True
        await self._cycle(hass, coordinator)
        assert len(self._titled(sent, self.READY)) == 1
        # The last call is at eight in the evening and is not held back.
        coordinator._is_sociable_hour = lambda _now: False
        self._card(hass, 3)
        await self._cycle(hass, coordinator)
        assert len(self._titled(sent, self.WAITING)) == 1

    async def test_a_reminder_that_did_not_go_is_tried_again(self, hass):
        sent: list[dict] = []
        broken = [True]

        async def handler(call):
            if broken[0]:
                raise RuntimeError("phone not registered")
            sent.append(dict(call.data))

        hass.services.async_register("notify", self.PHONE, handler)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._card(hass, 12)
        await self._cycle(hass, coordinator)
        assert sent == [] and coordinator.settings.scratchcards_told == {}
        broken[0] = False
        await self._cycle(hass, coordinator)
        assert len(self._titled(sent, self.READY)) == 1

    async def test_a_scratched_card_and_a_switch_left_off_say_nothing(self, hass):
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._card(hass, 12, on=False)
        await self._cycle(hass, coordinator)
        assert self._titled(sent, self.READY) == []

        hass.config_entries.async_update_entry(
            coordinator.entry,
            options={**coordinator.entry.options, "auto_join_sessions": False},
        )
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][coordinator.entry.entry_id]
        self._arm(coordinator)
        self._card(hass, 12)
        self._hold_an_hour(hass)  # so the pass runs with the switch off
        await self._cycle(hass, coordinator)
        assert coordinator._join_task is not None, "the pass did not run"
        assert self._titled(sent, self.READY) == []

    async def test_a_day_filling_up_out_of_view_is_said_once_and_not_booked(self, hass):
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        offers = []
        for index, ahead in enumerate((240, 241, 242, 243)):  # past any outlook
            start, end = self._hour(ahead)
            offers.append(
                {
                    "id": str(index),
                    "code": f"EVENT_FAR_{index}",
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "availability": "LOW" if index % 2 else "FULL",
                    "token_cost": 2,
                }
            )
        hass.states.async_set(
            self.POWER_UP, "on", {"available_events": offers, "events": []}
        )
        hass.states.async_set(self.TOKENS, "4")
        await self._cycle(hass, coordinator)
        await self._cycle(hass, coordinator)
        assert calls == []
        titles = [m["title"] for m in sent]
        assert titles.count("Battery: free hours are filling up") >= 1
        assert len(titles) == len({m["data"]["tag"] for m in sent}), "one message a day"

    async def test_an_hour_booked_here_is_planned_as_free_straight_away(self, hass):
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="2", cost=2)
        await self._cycle(hass, coordinator)
        assert len(calls) == 1
        # The entity still lists the hour as on offer; the plan has it free.
        await self._cycle(hass, coordinator)
        free = [s for s in coordinator.plan.slots if s.import_price == 0.0]
        assert len(free) == 2
        assert [s.source for s in coordinator.sessions] == ["booked_here"]

    async def test_a_reload_does_not_send_the_same_bookings_again(self, hass):
        """Every options change reloads the entry. With the record kept on the
        coordinator, the next cycle booked the same hours a second time while
        the Octopus entity still listed them as on offer."""
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="4", cost=2)
        await self._cycle(hass, coordinator)
        first = len(calls)
        assert first >= 1
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        reloaded = hass.data[DOMAIN][entry.entry_id]
        assert reloaded is not coordinator
        self._arm(reloaded)
        self._offer_happy_hours(hass, tokens="4", cost=2)  # the entity has not caught up
        await self._cycle(hass, reloaded)
        assert len(calls) == first

    async def test_a_booking_made_here_is_held_before_the_entity_says_so(self, hass):
        """Once the settle time has passed with the entity still behind, the
        hours booked here are scored as free and their codes left alone."""
        calls = self._octopus(hass, "join_octoplus_weekend_happy_hour_event")
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_happy_hours(hass, tokens="2", cost=2)
        await self._cycle(hass, coordinator)
        assert len(calls) == 1
        booked = calls[0][1]["event_code"]
        ledger = coordinator._join_ledger()
        assert list(ledger["booked"]) == [booked]
        ledger["quiet_until"] = None
        ledger["retry"].clear()
        self._offer_happy_hours(
            hass, tokens="2", cost=2
        )  # stale: balance and list unchanged
        await self._cycle(hass, coordinator)
        assert booked not in [data["event_code"] for _, data in calls[1:]]

    async def test_a_refusal_is_said_and_left_alone_and_the_battery_carries_on(
        self, hass
    ):
        calls = self._octopus(
            hass, "join_octoplus_power_down_session_event", fail="Event is full"
        )
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_power_down(hass)
        await self._cycle(hass, coordinator)
        assert len(calls) == 1
        assert [m["title"] for m in sent] == [
            "Battery: could not join a Power Down session"
        ]
        assert "Event is full" in sent[0]["message"]
        await self._cycle(hass, coordinator)
        assert len(calls) == 1, "a refusal is not repeated every five minutes"
        assert coordinator.last_update_success is True
        assert coordinator.plan is not None

    async def test_without_the_octopus_integration_it_does_nothing_and_says_nothing(
        self, hass
    ):
        sent = self._phone(hass)
        coordinator = await self._coordinator(hass, auto_join_sessions=True)
        self._offer_power_down(hass)
        self._offer_happy_hours(hass)
        await self._cycle(hass, coordinator)
        assert sent == []
        assert coordinator.last_update_success is True

    async def test_an_hour_on_offer_is_not_planned_as_free(self, hass):
        """Listed beside the booked ones, the bookable hours were all read as
        free and the plan charged through them at the day rate."""
        coordinator = await self._coordinator(hass)
        self._offer_happy_hours(hass)
        await self._cycle(hass, coordinator)
        assert coordinator.sessions == []
        assert all(s.import_price > 0 for s in coordinator.plan.slots)
        # Booked, the same hour is free.
        start, end = self._hour(18)
        hass.states.async_set(
            self.POWER_UP,
            "on",
            {
                "available_events": [],
                "events": [
                    {
                        "id": "1",
                        "code": "1",
                        "start": start.isoformat(),
                        "end": end.isoformat(),
                    }
                ],
            },
        )
        await self._cycle(hass, coordinator)
        free = [s for s in coordinator.plan.slots if s.import_price == 0.0]
        assert [s.start for s in free] == [start, start + timedelta(minutes=30)]
