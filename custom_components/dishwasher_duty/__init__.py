"""The Dishwasher Duty integration."""

from __future__ import annotations

import logging

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError, Unauthorized
from homeassistant.helpers import (
    config_validation as cv,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_CYCLE_ID,
    ATTR_END,
    ATTR_PERSON,
    ATTR_PERSONS,
    ATTR_START,
    CONF_SOURCE_SENSOR,
    DOMAIN,
    ISSUE_SOURCE_SENSOR_MISSING,
    SERVICE_CANCEL_CLAIM,
    SERVICE_CLAIM,
    SERVICE_CLAIM_MULTIPLE,
    SERVICE_CLAIM_PAST_CYCLE,
    SERVICE_GET_STATISTICS,
    SERVICE_MARK_EMPTY,
    SERVICE_RESET_STATISTICS,
    SERVICE_SET_UNLOAD,
    SERVICE_UNDO_EMPTY,
    STATUS_CLAIMED,
    STATUS_UNCLAIMED,
)
from .coordinator import DishwasherDutyCoordinator, person_key
from .remote import (
    CONF_REMOTE,
    DATA_REMOTE,
    REMOTE_SCHEMA,
    UNSUPPORTED,
    RemoteDishwasherDutyCoordinator,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON]

CONFIG_SCHEMA = vol.Schema(
    {vol.Optional(DOMAIN): {vol.Required(CONF_REMOTE): REMOTE_SCHEMA}}, extra=vol.ALLOW_EXTRA
)

type DishwasherDutyRuntime = DishwasherDutyCoordinator | RemoteDishwasherDutyCoordinator
type DishwasherDutyConfigEntry = ConfigEntry[DishwasherDutyRuntime]

_ENTRY_FIELD = {vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string}
CLAIM_SCHEMA = vol.Schema(
    {vol.Required(ATTR_PERSON): cv.string, vol.Optional(ATTR_CYCLE_ID): cv.string, **_ENTRY_FIELD}
)
CLAIM_MULTIPLE_SCHEMA = vol.Schema(
    {vol.Required(ATTR_PERSONS): vol.All(cv.ensure_list, [cv.string]), **_ENTRY_FIELD}
)
CLAIM_PAST_CYCLE_SCHEMA = vol.Schema(
    {vol.Required(ATTR_CYCLE_ID): cv.string, vol.Required(ATTR_PERSON): cv.string, **_ENTRY_FIELD}
)
_EXACT_CYCLE = {
    vol.Required(ATTR_CONFIG_ENTRY_ID): vol.All(str, vol.Length(min=1)),
    vol.Required(ATTR_CYCLE_ID): vol.All(str, vol.Length(min=1)),
}
EMPTY_SCHEMA = vol.Schema(_EXACT_CYCLE)
_PERSON_IDS = [vol.All(str, cv.entity_id, vol.Match(r"person\."))]
_DAY = vol.All(str, vol.Match(r"^\d{4}-\d{2}-\d{2}\Z"))
SET_UNLOAD_SCHEMA = vol.Schema(
    {
        **_EXACT_CYCLE,
        vol.Required(ATTR_PERSONS): _PERSON_IDS,
        vol.Required("expected_claimers"): _PERSON_IDS,
        vol.Required("expected_status"): vol.In((STATUS_CLAIMED, STATUS_UNCLAIMED)),
        vol.Optional("unloaded_on"): _DAY,
        vol.Optional("expected_unloaded_on"): vol.Any(None, _DAY),
    }
)
CANCEL_SCHEMA = vol.Any(
    vol.Schema({vol.Required(ATTR_PERSON): cv.string, **_EXACT_CYCLE}),
    vol.Schema({vol.Required(ATTR_PERSON): cv.string, **_ENTRY_FIELD}),
)
GET_STATS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_START): cv.datetime,
        vol.Optional(ATTR_END): cv.datetime,
        vol.Optional(ATTR_PERSON): cv.string,
        **_ENTRY_FIELD,
    }
)
RESET_SCHEMA = vol.Schema({vol.Optional(ATTR_PERSON): cv.string, **_ENTRY_FIELD})


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's actions (once, independent of entries)."""
    if remote := config.get(DOMAIN, {}).get(CONF_REMOTE):
        hass.data[DATA_REMOTE] = remote
    _async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DishwasherDutyConfigEntry) -> bool:
    """Set up Dishwasher Duty from a config entry."""
    coordinator: DishwasherDutyRuntime
    if remote := hass.data.get(DATA_REMOTE):
        if remote.local_entry_id != entry.entry_id:
            raise ConfigEntryError("This entry is not selected for remote Dishwasher Duty")
        coordinator = RemoteDishwasherDutyCoordinator(hass, entry, remote)
        await coordinator.async_refresh()
        ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_SOURCE_SENSOR_MISSING}_{entry.entry_id}")
    else:
        coordinator = DishwasherDutyCoordinator(hass, entry)
        await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    _async_remove_orphaned_entities(hass, entry, coordinator)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: DishwasherDutyConfigEntry) -> bool:
    """Unload a config entry (the coordinator shuts itself down on unload)."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: DishwasherDutyConfigEntry) -> None:
    """Clean up a repair issue that belongs to a removed entry."""
    ir.async_delete_issue(hass, DOMAIN, f"{ISSUE_SOURCE_SENSOR_MISSING}_{entry.entry_id}")


async def async_migrate_entry(hass: HomeAssistant, entry: DishwasherDutyConfigEntry) -> bool:
    """Migrate old config entries."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        # 1.1 -> 1.2: entries get the source sensor as unique_id, so the same
        # dishwasher cannot be added twice.
        source = {**entry.data, **entry.options}.get(CONF_SOURCE_SENSOR)
        taken = {
            other.unique_id
            for other in hass.config_entries.async_entries(DOMAIN)
            if other.entry_id != entry.entry_id
        }
        unique_id = source if source and source not in taken else entry.unique_id
        hass.config_entries.async_update_entry(entry, unique_id=unique_id, minor_version=2)
        _LOGGER.debug("Migrated %s to version 1.2 (unique_id=%s)", entry.title, unique_id)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: DishwasherDutyConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


def _async_remove_orphaned_entities(
    hass: HomeAssistant, entry: DishwasherDutyConfigEntry, coordinator: DishwasherDutyRuntime
) -> None:
    """Remove per-person entities of persons that are no longer configured."""
    expected = {f"{entry.entry_id}_total_cycles", f"{entry.entry_id}_claimable"}
    for person in coordinator.persons:
        expected.add(f"{entry.entry_id}_person_{person_key(person)}")
        expected.add(f"{entry.entry_id}_claim_{person_key(person)}")

    registry = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(registry, entry.entry_id):
        if reg_entry.unique_id not in expected:
            _LOGGER.debug("Removing orphaned entity %s", reg_entry.entity_id)
            registry.async_remove(reg_entry.entity_id)


# ----------------------------------------------------------------------
# Actions (services)
# ----------------------------------------------------------------------
def _error(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders or None,
    )


def _loaded_coordinators(hass: HomeAssistant) -> list[DishwasherDutyRuntime]:
    return [
        entry.runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]


def _coordinators_for_call(hass: HomeAssistant, call: ServiceCall) -> list[DishwasherDutyRuntime]:
    """Return the coordinator selected by ``config_entry_id`` or all loaded ones."""
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN:
            raise _error("entry_not_found", entry_id=entry_id)
        if entry.state is not ConfigEntryState.LOADED:
            raise _error("entry_not_loaded", title=entry.title)
        return [entry.runtime_data]
    coordinators = _loaded_coordinators(hass)
    if not coordinators:
        raise _error("not_configured")
    return coordinators


def _single_coordinator(hass: HomeAssistant, call: ServiceCall) -> DishwasherDutyRuntime:
    coordinators = _coordinators_for_call(hass, call)
    if len(coordinators) > 1:
        raise _error("multiple_entries")
    return coordinators[0]


def _coordinator_for_cycle_call(hass: HomeAssistant, call: ServiceCall) -> DishwasherDutyRuntime:
    # Cycle IDs are local to an entry, including entries that are unloaded.
    if (
        not call.data.get(ATTR_CONFIG_ENTRY_ID)
        and len(hass.config_entries.async_entries(DOMAIN)) > 1
    ):
        raise _error("multiple_entries")
    return _single_coordinator(hass, call)


def _async_register_services(hass: HomeAssistant) -> None:
    async def _can_decide(call: ServiceCall, coordinator: DishwasherDutyRuntime) -> bool:
        """Match HA entity services, including trusted automations without a user."""
        if not call.context.user_id:
            return True
        user = await hass.auth.async_get_user(call.context.user_id)
        entity = er.async_get(hass).async_get_entity_id(
            "binary_sensor", DOMAIN, f"{coordinator.config_entry.entry_id}_claimable"
        )
        return bool(user and entity and user.permissions.check_entity(entity, POLICY_CONTROL))

    async def _decision_target(call: ServiceCall) -> DishwasherDutyRuntime:
        coordinator = _coordinator_for_cycle_call(hass, call)
        if not await _can_decide(call, coordinator):
            raise Unauthorized(context=call.context, permission=POLICY_CONTROL)
        return coordinator

    async def _handle_claim(call: ServiceCall) -> None:
        person = call.data[ATTR_PERSON]
        cycle_id = call.data.get(ATTR_CYCLE_ID)
        if cycle_id is not None or DATA_REMOTE in hass.data:
            coordinator = _coordinator_for_cycle_call(hass, call)
            await coordinator.async_claim(person, cycle_id=cycle_id)
        else:
            await _dispatch_claim(hass, call, [person])

    async def _handle_claim_multiple(call: ServiceCall) -> None:
        _require_local(hass)
        await _dispatch_claim(hass, call, call.data[ATTR_PERSONS])

    async def _handle_claim_past_cycle(call: ServiceCall) -> None:
        coordinator = _coordinator_for_cycle_call(hass, call)
        await coordinator.async_claim_past_cycle(call.data[ATTR_CYCLE_ID], call.data[ATTR_PERSON])

    async def _handle_set_unload(call: ServiceCall) -> None:
        coordinator = await _decision_target(call)
        fields = dict(call.data)
        del fields[ATTR_CONFIG_ENTRY_ID]
        await coordinator.async_set_unload(**fields)

    async def _handle_empty(call: ServiceCall) -> None:
        coordinator = await _decision_target(call)
        await coordinator.async_set_empty(
            call.data[ATTR_CYCLE_ID], empty=call.service == SERVICE_MARK_EMPTY
        )

    async def _handle_cancel(call: ServiceCall) -> None:
        if ATTR_CYCLE_ID in call.data:
            coordinator = await _decision_target(call)
            await coordinator.async_cancel_claim(
                call.data[ATTR_PERSON], cycle_id=call.data[ATTR_CYCLE_ID]
            )
            return
        _require_local(hass)
        person = call.data[ATTR_PERSON]
        coordinators = [c for c in _coordinators_for_call(hass, call) if c.knows_person(person)]
        if not coordinators:
            raise _error("unknown_person", person=person)
        open_ones = [c for c in coordinators if c.claim_open]
        for coordinator in open_ones or coordinators[:1]:
            if not await _can_decide(call, coordinator):
                raise Unauthorized(context=call.context, permission=POLICY_CONTROL)
        if not open_ones:
            # Let the coordinator raise its translated "no open cycle" error.
            await coordinators[0].async_cancel_claim(person)
            return
        for coordinator in open_ones:
            await coordinator.async_cancel_claim(person)

    async def _handle_get_statistics(call: ServiceCall) -> ServiceResponse:
        coordinator = _single_coordinator(hass, call)
        start = call.data.get(ATTR_START)
        end = call.data.get(ATTR_END)
        if start:
            start = dt_util.as_utc(start)
        if end:
            end = dt_util.as_utc(end)
        if isinstance(coordinator, RemoteDishwasherDutyCoordinator):
            stats = await coordinator.async_get_statistics(start, end, call.data.get(ATTR_PERSON))
        else:
            stats = coordinator.get_statistics(start, end, call.data.get(ATTR_PERSON))
        if not await _can_decide(call, coordinator):
            return {**stats, "cycle_actions": []}
        return stats

    async def _handle_reset(call: ServiceCall) -> None:
        _require_local(hass)
        person = call.data.get(ATTR_PERSON)
        for coordinator in _coordinators_for_call(hass, call):
            await coordinator.async_reset_statistics(person)

    hass.services.async_register(DOMAIN, SERVICE_CLAIM, _handle_claim, schema=CLAIM_SCHEMA)
    hass.services.async_register(
        DOMAIN,
        SERVICE_CLAIM_MULTIPLE,
        _handle_claim_multiple,
        schema=CLAIM_MULTIPLE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CLAIM_PAST_CYCLE,
        _handle_claim_past_cycle,
        schema=CLAIM_PAST_CYCLE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_UNLOAD, _handle_set_unload, schema=SET_UNLOAD_SCHEMA
    )
    for action in (SERVICE_MARK_EMPTY, SERVICE_UNDO_EMPTY):
        hass.services.async_register(DOMAIN, action, _handle_empty, schema=EMPTY_SCHEMA)
    hass.services.async_register(DOMAIN, SERVICE_CANCEL_CLAIM, _handle_cancel, schema=CANCEL_SCHEMA)
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_STATISTICS,
        _handle_get_statistics,
        schema=GET_STATS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_RESET_STATISTICS, _handle_reset, schema=RESET_SCHEMA
    )


def _require_local(hass: HomeAssistant) -> None:
    if DATA_REMOTE in hass.data:
        raise ServiceValidationError(UNSUPPORTED)


async def _dispatch_claim(hass: HomeAssistant, call: ServiceCall, persons: list[str]) -> None:
    """Route a claim to the dishwasher(s) that know these persons."""
    coordinators = _coordinators_for_call(hass, call)

    handled = False
    last_error: ServiceValidationError | None = None
    for coordinator in coordinators:
        known = [p for p in persons if coordinator.knows_person(p)]
        if not known:
            continue
        try:
            await coordinator.async_claim_multiple(known)
            handled = True
        except ServiceValidationError as err:
            last_error = err
    if not handled:
        raise last_error or _error("unknown_person", person=", ".join(persons))
