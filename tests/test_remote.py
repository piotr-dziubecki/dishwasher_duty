"""The tablet client uses a pinned Home Assistant REST origin."""

from datetime import timedelta

from aiohttp import web
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
import pytest_socket

from custom_components.dishwasher_duty.const import DOMAIN
from custom_components.dishwasher_duty.diagnostics import async_get_config_entry_diagnostics

from .conftest import SENSOR, build_data

TOKEN = "fictional-test-token"
REMOTE_ENTRY = "authoritative-dishwasher"
REMOTE_CLAIMABLE = "binary_sensor.authoritative_dishwasher_claimable"
LOCAL_CLAIMABLE = "binary_sensor.dishwasher_duty_claimable"
LOCAL_ALICE = "sensor.tablet_alice_credits"
CYCLE1 = "older-cycle"
CYCLE2 = "displayed-cycle"
CYCLE3 = "newer-cycle"
DUTY_ROOT = "/api/services/dishwasher_duty/"


class DutyApi:
    """Serve Home Assistant's documented REST responses over real HTTP."""

    available = True
    reject_writes = False
    supports_empty = False
    drop_response = False
    current = CYCLE2
    stale_people = False
    close_during_read = False
    open_during_read = False
    changed = "before"
    close_after_stats = False
    finish_during_read = False

    def __init__(self):
        now = dt_util.utcnow()
        self.timeline = [
            {
                "cycle_id": cycle_id,
                "finished_timestamp": (now - timedelta(hours=2 - index)).isoformat(),
                "claimed_at": None,
                "claimers": [],
                "credits": {},
                "status": "unclaimed",
            }
            for index, cycle_id in enumerate((CYCLE1, CYCLE2))
        ]
        self.calls = []

    async def state(self, request):
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if not self.available:
            raise web.HTTPServiceUnavailable()
        current = self.timeline[-1]
        if self.close_after_stats and self.calls and self.calls[-1][0] == "get_statistics":
            self.changed = "after"
            self.close_after_stats = False
            current["status"] = "empty"
        return web.json_response(
            {
                "entity_id": REMOTE_CLAIMABLE,
                "last_changed": self.changed,
                "state": "on" if self.current else "off",
                "attributes": {
                    "cycle_id": self.current,
                    "claim_open_since": current["finished_timestamp"] if self.current else None,
                    "co_claim_window_until": None,
                    "current_claimers": ["person.home_alice"]
                    if self.stale_people
                    else current["claimers"]
                    if self.current
                    else [],
                },
            }
        )

    async def action(self, request):
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        service = request.match_info["service"]
        data = await request.json()
        self.calls.append((service, data))
        assert data["config_entry_id"] == REMOTE_ENTRY
        if not self.available:
            raise web.HTTPServiceUnavailable()
        if service == "get_statistics":
            if self.open_during_read:
                self.open_during_read = False
                self.current = CYCLE2
            if self.close_during_read:
                self.close_during_read = False
                self.current = None
                self.timeline[-1]["status"] = "empty"
            if self.finish_during_read:
                self.finish_during_read = False
                self.current = None
                self.timeline[-1].update(
                    status="claimed",
                    claimers=["person.home_alice"],
                    credits={"person.home_alice": 1},
                    claimed_at=dt_util.utcnow().isoformat(),
                )
            assert "return_response" in request.query
            return web.json_response(
                {
                    "changed_states": [],
                    "service_response": {
                        "start": data.get("start"),
                        "end": data.get("end"),
                        "total_cycles": len(self.timeline),
                        "unclaimed_cycles": sum(c["status"] == "unclaimed" for c in self.timeline),
                        "per_person": {},
                        **(
                            {
                                "empty_cycles": sum(c["status"] == "empty" for c in self.timeline),
                                "cycle_actions": [
                                    "mark_empty",
                                    "undo_empty",
                                    "cancel_claim",
                                    "set_unload",
                                ],
                            }
                            if self.supports_empty
                            else {}
                        ),
                        "timeline": self.timeline,
                    },
                }
            )
        if service == "set_unload":
            cycle = next(c for c in self.timeline if c["cycle_id"] == data["cycle_id"])
            if self.reject_writes or data["expected_claimers"] != cycle["claimers"]:
                raise web.HTTPConflict()
            people = data["persons"]
            cycle.update(
                claimers=people,
                status="claimed" if people else "unclaimed",
                credits={p: 1 / len(people) for p in people},
                claimed_at=dt_util.utcnow().isoformat() if people else None,
            )
            if people:
                cycle["unloaded_on"] = data["unloaded_on"]
            else:
                cycle.pop("unloaded_on", None)
            if self.drop_response:
                raise web.HTTPGatewayTimeout()
            return web.json_response([])
        assert service in {"cancel_claim", "claim", "claim_past_cycle", "mark_empty", "undo_empty"}
        if self.reject_writes:
            raise web.HTTPServiceUnavailable()
        if service == "cancel_claim":
            assert data["cycle_id"] == self.current
            self.timeline[-1]["claimers"].remove(data["person"])
            return web.json_response([])
        if service in {"mark_empty", "undo_empty"}:
            cycle = next(c for c in self.timeline if c["cycle_id"] == data["cycle_id"])
            cycle["status"] = "empty" if service == "mark_empty" else "unclaimed"
            if self.drop_response:
                raise web.HTTPGatewayTimeout()
            return web.json_response([])
        if service == "claim":
            assert data["cycle_id"] == self.current
            self.current = None
        cycle = next(c for c in self.timeline if c["cycle_id"] == data["cycle_id"])
        cycle.update(
            {
                "claimed_at": dt_util.utcnow().isoformat(),
                "claimers": [data["person"]],
                "credits": {data["person"]: 1.0},
                "status": "claimed",
            }
        )
        return web.json_response([])

    def add_new_cycle(self):
        self.current = CYCLE3
        self.timeline.append(
            {
                "cycle_id": CYCLE3,
                "finished_timestamp": dt_util.utcnow().isoformat(),
                "claimed_at": None,
                "claimers": [],
                "credits": {},
                "status": "unclaimed",
            }
        )

    @property
    def writes(self):
        return [(service, data) for service, data in self.calls if service != "get_statistics"]


@pytest.fixture
async def remote_api(socket_enabled, aiohttp_server):
    # Enable the fixture server before it binds, regardless of pytest hook order.
    pytest_socket.socket_allow_hosts(["127.0.0.1"])
    api = DutyApi()
    app = web.Application()
    app.router.add_get(f"/api/states/{REMOTE_CLAIMABLE}", api.state)
    app.router.add_post(f"{DUTY_ROOT}{{service}}", api.action)
    server = await aiohttp_server(app, host="127.0.0.1", access_log=None)
    return api, str(server.make_url("/"))


async def setup_remote(hass, origin):
    entry = MockConfigEntry(
        domain=DOMAIN, title="Dishwasher Duty", data=build_data(), version=1, minor_version=2
    )
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_person_alice",
        config_entry=entry,
        suggested_object_id="tablet_alice_credits",
    )
    config = {
        DOMAIN: {
            "remote": {
                "local_entry_id": entry.entry_id,
                "url": origin,
                "token": TOKEN,
                "config_entry_id": REMOTE_ENTRY,
                "claimable_entity": REMOTE_CLAIMABLE,
                "person_aliases": {"person.alice": "person.home_alice"},
            }
        }
    }
    assert await async_setup_component(hass, DOMAIN, config)
    assert entry.state is ConfigEntryState.LOADED
    await hass.async_block_till_done()
    return entry


async def call(hass, service, data=None, *, response=False):
    return await hass.services.async_call(
        DOMAIN, service, data or {}, blocking=True, return_response=response
    )


async def test_remote_preserves_registry_and_ignores_local_appliance(
    hass, hass_storage, remote_api
):
    _, origin = remote_api
    entry = await setup_remote(hass, origin)
    assert hass.states.get(LOCAL_CLAIMABLE).state == "on"
    assert hass.states.get(LOCAL_CLAIMABLE).attributes["cycle_id"] == CYCLE2
    assert hass.states.get("sensor.dishwasher_duty_total_cycles").state == "2"
    assert hass.states.get(LOCAL_ALICE).state == "0.0"
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [device.identifiers for device in devices] == [{(DOMAIN, entry.entry_id)}]

    for state in ("run", "finished"):
        hass.states.async_set(SENSOR, state)
        await hass.async_block_till_done()
    assert hass.states.get("sensor.dishwasher_duty_total_cycles").state == "2"
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert TOKEN not in str(diagnostics)
    assert origin not in str(diagnostics)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert f"{DOMAIN}.{entry.entry_id}" not in hass_storage


async def test_exact_remote_claims_refresh_credits_and_keep_tablet_aliases(hass, remote_api):
    api, origin = remote_api
    entry = await setup_remote(hass, origin)
    api.add_new_cycle()

    for data in ({"person": "alice"}, {"person": "alice", "cycle_id": CYCLE2}):
        with pytest.raises(ServiceValidationError):
            await call(hass, "claim", data)
    assert api.writes == []

    await call(
        hass,
        "claim_past_cycle",
        {"config_entry_id": entry.entry_id, "person": "alice", "cycle_id": CYCLE1},
    )
    assert hass.states.get(LOCAL_ALICE).state == "1.0"
    assert hass.states.get(LOCAL_CLAIMABLE).state == "on"

    await call(hass, "claim", {"person": "alice", "cycle_id": CYCLE3})
    assert hass.states.get(LOCAL_CLAIMABLE).state == "off"
    assert hass.states.get(LOCAL_ALICE).state == "2.0"
    assert (
        hass.states.get("sensor.dishwasher_duty_total_cycles").attributes["last_claim_at"]
        == api.timeline[-1]["claimed_at"]
    )
    assert api.writes == [
        (
            "claim_past_cycle",
            {"config_entry_id": REMOTE_ENTRY, "cycle_id": CYCLE1, "person": "person.home_alice"},
        ),
        (
            "claim",
            {"config_entry_id": REMOTE_ENTRY, "cycle_id": CYCLE3, "person": "person.home_alice"},
        ),
    ]

    response = await call(
        hass, "get_statistics", {"person": "alice", "start": "2026-01-01T00:00:00Z"}, response=True
    )
    assert response["timeline"][0]["claimers"] == ["person.alice"]
    assert response["timeline"][0]["credits"] == {"person.alice": 1.0}
    assert (
        "get_statistics",
        {
            "config_entry_id": REMOTE_ENTRY,
            "person": "person.home_alice",
            "start": "2026-01-01T00:00:00+00:00",
        },
    ) in api.calls


async def test_remote_never_forwards_other_writes_or_retries_failure(hass, remote_api):
    api, origin = remote_api
    await setup_remote(hass, origin)
    for action, data in [
        ("claim_multiple", {"persons": ["alice"]}),
        ("cancel_claim", {"person": "alice"}),
        ("reset_statistics", {}),
    ]:
        with pytest.raises(ServiceValidationError):
            await call(hass, action, data)
    assert api.writes == []

    api.reject_writes = True
    with pytest.raises(ServiceValidationError):
        await call(hass, "claim", {"person": "alice", "cycle_id": CYCLE2})
    assert api.writes == [
        (
            "claim",
            {"config_entry_id": REMOTE_ENTRY, "cycle_id": CYCLE2, "person": "person.home_alice"},
        )
    ]


async def test_remote_starts_unavailable_and_recovers_by_polling(hass, freezer, remote_api):
    api, origin = remote_api
    api.available = False
    await setup_remote(hass, origin)
    assert hass.states.get(LOCAL_CLAIMABLE).state == "unavailable"
    with pytest.raises(ServiceValidationError):
        await call(hass, "claim", {"person": "alice", "cycle_id": CYCLE2})
    assert api.writes == []

    api.available = True
    freezer.tick(6)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(LOCAL_CLAIMABLE).state == "on"


async def test_remote_displays_authority_claim_after_five_second_poll(hass, freezer, remote_api):
    api, origin = remote_api
    await setup_remote(hass, origin)
    assert hass.states.get(LOCAL_CLAIMABLE).state == "on"
    assert hass.states.get(LOCAL_ALICE).state == "0.0"

    api.current = None
    api.timeline[-1].update(
        status="claimed",
        claimers=["person.home_alice"],
        credits={"person.home_alice": 1.0},
        claimed_at=dt_util.utcnow().isoformat(),
    )
    freezer.tick(6)
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(LOCAL_CLAIMABLE).state == "off"
    assert hass.states.get(LOCAL_ALICE).state == "1.0"


async def test_remote_empty_requires_authority_support_and_confirms_exact_cycle(hass, remote_api):
    api, origin = remote_api
    entry = await setup_remote(hass, origin)
    fields = {"config_entry_id": entry.entry_id, "cycle_id": CYCLE1}
    assert hass.services.has_service(DOMAIN, "mark_empty")
    with pytest.raises(ServiceValidationError):
        await call(hass, "mark_empty", fields)
    assert not api.writes
    api.supports_empty = True
    await call(hass, "mark_empty", fields)
    stats = await call(hass, "get_statistics", response=True)
    assert stats["empty_cycles"] == 1
    assert stats["timeline"][0]["status"] == "empty"
    assert entry.runtime_data.data["cycle_id"] == CYCLE2
    await call(hass, "undo_empty", fields)
    assert api.writes == [
        (action, {"config_entry_id": REMOTE_ENTRY, "cycle_id": CYCLE1})
        for action in ("mark_empty", "undo_empty")
    ]
    api.reject_writes = True
    with pytest.raises(ServiceValidationError):
        await call(hass, "mark_empty", fields)
    assert len(api.writes) == 3
    assert entry.runtime_data.data["statistics"]["empty_cycles"] == 0
    api.available = False
    with pytest.raises(ServiceValidationError):
        await call(hass, "mark_empty", fields)
    assert len(api.writes) == 3


async def test_lost_response_reads_back_once_and_exact_remote_cancel_maps_person(hass, remote_api):
    api, origin = remote_api
    api.supports_empty = True
    api.drop_response = True
    entry = await setup_remote(hass, origin)
    fields = {"config_entry_id": entry.entry_id, "cycle_id": CYCLE1}
    await call(hass, "mark_empty", fields)
    assert len(api.writes) == 1
    assert entry.runtime_data.data["statistics"]["empty_cycles"] == 1
    api.timeline[-1]["claimers"] = ["person.home_alice"]
    with pytest.raises(ServiceValidationError):
        await call(hass, "cancel_claim", {**fields, "person": "person.alice"})
    await call(hass, "cancel_claim", {**fields, "cycle_id": CYCLE2, "person": "person.alice"})
    assert api.writes[1:] == [
        (
            "cancel_claim",
            {"config_entry_id": REMOTE_ENTRY, "cycle_id": CYCLE2, "person": "person.home_alice"},
        )
    ]
    assert entry.runtime_data.data["timeline"][-1]["claimers"] == []


async def test_retry_inconsistent_claim_window_without_writing(hass, remote_api):
    api, origin = remote_api
    entry = await setup_remote(hass, origin)
    api.close_during_read = True
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert not entry.runtime_data.claim_open
    assert entry.runtime_data.data["empty_cycles"] == 1
    assert not api.writes


async def test_inconsistent_participants_are_not_published(hass, remote_api):
    api, origin = remote_api
    entry = await setup_remote(hass, origin)
    api.stale_people = True
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert not api.writes


async def test_closed_window_can_open_during_statistics_read(hass, remote_api):
    api, origin = remote_api
    api.current = None
    entry = await setup_remote(hass, origin)
    api.open_during_read = True
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.claim_open
    assert entry.runtime_data.data["cycle_id"] == CYCLE2
    assert not api.writes


async def test_window_opened_and_closed_between_two_off_reads(hass, remote_api):
    api, origin = remote_api
    api.current = None
    entry = await setup_remote(hass, origin)
    api.calls.clear()
    api.close_after_stats = True
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.data["empty_cycles"] == 1
    assert not entry.runtime_data.claim_open
    assert not api.writes


@pytest.mark.parametrize("current", [False, True])
async def test_remote_alias_cannot_absorb_a_different_person(hass, remote_api, current):
    api, origin = remote_api
    if current:
        api.timeline[-1]["claimers"] = ["person.alice"]
    else:
        api.timeline[0].update(
            status="claimed",
            claimers=["person.home_alice", "person.alice"],
            credits={"person.home_alice": 0.5, "person.alice": 0.5},
            claimed_at=dt_util.utcnow().isoformat(),
        )
    await setup_remote(hass, origin)
    assert hass.states.get(LOCAL_CLAIMABLE).state == "unavailable"
    assert not api.writes


async def test_remote_rechecks_live_state_when_run_finishes_during_read(hass, remote_api):
    api, origin = remote_api
    api.finish_during_read = True
    await setup_remote(hass, origin)
    assert hass.states.get(LOCAL_CLAIMABLE).state == "off"
    assert hass.states.get(LOCAL_ALICE).state == "1.0"
    assert not api.writes


async def test_remote_reads_statistics_once_for_a_stable_window(hass, remote_api):
    api, origin = remote_api
    await setup_remote(hass, origin)
    assert [name for name, _ in api.calls] == ["get_statistics"]


async def test_remote_set_unload_maps_both_lists_and_confirms_after_timeout(hass, remote_api):
    api, origin = remote_api
    entry = await setup_remote(hass, origin)
    day = dt_util.now().date().isoformat()
    payload = {
        "config_entry_id": entry.entry_id,
        "cycle_id": CYCLE1,
        "expected_status": "unclaimed",
        "expected_claimers": [],
        "expected_unloaded_on": None,
        "persons": ["person.alice", "person.bob"],
        "unloaded_on": day,
    }
    with pytest.raises(ServiceValidationError):
        await call(hass, "set_unload", payload)
    assert not api.writes
    api.supports_empty = True
    api.drop_response = True
    await call(hass, "set_unload", payload)
    await call(hass, "set_unload", payload)
    mapped = ["person.home_alice", "person.bob"]
    assert api.writes == [
        ("set_unload", payload | {"config_entry_id": REMOTE_ENTRY, "persons": mapped})
    ]
    saved = entry.runtime_data.data["timeline"][0]
    assert saved["claimers"] == payload["persons"]
    assert saved["unloaded_on"] == day
    clear = {
        **payload,
        "expected_status": "claimed",
        "expected_claimers": payload["persons"],
        "expected_unloaded_on": day,
        "persons": [],
    }
    # A form may still send its date when undoing the selection.
    api.reject_writes = True
    with pytest.raises(ServiceValidationError):
        await call(hass, "set_unload", clear)
    api.reject_writes = False
    await call(hass, "set_unload", clear)
    assert api.writes[-1][1]["expected_claimers"] == mapped
    assert entry.runtime_data.data["timeline"][0]["claimers"] == []
    assert entry.runtime_data.data["cycle_id"] == CYCLE2
