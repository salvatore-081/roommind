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
    ALIASES_KEY,
    DISMISSED_KEY,
    MAX_DISMISSED,
    build_schedule_suggestions,
    dismiss_schedule_suggestions,
    give_room_own_schedule,
    is_dismissed,
)
from custom_components.roommind.utils.history_store import HistoryStore
from custom_components.roommind.websocket_api import (
    websocket_dismiss_schedule_suggestions,
    websocket_list_schedule_suggestions,
    websocket_split_schedule,
)

_list = websocket_list_schedule_suggestions.__wrapped__
_dismiss = websocket_dismiss_schedule_suggestions.__wrapped__.__wrapped__
_split = websocket_split_schedule.__wrapped__.__wrapped__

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


def _coordinator_by_room(leave_hours: dict[str, int], **kw) -> MagicMock:
    """Each room leaves at its own hour."""
    coordinator = MagicMock()
    coordinator._history_store.read_history = MagicMock(
        side_effect=lambda area_id, *_: _rows(leave_hours[area_id], **kw)
    )
    coordinator._history_store.read_detail = MagicMock(return_value=[])
    return coordinator


def _rooms(*area_ids: str, **kw) -> dict:
    return {area_id: _room(area_id=area_id, **kw) for area_id in area_ids}


async def _build(hass, rooms, coordinator, settings=None) -> dict:
    result = await build_schedule_suggestions(hass, rooms, settings or {}, coordinator)
    return result["schedules"]


def _short(suggestions: list[dict]) -> list[tuple]:
    return [(s["kind"], s["from"], s["to"]) for s in suggestions]


@pytest.mark.asyncio
async def test_schedule_of_one_room_gets_its_suggestions(hass):
    result = await build_schedule_suggestions(_with_schedule(hass), _rooms("living"), {}, _coordinator(_rows()))
    assert (result["lookback_days"], result["min_days"]) == (56, 10)
    entry = result["schedules"][SCHEDULE]
    assert entry["rooms"] == ["living"]
    assert entry["without_sensors"] == []
    assert _short(entry["common"]) == [(KIND_SHORTEN_END, "21:00:00", "22:00:00")]
    assert entry["per_room"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "room", [_room(occupancy_sensors=[]), _room(schedules=[]), _room(schedules=[{"entity_id": ""}])]
)
async def test_nothing_without_sensors_or_schedules(hass, room):
    assert await _build(_with_schedule(hass), {"living": room}, _coordinator(_rows())) == {}


@pytest.mark.asyncio
async def test_nothing_without_history_store(hass):
    assert await _build(_with_schedule(hass), _rooms("living"), None) == {}


@pytest.mark.asyncio
async def test_schedule_that_cannot_be_read_is_left_out(hass):
    hass.services.async_call = AsyncMock(side_effect=RuntimeError("no schedule"))
    assert await _build(hass, _rooms("living"), _coordinator(_rows())) == {}


@pytest.mark.asyncio
async def test_schedule_that_matches_its_room_is_left_out(hass):
    assert await _build(_with_schedule(hass), _rooms("living"), _coordinator(_rows(22))) == {}


@pytest.mark.asyncio
async def test_room_with_two_schedules_reads_only_tagged_rows(hass):
    """Untagged rows cannot be told apart; tagged ones go to their schedule."""
    other = "schedule.living_early"
    rooms = {"living": _room(schedules=[{"entity_id": SCHEDULE}, {"entity_id": other}])}
    _with_schedule(hass, entities=(SCHEDULE, other))

    assert await _build(hass, rooms, _coordinator(_rows())) == {}
    tagged = await _build(hass, rooms, _coordinator(_rows(schedule=other)))
    assert list(tagged) == [other]


@pytest.mark.asyncio
async def test_rooms_that_agree_change_the_shared_schedule(hass):
    """Both rooms are empty from 21:00: one suggestion for the schedule, nobody needs a copy."""
    schedules = await _build(
        _with_schedule(hass), _rooms("living", "kitchen"), _coordinator_by_room({"living": 21, "kitchen": 21})
    )
    entry = schedules[SCHEDULE]
    assert entry["rooms"] == ["living", "kitchen"]
    assert _short(entry["common"]) == [(KIND_SHORTEN_END, "21:00:00", "22:00:00")]
    assert entry["per_room"] == []


@pytest.mark.asyncio
async def test_rooms_agree_only_on_what_holds_for_all(hass):
    """Living empties at 20:00, kitchen at 21:00: shared end 21:00, living would go further on its own."""
    schedules = await _build(
        _with_schedule(hass), _rooms("living", "kitchen"), _coordinator_by_room({"living": 20, "kitchen": 21})
    )
    entry = schedules[SCHEDULE]
    assert _short(entry["common"]) == [(KIND_SHORTEN_END, "21:00:00", "22:00:00")]
    (own,) = entry["per_room"]
    assert own["area_id"] == "living"
    assert _short(own["suggestions"]) == [(KIND_SHORTEN_END, "20:00:00", "22:00:00")]


@pytest.mark.asyncio
async def test_room_used_differently_is_listed_on_its_own(hass):
    """Kitchen fits the schedule, living leaves early: nothing shared, living gets its own."""
    schedules = await _build(
        _with_schedule(hass), _rooms("living", "kitchen"), _coordinator_by_room({"living": 20, "kitchen": 22})
    )
    entry = schedules[SCHEDULE]
    assert entry["common"] == []
    assert [r["area_id"] for r in entry["per_room"]] == ["living"]


@pytest.mark.asyncio
async def test_room_without_sensors_is_named_and_has_no_say(hass):
    rooms = {**_rooms("living"), "hall": _room(area_id="hall", occupancy_sensors=[])}
    schedules = await _build(_with_schedule(hass), rooms, _coordinator(_rows()))
    entry = schedules[SCHEDULE]
    assert entry["without_sensors"] == ["hall"]
    assert len(entry["common"]) == 1
    assert entry["per_room"] == []


@pytest.mark.asyncio
async def test_room_with_too_few_days_has_no_say_yet(hass):
    """Kitchen got its sensor a week ago: living's habit is suggested for the schedule."""
    coordinator = MagicMock()
    coordinator._history_store.read_history = MagicMock(
        side_effect=lambda area_id, *_: _rows(21) if area_id == "living" else _rows(22, days=7)
    )
    coordinator._history_store.read_detail = MagicMock(return_value=[])
    schedules = await _build(_with_schedule(hass), _rooms("living", "kitchen"), coordinator)
    assert len(schedules[SCHEDULE]["common"]) == 1
    assert schedules[SCHEDULE]["per_room"] == []


def test_dismissal_covers_only_the_same_room_kind_days_and_time():
    suggestion = {"kind": KIND_SHORTEN_END, "weekdays": ["monday", "tuesday"], "from": "21:00:00", "to": "22:00:00"}
    base = {"area_id": "", "kind": KIND_SHORTEN_END, "weekdays": ["tuesday"], "from": "21:30:00", "to": "22:00:00"}
    assert is_dismissed([base], "", suggestion)
    assert not is_dismissed([{**base, "kind": "pause"}], "", suggestion)
    assert not is_dismissed([{**base, "weekdays": ["sunday"]}], "", suggestion)
    assert not is_dismissed([{**base, "from": "06:00:00", "to": "07:00:00"}], "", suggestion)
    assert not is_dismissed([base], "living", suggestion)


@pytest.fixture
def connection():
    return MagicMock()


async def _setup(hass, store, coordinator, *area_ids: str):
    hass.data[DOMAIN] = {"store": store, "coordinator": coordinator}
    _with_schedule(hass)
    await store.async_load()
    for area_id in area_ids:
        await store.async_save_room(
            area_id, {"occupancy_sensors": [f"binary_sensor.{area_id}"], "schedules": [{"entity_id": SCHEDULE}]}
        )


@pytest.mark.asyncio
async def test_websocket_list_and_dismiss(hass, store, connection):
    await _setup(hass, store, _coordinator(_rows()), "living")

    await _list(hass, connection, {"id": 1, "type": "roommind/schedule_suggestions/list"})
    assert len(connection.send_result.call_args[0][1]["schedules"][SCHEDULE]["common"]) == 1

    msg = {"id": 2, "type": "roommind/schedule_suggestions/dismiss", "schedule_entity_id": SCHEDULE}
    await _dismiss(hass, connection, msg)
    assert connection.send_result.call_args[0][1] == {"dismissed": 1}
    (entry,) = store.get_settings()[DISMISSED_KEY][SCHEDULE]
    assert (entry["area_id"], entry["kind"], entry["from"]) == ("", KIND_SHORTEN_END, "21:00:00")

    await _list(hass, connection, {"id": 3, "type": "roommind/schedule_suggestions/list"})
    assert connection.send_result.call_args[0][1]["schedules"] == {}

    # Nothing left to hide; an unknown schedule hides nothing either
    await _dismiss(hass, connection, msg)
    assert connection.send_result.call_args[0][1] == {"dismissed": 0}
    await _dismiss(hass, connection, {**msg, "schedule_entity_id": "schedule.unknown"})
    assert connection.send_result.call_args[0][1] == {"dismissed": 0}
    assert len(store.get_settings()[DISMISSED_KEY][SCHEDULE]) == 1


@pytest.mark.asyncio
async def test_dismiss_hides_shared_and_per_room_but_a_new_one_shows(hass, store):
    coordinator = _coordinator_by_room({"living": 20, "kitchen": 21})
    await _setup(hass, store, coordinator, "living", "kitchen")
    assert await dismiss_schedule_suggestions(hass, store, coordinator, SCHEDULE) == 2
    assert await _build(hass, store.get_rooms(), coordinator, store.get_settings()) == {}

    # Later both rooms also turn out to be empty until 11:00
    def late(area_id, *_):
        rows = _rows({"living": 20, "kitchen": 21}[area_id])
        midnight = dt_util.start_of_local_day().timestamp()
        for row in rows:
            if 9 * 60 <= (float(row["timestamp"]) - midnight) % 86400 // 60 < 11 * 60:
                row["occupied"] = "0.0"
        return rows

    coordinator._history_store.read_history = MagicMock(side_effect=late)
    entry = (await _build(hass, store.get_rooms(), coordinator, store.get_settings()))[SCHEDULE]
    assert _short(entry["common"]) == [("shorten_start", "09:00:00", "11:00:00")]


@pytest.mark.asyncio
async def test_dismiss_one_hides_only_that_suggestion(hass, store):
    coordinator = _coordinator_by_room({"living": 20, "kitchen": 21})
    await _setup(hass, store, coordinator, "living", "kitchen")
    before = (await _build(hass, store.get_rooms(), coordinator, store.get_settings()))[SCHEDULE]
    (shared,) = before["common"]
    assert before["per_room"]

    # Another suggestion, or the same one of a room, hides nothing
    assert await dismiss_schedule_suggestions(hass, store, coordinator, SCHEDULE, {**shared, "from": "05:00:00"}) == 0
    assert await dismiss_schedule_suggestions(hass, store, coordinator, SCHEDULE, {**shared, "area_id": "living"}) == 0

    assert await dismiss_schedule_suggestions(hass, store, coordinator, SCHEDULE, shared) == 1
    after = (await _build(hass, store.get_rooms(), coordinator, store.get_settings()))[SCHEDULE]
    assert after["common"] == []
    assert after["per_room"] == before["per_room"]


@pytest.mark.asyncio
async def test_dismissed_list_is_capped(hass, store):
    coordinator = _coordinator(_rows())
    await _setup(hass, store, coordinator, "living")
    await store.async_save_settings({DISMISSED_KEY: {SCHEDULE: [{"kind": "old"}] * MAX_DISMISSED}})
    await dismiss_schedule_suggestions(hass, store, coordinator, SCHEDULE)
    dismissed = store.get_settings()[DISMISSED_KEY][SCHEDULE]
    assert len(dismissed) == MAX_DISMISSED
    assert dismissed[-1]["kind"] == KIND_SHORTEN_END


@pytest.mark.asyncio
async def test_room_moves_to_its_copy_and_keeps_its_history(hass, store, connection):
    """Living leaves the shared schedule for a copy: its days under the old schedule still count."""
    copy = "schedule.living_copy"
    coordinator = _coordinator_by_room({"living": 20, "kitchen": 22}, schedule=SCHEDULE)
    await _setup(hass, store, coordinator, "living", "kitchen")
    coordinator.async_request_refresh = AsyncMock()
    _with_schedule(hass, entities=(SCHEDULE, copy))

    msg = {"id": 1, "area_id": "living", "schedule_entity_id": SCHEDULE, "copy_entity_id": copy}
    await _split(hass, connection, msg)
    assert connection.send_result.call_args[0][1]["room"]["schedules"] == [{"entity_id": copy}]
    assert store.get_room("kitchen")["schedules"] == [{"entity_id": SCHEDULE}]
    assert store.get_settings()[ALIASES_KEY] == {copy: [SCHEDULE]}
    coordinator.async_request_refresh.assert_awaited_once()

    schedules = await _build(hass, store.get_rooms(), coordinator, store.get_settings())
    assert list(schedules) == [copy]
    assert schedules[copy]["rooms"] == ["living"]
    assert _short(schedules[copy]["common"]) == [(KIND_SHORTEN_END, "20:00:00", "22:00:00")]


@pytest.mark.asyncio
async def test_copy_of_a_copy_keeps_the_whole_line(hass, store):
    await _setup(hass, store, _coordinator(_rows()), "living")
    await give_room_own_schedule(store, "living", SCHEDULE, "schedule.b")
    await give_room_own_schedule(store, "living", "schedule.b", "schedule.c")
    assert store.get_settings()[ALIASES_KEY]["schedule.c"] == ["schedule.b", SCHEDULE]


@pytest.mark.asyncio
async def test_split_refuses_unknown_room_and_unused_schedule(hass, store, connection):
    await _setup(hass, store, _coordinator(_rows()), "living")
    base = {"id": 1, "schedule_entity_id": SCHEDULE, "copy_entity_id": "schedule.copy"}
    await _split(hass, connection, {**base, "area_id": "nope"})
    await _split(hass, connection, {**base, "area_id": "living", "schedule_entity_id": "schedule.other"})
    assert [call[0][1] for call in connection.send_error.call_args_list] == ["not_found", "invalid_format"]
    assert store.get_room("living")["schedules"] == [{"entity_id": SCHEDULE}]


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


def test_minutes_to_cool_follows_the_model_and_is_capped():
    from custom_components.roommind.control.thermal_model import RCModel
    from custom_components.roommind.services.schedule_suggestions import minutes_to_cool

    # Time constant 36 h, 14 K to the outside: about 0.39 K/h, half a degree in about 75 min
    assert minutes_to_cool(RCModel(C=1.0, U=0.0275), 20.0, 6.0) == 60
    assert 40 <= minutes_to_cool(RCModel(C=1.0, U=0.05), 20.0, 6.0) <= 45
    assert minutes_to_cool(RCModel(C=1.0, U=0.5), 20.0, 6.0) == 0


def test_typical_outdoor_is_the_median_around_that_time():
    from custom_components.roommind.services.schedule_suggestions import typical_outdoor

    today = dt_util.now().date()
    rows = []
    for back, outdoor in ((1, 4.0), (2, 6.0), (3, 30.0), (20, -10.0)):
        day = dt_util.start_of_local_day() - timedelta(days=back)
        rows.append({"timestamp": (day + timedelta(hours=22, minutes=10)).timestamp(), "outdoor_temp": outdoor})
        rows.append({"timestamp": (day + timedelta(hours=12)).timestamp(), "outdoor_temp": 50.0})
    assert typical_outdoor(rows, 22 * 60, today) == 6.0
    assert typical_outdoor([], 22 * 60, today) is None
