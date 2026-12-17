"""Setup/unload, services, multi-entry, restart, repairs and diagnostics."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.dishwasher_duty.const import (
    CONF_PERSONS,
    DOMAIN,
    SERVICE_CANCEL_CLAIM,
    SERVICE_CLAIM,
    SERVICE_CLAIM_MULTIPLE,
    SERVICE_GET_STATISTICS,
    SERVICE_RESET_STATISTICS,
)
from custom_components.dishwasher_duty.coordinator import DishwasherDutyCoordinator
from custom_components.dishwasher_duty.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .conftest import PERSONS, SENSOR, build_data, setup_integration

OTHER_SENSOR = "sensor.kitchen_dishwasher_operation_state"


async def _run_cycle(hass, sensor: str = SENSOR) -> None:
    hass.states.async_set(sensor, "run")
    await hass.async_block_till_done()
    hass.states.async_set(sensor, "finished")
    await hass.async_block_till_done()


# --------------------------------------------------------------------------
# Setup / entities
# --------------------------------------------------------------------------
async def test_setup_creates_entities_and_services(hass):
    entry = await setup_integration(hass, allow_co_claim=False)
    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data, DishwasherDutyCoordinator)

    # Entity ids are unchanged from 1.0.x (now derived from translated names).
    total = hass.states.get("sensor.dishwasher_duty_total_cycles")
    assert total is not None
    assert total.attributes["friendly_name"] == "Dishwasher Duty Total cycles"
    claimable = hass.states.get("binary_sensor.dishwasher_duty_claimable")
    assert claimable.attributes["friendly_name"] == "Dishwasher Duty Claimable"
    alice = hass.states.get("sensor.dishwasher_duty_alice")
    assert alice.attributes["friendly_name"] == "Dishwasher Duty Alice"
    assert alice.attributes["unit_of_measurement"] == "credits"
    button = hass.states.get("button.dishwasher_duty_claim_alice")
    assert button.attributes["friendly_name"] == "Dishwasher Duty Claim Alice"

    registry = er.async_get(hass)
    assert (
        registry.async_get("sensor.dishwasher_duty_alice").unique_id
        == f"{entry.entry_id}_person_alice"
    )
    assert (
        registry.async_get("button.dishwasher_duty_claim_alice").unique_id
        == f"{entry.entry_id}_claim_alice"
    )

    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert len(devices) == 1
    device = devices[0]
    assert device.identifiers == {(DOMAIN, entry.entry_id)}
    assert device.entry_type is dr.DeviceEntryType.SERVICE
    assert device.name == "Dishwasher Duty"

    for service in (
        SERVICE_CLAIM,
        SERVICE_CLAIM_MULTIPLE,
        SERVICE_CANCEL_CLAIM,
        SERVICE_GET_STATISTICS,
        SERVICE_RESET_STATISTICS,
    ):
        assert hass.services.has_service(DOMAIN, service)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    # Actions are registered in async_setup and stay available.
    assert hass.services.has_service(DOMAIN, SERVICE_CLAIM)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, SERVICE_CLAIM, {"person": "person.alice"}, blocking=True
        )
    assert err.value.translation_key == "not_configured"


async def test_existing_entity_ids_are_kept(hass):
    """Registry entries created by 1.0.x keep their entity ids."""
    data = build_data()
    entry = MockConfigEntry(domain=DOMAIN, title="Dishwasher Duty", data=data, unique_id=SENSOR)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_person_alice",
        config_entry=entry,
        suggested_object_id="my_custom_alice",
    )
    await setup_integration(hass, entry=entry)
    assert hass.states.get("sensor.my_custom_alice") is not None


async def test_claim_service_end_to_end(hass):
    entry = await setup_integration(hass, allow_co_claim=False)
    coordinator = entry.runtime_data

    # Drive the real source sensor through run -> finished (lowercase, HA 2025.1+).
    await _run_cycle(hass)
    assert coordinator.total_cycles == 1
    assert hass.states.get("binary_sensor.dishwasher_duty_claimable").state == "on"

    await hass.services.async_call(DOMAIN, SERVICE_CLAIM, {"person": "person.alice"}, blocking=True)
    await hass.async_block_till_done()

    assert coordinator.person_stats("person.alice")["credits_total"] == 1.0
    assert hass.states.get("sensor.dishwasher_duty_alice").state == "1.0"
    assert hass.states.get("binary_sensor.dishwasher_duty_claimable").state == "off"

    response = await hass.services.async_call(
        DOMAIN, SERVICE_GET_STATISTICS, {}, blocking=True, return_response=True
    )
    assert response["total_cycles"] == 1
    assert response["unclaimed_cycles"] == 0


async def test_exact_claim_rejects_a_stale_cycle_without_crediting_the_newer_cycle(hass, freezer):
    entry = await setup_integration(hass, allow_co_claim=False)
    claimable_id = "binary_sensor.dishwasher_duty_claimable"
    assert hass.states.get(claimable_id).attributes.get("cycle_id") is None
    await _run_cycle(hass)
    freezer.tick(3600)
    await _run_cycle(hass)
    before = await hass.services.async_call(
        DOMAIN, SERVICE_GET_STATISTICS, {}, blocking=True, return_response=True
    )
    older, newer = before["timeline"]

    with pytest.raises(ServiceValidationError) as exc:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_CLAIM,
            {"person": "alice", "cycle_id": older["cycle_id"]},
            blocking=True,
        )
    assert exc.value.translation_key == "cycle_not_open"
    after = await hass.services.async_call(
        DOMAIN, SERVICE_GET_STATISTICS, {}, blocking=True, return_response=True
    )
    assert after == before
    claimable = hass.states.get(claimable_id)
    assert claimable.state == "on"
    assert claimable.attributes["cycle_id"] == newer["cycle_id"]
    assert claimable.attributes["claim_open_since"] == newer["finished_timestamp"]

    await hass.services.async_call(
        DOMAIN,
        SERVICE_CLAIM,
        {"person": "alice", "cycle_id": claimable.attributes["cycle_id"]},
        blocking=True,
    )
    assert entry.runtime_data.person_stats("person.alice")["credits_total"] == 1.0
    claimable = hass.states.get(claimable_id)
    assert claimable.state == "off"
    assert claimable.attributes["cycle_id"] is None


async def test_claim_past_cycle_keeps_newer_cycle_open_and_survives_reload(
    hass, hass_storage, freezer
):
    entry = await setup_integration(hass, allow_co_claim=False)
    await _run_cycle(hass)
    freezer.tick(3600)
    await _run_cycle(hass)
    before = await hass.services.async_call(
        DOMAIN, SERVICE_GET_STATISTICS, {}, blocking=True, return_response=True
    )
    older, newer = before["timeline"]
    # Flush the cycle events' pending save before the action changes the stored history.
    freezer.tick(2)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    storage_key = f"{DOMAIN}.{entry.entry_id}"
    assert hass_storage[storage_key]["data"]["cycles"][0]["status"] == "unclaimed"

    claimed_at = dt_util.utcnow().isoformat()
    payload = {"cycle_id": older["cycle_id"], "person": "Alice"}
    await hass.services.async_call(DOMAIN, "claim_past_cycle", payload, blocking=True)
    freezer.tick(60)
    # Retrying the same assignment must not award more credit or change its time.
    await hass.services.async_call(DOMAIN, "claim_past_cycle", payload, blocking=True)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass_storage[storage_key]["data"]["cycles"][0]["claimed_at"] == claimed_at

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    after = await hass.services.async_call(
        DOMAIN, SERVICE_GET_STATISTICS, {}, blocking=True, return_response=True
    )
    older_after, newer_after = after["timeline"]
    assert after["total_cycles"] == 2
    assert after["unclaimed_cycles"] == 1
    assert older_after["status"] == "claimed"
    assert older_after["claimers"] == ["person.alice"]
    assert older_after["credits"] == {"person.alice": 1.0}
    assert older_after["finished_timestamp"] == older["finished_timestamp"]
    assert older_after["claimed_at"] == claimed_at
    assert newer_after == newer
    assert hass.states.get("sensor.dishwasher_duty_alice").state == "1.0"
    assert hass.states.get("binary_sensor.dishwasher_duty_claimable").state == "on"
    await hass.services.async_call(DOMAIN, SERVICE_CLAIM, {"person": "bob"}, blocking=True)
    assert hass.states.get("sensor.dishwasher_duty_bob").state == "1.0"


async def test_latest_claim_credits_follow_claim_time_for_past_cycles(hass, freezer):
    await setup_integration(hass, allow_co_claim=False)
    await _run_cycle(hass)
    freezer.tick(3600)
    await _run_cycle(hass)
    await hass.services.async_call(DOMAIN, SERVICE_CLAIM, {"person": "bob"}, blocking=True)
    response = await hass.services.async_call(
        DOMAIN, SERVICE_GET_STATISTICS, {}, blocking=True, return_response=True
    )
    freezer.tick(60)
    await hass.services.async_call(
        DOMAIN,
        "claim_past_cycle",
        {"cycle_id": response["timeline"][0]["cycle_id"], "person": "alice"},
        blocking=True,
    )
    total = hass.states.get("sensor.dishwasher_duty_total_cycles")
    assert total.attributes["last_claim_credits"] == {"person.alice": 1.0}


async def test_last_claim_at_updates_for_two_historical_claims_with_the_same_credits(hass, freezer):
    await setup_integration(hass)
    for _ in range(2):
        await _run_cycle(hass)
    hass.states.async_set(SENSOR, "run")
    await hass.async_block_till_done()
    response = await hass.services.async_call(
        DOMAIN, SERVICE_GET_STATISTICS, {}, blocking=True, return_response=True
    )
    total_id = "sensor.dishwasher_duty_total_cycles"
    assert hass.states.get(total_id).attributes["last_claim_at"] is None

    for cycle in response["timeline"]:
        freezer.tick(60)
        await hass.services.async_call(
            DOMAIN,
            "claim_past_cycle",
            {"cycle_id": cycle["cycle_id"], "person": "alice"},
            blocking=True,
        )
        attributes = hass.states.get(total_id).attributes
        assert attributes["last_claim_credits"] == {"person.alice": 1.0}
        assert attributes["last_claim_at"] == dt_util.utcnow().isoformat()


async def test_claim_past_cycle_rejects_invalid_assignments(hass):
    await setup_integration(hass)
    hass.states.async_set("person.dave", "home")
    await _run_cycle(hass)
    response = await hass.services.async_call(
        DOMAIN, SERVICE_GET_STATISTICS, {}, blocking=True, return_response=True
    )
    cycle_id = response["timeline"][0]["cycle_id"]

    for person, target, error in (
        ("person.dave", cycle_id, "person_not_authorised"),
        ("alice", "missing", "cycle_not_found"),
        ("alice", cycle_id, "cycle_still_open"),
    ):
        with pytest.raises(ServiceValidationError) as exc:
            await hass.services.async_call(
                DOMAIN, "claim_past_cycle", {"cycle_id": target, "person": person}, blocking=True
            )
        assert exc.value.translation_key == error

    hass.states.async_set(SENSOR, "run")
    await hass.async_block_till_done()
    await hass.services.async_call(
        DOMAIN, "claim_past_cycle", {"cycle_id": cycle_id, "person": "alice"}, blocking=True
    )
    with pytest.raises(ServiceValidationError) as exc:
        await hass.services.async_call(
            DOMAIN, "claim_past_cycle", {"cycle_id": cycle_id, "person": "bob"}, blocking=True
        )
    assert exc.value.translation_key == "cycle_already_claimed"
    assert hass.states.get("sensor.dishwasher_duty_alice").state == "1.0"
    assert hass.states.get("sensor.dishwasher_duty_bob").state == "0.0"


async def test_button_press_claims(hass):
    entry = await setup_integration(hass, allow_co_claim=False)
    await _run_cycle(hass)
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.dishwasher_duty_claim_bob"}, blocking=True
    )
    assert entry.runtime_data.person_stats("person.bob")["credits_total"] == 1.0


async def test_cancel_claim_service_without_open_window(hass):
    await setup_integration(hass)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, SERVICE_CANCEL_CLAIM, {"person": "person.alice"}, blocking=True
        )
    assert err.value.translation_key == "no_open_cycle"


async def test_cancel_claim_service_unknown_person(hass):
    await setup_integration(hass)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, SERVICE_CANCEL_CLAIM, {"person": "person.dave"}, blocking=True
        )
    assert err.value.translation_key == "unknown_person"


async def test_reset_statistics_service(hass):
    entry = await setup_integration(hass, allow_co_claim=False)
    await _run_cycle(hass)
    await hass.services.async_call(DOMAIN, SERVICE_CLAIM, {"person": "alice"}, blocking=True)
    await hass.services.async_call(
        DOMAIN, SERVICE_RESET_STATISTICS, {"person": "person.alice"}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_duty_alice").state == "0.0"
    assert entry.runtime_data.total_cycles == 1
    await hass.services.async_call(DOMAIN, SERVICE_RESET_STATISTICS, {}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_duty_total_cycles").state == "0"


# --------------------------------------------------------------------------
# Source sensor going unavailable mid-run (real state events)
# --------------------------------------------------------------------------
async def test_unavailable_mid_run_end_to_end(hass):
    entry = await setup_integration(hass)
    for state in ("run", "unavailable", "finished"):
        hass.states.async_set(SENSOR, state)
        await hass.async_block_till_done()
    assert entry.runtime_data.total_cycles == 1


async def test_last_state_survives_restart_with_unavailable(hass):
    """run -> (HA restart, sensor unavailable) -> finished still counts."""
    entry = await setup_integration(hass)
    hass.states.async_set(SENSOR, "run")
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    hass.states.async_set(SENSOR, "unavailable")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(SENSOR, "finished")
    await hass.async_block_till_done()
    assert entry.runtime_data.total_cycles == 1


# --------------------------------------------------------------------------
# Co-claim timer
# --------------------------------------------------------------------------
async def test_co_claim_window_expires(hass, freezer):
    entry = await setup_integration(hass, co_claim_window=90)
    coordinator = entry.runtime_data
    await _run_cycle(hass)
    await hass.services.async_call(DOMAIN, SERVICE_CLAIM, {"person": "person.alice"}, blocking=True)
    freezer.tick(30)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await hass.services.async_call(DOMAIN, SERVICE_CLAIM, {"person": "person.bob"}, blocking=True)
    assert coordinator.claim_open is True

    freezer.tick(61)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert coordinator.claim_open is False
    assert coordinator.cycles[-1]["credits"] == {"person.alice": 0.5, "person.bob": 0.5}
    assert hass.states.get("binary_sensor.dishwasher_duty_claimable").state == "off"


def _stored(entry_id: str, until: str, claimers: list[str]) -> dict:
    return {
        "version": 1,
        "key": f"{DOMAIN}.{entry_id}",
        "data": {
            "total_cycles": 1,
            "cycles": [
                {
                    "cycle_id": "c1",
                    "finished_timestamp": "2026-05-15T10:00:00+00:00",
                    "claimers": claimers,
                    "credits": {},
                    "claimed_at": None,
                    "status": "unclaimed",
                }
            ],
            "last_state": "Finished",
            "claim_open": True,
            "current_cycle_id": "c1",
            "co_claim_until": until,
        },
    }


async def test_restart_with_expired_window_finalises(hass, hass_storage):
    entry = MockConfigEntry(
        domain=DOMAIN, title="Dishwasher Duty", data=build_data(), unique_id=SENSOR
    )
    entry.add_to_hass(hass)
    past = (dt_util.utcnow() - timedelta(minutes=5)).isoformat()
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = _stored(entry.entry_id, past, ["person.alice"])

    await setup_integration(hass, entry=entry)
    coordinator = entry.runtime_data
    assert coordinator.claim_open is False
    assert coordinator.cycles[-1]["credits"] == {"person.alice": 1.0}
    assert hass.states.get("sensor.dishwasher_duty_alice").state == "1.0"


async def test_restart_with_running_window_rearms_timer(hass, hass_storage, freezer):
    entry = MockConfigEntry(domain=DOMAIN, data=build_data(), unique_id=SENSOR)
    entry.add_to_hass(hass)
    future = (dt_util.utcnow() + timedelta(seconds=40)).isoformat()
    hass_storage[f"{DOMAIN}.{entry.entry_id}"] = _stored(entry.entry_id, future, ["person.bob"])

    await setup_integration(hass, entry=entry)
    coordinator = entry.runtime_data
    assert coordinator.claim_open is True

    freezer.tick(41)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert coordinator.claim_open is False
    assert coordinator.cycles[-1]["credits"] == {"person.bob": 1.0}


# --------------------------------------------------------------------------
# Options reload + orphan cleanup
# --------------------------------------------------------------------------
async def test_options_change_reloads_and_removes_orphans(hass):
    entry = await setup_integration(hass)
    old = entry.runtime_data
    registry = er.async_get(hass)
    assert registry.async_get("sensor.dishwasher_duty_carol") is not None

    hass.config_entries.async_update_entry(
        entry, options={**build_data(), CONF_PERSONS: ["person.alice", "person.bob"]}
    )
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not old
    assert entry.runtime_data.persons == ["person.alice", "person.bob"]
    assert registry.async_get("sensor.dishwasher_duty_carol") is None
    assert registry.async_get("button.dishwasher_duty_claim_carol") is None
    assert hass.states.get("sensor.dishwasher_duty_carol") is None
    assert registry.async_get("sensor.dishwasher_duty_alice") is not None


# --------------------------------------------------------------------------
# Multiple dishwashers
# --------------------------------------------------------------------------
async def _two_entries(hass):
    first = await setup_integration(hass, allow_co_claim=False)
    data = build_data(
        source_sensor=OTHER_SENSOR, persons=["person.alice", "person.dave"], allow_co_claim=False
    )
    second = MockConfigEntry(
        domain=DOMAIN,
        title="Dishwasher Duty (Kitchen)",
        data=data,
        unique_id=OTHER_SENSOR,
        version=1,
        minor_version=2,
    )
    await setup_integration(hass, entry=second)
    return first, second


async def test_multiple_entries_have_separate_entities(hass):
    first, second = await _two_entries(hass)
    assert hass.states.get("sensor.dishwasher_duty_total_cycles") is not None
    assert hass.states.get("sensor.dishwasher_duty_kitchen_total_cycles") is not None
    assert hass.states.get("button.dishwasher_duty_kitchen_claim_dave") is not None
    assert hass.states.get("sensor.dishwasher_duty_kitchen_alice") is not None

    await _run_cycle(hass, OTHER_SENSOR)
    assert first.runtime_data.total_cycles == 0
    assert second.runtime_data.total_cycles == 1

    # dave only exists on the second dishwasher -> routed there.
    await hass.services.async_call(DOMAIN, SERVICE_CLAIM, {"person": "person.dave"}, blocking=True)
    assert second.runtime_data.person_stats("person.dave")["credits_total"] == 1.0


async def test_claim_past_cycle_targets_only_the_selected_dishwasher(hass, freezer):
    first, second = await _two_entries(hass)
    for sensor in (SENSOR, OTHER_SENSOR):
        await _run_cycle(hass, sensor)
        hass.states.async_set(sensor, "run")
        await hass.async_block_till_done()
    # Both entries have the same cycle ID because they finished at the same time.
    cycle_id = first.runtime_data.cycles[0]["cycle_id"]
    assert second.runtime_data.cycles[0]["cycle_id"] == cycle_id
    payload = {"cycle_id": cycle_id, "person": "alice"}
    with pytest.raises(ServiceValidationError) as exc:
        await hass.services.async_call(DOMAIN, "claim_past_cycle", payload, blocking=True)
    assert exc.value.translation_key == "multiple_entries"

    assert await hass.config_entries.async_unload(second.entry_id)
    await hass.async_block_till_done()
    with pytest.raises(ServiceValidationError) as exc:
        await hass.services.async_call(DOMAIN, "claim_past_cycle", payload, blocking=True)
    assert exc.value.translation_key == "multiple_entries"
    assert await hass.config_entries.async_setup(second.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(
        DOMAIN, "claim_past_cycle", {**payload, "config_entry_id": second.entry_id}, blocking=True
    )
    assert first.runtime_data.person_stats("person.alice")["credits_total"] == 0.0
    assert second.runtime_data.person_stats("person.alice")["credits_total"] == 1.0


async def test_exact_claim_selects_one_dishwasher_when_cycle_ids_match(hass, freezer):
    first, second = await _two_entries(hass)
    for sensor in (SENSOR, OTHER_SENSOR):
        await _run_cycle(hass, sensor)
    cycle_id = first.runtime_data.cycles[0]["cycle_id"]
    assert second.runtime_data.cycles[0]["cycle_id"] == cycle_id

    payload = {"cycle_id": cycle_id, "person": "alice"}
    with pytest.raises(ServiceValidationError) as exc:
        await hass.services.async_call(DOMAIN, SERVICE_CLAIM, payload, blocking=True)
    assert exc.value.translation_key == "multiple_entries"

    await hass.services.async_call(
        DOMAIN, SERVICE_CLAIM, {**payload, "config_entry_id": second.entry_id}, blocking=True
    )
    assert first.runtime_data.claim_open
    assert first.runtime_data.person_stats("person.alice")["credits_total"] == 0.0
    assert second.runtime_data.person_stats("person.alice")["credits_total"] == 1.0


async def test_multiple_entries_config_entry_id(hass):
    first, second = await _two_entries(hass)
    await _run_cycle(hass)
    await _run_cycle(hass, OTHER_SENSOR)

    await hass.services.async_call(
        DOMAIN,
        SERVICE_CLAIM,
        {"person": "person.alice", "config_entry_id": second.entry_id},
        blocking=True,
    )
    assert second.runtime_data.person_stats("person.alice")["credits_total"] == 1.0
    assert first.runtime_data.person_stats("person.alice")["credits_total"] == 0.0

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, SERVICE_GET_STATISTICS, {}, blocking=True, return_response=True
        )
    assert err.value.translation_key == "multiple_entries"

    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_STATISTICS,
        {"config_entry_id": second.entry_id},
        blocking=True,
        return_response=True,
    )
    assert response["per_person"] == {"person.alice": {"participations": 1, "credits": 1.0}}

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_STATISTICS,
            {"config_entry_id": "nope"},
            blocking=True,
            return_response=True,
        )
    assert err.value.translation_key == "entry_not_found"


# --------------------------------------------------------------------------
# Migration
# --------------------------------------------------------------------------
async def test_migration_sets_unique_id(hass):
    entry = MockConfigEntry(domain=DOMAIN, title="Dishwasher Duty", data=build_data(), version=1)
    await setup_integration(hass, entry=entry)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == SENSOR
    assert entry.minor_version == 2
    assert hass.states.get("sensor.dishwasher_duty_total_cycles") is not None


async def test_migration_skips_conflicting_unique_id(hass):
    MockConfigEntry(domain=DOMAIN, data=build_data(), unique_id=SENSOR).add_to_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, title="Copy", data=build_data(), version=1)
    await setup_integration(hass, entry=entry)
    assert entry.unique_id is None
    assert entry.minor_version == 2


# --------------------------------------------------------------------------
# Repairs
# --------------------------------------------------------------------------
async def test_repair_issue_when_source_sensor_missing(hass):
    entry = await setup_integration(hass, sensor_state=None)
    issue_id = f"source_sensor_missing_{entry.entry_id}"
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, issue_id) is not None

    hass.states.async_set(SENSOR, "ready")
    await hass.async_block_till_done()
    assert issues.async_get_issue(DOMAIN, issue_id) is None


async def test_no_repair_issue_for_registered_but_unloaded_sensor(hass):
    er.async_get(hass).async_get_or_create(
        "sensor", "home_connect", "op_state", suggested_object_id="dishwasher_operation_state"
    )
    entry = await setup_integration(hass, sensor_state=None)
    issue_id = f"source_sensor_missing_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_repair_issue_removed_with_entry(hass):
    entry = await setup_integration(hass, sensor_state=None)
    issue_id = f"source_sensor_missing_{entry.entry_id}"
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


# --------------------------------------------------------------------------
# Diagnostics
# --------------------------------------------------------------------------
async def test_diagnostics_redacts_persons(hass):
    entry = await setup_integration(hass, allow_co_claim=False)
    await _run_cycle(hass)
    await hass.services.async_call(DOMAIN, SERVICE_CLAIM, {"person": "person.bob"}, blocking=True)

    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = repr(diag)
    for person in PERSONS:
        assert person not in text
    assert diag["entry"]["data"][CONF_PERSONS] == "**REDACTED**"
    assert diag["entry"]["person_count"] == 3
    assert diag["state"]["total_cycles"] == 1
    assert diag["recent_cycles"][-1]["credits"] == {"person_2": 1.0}
    assert diag["source_sensor"]["state"] == "finished"


async def test_empty_is_a_completed_cycle_not_a_duty_and_survives_reload(hass):
    entry = await setup_integration(hass, allow_co_claim=False)
    await _run_cycle(hass)
    target = {
        "config_entry_id": entry.entry_id,
        "cycle_id": entry.runtime_data.cycles[0]["cycle_id"],
    }

    async def call(name, **extra):
        await hass.services.async_call(DOMAIN, name, {**target, **extra}, blocking=True)

    assert hass.services.has_service(DOMAIN, "mark_empty")
    await call("mark_empty")
    await call("mark_empty")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    c = entry.runtime_data
    stats = c.get_statistics(None, None, None)
    assert (stats["total_cycles"], stats["unclaimed_cycles"], stats["empty_cycles"]) == (1, 0, 1)
    assert stats["timeline"][0]["status"] == "empty"
    assert stats["timeline"][0]["claimed_at"] is None
    assert not c.claim_open and not stats["per_person"]
    for action in ("claim", "claim_past_cycle"):
        with pytest.raises(ServiceValidationError):
            await call(action, person="person.alice")
    await _run_cycle(hass)
    new = c.data["cycle_id"]
    await call("undo_empty")
    await call("undo_empty")
    assert c.data["cycle_id"] == new and c.claim_open
    assert c.get_statistics(None, None, None)["unclaimed_cycles"] == 2
    await call("claim_past_cycle", person="person.alice")
    with pytest.raises(ServiceValidationError):
        await call("mark_empty")
    with pytest.raises(ServiceValidationError):
        await call("undo_empty")
    assert c.get_statistics(None, None, None)["per_person"]["person.alice"]["credits"] == 1


async def test_empty_requires_exact_target_and_cannot_erase_pending_participants(hass):
    import voluptuous as vol

    entry = await setup_integration(hass, allow_co_claim=True)
    await _run_cycle(hass)
    c = entry.runtime_data
    target = {"config_entry_id": entry.entry_id, "cycle_id": c.data["cycle_id"]}
    assert hass.services.has_service(DOMAIN, "undo_empty")
    for key in target:
        for fields in [{key: target[key]}, {**target, key: ""}]:
            with pytest.raises(vol.Invalid):
                await hass.services.async_call(DOMAIN, "mark_empty", fields, blocking=True)
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                DOMAIN, "mark_empty", {**target, key: "missing"}, blocking=True
            )
    await c.async_claim("person.alice")
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "mark_empty", target, blocking=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "cancel_claim",
            {**target, "cycle_id": "another", "person": "person.alice"},
            blocking=True,
        )
    assert c.cycles[0]["claimers"] == ["person.alice"]
    await hass.services.async_call(
        DOMAIN, "cancel_claim", {**target, "person": "person.alice"}, blocking=True
    )
    await hass.services.async_call(DOMAIN, "mark_empty", target, blocking=True)
    await hass.services.async_call(DOMAIN, "undo_empty", target, blocking=True)
    assert c.get_statistics(None, None, None)["unclaimed_cycles"] == 1
    assert not c.claim_open
    await c.async_claim_past_cycle(target["cycle_id"], "person.bob")
    assert c.get_statistics(None, None, None)["empty_cycles"] == 0


async def test_history_decisions_refresh_the_claimable_entity_without_moving_open_window(hass):
    entry = await setup_integration(hass)
    await _run_cycle(hass)
    first = entry.runtime_data.data["cycle_id"]
    await _run_cycle(hass)
    current = entry.runtime_data.data["cycle_id"]
    for service, count in (("mark_empty", 1), ("undo_empty", 0)):
        await hass.services.async_call(
            DOMAIN, service, {"config_entry_id": entry.entry_id, "cycle_id": first}, blocking=True
        )
        state = hass.states.get("binary_sensor.dishwasher_duty_claimable")
        assert state.attributes.get("empty_cycles") == count
        assert state.attributes["cycle_id"] == current


async def test_read_only_user_cannot_change_a_cycle(hass, hass_read_only_user):
    """Do not advertise or execute these actions for a read-only HA account."""
    entry = await setup_integration(hass, allow_co_claim=True)
    await _run_cycle(hass)
    target = {"config_entry_id": entry.entry_id}
    context = Context(user_id=hass_read_only_user.id)
    stats = await hass.services.async_call(
        DOMAIN, SERVICE_GET_STATISTICS, target, blocking=True, return_response=True, context=context
    )
    assert not stats["cycle_actions"]
    target["cycle_id"] = stats["timeline"][0]["cycle_id"]
    for name in ("mark_empty", "undo_empty", "cancel_claim"):
        data = {**target, "person": "person.alice"} if name == "cancel_claim" else target
        with pytest.raises(Unauthorized):
            await hass.services.async_call(DOMAIN, name, data, blocking=True, context=context)
    assert entry.runtime_data.claim_open


async def test_legacy_cancel_respects_control_and_removed_participant(hass, hass_read_only_user):
    entry = await setup_integration(hass, allow_co_claim=True)
    await _run_cycle(hass)
    c = entry.runtime_data
    await c.async_claim("person.alice")
    data = {"person": "person.alice", "config_entry_id": entry.entry_id}
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "cancel_claim",
            data,
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    c._config[CONF_PERSONS] = ["person.bob"]
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "cancel_claim", {**data, "cycle_id": c.data["cycle_id"]}, blocking=True
        )
    assert c.cycles[-1]["claimers"] == ["person.alice"]


@pytest.mark.parametrize("co_claim", [False, True])
async def test_set_unload_save_edit_and_clear_exact_cycle(hass, freezer, co_claim):
    entry = await setup_integration(hass, allow_co_claim=co_claim)
    await _run_cycle(hass)
    c = entry.runtime_data
    assert "set_unload" in c.get_statistics(None, None, None)["cycle_actions"]
    target = {"config_entry_id": entry.entry_id, "cycle_id": c.data["cycle_id"]}

    async def save(before, after):
        payload = dict(
            **target,
            expected_status="claimed" if before else "unclaimed",
            expected_claimers=before,
            persons=after,
        )
        await hass.services.async_call(DOMAIN, "set_unload", payload, blocking=True)

    await save([], PERSONS)
    assert not c.claim_open
    assert c.cycles[0]["credits"] == dict(zip(PERSONS, [0.34, 0.33, 0.33], strict=True))
    timestamp = c.cycles[0]["claimed_at"]
    freezer.tick(60)
    await save([], PERSONS)
    assert c.cycles[0]["claimed_at"] == timestamp
    with pytest.raises(ServiceValidationError):
        await save([], PERSONS[:1])
    await save(PERSONS, PERSONS[1:])
    assert c.cycles[0]["credits"] == dict.fromkeys(PERSONS[1:], 0.5)
    with pytest.raises(ServiceValidationError):
        await save(PERSONS, [])
    await save(PERSONS[1:], [])
    await save(PERSONS[1:], [])
    assert c.claim_open
    assert c.data["cycle_id"] == target["cycle_id"]
    assert c.cycles[0]["credits"] == {}
    assert c.cycles[0]["claimed_at"] is None
    assert c.total_cycles == 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data["cycle_id"] == target["cycle_id"]


async def test_set_unload_rejects_unavailable_people_and_unauthorized(hass, hass_read_only_user):
    entry = await setup_integration(hass)
    await _run_cycle(hass)
    c = entry.runtime_data
    payload = {
        "config_entry_id": entry.entry_id,
        "cycle_id": c.data["cycle_id"],
        "expected_status": "unclaimed",
        "expected_claimers": [],
        "persons": PERSONS,
    }
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "set_unload",
            payload,
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    for invalid in (
        {"persons": ["person.alice", "person.other"]},
        {"persons": ["person.alice"] * 2},
        {"cycle_id": "missing"},
        {"expected_status": "claimed"},
    ):
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(DOMAIN, "set_unload", payload | invalid, blocking=True)
    assert c.cycles[0]["claimers"] == []
    await c.async_set_empty(payload["cycle_id"], empty=True)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "set_unload", payload, blocking=True)
    assert c.cycles[0]["status"] == "empty"


async def test_wall_user_can_edit_previous_cycle_during_another_wash(hass):
    from homeassistant.auth.const import GROUP_ID_USER
    from pytest_homeassistant_custom_component.common import MockUser
    import voluptuous as vol

    user = MockUser(groups=[await hass.auth.async_get_group(GROUP_ID_USER)]).add_to_hass(hass)
    assert not user.is_admin
    context = Context(user_id=user.id)
    entry = await setup_integration(hass, allow_co_claim=False)
    await _run_cycle(hass)
    c = entry.runtime_data
    cycle_id = c.data["cycle_id"]
    await c.async_claim(PERSONS[0])
    hass.states.async_set(SENSOR, "run")
    await hass.async_block_till_done()
    day = dt_util.now().date().isoformat()
    payload = {
        "config_entry_id": entry.entry_id,
        "cycle_id": cycle_id,
        "expected_status": "claimed",
        "expected_claimers": PERSONS[:1],
        "expected_unloaded_on": None,
        "persons": PERSONS[1:],
        "unloaded_on": day,
    }

    async def save(data):
        await hass.services.async_call(DOMAIN, "set_unload", data, blocking=True, context=context)

    for key in ("cycle_id", "config_entry_id", "persons", "expected_status", "expected_claimers"):
        with pytest.raises(vol.Invalid):
            await save({k: v for k, v in payload.items() if k != key})
    await save(payload)
    assert not c.claim_open and c.total_cycles == 1
    stats = await hass.services.async_call(
        DOMAIN, SERVICE_GET_STATISTICS, {}, blocking=True, return_response=True, context=context
    )
    assert "set_unload" in stats["cycle_actions"]
    assert stats["timeline"][0]["claimers"] == PERSONS[1:]
    assert stats["timeline"][0]["unloaded_on"] == day
    hass.states.async_set(SENSOR, "finished")
    await hass.async_block_till_done()
    assert c.data["cycle_id"] != cycle_id and c.total_cycles == 2


async def test_undo_does_not_reopen_after_restart_during_new_run(hass):
    entry = await setup_integration(hass, allow_co_claim=False)
    await _run_cycle(hass)
    c = entry.runtime_data
    previous = c.cycles[-1]["cycle_id"]
    await c.async_set_unload(previous, ["person.alice"], [], "unclaimed")
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(SENSOR, "run")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    c = entry.runtime_data
    await c.async_set_unload(previous, [], ["person.alice"], "claimed")
    assert not c.claim_open
    hass.states.async_set(SENSOR, "finished")
    await hass.async_block_till_done()
    assert c.total_cycles == 2
    assert c.claim_open
    assert c.cycles[-1]["cycle_id"] != previous


async def test_credit_sensor_supports_decreases_and_reassignment(hass):
    entry = await setup_integration(hass, allow_co_claim=False)
    c = entry.runtime_data
    for _ in range(2):
        await _run_cycle(hass)
        cycle = c.cycles[-1]["cycle_id"]
        await c.async_set_unload(cycle, ["person.alice"], [], "unclaimed")
    entity = "sensor.dishwasher_duty_alice"
    assert float(hass.states.get(entity).state) == 2
    await c.async_set_unload(cycle, ["person.bob"], ["person.alice"], "claimed")
    assert float(hass.states.get(entity).state) == 1
    assert hass.states.get(entity).attributes["state_class"] == "total"
    await c.async_set_unload(cycle, ["person.alice"], ["person.bob"], "claimed")
    assert float(hass.states.get(entity).state) == 2
    total = hass.states.get("sensor.dishwasher_duty_total_cycles")
    assert total.attributes["state_class"] == "total_increasing"
