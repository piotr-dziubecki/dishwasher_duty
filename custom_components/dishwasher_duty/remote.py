"""Read and claim cycles on one authoritative Home Assistant instance."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
import re
from typing import TYPE_CHECKING, Any, Literal

from aiohttp import ClientError, ClientTimeout
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
import voluptuous as vol
from yarl import URL

from .const import (
    ATTR_CLAIM_OPEN_SINCE,
    ATTR_CO_CLAIM_WINDOW_UNTIL,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_CURRENT_CLAIMERS,
    ATTR_CURRENT_CYCLE_CLAIMED_BY,
    ATTR_CYCLE_ID,
    ATTR_END,
    ATTR_LAST_CLAIM_AT,
    ATTR_LAST_CLAIM_CREDITS,
    ATTR_LAST_CYCLE_FINISHED,
    ATTR_PERSON,
    ATTR_START,
    CONF_PERSONS,
    CYCLE_ACTIONS,
    DOMAIN,
    SERVICE_CANCEL_CLAIM,
    SERVICE_CLAIM,
    SERVICE_CLAIM_PAST_CYCLE,
    SERVICE_GET_STATISTICS,
    SERVICE_MARK_EMPTY,
    SERVICE_SET_UNLOAD,
    SERVICE_UNDO_EMPTY,
    STATUS_CLAIMED,
    STATUS_EMPTY,
    STATUS_UNCLAIMED,
)
from .coordinator import (
    calculate_person_stats,
    normalize_person,
    unload_matches,
    validate_participants,
)

if TYPE_CHECKING:
    from . import DishwasherDutyConfigEntry

_LOGGER = logging.getLogger(__name__)
REQUEST_TIMEOUT = ClientTimeout(total=5)
POLL_INTERVAL = timedelta(seconds=5)
CONF_REMOTE = "remote"
DATA_REMOTE = f"{DOMAIN}.remote"
UNAVAILABLE = "Remote Dishwasher Duty is unavailable"
UNSUPPORTED = "This action is unavailable in remote Dishwasher Duty mode"
_SERVICE_PATH = f"/api/services/{DOMAIN}/"


def _origin(value: str) -> URL:
    try:
        url = URL(value)
        if (
            url.scheme in ("http", "https")
            and url.host
            and url.user is None
            and url.password is None
            and url.path == "/"
            and not url.query_string
            and not url.fragment
        ):
            return url.origin()
    except (TypeError, ValueError):
        pass
    raise vol.Invalid("expected a Home Assistant HTTP(S) origin")


@dataclass(frozen=True, slots=True)
class RemoteConfig:
    """Instance settings kept outside the Home Assistant config entry."""

    local_entry_id: str
    url: URL = field(repr=False)
    token: str = field(repr=False)
    config_entry_id: str
    claimable_entity: str
    person_aliases: dict[str, str] = field(repr=False)


_ENTRY_ID = vol.Match(re.compile(r"[a-zA-Z0-9_-]+\Z"))
_PERSON_ID = vol.All(cv.entity_id, vol.Match(r"person\."))
REMOTE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("local_entry_id"): _ENTRY_ID,
            vol.Required("url"): vol.All(cv.string, _origin),
            vol.Required("token"): vol.All(cv.string, vol.Match(r"\S+\Z")),
            vol.Required(ATTR_CONFIG_ENTRY_ID): _ENTRY_ID,
            vol.Required("claimable_entity"): vol.All(cv.entity_id, vol.Match(r"binary_sensor\.")),
            vol.Optional("person_aliases", default=dict): {_PERSON_ID: _PERSON_ID},
        }
    ),
    lambda config: RemoteConfig(**config),
)


class RemoteDishwasherDutyCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Maintain a live view without opening the local history store or appliance."""

    config_entry: DishwasherDutyConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: DishwasherDutyConfigEntry,
        config: RemoteConfig,
    ) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=POLL_INTERVAL
        )
        self._remote = config
        self._session = async_get_clientsession(hass)
        self._claim_lock = asyncio.Lock()
        self.persons = list(entry.options.get(CONF_PERSONS, entry.data.get(CONF_PERSONS, [])))
        self._remote_people = {p: config.person_aliases.get(p, p) for p in self.persons}
        self._local_people = {remote: local for local, remote in self._remote_people.items()}
        if config.person_aliases.keys() - self._remote_people.keys() or len(
            self._remote_people
        ) != len(self._local_people):
            raise ConfigEntryError("Remote Dishwasher Duty person aliases are inconsistent")

    @property
    def total_cycles(self) -> int:
        return (self.data or {}).get("total_cycles", 0)

    @property
    def claim_open(self) -> bool:
        return self.last_update_success and bool((self.data or {}).get("claim_open"))

    def person_stats(self, person: str) -> dict[str, Any]:
        return calculate_person_stats((self.data or {}).get("timeline", []), person)

    def _person(self, person: str) -> str:
        resolved = normalize_person(self.hass, self.persons, person)
        if resolved not in self._remote_people:
            raise ServiceValidationError("This person is not configured for remote Dishwasher Duty")
        return self._remote_people[resolved]

    def _local_person(self, person: str) -> str:
        # An unmapped historical person can share a local ID with an alias.
        # Never combine their credits or attribute a pending claim to that alias.
        if person not in self._local_people and person in self._remote_people:
            raise ValueError("Remote person conflicts with a configured local alias")
        return self._local_people.get(person, person)

    async def _request(
        self,
        method: Literal["GET", "POST"],
        path: str,
        *,
        data: dict[str, Any] | None = None,
        with_response: bool = False,
    ) -> Any:
        try:
            async with self._session.request(
                method,
                self._remote.url.with_path(path),
                headers={"Authorization": f"Bearer {self._remote.token}"},
                params={"return_response": ""} if with_response else None,
                json=data,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise UpdateFailed(UNAVAILABLE)
                if method == "GET" or with_response:
                    return await response.json()
                await response.read()
        except (ClientError, TimeoutError, ValueError):
            raise UpdateFailed(UNAVAILABLE) from None

    async def _statistics(self, **filters: str) -> dict[str, Any]:
        try:
            body = await self._request(
                "POST",
                f"{_SERVICE_PATH}{SERVICE_GET_STATISTICS}",
                data={ATTR_CONFIG_ENTRY_ID: self._remote.config_entry_id, **filters},
                with_response=True,
            )
            stats = body["service_response"]
            if type(stats["total_cycles"]) is not int or type(stats["unclaimed_cycles"]) is not int:
                raise ValueError("Invalid cycle counts")
            if not isinstance(stats["timeline"], list) or not isinstance(stats["per_person"], dict):
                raise ValueError("Invalid statistics collections")
            actions = stats.get("cycle_actions", [])
            if not isinstance(actions, list):
                raise ValueError("Invalid cycle actions")
            return {
                "cycle_actions": [name for name in CYCLE_ACTIONS if name in actions],
                "empty_cycles": sum(c["status"] == STATUS_EMPTY for c in stats["timeline"]),
                "start": stats["start"],
                "end": stats["end"],
                "total_cycles": stats["total_cycles"],
                "unclaimed_cycles": stats["unclaimed_cycles"],
                "timeline": [
                    {
                        ATTR_CYCLE_ID: cycle[ATTR_CYCLE_ID],
                        "finished_timestamp": cycle["finished_timestamp"],
                        "claimed_at": cycle["claimed_at"],
                        **({"unloaded_on": cycle["unloaded_on"]} if "unloaded_on" in cycle else {}),
                        "status": cycle["status"],
                        "claimers": [self._local_person(p) for p in cycle["claimers"]],
                        "credits": {self._local_person(p): c for p, c in cycle["credits"].items()},
                    }
                    for cycle in stats["timeline"]
                ],
                "per_person": {self._local_person(p): s for p, s in stats["per_person"].items()},
            }
        except (AttributeError, KeyError, TypeError, ValueError):
            raise UpdateFailed("Remote Dishwasher Duty returned invalid statistics") from None

    async def _async_update_data(self) -> dict[str, Any]:
        return await self._read_consistent(retry=True)

    async def _read_consistent(self, *, retry: bool) -> dict[str, Any]:
        state = await self._request("GET", f"/api/states/{self._remote.claimable_entity}")
        try:
            if state["entity_id"] != self._remote.claimable_entity or state["state"] not in (
                "on",
                "off",
            ):
                raise ValueError("Wrong or unavailable entity")
            attributes = state["attributes"]
            if not isinstance(attributes, dict):
                raise ValueError("Invalid claimable attributes")
            statistics = await self._statistics()
            timeline = statistics["timeline"]
            latest = timeline[-1] if timeline else None
            is_open = state["state"] == "on"
            cycle_id = attributes.get(ATTR_CYCLE_ID) if is_open else None
            claimers = [self._local_person(p) for p in attributes[ATTR_CURRENT_CLAIMERS]]
            # The state can return to its previous value while statistics are in flight.
            # Compare HA revisions, not last_reported (it also moves on unchanged polls).
            after = await self._request("GET", f"/api/states/{self._remote.claimable_entity}")
            changed = any(
                state.get(key) != after.get(key)
                for key in ("entity_id", "state", "last_changed", "last_updated", "attributes")
            )
            if changed or (
                is_open
                and (
                    not isinstance(cycle_id, str)
                    or not cycle_id
                    or latest is None
                    or latest["status"] != STATUS_UNCLAIMED
                    or claimers != latest["claimers"]
                    or cycle_id != latest[ATTR_CYCLE_ID]
                    or attributes.get(ATTR_CLAIM_OPEN_SINCE) != latest["finished_timestamp"]
                )
            ):
                # HA may close the window or accept a new participant between the two reads.
                if retry:
                    return await self._read_consistent(retry=False)
                raise ValueError("Cycle changed during refresh or source lacks exact claims")
            latest_claim = max(
                (c for c in reversed(timeline) if c["status"] == STATUS_CLAIMED),
                key=lambda c: c["claimed_at"] or c["finished_timestamp"],
                default=None,
            )
            return {
                "statistics": statistics,
                "timeline": timeline,
                "total_cycles": statistics["total_cycles"],
                "claim_open": is_open,
                "empty_cycles": statistics["empty_cycles"],
                ATTR_CYCLE_ID: cycle_id,
                ATTR_CURRENT_CLAIMERS: claimers,
                ATTR_CURRENT_CYCLE_CLAIMED_BY: claimers,
                ATTR_CLAIM_OPEN_SINCE: attributes.get(ATTR_CLAIM_OPEN_SINCE),
                ATTR_CO_CLAIM_WINDOW_UNTIL: attributes.get(ATTR_CO_CLAIM_WINDOW_UNTIL),
                ATTR_LAST_CYCLE_FINISHED: latest["finished_timestamp"] if latest else None,
                ATTR_LAST_CLAIM_AT: latest_claim["claimed_at"] if latest_claim else None,
                ATTR_LAST_CLAIM_CREDITS: latest_claim["credits"] if latest_claim else {},
            }
        except (AttributeError, KeyError, TypeError, ValueError):
            raise UpdateFailed("Remote Dishwasher Duty returned inconsistent claim state") from None

    async def _async_require_refresh(self) -> dict[str, Any]:
        await self.async_refresh()
        if not self.last_update_success or self.data is None:
            raise ServiceValidationError(UNAVAILABLE)
        return self.data

    async def async_get_statistics(
        self, start: datetime | None, end: datetime | None, person: str | None
    ) -> dict[str, Any]:
        """Return fresh authoritative statistics with local person IDs."""
        filters = {}
        if start is not None:
            filters[ATTR_START] = start.isoformat()
        if end is not None:
            filters[ATTR_END] = end.isoformat()
        if person:
            filters[ATTR_PERSON] = self._person(person)
        data = await self._async_require_refresh()
        if not filters:
            return data["statistics"]
        try:
            return await self._statistics(**filters)
        except UpdateFailed as err:
            self.async_set_update_error(err)
            raise ServiceValidationError(UNAVAILABLE) from None

    async def async_claim(self, person: str, *, cycle_id: str | None = None) -> None:
        """Claim exactly the current cycle named by the caller."""
        if not cycle_id:
            raise ServiceValidationError("Remote Dishwasher Duty requires an explicit cycle_id")
        await self._async_claim(SERVICE_CLAIM, cycle_id, person)

    async def async_claim_past_cycle(self, cycle_id: str, person: str) -> None:
        """Claim one exact historical cycle on the authority."""
        if not cycle_id:
            raise ServiceValidationError("Remote Dishwasher Duty requires an explicit cycle_id")
        await self._async_claim(SERVICE_CLAIM_PAST_CYCLE, cycle_id, person)

    async def async_set_unload(
        self,
        cycle_id: str,
        persons: list[str],
        expected_claimers: list[str],
        expected_status: str,
        **dates: str | None,
    ) -> None:
        """Send one exact decision. The authority compares the submitted snapshot."""
        validate_participants(self.persons, persons, expected_claimers)
        payload = {
            "persons": [self._person(p) for p in persons],
            "expected_claimers": [self._person(p) for p in expected_claimers],
            "expected_status": expected_status,
            **dates,
        }
        await self._async_cycle_action(SERVICE_SET_UNLOAD, cycle_id, selection=payload)

    async def async_set_empty(self, cycle_id: str, *, empty: bool) -> None:
        """Only forward a decision about one identified, unassigned cycle."""
        await self._async_cycle_action(
            SERVICE_MARK_EMPTY if empty else SERVICE_UNDO_EMPTY, cycle_id
        )

    async def async_cancel_claim(self, person: str, *, cycle_id: str) -> None:
        """Only forward cancellation scoped to the current cycle and mapped person."""
        await self._async_cycle_action(SERVICE_CANCEL_CLAIM, cycle_id, person)

    async def _async_cycle_action(
        self,
        action: str,
        cycle_id: str,
        person: str | None = None,
        *,
        selection: dict[str, Any] | None = None,
    ) -> None:
        async with self._claim_lock:
            data = await self._async_require_refresh()
            if action not in data["statistics"]["cycle_actions"]:
                raise ServiceValidationError(UNSUPPORTED)
            payload: dict[str, Any] = {
                ATTR_CONFIG_ENTRY_ID: self._remote.config_entry_id,
                ATTR_CYCLE_ID: cycle_id,
            }
            if selection is not None:
                payload.update(selection)
            if person is not None:
                if data[ATTR_CYCLE_ID] != cycle_id or not self.claim_open:
                    raise ServiceValidationError("The selected cycle is no longer open")
                payload[ATTR_PERSON] = self._person(person)

            def confirmed(snapshot: dict[str, Any]) -> bool:
                cycle = next(
                    (c for c in snapshot["timeline"] if c[ATTR_CYCLE_ID] == cycle_id), None
                )
                if not cycle:
                    raise ServiceValidationError("The selected cycle is unavailable")
                if selection is not None:
                    persons = [self._local_person(p) for p in selection["persons"]]
                    return unload_matches(cycle, persons, selection.get("unloaded_on"))
                if person is not None:
                    return self._local_person(payload[ATTR_PERSON]) not in cycle["claimers"]
                if cycle["claimers"] or cycle["status"] not in (STATUS_EMPTY, STATUS_UNCLAIMED):
                    raise ServiceValidationError("The selected cycle already has participants")
                return (cycle["status"] == STATUS_EMPTY) == (action == SERVICE_MARK_EMPTY)

            if confirmed(data):
                return
            # A response can be lost after commit. Read back before reporting the outcome.
            with suppress(UpdateFailed):
                await self._request("POST", f"{_SERVICE_PATH}{action}", data=payload)
            if not confirmed(await self._async_require_refresh()):
                raise ServiceValidationError("The remote cycle change could not be confirmed")

    async def _async_claim(
        self, service: Literal["claim", "claim_past_cycle"], cycle_id: str, person: str
    ) -> None:
        remote_person = self._person(person)
        async with self._claim_lock:
            data = await self._async_require_refresh()
            if service == SERVICE_CLAIM and (
                not self.claim_open or data[ATTR_CYCLE_ID] != cycle_id
            ):
                raise ServiceValidationError(
                    "The selected remote dishwasher cycle is no longer open"
                )
            try:
                await self._request(
                    "POST",
                    f"{_SERVICE_PATH}{service}",
                    data={
                        ATTR_CONFIG_ENTRY_ID: self._remote.config_entry_id,
                        ATTR_CYCLE_ID: cycle_id,
                        ATTR_PERSON: remote_person,
                    },
                )
            except UpdateFailed:
                await self.async_refresh()
                raise ServiceValidationError(
                    "The remote dishwasher claim could not be confirmed"
                ) from None
            await self.async_refresh()
