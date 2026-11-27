"""Schedule suggestions of all rooms: history and schedules in, what the schedule editor shows out."""

from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..utils.schedule_utils import read_schedule_blocks
from .schedule_advisor import LOOKBACK_DAYS, MIN_DAYS, suggest_schedule_changes

if TYPE_CHECKING:
    from ..coordinator import RoomMindCoordinator
    from ..store import RoomMindStore

# Dismissed suggestions kept per room; the oldest go first
MAX_DISMISSED = 100


def is_dismissed(dismissed: list[dict], schedule_entity_id: str, suggestion: dict) -> bool:
    """True when a dismissed suggestion of the same kind covers part of this one.

    A suggestion that only moved a little stays hidden; a different one (another kind,
    other weekdays, another time of the day) shows up.
    """
    return any(
        d.get("schedule_entity_id") == schedule_entity_id
        and d.get("kind") == suggestion["kind"]
        and set(d.get("weekdays", [])) & set(suggestion["weekdays"])
        and d.get("from", "") < suggestion["to"]
        and suggestion["from"] < d.get("to", "")
        for d in dismissed
    )


async def room_suggestions(
    hass: HomeAssistant,
    room: dict,
    coordinator: RoomMindCoordinator | None,
    *,
    with_dismissed: bool = False,
) -> dict[str, list[dict]]:
    """Suggestions per schedule of a room; nothing without occupancy sensors, schedules or history."""
    schedules = [s.get("entity_id", "") for s in room.get("schedules", []) if s.get("entity_id")]
    history_store = getattr(coordinator, "_history_store", None)
    if not room.get("occupancy_sensors") or not schedules or history_store is None:
        return {}

    area_id = room["area_id"]
    now = time.time()
    start = now - (LOOKBACK_DAYS + 1) * 86400
    rows = await hass.async_add_executor_job(history_store.read_history, area_id, None, start, None)
    rows += await hass.async_add_executor_job(history_store.read_detail, area_id, None, start, None)

    def to_local(ts: float) -> datetime:
        local: datetime = dt_util.as_local(dt_util.utc_from_timestamp(ts))
        return local

    today = to_local(now).date()
    dismissed = [] if with_dismissed else room.get("dismissed_schedule_suggestions", [])
    result: dict[str, list[dict]] = {}
    for entity_id in schedules:
        blocks = await read_schedule_blocks(hass, entity_id)
        if blocks is None:
            continue
        found = await hass.async_add_executor_job(
            suggest_schedule_changes, rows, blocks, to_local, today, entity_id, len(schedules) > 1
        )
        suggestions = [s.as_dict() for s in found]
        result[entity_id] = [s for s in suggestions if not is_dismissed(dismissed, entity_id, s)]
    return result


async def build_schedule_suggestions(
    hass: HomeAssistant,
    rooms: dict[str, dict],
    coordinator: RoomMindCoordinator | None,
) -> dict:
    """Open suggestions by schedule: for each, the rooms whose occupancy history suggests a change."""
    schedules: dict[str, list[dict]] = {}
    for area_id, room in rooms.items():
        for entity_id, suggestions in (await room_suggestions(hass, room, coordinator)).items():
            if suggestions:
                schedules.setdefault(entity_id, []).append({"area_id": area_id, "suggestions": suggestions})
    return {"lookback_days": LOOKBACK_DAYS, "min_days": MIN_DAYS, "schedules": schedules}


async def dismiss_schedule_suggestions(
    hass: HomeAssistant,
    store: RoomMindStore,
    coordinator: RoomMindCoordinator | None,
    schedule_entity_id: str,
) -> int:
    """Hide what is suggested for a schedule right now, in every room that uses it.

    Returns how many suggestions were hidden. They stay hidden; new ones show up.
    """
    hidden = 0
    now = time.time()
    for area_id, room in store.get_rooms().items():
        current = (await room_suggestions(hass, room, coordinator)).get(schedule_entity_id, [])
        if not current:
            continue
        entries = [
            {
                "schedule_entity_id": schedule_entity_id,
                **{key: s[key] for key in ("kind", "weekdays", "from", "to")},
                "at": now,
            }
            for s in current
        ]
        dismissed = [*room.get("dismissed_schedule_suggestions", []), *entries][-MAX_DISMISSED:]
        await store.async_update_room(area_id, {"dismissed_schedule_suggestions": dismissed})
        hidden += len(entries)
    return hidden
