"""Tests for the schedule suggestions of a room: history, schedules, dismissals, WebSocket."""

from __future__ import annotations

import time
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.util import dt as dt_util

from custom_components.roommind.const import DOMAIN
from custom_components.roommind.services.schedule_advisor import KIND_SHORTEN_END, WEEKDAYS
from custom_components.roommind.services.schedule_suggestions import (
    DISMISS_SECONDS,
    build_schedule_suggestions,
    dismissed_after,
    is_dismissed,
)
from custom_components.roommind.utils.history_store import HistoryStore
from custom_components.roommind.websocket_api import (
    websocket_dismiss_schedule_suggestion,
    websocket_get_schedule_suggestions,
)

_get = websocket_get_schedule_suggestions.__wrapped__
_dismiss = websocket_dismiss_schedule_suggestion.__wrapped__.__wrapped__

SCHEDULE = "schedule.living"
BLOCKS = {day: [{"from": "09:00:00", "to": "22:00:00", "data": {"temperature": 20}}] for day in WEEKDAYS}


def _rows(leave_hour: int = 21, days: int = 21, schedule: str = "") -> list[dict]:
    """History of a room used from 09:00 until ``leave_hour`` on each of the last days."""
    midnight = dt_util.start_of_local_day()
    rows = []
    for back in range(1, days + 1):
        start = midnight - timedelta(days=back)
        for minute in range(0, 24 * 60, 5):
            rows.append(
                {
                    "timestamp": str((start + timedelta(minutes=minute)).timestamp()),
                    "model_occupancy": "1.0" if 9 * 60 <= minute < leave_hour * 60 else "0.0",
                    "target_reason": "",
                    "schedule": schedule,
                }
            )
    return rows


def _room(**kw) -> dict:
    return {
        "area_id": "living",
        "occupancy_sensors": ["binary_sensor.living_presence"],
        "schedules": [{"entity_id": SCHEDULE}],
        **kw,
    }


def _coordinator(rows: list[dict]) -> MagicMock:
    coordinator = MagicMock()
    coordinator._history_store.read_history = MagicMock(return_value=rows)
    coordinator._history_store.read_detail = MagicMock(return_value=[])
    return coordinator


def _with_schedule(hass, blocks=BLOCKS, entities=(SCHEDULE,)):
    hass.services.async_call = AsyncMock(return_value={entity: blocks for entity in entities})
    return hass


@pytest.mark.asyncio
async def test_suggestions_for_a_room(hass):
    result = await build_schedule_suggestions(_with_schedule(hass), _room(), _coordinator(_rows()))
    assert result["available"] is True
    (schedule,) = result["schedules"]
    assert schedule["entity_id"] == SCHEDULE
    (suggestion,) = schedule["suggestions"]
    assert (suggestion["kind"], suggestion["from"], suggestion["to"]) == (KIND_SHORTEN_END, "21:00:00", "22:00:00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "room", [_room(occupancy_sensors=[]), _room(schedules=[]), _room(schedules=[{"entity_id": ""}])]
)
async def test_not_available_without_sensors_or_schedules(hass, room):
    result = await build_schedule_suggestions(_with_schedule(hass), room, _coordinator(_rows()))
    assert result["available"] is False
    assert result["schedules"] == []


@pytest.mark.asyncio
async def test_no_history_store_or_coordinator_gives_no_schedules(hass):
    assert (await build_schedule_suggestions(_with_schedule(hass), _room(), None))["schedules"] == []


@pytest.mark.asyncio
async def test_schedule_that_cannot_be_read_is_left_out(hass):
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("no schedule"))
    assert (await build_schedule_suggestions(hass, _room(), _coordinator(_rows())))["schedules"] == []


@pytest.mark.asyncio
async def test_room_with_two_schedules_reads_only_tagged_rows(hass):
    """Untagged rows cannot be told apart; tagged ones go to their schedule."""
    other = "schedule.living_early"
    room = _room(schedules=[{"entity_id": SCHEDULE}, {"entity_id": other}])
    _with_schedule(hass, entities=(SCHEDULE, other))

    untagged = await build_schedule_suggestions(hass, room, _coordinator(_rows()))
    assert [s["suggestions"] for s in untagged["schedules"]] == [[], []]

    tagged = await build_schedule_suggestions(hass, room, _coordinator(_rows(schedule=other)))
    assert [len(s["suggestions"]) for s in tagged["schedules"]] == [0, 1]


@pytest.mark.asyncio
async def test_dismissed_suggestion_is_hidden_until_it_expires(hass):
    now = time.time()
    entry = {
        "schedule_entity_id": SCHEDULE,
        "kind": KIND_SHORTEN_END,
        "weekdays": ["monday"],
        "from": "21:30:00",
        "to": "22:00:00",
    }
    _with_schedule(hass)

    hidden = await build_schedule_suggestions(
        hass, _room(dismissed_schedule_suggestions=[{**entry, "at": now}]), _coordinator(_rows())
    )
    assert hidden["schedules"][0]["suggestions"] == []

    expired = {**entry, "at": now - DISMISS_SECONDS - 1}
    back = await build_schedule_suggestions(
        hass, _room(dismissed_schedule_suggestions=[expired]), _coordinator(_rows())
    )
    assert len(back["schedules"][0]["suggestions"]) == 1


def test_dismissal_covers_only_the_same_kind_schedule_days_and_time():
    now = 1_000_000.0
    suggestion = {"kind": KIND_SHORTEN_END, "weekdays": ["monday", "tuesday"], "from": "21:00:00", "to": "22:00:00"}
    base = {
        "schedule_entity_id": SCHEDULE,
        "kind": KIND_SHORTEN_END,
        "weekdays": ["tuesday"],
        "from": "21:30:00",
        "to": "22:00:00",
        "at": now,
    }
    assert is_dismissed([base], SCHEDULE, suggestion, now)
    assert not is_dismissed([{**base, "kind": "pause"}], SCHEDULE, suggestion, now)
    assert not is_dismissed([{**base, "weekdays": ["sunday"]}], SCHEDULE, suggestion, now)
    assert not is_dismissed([{**base, "from": "06:00:00", "to": "07:00:00"}], SCHEDULE, suggestion, now)
    assert not is_dismissed([base], "schedule.other", suggestion, now)


def test_dismissing_drops_expired_entries():
    now = 1_000_000.0
    kept = dismissed_after(
        [{"kind": "old", "at": now - DISMISS_SECONDS - 1}, {"kind": "recent", "at": now - 5}], {"kind": "new"}, now
    )
    assert [d["kind"] for d in kept] == ["recent", "new"]
    assert kept[-1]["at"] == now


@pytest.fixture
def connection():
    return MagicMock()


@pytest.mark.asyncio
async def test_websocket_get_and_dismiss(hass, store, connection):
    hass.data[DOMAIN] = {"store": store, "coordinator": _coordinator(_rows())}
    _with_schedule(hass)
    await store.async_load()
    await store.async_save_room(
        "living", {"occupancy_sensors": ["binary_sensor.living_presence"], "schedules": [{"entity_id": SCHEDULE}]}
    )

    await _get(hass, connection, {"id": 1, "type": "roommind/schedule_suggestions/get", "area_id": "living"})
    (suggestion,) = connection.send_result.call_args[0][1]["schedules"][0]["suggestions"]

    dismiss = {key: suggestion[key] for key in ("kind", "weekdays", "from", "to")}
    await _dismiss(
        hass,
        connection,
        {
            "id": 2,
            "type": "roommind/schedule_suggestions/dismiss",
            "area_id": "living",
            "schedule_entity_id": SCHEDULE,
            **dismiss,
        },
    )
    assert connection.send_result.call_args[0][1] == {"success": True}
    assert len(store.get_room("living")["dismissed_schedule_suggestions"]) == 1

    await _get(hass, connection, {"id": 3, "type": "roommind/schedule_suggestions/get", "area_id": "living"})
    assert connection.send_result.call_args[0][1]["schedules"][0]["suggestions"] == []


@pytest.mark.asyncio
async def test_websocket_unknown_room(hass, store, connection):
    hass.data[DOMAIN] = {"store": store}
    await store.async_load()
    await _get(hass, connection, {"id": 1, "type": "roommind/schedule_suggestions/get", "area_id": "nope"})
    await _dismiss(
        hass,
        connection,
        {
            "id": 2,
            "area_id": "nope",
            "schedule_entity_id": SCHEDULE,
            "kind": KIND_SHORTEN_END,
            "weekdays": [],
            "from": "",
            "to": "",
        },
    )
    assert [call[0][1] for call in connection.send_error.call_args_list] == ["not_found", "not_found"]


def test_history_keeps_the_schedule_in_force(tmp_path):
    """The active schedule is written with each row and survives the downsampling."""
    history = HistoryStore(str(tmp_path))
    old = time.time() - 3 * 86400
    history.record("living", {"room_temp": 20.0, "schedule": SCHEDULE}, timestamp=old)
    history.record("living", {"room_temp": 20.0}, timestamp=time.time())
    assert [r["schedule"] for r in history.read_detail("living")] == [SCHEDULE, ""]
    history.rotate("living")
    assert [r["schedule"] for r in history.read_history("living")] == [SCHEDULE]
