"""Central logic for Dishwasher Duty: state tracking + claim engine.

A single :class:`DishwasherDutyCoordinator` owns all runtime state for one
dishwasher (one config entry): it watches the source sensor for a valid
``running -> finished`` transition, opens a claim window, distributes credit
among the people who claim the cycle, persists the full cycle history and
derives per-person statistics.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from datetime import date, datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_CYCLE_ID,
    ATTR_LAST_CLAIM_AT,
    ATTR_LAST_CLAIM_CREDITS,
    CONF_ALLOW_CO_CLAIM,
    CONF_CO_CLAIM_WINDOW,
    CONF_DEBOUNCE,
    CONF_FINISHED_VALUE,
    CONF_PERSONS,
    CONF_RUNNING_VALUE,
    CONF_SOURCE_SENSOR,
    CYCLE_ACTIONS,
    DEFAULT_ALLOW_CO_CLAIM,
    DEFAULT_CO_CLAIM_WINDOW,
    DEFAULT_DEBOUNCE,
    DEFAULT_FINISHED_VALUE,
    DEFAULT_RUNNING_VALUE,
    DOMAIN,
    IGNORED_STATES,
    ISSUE_SOURCE_SENSOR_MISSING,
    STATUS_CLAIMED,
    STATUS_EMPTY,
    STATUS_UNCLAIMED,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
)

if TYPE_CHECKING:
    from . import DishwasherDutyConfigEntry

_LOGGER = logging.getLogger(__name__)


def person_key(entity_id: str) -> str:
    """Return the object_id slug of a person entity id."""
    return entity_id.split(".", 1)[-1]


def states_match(value: str | None, configured: str) -> bool:
    """Compare a sensor state with a configured value, ignoring case/whitespace."""
    if value is None:
        return False
    return value.strip().casefold() == configured.strip().casefold()


def distribute_credits(claimers: list[str]) -> dict[str, float]:
    """Split a credit of exactly 1.0 over the claimers (2 decimals, sum=1.0).

    Every claimer gets ``floor(100 / n)`` cents; the leftover cents go to the
    earliest claimers (n=3 -> 0.34 / 0.33 / 0.33).
    """
    n = len(claimers)
    if n == 0:
        return {}
    base = 100 // n  # cents each (floored)
    remainder = 100 - base * n  # leftover cents handed to the first claimers
    credits: dict[str, float] = {}
    for index, person in enumerate(claimers):
        cents = base + (1 if index < remainder else 0)
        credits[person] = round(cents / 100, 2)
    return credits


def _validation_error(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders or None,
    )


def normalize_person(hass: HomeAssistant, persons: list[str], person: str) -> str:
    """Resolve a person reference to a configured entity id.

    Accepts the configured entity id (``person.mia``), its object-id slug
    (``mia`` / ``Mia``, case-insensitive) or the person's display name
    (``Mia``). Returns the input unchanged if nothing matches.
    """
    if person in persons:
        return person
    needle = person.strip().casefold()
    for configured in persons:
        if (
            configured.casefold() == needle
            or person_key(configured).casefold() == needle
            or configured.casefold() == f"person.{needle}"
        ):
            return configured
        state = hass.states.get(configured)
        if state is not None and (state.name or "").casefold() == needle:
            return configured
    return person


def _period_starts(now_local: datetime) -> dict[str, date]:
    today = now_local.date()
    return {
        "today": today,
        "week": today - timedelta(days=today.weekday()),
        "month": today.replace(day=1),
        "year": today.replace(month=1, day=1),
    }


def validate_participants(configured: list[str], *selections: list[str]) -> None:
    """Reject a whole selection rather than silently dropping an unknown participant."""
    for ids in selections:
        if len(ids) != len(set(ids)) or not set(ids).issubset(configured):
            raise ServiceValidationError("Select distinct configured people")


def unload_matches(cycle: dict, persons: list[str], unloaded_on: str | None) -> bool:
    """Match a finalized decision on retries, including any explicit calendar date."""
    return (
        cycle["status"] == (STATUS_CLAIMED if persons else STATUS_UNCLAIMED)
        and cycle["claimers"] == persons
        and (not persons or unloaded_on is None or cycle.get("unloaded_on") == unloaded_on)
    )


def calculate_person_stats(cycles: list[dict], person: str) -> dict[str, Any]:
    """Aggregate credit statistics for one person across all cycles."""
    now_local = dt_util.now()
    starts = _period_starts(now_local)
    totals: dict[str, Any] = {
        "credits_total": 0.0,
        "credits_today": 0.0,
        "credits_this_week": 0.0,
        "credits_this_month": 0.0,
        "credits_this_year": 0.0,
        "claims_count_total": 0,
        "last_claim": None,
    }
    for cycle in cycles:
        credit = cycle.get("credits", {}).get(person)
        if not credit:
            continue
        totals["credits_total"] += credit
        totals["claims_count_total"] += 1
        claimed_at = cycle.get("claimed_at") or cycle.get("finished_timestamp")
        ts = dt_util.parse_datetime(claimed_at) if claimed_at else None
        if ts is None:
            continue
        # A backfill can be recorded in a different month from the unload.
        day = dt_util.parse_date(cycle.get("unloaded_on") or "") or dt_util.as_local(ts).date()
        if totals["last_claim"] is None or claimed_at > totals["last_claim"]:
            totals["last_claim"] = claimed_at
        if day >= starts["today"]:
            totals["credits_today"] += credit
        if day >= starts["week"]:
            totals["credits_this_week"] += credit
        if day >= starts["month"]:
            totals["credits_this_month"] += credit
        if day >= starts["year"]:
            totals["credits_this_year"] += credit
    for key in (
        "credits_total",
        "credits_today",
        "credits_this_week",
        "credits_this_month",
        "credits_this_year",
    ):
        totals[key] = round(totals[key], 2)
    return totals


class DishwasherDutyCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Track the dishwasher and manage cycle claims."""

    config_entry: DishwasherDutyConfigEntry

    def __init__(self, hass: HomeAssistant, entry: DishwasherDutyConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN)
        self._config = {**entry.data, **entry.options}
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}{entry.entry_id}"
        )
        self._lock = asyncio.Lock()
        self._unsubs: list = []
        self._unsub_timer = None
        self._restored = False

        # --- persisted state ---
        self.total_cycles: int = 0
        self.cycles: list[dict] = []
        self._last_state: str | None = None
        self._claim_open: bool = False
        self._started_since_finish = False
        self._current_cycle_id: str | None = None
        self._co_claim_until: datetime | None = None

    # ------------------------------------------------------------------
    # Config accessors
    # ------------------------------------------------------------------
    @property
    def entry(self) -> DishwasherDutyConfigEntry:
        """Return the config entry (kept for backwards compatibility)."""
        return self.config_entry

    @property
    def source_sensor(self) -> str:
        return self._config[CONF_SOURCE_SENSOR]

    @property
    def finished_value(self) -> str:
        return self._config.get(CONF_FINISHED_VALUE, DEFAULT_FINISHED_VALUE)

    @property
    def running_value(self) -> str:
        return self._config.get(CONF_RUNNING_VALUE, DEFAULT_RUNNING_VALUE)

    @property
    def persons(self) -> list[str]:
        return list(self._config.get(CONF_PERSONS, []))

    @property
    def allow_co_claim(self) -> bool:
        return bool(self._config.get(CONF_ALLOW_CO_CLAIM, DEFAULT_ALLOW_CO_CLAIM))

    @property
    def co_claim_window(self) -> int:
        return int(self._config.get(CONF_CO_CLAIM_WINDOW, DEFAULT_CO_CLAIM_WINDOW))

    @property
    def debounce_seconds(self) -> int:
        return int(self._config.get(CONF_DEBOUNCE, DEFAULT_DEBOUNCE))

    @property
    def claim_open(self) -> bool:
        return self._claim_open

    @property
    def last_state(self) -> str | None:
        return self._last_state

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def _async_setup(self) -> None:
        """Restore state and start listeners (runs on the first refresh)."""
        await self._async_restore()

        self._unsubs.append(
            async_track_state_change_event(
                self.hass, [self.source_sensor], self._handle_state_event
            )
        )
        # Recompute the daily/period attributes at local midnight.
        self._unsubs.append(
            async_track_time_change(self.hass, self._handle_midnight, hour=0, minute=0, second=5)
        )

        # Re-arm or resolve a co-claim window that was open across a restart.
        if self._claim_open and self._co_claim_until is not None:
            if self._co_claim_until <= dt_util.utcnow():
                async with self._lock:
                    self._finalize_current_locked()
            else:
                self._schedule_co_claim_timer(self._co_claim_until)

        # A programme may have started while HA was offline. Its running
        # state supersedes the old claim window even before the next event.
        state = self.hass.states.get(self.source_sensor)
        if state is not None and states_match(state.state, self.running_value):
            self._process_state_locked(state.state)
        elif self._last_state is None and state is not None and not _ignored(state.state):
            self._last_state = state.state

        self._async_check_source_sensor(state is not None)

    async def _async_update_data(self) -> dict[str, Any]:
        """Return the current snapshot (the coordinator is push-based)."""
        return self._snapshot()

    async def async_shutdown(self) -> None:
        """Stop listeners and persist state (idempotent)."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._cancel_timer()
        # Only persist once the stored data was loaded - never overwrite it
        # with an empty state after a failed setup.
        if self._restored:
            async with self._lock:
                await self._store.async_save(self._build_storage_data())
        await super().async_shutdown()

    def _async_create_task(self, target: Coroutine[Any, Any, Any], name: str) -> None:
        """Run a coroutine tied to the config entry (cancelled on unload)."""
        self.config_entry.async_create_task(self.hass, target, f"{DOMAIN} {name}")

    # ------------------------------------------------------------------
    # Source sensor / repairs
    # ------------------------------------------------------------------
    @property
    def _issue_id(self) -> str:
        return f"{ISSUE_SOURCE_SENSOR_MISSING}_{self.config_entry.entry_id}"

    @callback
    def _async_check_source_sensor(self, has_state: bool) -> None:
        """Raise a repair issue if the source sensor no longer exists.

        A sensor that is registered but not (yet) loaded is fine - e.g. while
        Home Connect is still starting up.
        """
        registered = er.async_get(self.hass).async_get(self.source_sensor) is not None
        if has_state or registered:
            ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_SOURCE_SENSOR_MISSING,
            translation_placeholders={
                "entity_id": self.source_sensor,
                "title": self.config_entry.title,
            },
        )

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _build_storage_data(self) -> dict:
        return {
            "total_cycles": self.total_cycles,
            "cycles": self.cycles,
            "last_state": self._last_state,
            "started_since_finish": self._started_since_finish,
            "claim_open": self._claim_open,
            "current_cycle_id": self._current_cycle_id,
            "co_claim_until": (self._co_claim_until.isoformat() if self._co_claim_until else None),
        }

    def _save(self) -> None:
        self._store.async_delay_save(self._build_storage_data, 1)

    async def _async_restore(self) -> None:
        stored = await self._store.async_load()
        self._restored = True
        if not stored:
            return
        self.total_cycles = int(stored.get("total_cycles", 0))
        self.cycles = list(stored.get("cycles", []))
        last_state = stored.get("last_state")
        # Older versions stored "unavailable"/"unknown" too; drop those.
        self._last_state = None if _ignored(last_state) else last_state
        self._started_since_finish = stored.get(
            "started_since_finish", states_match(self._last_state, self.running_value)
        )
        self._claim_open = bool(stored.get("claim_open", False))
        self._current_cycle_id = stored.get("current_cycle_id")
        until = stored.get("co_claim_until")
        self._co_claim_until = dt_util.parse_datetime(until) if until else None
        _LOGGER.debug(
            "%s: restored %d cycles, claim_open=%s",
            self.config_entry.title,
            self.total_cycles,
            self._claim_open,
        )

    # ------------------------------------------------------------------
    # State tracking
    # ------------------------------------------------------------------
    @callback
    def _handle_state_event(self, event: Event[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        self._async_check_source_sensor(new_state is not None)
        new_value = new_state.state if new_state else None
        self._async_create_task(self._async_process_state(new_value), "process state")

    async def _async_process_state(self, new_value: str | None) -> None:
        async with self._lock:
            self._process_state_locked(new_value)
        self.async_set_updated_data(self._snapshot())

    def _process_state_locked(self, new_value: str | None) -> None:
        # unavailable/unknown say nothing about the programme: ignore them and
        # keep the last real state, so run -> unavailable -> finished counts.
        if _ignored(new_value):
            return
        assert new_value is not None
        prev = self._last_state

        # A new run starting closes any still-open claim window.
        if states_match(new_value, self.running_value):
            self._started_since_finish = True
            if self._claim_open:
                self._close_open_window()

        # Only a genuine running -> finished transition opens a new cycle.
        if states_match(new_value, self.finished_value) and states_match(prev, self.running_value):
            self._register_finished_cycle()

        self._last_state = new_value
        self._save()

    def _register_finished_cycle(self) -> None:
        now = dt_util.utcnow()
        # Optional debounce against rapid re-triggers.
        if self.debounce_seconds and self.cycles:
            last_ts = dt_util.parse_datetime(self.cycles[-1]["finished_timestamp"])
            if last_ts and (now - last_ts).total_seconds() < self.debounce_seconds:
                _LOGGER.debug("%s: debounced finished transition", self.config_entry.title)
                return

        cycle_id = f"{int(now.timestamp())}-{self.total_cycles + 1}"
        cycle = {
            "cycle_id": cycle_id,
            "finished_timestamp": now.isoformat(),
            "claimers": [],
            "credits": {},
            "claimed_at": None,
            "status": STATUS_UNCLAIMED,
        }
        self._started_since_finish = False
        self.cycles.append(cycle)
        self.total_cycles += 1
        self._claim_open = True
        self._current_cycle_id = cycle_id
        self._co_claim_until = None
        self._cancel_timer()
        _LOGGER.info(
            "%s: cycle %s finished (#%d) -> claim window open",
            self.config_entry.title,
            cycle_id,
            self.total_cycles,
        )

    # ------------------------------------------------------------------
    # Claim engine
    # ------------------------------------------------------------------
    def _current_cycle(self) -> dict | None:
        if self._current_cycle_id is None:
            return None
        return self._find_cycle(self._current_cycle_id)

    def _find_cycle(self, cycle_id: str) -> dict | None:
        for cycle in reversed(self.cycles):
            if cycle["cycle_id"] == cycle_id:
                return cycle
        return None

    def knows_person(self, person: str) -> bool:
        """Return True if ``person`` resolves to a configured person."""
        return self._normalize_person(person) in self.persons

    async def async_claim(self, person: str, *, cycle_id: str | None = None) -> None:
        """Claim the open cycle for a single person."""
        await self.async_claim_multiple([person], cycle_id=cycle_id)

    async def async_claim_multiple(
        self, persons: list[str], *, cycle_id: str | None = None
    ) -> None:
        """Claim the open cycle for one or more people."""
        normalized = [self._normalize_person(p) for p in persons]
        async with self._lock:
            cycle = self._current_cycle()
            if not self._claim_open or cycle is None:
                raise _validation_error("no_open_cycle", title=self.config_entry.title)
            if cycle_id is not None and cycle[ATTR_CYCLE_ID] != cycle_id:
                raise _validation_error(
                    "cycle_not_open", cycle_id=cycle_id, title=self.config_entry.title
                )

            for person in normalized:
                if person not in self.persons:
                    raise _validation_error(
                        "person_not_authorised", person=person, title=self.config_entry.title
                    )

            changed = False
            for person in normalized:
                if person in cycle["claimers"]:
                    continue  # idempotent: one contribution per person/cycle
                cycle["claimers"].append(person)
                changed = True

            if not changed:
                return

            if not self.allow_co_claim:
                self._finalize_locked(cycle)
            elif self._co_claim_until is None:
                # First claim starts the co-claim window.
                self._co_claim_until = dt_util.utcnow() + timedelta(seconds=self.co_claim_window)
                self._schedule_co_claim_timer(self._co_claim_until)
            self._save()
        self.async_set_updated_data(self._snapshot())

    async def async_claim_past_cycle(self, cycle_id: str, person: str) -> None:
        """Assign a previously closed, unclaimed cycle to a configured person."""
        person = self._normalize_person(person)
        title = self.config_entry.title
        async with self._lock:
            if person not in self.persons:
                raise _validation_error("person_not_authorised", person=person, title=title)
            cycle = self._find_cycle(cycle_id)
            if cycle is None:
                raise _validation_error("cycle_not_found", cycle_id=cycle_id, title=title)
            if self._claim_open and cycle_id == self._current_cycle_id:
                raise _validation_error("cycle_still_open", cycle_id=cycle_id, title=title)
            if cycle["status"] == STATUS_EMPTY:
                raise _validation_error("cycle_empty", cycle_id=cycle_id, title=title)
            if cycle["status"] == STATUS_CLAIMED:
                if cycle["claimers"] == [person]:
                    return
                raise _validation_error("cycle_already_claimed", cycle_id=cycle_id, title=title)

            cycle["claimers"] = [person]
            self._record_claim_locked(cycle)
            self._save()
        self.async_set_updated_data(self._snapshot())

    async def async_set_unload(
        self,
        cycle_id: str,
        persons: list[str],
        expected_claimers: list[str],
        expected_status: str,
        unloaded_on: str | None = None,
        expected_unloaded_on: str | None = "",
    ) -> None:
        """Commit one complete selection or undo it without moving a newer window."""
        validate_participants(self.persons, persons, expected_claimers)
        title = self.config_entry.title
        async with self._lock:
            cycle = self._find_cycle(cycle_id)
            if cycle is None:
                raise _validation_error("cycle_not_found", cycle_id=cycle_id, title=title)
            if cycle["status"] == STATUS_EMPTY:
                raise _validation_error("cycle_empty", cycle_id=cycle_id, title=title)
            if unload_matches(cycle, persons, unloaded_on):
                return
            if (
                cycle["status"] != expected_status
                or cycle["claimers"] != expected_claimers
                # Omitted skips the date check. Explicit null means a legacy or blank entry.
                or (expected_unloaded_on != "" and cycle.get("unloaded_on") != expected_unloaded_on)
            ):
                raise ServiceValidationError("The unload changed. Refresh this cycle first.")

            current = self._current_cycle_id == cycle_id
            if persons:
                finished = dt_util.as_local(
                    dt_util.parse_datetime(cycle["finished_timestamp"])
                ).date()
                today = dt_util.now().date()
                if unloaded_on is not None:
                    day = dt_util.parse_date(unloaded_on)
                    if day is None or not finished <= day <= today:
                        raise ServiceValidationError("Choose a day from cycle completion to today")
                elif cycle["claimed_at"]:
                    day = (
                        dt_util.parse_date(cycle.get("unloaded_on") or "")
                        or dt_util.as_local(dt_util.parse_datetime(cycle["claimed_at"])).date()
                    )
                else:
                    day = today if current else finished
                cycle["claimers"] = list(persons)
                self._record_claim_locked(cycle)
                cycle["unloaded_on"] = day.isoformat()
                if current:
                    self._close_window_state()
            else:
                cycle.update(status=STATUS_UNCLAIMED, claimers=[], credits={}, claimed_at=None)
                cycle.pop("unloaded_on", None)
                if cycle is self.cycles[-1] and not self._started_since_finish:
                    self._close_window_state()
                    self._claim_open = True
                    self._current_cycle_id = cycle_id
            self._save()
        self.async_set_updated_data(self._snapshot())

    async def async_set_empty(self, cycle_id: str, *, empty: bool) -> None:
        """Resolve an unassigned run without distributing a credit, or undo that decision."""
        title = self.config_entry.title
        async with self._lock:
            cycle = self._find_cycle(cycle_id)
            if cycle is None:
                raise _validation_error("cycle_not_found", cycle_id=cycle_id, title=title)
            if cycle["claimers"] or cycle["status"] not in (STATUS_EMPTY, STATUS_UNCLAIMED):
                raise _validation_error("cycle_already_claimed", cycle_id=cycle_id, title=title)
            target = STATUS_EMPTY if empty else STATUS_UNCLAIMED
            if cycle["status"] == target:
                return
            # Undo returns to history. Reopening a window could displace a newer run.
            if empty and self._current_cycle_id == cycle_id:
                self._close_window_state()
            cycle["status"] = target
            self._save()
        self.async_set_updated_data(self._snapshot())

    async def async_cancel_claim(self, person: str, *, cycle_id: str | None = None) -> None:
        """Withdraw a person's claim while the window is still open."""
        person = self._normalize_person(person)
        async with self._lock:
            if person not in self.persons:
                raise _validation_error(
                    "person_not_authorised", person=person, title=self.config_entry.title
                )
            cycle = self._current_cycle()
            if not self._claim_open or cycle is None:
                raise _validation_error("no_open_cycle", title=self.config_entry.title)
            if cycle_id is not None and cycle[ATTR_CYCLE_ID] != cycle_id:
                raise _validation_error(
                    "cycle_not_open", cycle_id=cycle_id, title=self.config_entry.title
                )
            if person in cycle["claimers"]:
                cycle["claimers"].remove(person)
                if not cycle["claimers"]:
                    # No one left: stop the window so a fresh claim restarts it.
                    self._co_claim_until = None
                    self._cancel_timer()
                self._save()
        self.async_set_updated_data(self._snapshot())

    @callback
    def _on_co_claim_timeout(self, _now: datetime) -> None:
        self._unsub_timer = None
        self._async_create_task(self._async_finalize_current(), "co-claim timeout")

    async def _async_finalize_current(self) -> None:
        async with self._lock:
            self._finalize_current_locked()
        self.async_set_updated_data(self._snapshot())

    def _finalize_current_locked(self) -> None:
        cycle = self._current_cycle()
        if cycle is not None and self._claim_open:
            self._finalize_locked(cycle)
            self._save()

    def _finalize_locked(self, cycle: dict) -> None:
        """Finalise the open cycle, distributing credit to its claimers."""
        if cycle["claimers"]:
            self._record_claim_locked(cycle)
        self._close_window_state()

    def _record_claim_locked(self, cycle: dict) -> None:
        cycle["credits"] = distribute_credits(cycle["claimers"])
        cycle["status"] = STATUS_CLAIMED
        cycle["claimed_at"] = dt_util.utcnow().isoformat()
        _LOGGER.info(
            "%s: cycle %s claimed by %s -> %s",
            self.config_entry.title,
            cycle["cycle_id"],
            cycle["claimers"],
            cycle["credits"],
        )

    def _close_window_state(self) -> None:
        self._claim_open = False
        self._current_cycle_id = None
        self._co_claim_until = None
        self._cancel_timer()

    def _close_open_window(self) -> None:
        """A new run started; finalise existing claimers or leave unclaimed."""
        cycle = self._current_cycle()
        if cycle is not None and cycle["claimers"]:
            self._finalize_locked(cycle)
        else:
            if cycle is not None:
                _LOGGER.info(
                    "%s: cycle %s left unclaimed (new run)",
                    self.config_entry.title,
                    cycle["cycle_id"],
                )
            self._close_window_state()

    # ------------------------------------------------------------------
    # Timer helpers
    # ------------------------------------------------------------------
    def _schedule_co_claim_timer(self, when: datetime) -> None:
        self._cancel_timer()
        self._unsub_timer = async_track_point_in_time(self.hass, self._on_co_claim_timeout, when)

    def _cancel_timer(self) -> None:
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None

    # ------------------------------------------------------------------
    # Statistics
    # ------------------------------------------------------------------
    def _normalize_person(self, person: str) -> str:
        return normalize_person(self.hass, self.persons, person)

    def person_stats(self, person: str) -> dict[str, Any]:
        return calculate_person_stats(self.cycles, person)

    def get_statistics(
        self, start: datetime | None, end: datetime | None, person: str | None
    ) -> dict[str, Any]:
        """Structured statistics for a time range (service response)."""
        person = self._normalize_person(person) if person else None
        per_person: dict[str, dict[str, Any]] = {}
        timeline: list[dict] = []
        total = 0
        unclaimed = 0
        empty = 0
        for cycle in self.cycles:
            ts_raw = cycle.get("finished_timestamp")
            ts = dt_util.parse_datetime(ts_raw) if ts_raw else None
            if ts is None:
                continue
            if start and ts < start:
                continue
            if end and ts > end:
                continue
            total += 1
            if cycle.get("status") == STATUS_EMPTY:
                empty += 1
            elif cycle.get("status") != STATUS_CLAIMED:
                unclaimed += 1
            timeline.append(
                {
                    "cycle_id": cycle["cycle_id"],
                    "finished_timestamp": ts_raw,
                    "claimed_at": cycle.get("claimed_at"),
                    **({"unloaded_on": cycle["unloaded_on"]} if "unloaded_on" in cycle else {}),
                    "claimers": list(cycle.get("claimers", [])),
                    "credits": dict(cycle.get("credits", {})),
                    "status": cycle.get("status"),
                }
            )
            for claimer, credit in cycle.get("credits", {}).items():
                if person and claimer != person:
                    continue
                stats = per_person.setdefault(claimer, {"participations": 0, "credits": 0.0})
                stats["participations"] += 1
                stats["credits"] = round(stats["credits"] + credit, 2)

        return {
            "start": start.isoformat() if start else None,
            "end": end.isoformat() if end else None,
            "total_cycles": total,
            "unclaimed_cycles": unclaimed,
            "empty_cycles": empty,
            "cycle_actions": list(CYCLE_ACTIONS),
            "per_person": per_person,
            "timeline": timeline,
        }

    async def async_reset_statistics(self, person: str | None) -> None:
        """Reset stored history. With a person, only their claims/credits."""
        async with self._lock:
            if person is None:
                self.cycles = []
                self.total_cycles = 0
                self._close_window_state()
            else:
                person = self._normalize_person(person)
                current = self._current_cycle()
                for cycle in self.cycles:
                    cycle.get("credits", {}).pop(person, None)
                    if person not in cycle.get("claimers", []):
                        continue
                    cycle["claimers"].remove(person)
                    if cycle["claimers"]:
                        continue
                    if cycle is current:
                        # Open window with nobody left: restart it on the next claim.
                        self._co_claim_until = None
                        self._cancel_timer()
                    elif cycle.get("status") == STATUS_CLAIMED:
                        # Nobody left who claimed it -> it is an unclaimed cycle now.
                        cycle["status"] = STATUS_UNCLAIMED
                        cycle["claimed_at"] = None
                        cycle.pop("unloaded_on", None)
                        cycle["credits"] = {}
            self._save()
        _LOGGER.warning("%s: statistics reset (person=%s)", self.config_entry.title, person)
        self.async_set_updated_data(self._snapshot())

    # ------------------------------------------------------------------
    # Snapshot / midnight
    # ------------------------------------------------------------------
    @callback
    def _handle_midnight(self, _now: datetime) -> None:
        self.async_set_updated_data(self._snapshot())

    def _snapshot(self) -> dict[str, Any]:
        cycle = self._current_cycle()
        claimers = list(cycle["claimers"]) if cycle else []
        latest_claim = self._latest_claim()
        return {
            "total_cycles": self.total_cycles,
            "claim_open": self._claim_open,
            "empty_cycles": sum(c.get("status") == STATUS_EMPTY for c in self.cycles),
            ATTR_CYCLE_ID: cycle[ATTR_CYCLE_ID] if self._claim_open and cycle else None,
            "current_claimers": claimers,
            # Kept for backwards compatibility - same value as current_claimers.
            "current_cycle_claimed_by": list(claimers),
            "claim_open_since": cycle["finished_timestamp"] if cycle else None,
            "co_claim_window_until": (
                self._co_claim_until.isoformat() if self._co_claim_until else None
            ),
            "last_cycle_finished": (self.cycles[-1]["finished_timestamp"] if self.cycles else None),
            ATTR_LAST_CLAIM_AT: (
                latest_claim.get("claimed_at") or latest_claim.get("finished_timestamp")
                if latest_claim is not None
                else None
            ),
            ATTR_LAST_CLAIM_CREDITS: dict(latest_claim.get("credits", {})) if latest_claim else {},
        }

    def _latest_claim(self) -> dict | None:
        return max(
            (cycle for cycle in reversed(self.cycles) if cycle.get("status") == STATUS_CLAIMED),
            key=lambda cycle: cycle.get("claimed_at") or cycle.get("finished_timestamp") or "",
            default=None,
        )


def _ignored(value: str | None) -> bool:
    return value is None or value.strip().casefold() in IGNORED_STATES
