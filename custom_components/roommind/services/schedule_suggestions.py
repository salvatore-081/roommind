"""Schedule suggestions for a room: history and schedules in, what the panel shows out."""

from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..utils.schedule_utils import read_schedule_blocks
from .schedule_advisor import LOOKBACK_DAYS, MIN_DAYS, Suggestion, suggest_schedule_changes

if TYPE_CHECKING:
    from ..coordinator import RoomMindCoordinator

# A dismissed suggestion stays hidden this long, then the history may bring it up again
DISMISS_SECONDS = 28 * 24 * 3600


def _overlaps(dismissed: dict, schedule_entity_id: str, suggestion: dict) -> bool:
    return bool(
        dismissed.get("schedule_entity_id") == schedule_entity_id
        and dismissed.get("kind") == suggestion["kind"]
        and set(dismissed.get("weekdays", [])) & set(suggestion["weekdays"])
        and dismissed.get("from", "") < suggestion["to"]
        and suggestion["from"] < dismissed.get("to", "")
    )


def dismissed_after(dismissed: list[dict], entry: dict, now: float) -> list[dict]:
    """The room's dismissed suggestions with ``entry`` added and the expired ones dropped."""
    kept = [d for d in dismissed if now - d.get("at", 0) < DISMISS_SECONDS]
    return [*kept, {**entry, "at": now}]


def is_dismissed(dismissed: list[dict], schedule_entity_id: str, suggestion: dict, now: float) -> bool:
    """True while a dismissed suggestion of the same kind covers part of this one."""
    return any(
        now - d.get("at", 0) < DISMISS_SECONDS and _overlaps(d, schedule_entity_id, suggestion) for d in dismissed
    )


async def build_schedule_suggestions(
    hass: HomeAssistant,
    room: dict,
    coordinator: RoomMindCoordinator | None,
) -> dict:
    """What the occupancy history of a room suggests changing in each of its schedules.

    ``available`` is False for a room without occupancy sensors or schedules:
    there is nothing to compare.
    """
    area_id = room["area_id"]
    schedules = [s.get("entity_id", "") for s in room.get("schedules", []) if s.get("entity_id")]
    result: dict = {
        "available": bool(room.get("occupancy_sensors")) and bool(schedules),
        "lookback_days": LOOKBACK_DAYS,
        "min_days": MIN_DAYS,
        "schedules": [],
    }
    history_store = getattr(coordinator, "_history_store", None)
    if not result["available"] or history_store is None:
        return result

    now = time.time()
    start = now - (LOOKBACK_DAYS + 1) * 86400
    rows = await hass.async_add_executor_job(history_store.read_history, area_id, None, start, None)
    rows += await hass.async_add_executor_job(history_store.read_detail, area_id, None, start, None)

    def to_local(ts: float) -> datetime:
        local: datetime = dt_util.as_local(dt_util.utc_from_timestamp(ts))
        return local

    today = to_local(now).date()
    dismissed = room.get("dismissed_schedule_suggestions", [])
    for entity_id in schedules:
        blocks = await read_schedule_blocks(hass, entity_id)
        if blocks is None:
            continue
        found: list[Suggestion] = await hass.async_add_executor_job(
            suggest_schedule_changes, rows, blocks, to_local, today, entity_id, len(schedules) > 1
        )
        suggestions = [s.as_dict() for s in found]
        result["schedules"].append(
            {
                "entity_id": entity_id,
                "suggestions": [s for s in suggestions if not is_dismissed(dismissed, entity_id, s, now)],
            }
        )
    return result
