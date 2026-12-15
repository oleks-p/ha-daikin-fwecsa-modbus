"""The write path: opt-in, range, read-back, no wear, rate limits, consent."""

from __future__ import annotations

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.daikin_fwecsa_modbus.const import EVENT_WRITTEN, WRITE_MIN_INTERVAL
from custom_components.daikin_fwecsa_modbus.registers import Table
from custom_components.daikin_fwecsa_modbus.transport import (
    FwecsaIllegalError,
    FwecsaTransientError,
)


def _gate(entry):
    return entry.runtime_data.coordinator.writes


async def test_off_by_default(hass, fake, setup_integration):
    with pytest.raises(ServiceValidationError, match="writes_disabled|Allow writes"):
        await _gate(setup_integration).async_write("power", 0)
    assert fake.writes == []


async def test_a_number_writes_and_reads_back(hass, fake, writes_on, setup_integration):
    events = []
    hass.bus.async_listen(EVENT_WRITTEN, events.append)
    await hass.services.async_call("number", "set_value",
                                   {"entity_id": "number.fancoil_heating_setpoint", "value": 20.5},
                                   blocking=True)
    await hass.async_block_till_done()
    assert [w[1:] for w in fake.writes] == [("holding", 3, 205)]
    assert hass.states.get("number.fancoil_heating_setpoint").state == "20.5"
    assert events[0].data["old"] == 21.0 and events[0].data["applied"] is True


async def test_a_switch_writes_a_coil(hass, fake, writes_on, setup_integration):
    await hass.services.async_call("switch", "turn_on",
                                   {"entity_id": "switch.fancoil_keyboard_lock"}, blocking=True)
    await hass.async_block_till_done()
    assert [w[1:] for w in fake.writes] == [("coil", 14, 1)]
    assert hass.states.get("switch.fancoil_keyboard_lock").state == "on"


async def test_the_mode_is_a_select_on_coil_1(hass, fake, writes_on, setup_integration):
    state = hass.states.get("select.fancoil_mode")
    assert (state.state, state.attributes["options"]) == ("heating", ["heating", "cooling"])
    await hass.services.async_call("select", "select_option",
                                   {"entity_id": "select.fancoil_mode", "option": "cooling"},
                                   blocking=True)
    await hass.async_block_till_done()
    assert [w[1:] for w in fake.writes] == [("coil", 1, 0)]
    assert hass.states.get("select.fancoil_mode").state == "cooling"
    # With keyboard switching the unit follows the command.
    assert hass.states.get("sensor.fancoil_mode_in_use").state == "cooling"
    assert hass.states.get("climate.fancoil").state == "cool"


async def test_the_same_value_is_not_written(hass, fake, writes_on, setup_integration):
    await _gate(setup_integration).async_write("single_setpoint", 23.0)
    await _gate(setup_integration).async_write("power", 1)
    assert fake.writes == []


async def test_range_and_step(hass, fake, writes_on, setup_integration):
    gate = _gate(setup_integration)
    for key, value in (("heating_setpoint", 45), ("heating_setpoint", 20.05), ("fan_speed", 5)):
        with pytest.raises(ServiceValidationError):
            await gate.async_write(key, value)
    with pytest.raises(ServiceValidationError):
        await gate.async_write("room_temperature", 20)      # an input register
    assert fake.writes == []


async def test_rate_limited(hass, fake, writes_on, setup_integration, freezer):
    gate = _gate(setup_integration)
    await gate.async_write("cooling_setpoint", 25)
    with pytest.raises(HomeAssistantError, match="rate_limited|Too many"):
        await gate.async_write("cooling_setpoint", 26)
    freezer.tick(WRITE_MIN_INTERVAL)
    await gate.async_write("cooling_setpoint", 26)
    assert [w[3] for w in fake.writes] == [250, 260]


async def test_not_applied_names_the_consent_coil(hass, fake, writes_on, setup_integration):
    fake.ignore.add(("coil", 2))                # economy: acknowledged, not kept
    with pytest.raises(HomeAssistantError) as err:
        await _gate(setup_integration).async_write("economy", 1)
    assert err.value.translation_key == "write_not_applied_consent"
    assert err.value.translation_placeholders["consent"] == "master_economy"

    fake.ignore.add(("holding", 6))             # setpoint: its consent coil is on
    with pytest.raises(HomeAssistantError) as err:
        await _gate(setup_integration).async_write("single_setpoint", 22)
    assert err.value.translation_key == "write_not_applied"


# Every write sequence reports its outcome, failures included: a schedule's
# failed write has no one to see the error, so the event is how it is heard.

def _fail(entry, method, error, *, nth=1):
    """Make the nth call of a bus method raise `error` (1 = the first)."""
    bus = entry.runtime_data.coordinator.bus
    real, calls = getattr(bus, method), []

    async def wrapper(*args, **kwargs):
        calls.append(args)
        if len(calls) == nth:
            raise error
        return await real(*args, **kwargs)

    setattr(bus, method, wrapper)


def _illegal():
    return FwecsaIllegalError(Table.HOLDING, 3, 1, 2)


async def test_a_write_taken_is_applied(hass, fake, writes_on, setup_integration):
    events = async_capture_events(hass, EVENT_WRITTEN)
    await _gate(setup_integration).async_write("heating_setpoint", 20.5)
    await hass.async_block_till_done()
    assert len(events) == 1
    data = events[0].data
    assert (data["outcome"], data["applied"], data["read_back"], data["new"]) == (
        "applied", True, 20.5, 20.5)
    assert data["entry_id"] == setup_integration.entry_id


async def test_a_write_read_back_different_is_not_applied(hass, fake, writes_on,
                                                          setup_integration):
    events = async_capture_events(hass, EVENT_WRITTEN)
    fake.ignore.add(("holding", 6))
    with pytest.raises(HomeAssistantError) as err:
        await _gate(setup_integration).async_write("single_setpoint", 22)
    await hass.async_block_till_done()
    assert err.value.translation_key == "write_not_applied"
    assert [(e.data["outcome"], e.data["applied"]) for e in events] == [("not_applied", False)]
    assert events[0].data["read_back"] == 23.0


async def test_a_write_with_no_answer_is_reported_before_the_error(hass, fake, writes_on,
                                                                    setup_integration):
    events = async_capture_events(hass, EVENT_WRITTEN)
    _fail(setup_integration, "write", FwecsaTransientError("timeout"))
    with pytest.raises(HomeAssistantError) as err:
        await _gate(setup_integration).async_write("heating_setpoint", 20.5)
    await hass.async_block_till_done()
    assert err.value.translation_key == "write_failed"
    assert len(events) == 1
    assert (events[0].data["outcome"], events[0].data["read_back"]) == ("no_answer", None)
    assert events[0].data["old"] == 21.0 and events[0].data["applied"] is False


async def test_a_read_back_with_no_answer_is_no_answer(hass, fake, writes_on, setup_integration):
    events = async_capture_events(hass, EVENT_WRITTEN)
    _fail(setup_integration, "read", FwecsaTransientError("timeout"), nth=2)
    with pytest.raises(HomeAssistantError) as err:
        await _gate(setup_integration).async_write("heating_setpoint", 20.5)
    await hass.async_block_till_done()
    assert err.value.translation_key == "write_failed"
    assert len(events) == 1
    data = events[0].data
    assert (data["outcome"], data["read_back"], data["old"], data["applied"]) == (
        "no_answer", None, 21.0, False)


async def test_a_read_before_with_no_answer_is_no_answer(hass, fake, writes_on,
                                                         setup_integration):
    events = async_capture_events(hass, EVENT_WRITTEN)
    _fail(setup_integration, "read", FwecsaTransientError("timeout"))
    with pytest.raises(HomeAssistantError) as err:
        await _gate(setup_integration).async_write("heating_setpoint", 20.5)
    await hass.async_block_till_done()
    assert err.value.translation_key == "write_failed"
    assert fake.writes == []
    assert len(events) == 1
    assert (events[0].data["outcome"], events[0].data["old"]) == ("no_answer", None)


async def test_a_refused_write_is_refused(hass, fake, writes_on, setup_integration):
    events = async_capture_events(hass, EVENT_WRITTEN)
    _fail(setup_integration, "write", _illegal())
    with pytest.raises(HomeAssistantError) as err:
        await _gate(setup_integration).async_write("heating_setpoint", 20.5)
    await hass.async_block_till_done()
    assert err.value.translation_key == "write_refused"
    assert [(e.data["outcome"], e.data["applied"]) for e in events] == [("refused", False)]


async def test_a_write_over_the_limit_is_held_back(hass, fake, writes_on, setup_integration):
    gate = _gate(setup_integration)
    await gate.async_write("cooling_setpoint", 25)
    events = async_capture_events(hass, EVENT_WRITTEN)
    with pytest.raises(HomeAssistantError) as err:
        await gate.async_write("cooling_setpoint", 26)
    await hass.async_block_till_done()
    assert err.value.translation_key == "rate_limited"
    assert len(events) == 1
    data = events[0].data
    assert (data["outcome"], data["applied"], data["read_back"], data["old"], data["new"]) == (
        "held_back", False, None, 25.0, 26.0)
    assert [w[3] for w in fake.writes] == [250]


async def test_no_event_when_already_so_or_invalid(hass, fake, writes_on, setup_integration):
    events = async_capture_events(hass, EVENT_WRITTEN)
    gate = _gate(setup_integration)
    await gate.async_write("single_setpoint", 23.0)             # already so
    with pytest.raises(ServiceValidationError):
        await gate.async_write("heating_setpoint", 45)           # out of range
    with pytest.raises(ServiceValidationError):
        await gate.async_write("room_temperature", 20)           # not writable
    gate.allowed = False
    with pytest.raises(ServiceValidationError):
        await gate.async_write("heating_setpoint", 20.5)         # writes disabled
    await hass.async_block_till_done()
    assert events == []


async def test_the_log_records_failures(hass, fake, writes_on, setup_integration):
    _fail(setup_integration, "write", FwecsaTransientError("timeout"))
    with pytest.raises(HomeAssistantError):
        await _gate(setup_integration).async_write("heating_setpoint", 20.5)
    record = _gate(setup_integration).log[-1]
    assert record["outcome"] == "no_answer" and "entry_id" not in record
