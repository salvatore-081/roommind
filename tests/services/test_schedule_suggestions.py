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
    MAX_DISMISSED,
    build_schedule_suggestions,
    dismiss_schedule_suggestions,
    is_dismissed,
    room_suggestions,
)
from custom_components.roommind.utils.history_store import HistoryStore
from custom_components.roommind.websocket_api import (
    websocket_dismiss_schedule_suggestions,
    websocket_list_schedule_suggestions,
)

_list = websocket_list_schedule_suggestions.__wrapped__
_dismiss = websocket_dismiss_schedule_suggestions.__wrapped__.__wrapped__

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
                    "occupied": "1.0" if 9 * 60 <= minute < leave_hour * 60 else "0.0",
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
async def test_suggestions_of_a_room_by_schedule(hass):
    result = await room_suggestions(_with_schedule(hass), _room(), _coordinator(_rows()))
    (suggestion,) = result[SCHEDULE]
    assert (suggestion["kind"], suggestion["from"], suggestion["to"]) == (KIND_SHORTEN_END, "21:00:00", "22:00:00")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "room", [_room(occupancy_sensors=[]), _room(schedules=[]), _room(schedules=[{"entity_id": ""}])]
)
async def test_nothing_without_sensors_or_schedules(hass, room):
    assert await room_suggestions(_with_schedule(hass), room, _coordinator(_rows())) == {}


@pytest.mark.asyncio
async def test_nothing_without_history_store(hass):
    assert await room_suggestions(_with_schedule(hass), _room(), None) == {}


@pytest.mark.asyncio
async def test_schedule_that_cannot_be_read_is_left_out(hass):
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("no schedule"))
    assert await room_suggestions(hass, _room(), _coordinator(_rows())) == {}


@pytest.mark.asyncio
async def test_room_with_two_schedules_reads_only_tagged_rows(hass):
    """Untagged rows cannot be told apart; tagged ones go to their schedule."""
    other = "schedule.living_early"
    room = _room(schedules=[{"entity_id": SCHEDULE}, {"entity_id": other}])
    _with_schedule(hass, entities=(SCHEDULE, other))

    untagged = await room_suggestions(hass, room, _coordinator(_rows()))
    assert untagged == {SCHEDULE: [], other: []}

    tagged = await room_suggestions(hass, room, _coordinator(_rows(schedule=other)))
    assert [len(tagged[SCHEDULE]), len(tagged[other])] == [0, 1]


@pytest.mark.asyncio
async def test_all_rooms_grouped_by_schedule_without_the_empty_ones(hass):
    """Two rooms share a schedule, one has a habit that differs from it; a third room has none."""
    _with_schedule(hass)
    rooms = {
        "living": _room(),
        "kitchen": _room(area_id="kitchen"),
        "hall": _room(area_id="hall", occupancy_sensors=[]),
    }
    coordinator = MagicMock()
    coordinator._history_store.read_history = MagicMock(
        side_effect=lambda area_id, *_: _rows(21 if area_id == "living" else 22)
    )
    coordinator._history_store.read_detail = MagicMock(return_value=[])

    result = await build_schedule_suggestions(hass, rooms, coordinator)
    assert (result["lookback_days"], result["min_days"]) == (56, 10)
    (entry,) = result["schedules"][SCHEDULE]
    assert entry["area_id"] == "living"
    assert entry["suggestions"][0]["kind"] == KIND_SHORTEN_END


def test_dismissal_covers_only_the_same_kind_schedule_days_and_time():
    suggestion = {"kind": KIND_SHORTEN_END, "weekdays": ["monday", "tuesday"], "from": "21:00:00", "to": "22:00:00"}
    base = {
        "schedule_entity_id": SCHEDULE,
        "kind": KIND_SHORTEN_END,
        "weekdays": ["tuesday"],
        "from": "21:30:00",
        "to": "22:00:00",
    }
    assert is_dismissed([base], SCHEDULE, suggestion)
    assert not is_dismissed([{**base, "kind": "pause"}], SCHEDULE, suggestion)
    assert not is_dismissed([{**base, "weekdays": ["sunday"]}], SCHEDULE, suggestion)
    assert not is_dismissed([{**base, "from": "06:00:00", "to": "07:00:00"}], SCHEDULE, suggestion)
    assert not is_dismissed([base], "schedule.other", suggestion)


@pytest.fixture
def connection():
    return MagicMock()


async def _living(hass, store, rows):
    hass.data[DOMAIN] = {"store": store, "coordinator": _coordinator(rows)}
    _with_schedule(hass)
    await store.async_load()
    await store.async_save_room(
        "living", {"occupancy_sensors": ["binary_sensor.living_presence"], "schedules": [{"entity_id": SCHEDULE}]}
    )


@pytest.mark.asyncio
async def test_websocket_list_and_dismiss(hass, store, connection):
    await _living(hass, store, _rows())

    await _list(hass, connection, {"id": 1, "type": "roommind/schedule_suggestions/list"})
    assert len(connection.send_result.call_args[0][1]["schedules"][SCHEDULE][0]["suggestions"]) == 1

    msg = {"id": 2, "type": "roommind/schedule_suggestions/dismiss", "schedule_entity_id": SCHEDULE}
    await _dismiss(hass, connection, msg)
    assert connection.send_result.call_args[0][1] == {"dismissed": 1}
    (entry,) = store.get_room("living")["dismissed_schedule_suggestions"]
    assert (entry["kind"], entry["from"], entry["to"]) == (KIND_SHORTEN_END, "21:00:00", "22:00:00")

    await _list(hass, connection, {"id": 3, "type": "roommind/schedule_suggestions/list"})
    assert connection.send_result.call_args[0][1]["schedules"] == {}

    # Nothing left to hide, and another schedule's dismissal touches nothing
    await _dismiss(hass, connection, msg)
    assert connection.send_result.call_args[0][1] == {"dismissed": 0}
    assert len(store.get_room("living")["dismissed_schedule_suggestions"]) == 1


@pytest.mark.asyncio
async def test_dismissed_suggestion_stays_hidden_but_a_new_one_shows(hass, store):
    """The evening was dismissed; later the room also turns out to be empty in the morning."""
    await _living(hass, store, _rows())
    assert await dismiss_schedule_suggestions(hass, store, hass.data[DOMAIN]["coordinator"], SCHEDULE) == 1

    late_start = _rows()
    midnight = dt_util.start_of_local_day().timestamp()
    for row in late_start:
        minute = (float(row["timestamp"]) - midnight) % 86400 // 60
        if 9 * 60 <= minute < 11 * 60:
            row["occupied"] = "0.0"
    result = await room_suggestions(hass, store.get_room("living"), _coordinator(late_start))
    assert [(s["kind"], s["to"]) for s in result[SCHEDULE]] == [("shorten_start", "11:00:00")]
    with_hidden = await room_suggestions(hass, store.get_room("living"), _coordinator(late_start), with_dismissed=True)
    assert len(with_hidden[SCHEDULE]) == 2


@pytest.mark.asyncio
async def test_dismissed_list_is_capped(hass, store):
    await _living(hass, store, _rows())
    await store.async_update_room("living", {"dismissed_schedule_suggestions": [{"kind": "old"}] * MAX_DISMISSED})
    await dismiss_schedule_suggestions(hass, store, hass.data[DOMAIN]["coordinator"], SCHEDULE)
    dismissed = store.get_room("living")["dismissed_schedule_suggestions"]
    assert len(dismissed) == MAX_DISMISSED
    assert dismissed[-1]["kind"] == KIND_SHORTEN_END


def test_history_keeps_the_schedule_in_force(tmp_path):
    """The active schedule is written with each row and survives the downsampling."""
    history = HistoryStore(str(tmp_path))
    old = time.time() - 3 * 86400
    history.record("living", {"room_temp": 20.0, "schedule": SCHEDULE}, timestamp=old)
    history.record("living", {"room_temp": 20.0}, timestamp=time.time())
    assert [r["schedule"] for r in history.read_detail("living")] == [SCHEDULE, ""]
    history.rotate("living")
    assert [r["schedule"] for r in history.read_history("living")] == [SCHEDULE]


def test_history_keeps_what_the_occupancy_sensors_said(tmp_path):
    """Somebody, nobody and "no answer" stay apart; a history bucket holds the share with somebody."""
    history = HistoryStore(str(tmp_path))
    old = (time.time() - 3 * 86400) // 300 * 300
    for offset, occupied in ((0, 1), (100, 0), (200, ""), (300, ""), (400, "")):
        history.record("living", {"room_temp": 20.0, "occupied": occupied}, timestamp=old + offset)
    assert [r["occupied"] for r in history.read_detail("living")] == ["1", "0", "", "", ""]
    history.rotate("living")
    assert [r["occupied"] for r in history.read_history("living")] == ["0.5", ""]


def test_room_occupied_reads_the_sensors(hass):
    from custom_components.roommind.utils.presence_utils import room_occupied

    states = {"binary_sensor.a": "off", "binary_sensor.b": "on", "binary_sensor.c": "unavailable"}
    hass.states.get = lambda eid: MagicMock(state=states[eid]) if eid in states else None

    def room(*sensors):
        return {"occupancy_sensors": [f"binary_sensor.{s}" for s in sensors]}

    assert room_occupied(hass, room("a", "b")) is True
    assert room_occupied(hass, room("a", "c")) is False
    assert room_occupied(hass, room("c", "missing")) is None
    assert room_occupied(hass, room()) is None
