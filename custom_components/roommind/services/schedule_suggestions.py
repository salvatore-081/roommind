"""Schedule suggestions of all rooms: history and schedules in, what the schedule editor shows out.

A schedule used by one room gets that room's suggestions. A schedule shared by several rooms
gets what all of them agree on (``common``); a room whose own habits ask for something else is
listed on its own (``per_room``), to be given a copy of the schedule.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from functools import partial
from statistics import median
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..const import DEFAULT_COMFORT_HEAT
from ..control.mpc_controller import is_mpc_active
from ..control.thermal_model import RCModel, RoomModelManager
from ..utils.schedule_utils import read_schedule_blocks, sanitize_block_temp
from ..utils.temp_utils import ha_temp_to_celsius
from .schedule_advisor import (
    COAST_DROP_K,
    LOOKBACK_DAYS,
    MAX_COAST_MINUTES,
    MIN_DAYS,
    CoastMinutes,
    suggest_from_days,
    usage_days,
)

if TYPE_CHECKING:
    from ..coordinator import RoomMindCoordinator
    from ..store import RoomMindStore

# Settings key: dismissed suggestions by schedule entity id; the oldest go first
DISMISSED_KEY = "dismissed_schedule_suggestions"
MAX_DISMISSED = 100
# Settings key: for a schedule made as a room's copy of another, the schedules it comes from.
# The room's history under those counts for the copy.
ALIASES_KEY = "schedule_history_aliases"

_IDENTITY = ("kind", "weekdays", "from", "to")

# Outdoor temperature for the inertia: the median at that time of day over these last days
OUTDOOR_DAYS = 14
OUTDOOR_WINDOW_MIN = 30
COAST_STEP_MIN = 5


def _to_local(ts: float) -> datetime:
    local: datetime = dt_util.as_local(dt_util.utc_from_timestamp(ts))
    return local


def _same(a: list[dict], b: list[dict]) -> bool:
    """Two suggestion lists ask for the same changes."""
    return [[s[k] for k in _IDENTITY] for s in a] == [[s[k] for k in _IDENTITY] for s in b]


def minutes_to_cool(model: RCModel, start: float, outdoor: float) -> int:
    """Minutes a room takes, without heating, to fall COAST_DROP_K below ``start``.

    At most MAX_COAST_MINUTES. Without the occupancy gain: learned as a steady source, it would
    keep a bathroom warm after a shower, when the air in fact cools fastest.
    """
    temp = start
    for minutes in range(COAST_STEP_MIN, MAX_COAST_MINUTES + 1, COAST_STEP_MIN):
        temp = model.predict(temp, outdoor, 0.0, COAST_STEP_MIN)
        if temp < start - COAST_DROP_K:
            return minutes - COAST_STEP_MIN
    return MAX_COAST_MINUTES


def typical_outdoor(rows: list[dict], minute: int, today: date) -> float | None:
    """Median outdoor temperature of the history around ``minute`` of the day, last OUTDOOR_DAYS days."""
    first = today - timedelta(days=OUTDOOR_DAYS)
    values = []
    for row in rows:
        try:
            ts = float(row["timestamp"])
            outdoor = float(row.get("outdoor_temp", ""))
        except (KeyError, TypeError, ValueError):
            continue
        local = _to_local(ts)
        if not first <= local.date() < today:
            continue
        distance = abs(local.hour * 60 + local.minute - minute)
        if min(distance, 1440 - distance) <= OUTDOOR_WINDOW_MIN:
            values.append(outdoor)
    return median(values) if values else None


def _block_temp(blocks: dict, weekday: str, minute: int, convert: Callable[[float], float]) -> float | None:
    """Temperature of the last block of ``weekday`` that starts before ``minute``."""
    found = None
    for block in blocks.get(weekday, []):
        raw = str(block.get("from", "00:00:00")).split(":")
        if int(raw[0]) * 60 + int(raw[1]) < minute:
            found = block
    if found is None:
        return None
    data = found.get("data") or {}
    raw_temp = data.get("heat_temperature", data.get("temperature"))
    return None if raw_temp is None else sanitize_block_temp(raw_temp, convert)


def _coast(
    hass: HomeAssistant,
    coordinator: RoomMindCoordinator | None,
    settings: dict,
    rooms: dict[str, dict],
    area_ids: list[str],
    blocks: dict,
    rows_cache: dict[str, list[dict]],
    today: date,
) -> CoastMinutes | None:
    """How long the rooms of a schedule stay warm after a block ends, from their learned models.

    Only when every room has occupancy history and a model ready for predictive control;
    the room that cools fastest decides. None otherwise.
    """
    manager = getattr(coordinator, "_model_manager", None)
    if not isinstance(manager, RoomModelManager) or not area_ids:
        return None
    outdoor_now = getattr(coordinator, "outdoor_temp_effective", None)
    if not isinstance(outdoor_now, int | float):
        return None
    for area_id in area_ids:
        comfort = float(rooms[area_id].get("comfort_heat", DEFAULT_COMFORT_HEAT))
        if area_id not in rows_cache or not is_mpc_active(
            manager, area_id, True, False, comfort, float(outdoor_now), settings=settings
        ):
            return None
    convert = partial(ha_temp_to_celsius, hass)

    def coast(weekday: str, minute: int) -> int:
        lasting = []
        for area_id in area_ids:
            start = _block_temp(blocks, weekday, minute, convert)
            if start is None:
                start = float(rooms[area_id].get("comfort_heat", DEFAULT_COMFORT_HEAT))
            outdoor = typical_outdoor(rows_cache[area_id], minute, today)
            if outdoor is None:
                return 0
            lasting.append(minutes_to_cool(manager.get_model(area_id), start, outdoor))
        return min(lasting)

    return coast


def is_dismissed(dismissed: list[dict], area_id: str, suggestion: dict) -> bool:
    """True when a dismissed suggestion of the same kind and room covers part of this one.

    A suggestion that only moved a little stays hidden; a different one (another kind,
    other weekdays, another time of the day) shows up. ``area_id`` "" is the shared part.
    """
    return any(
        d.get("area_id", "") == area_id
        and d.get("kind") == suggestion["kind"]
        and set(d.get("weekdays", [])) & set(suggestion["weekdays"])
        and d.get("from", "") < suggestion["to"]
        and suggestion["from"] < d.get("to", "")
        for d in dismissed
    )


def _schedule_rooms(rooms: dict[str, dict]) -> dict[str, list[str]]:
    """Rooms by the schedule they use for their temperature."""
    users: dict[str, list[str]] = {}
    for area_id, room in rooms.items():
        for entry in room.get("schedules", []):
            if entry.get("entity_id"):
                users.setdefault(entry["entity_id"], []).append(area_id)
    return users


async def _room_days(
    hass: HomeAssistant,
    room: dict,
    coordinator: RoomMindCoordinator | None,
    entity_id: str,
    aliases: list[str],
    today: date,
    rows_cache: dict[str, list[dict]],
) -> dict | None:
    """The days of a room's history that count for a schedule; None without occupancy sensors."""
    history_store = getattr(coordinator, "_history_store", None)
    if not room.get("occupancy_sensors") or history_store is None:
        return None
    area_id = room["area_id"]
    if area_id not in rows_cache:
        start = time.time() - (LOOKBACK_DAYS + 1) * 86400
        rows = await hass.async_add_executor_job(history_store.read_history, area_id, None, start, None)
        rows += await hass.async_add_executor_job(history_store.read_detail, area_id, None, start, None)
        rows_cache[area_id] = rows
    several = len([s for s in room.get("schedules", []) if s.get("entity_id")]) > 1
    days: dict = await hass.async_add_executor_job(
        usage_days, rows_cache[area_id], _to_local, today, entity_id, several, aliases
    )
    return days


async def schedule_suggestions(
    hass: HomeAssistant,
    entity_id: str,
    area_ids: list[str],
    rooms: dict[str, dict],
    settings: dict,
    coordinator: RoomMindCoordinator | None,
    rows_cache: dict[str, list[dict]] | None = None,
    *,
    with_dismissed: bool = False,
) -> dict | None:
    """What the rooms of one schedule suggest; None when the schedule cannot be read.

    ``common``: what every room with occupancy data agrees on. ``per_room``: rooms that would
    change the schedule differently, each with its own suggestions.
    """
    blocks = await read_schedule_blocks(hass, entity_id)
    if blocks is None:
        return None
    today = _to_local(time.time()).date()
    aliases = settings.get(ALIASES_KEY, {}).get(entity_id, [])
    cache = rows_cache if rows_cache is not None else {}
    days_by_room: dict[str, dict] = {}
    for area_id in area_ids:
        days = await _room_days(hass, rooms[area_id], coordinator, entity_id, aliases, today, cache)
        if days is not None:
            days_by_room[area_id] = days

    def suggest(days: list[dict], coast: CoastMinutes | None) -> list[dict]:
        return [s.as_dict() for s in suggest_from_days(days, blocks, coast)]

    common_coast = _coast(hass, coordinator, settings, rooms, area_ids, blocks, cache, today)
    common = suggest(list(days_by_room.values()), common_coast) if days_by_room else []
    per_room: list[dict] = []
    if len(days_by_room) > 1:
        for area_id, days in days_by_room.items():
            own = suggest([days], _coast(hass, coordinator, settings, rooms, [area_id], blocks, cache, today))
            if own and not _same(own, common):
                per_room.append({"area_id": area_id, "suggestions": own})

    if not with_dismissed:
        dismissed = settings.get(DISMISSED_KEY, {}).get(entity_id, [])
        common = [s for s in common if not is_dismissed(dismissed, "", s)]
        for entry in per_room:
            entry["suggestions"] = [s for s in entry["suggestions"] if not is_dismissed(dismissed, entry["area_id"], s)]
        per_room = [entry for entry in per_room if entry["suggestions"]]

    return {
        "rooms": area_ids,
        "without_sensors": [a for a in area_ids if a not in days_by_room],
        "common": common,
        "per_room": per_room,
    }


async def build_schedule_suggestions(
    hass: HomeAssistant,
    rooms: dict[str, dict],
    settings: dict,
    coordinator: RoomMindCoordinator | None,
) -> dict:
    """Open suggestions by schedule; schedules with nothing to suggest are left out."""
    schedules: dict[str, dict] = {}
    rows_cache: dict[str, list[dict]] = {}
    for entity_id, area_ids in _schedule_rooms(rooms).items():
        if not any(rooms[a].get("occupancy_sensors") for a in area_ids):
            continue
        found = await schedule_suggestions(hass, entity_id, area_ids, rooms, settings, coordinator, rows_cache)
        if found and (found["common"] or found["per_room"]):
            schedules[entity_id] = found
    return {"lookback_days": LOOKBACK_DAYS, "min_days": MIN_DAYS, "schedules": schedules}


async def dismiss_schedule_suggestions(
    hass: HomeAssistant,
    store: RoomMindStore,
    coordinator: RoomMindCoordinator | None,
    schedule_entity_id: str,
    only: dict | None = None,
) -> int:
    """Hide what is suggested for a schedule right now, shared and per room.

    ``only``: one suggestion to hide (its kind, weekdays, from, to, and ``area_id`` for a
    room's own; none for the shared part), the others stay. Returns how many suggestions
    were hidden. They stay hidden; new ones show up.
    """
    rooms = store.get_rooms()
    settings = store.get_settings()
    area_ids = _schedule_rooms(rooms).get(schedule_entity_id, [])
    found = await schedule_suggestions(hass, schedule_entity_id, area_ids, rooms, settings, coordinator)
    if not found:
        return 0
    now = time.time()
    current = [("", s) for s in found["common"]]
    current += [(entry["area_id"], s) for entry in found["per_room"] for s in entry["suggestions"]]
    if only is not None:
        wanted = (only.get("area_id", ""), *(only.get(k) for k in _IDENTITY))
        current = [(a, s) for a, s in current if (a, *(s[k] for k in _IDENTITY)) == wanted]
    if not current:
        return 0
    entries = [{"area_id": area_id, **{k: s[k] for k in _IDENTITY}, "at": now} for area_id, s in current]
    dismissed = dict(settings.get(DISMISSED_KEY, {}))
    dismissed[schedule_entity_id] = [*dismissed.get(schedule_entity_id, []), *entries][-MAX_DISMISSED:]
    await store.async_save_settings({DISMISSED_KEY: dismissed})
    return len(entries)


async def give_room_own_schedule(
    store: RoomMindStore, area_id: str, schedule_entity_id: str, copy_entity_id: str
) -> dict:
    """Put a room on its copy of a shared schedule, in the same place of its schedule list.

    The room's history under the shared schedule keeps counting for the copy. Raises KeyError
    for an unknown room and ValueError when the room does not use the schedule.
    """
    room = store.get_room(area_id)
    if room is None:
        raise KeyError(area_id)
    schedules = [dict(entry) for entry in room.get("schedules", [])]
    if not any(entry.get("entity_id") == schedule_entity_id for entry in schedules):
        raise ValueError(f"Room '{area_id}' does not use {schedule_entity_id}")
    for entry in schedules:
        if entry.get("entity_id") == schedule_entity_id:
            entry["entity_id"] = copy_entity_id
    aliases = dict(store.get_settings().get(ALIASES_KEY, {}))
    aliases[copy_entity_id] = [schedule_entity_id, *aliases.get(schedule_entity_id, [])]
    await store.async_save_settings({ALIASES_KEY: aliases})
    updated: dict = await store.async_update_room(area_id, {"schedules": schedules})
    return updated
