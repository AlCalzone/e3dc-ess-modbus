from __future__ import annotations

import asyncio
import logging

import pytest
from modbus_connection import (
    IllegalDataAddressError,
    IllegalDataValueError,
    ModbusConnectionError,
    ModbusTimeoutError,
    ServerDeviceFailureError,
)
from modbus_connection.mock import MockModbusConnection, MockModbusUnit

from e3dc_ess_modbus import (
    E3dcError,
    E3dcPowerStation,
    EmergencyPowerStatus,
    EmsStatus,
    InverterMode,
    Inverters,
    NotAnE3dcError,
    PowerMeterType,
    SgReadyStatus,
    WallboxControl,
)
from e3dc_ess_modbus.inverter import inverter_registers
from e3dc_ess_modbus.model import register

from .conftest import FIRMWARE, MODEL, SERIAL, connect_inverter, seed


async def test_detect_reads_the_identity(mock_modbus_unit: MockModbusUnit) -> None:
    seed(mock_modbus_unit)
    station = await E3dcPowerStation.async_detect(mock_modbus_unit)

    assert station.serial_number == SERIAL
    assert station.model == MODEL
    assert station.identity.manufacturer == "HagerEnergy GmbH"
    assert station.identity.firmware_release == FIRMWARE
    assert station.identity.modbus_version == "2.3"
    assert station.identity.register_count == 210


async def test_detect_rejects_a_device_without_the_magic(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    seed(mock_modbus_unit, {40001: 0x5375})  # the first SunSpec word
    with pytest.raises(NotAnE3dcError, match="0x5375"):
        await E3dcPowerStation.async_detect(mock_modbus_unit)


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        pytest.param(IllegalDataAddressError(), NotAnE3dcError, id="not_e3dc"),
        pytest.param(ModbusConnectionError(), ModbusConnectionError, id="link_down"),
    ],
)
async def test_detect_closes_a_device_whose_setup_fails(
    mock_modbus_unit: MockModbusUnit,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    raised: type[Exception],
) -> None:
    closed: list[E3dcPowerStation] = []
    close = E3dcPowerStation.close

    def record_close(station: E3dcPowerStation) -> None:
        closed.append(station)
        close(station)

    monkeypatch.setattr(E3dcPowerStation, "close", record_close)
    mock_modbus_unit.fail_read(register(40001), error)

    with pytest.raises(raised):
        await E3dcPowerStation.async_detect(mock_modbus_unit)

    assert len(closed) == 1


async def test_setup_rejects_a_device_without_the_magic(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    station = E3dcPowerStation(mock_modbus_unit)
    with pytest.raises(NotAnE3dcError, match="nothing|0x0000"):
        await station.async_update()


async def test_asks_for_the_manuals_request_rate(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    E3dcPowerStation(mock_modbus_unit, timeout=5)

    assert mock_modbus_unit.message_spacing == 0.1
    assert mock_modbus_unit.required_timeout == 5


async def test_power_flows(station: E3dcPowerStation) -> None:
    report = await station.async_update_readings()

    assert report.complete
    power = station.power
    assert power.pv_power == 5321
    assert power.battery_power == -1200
    assert power.house_power == 870
    assert power.grid_power == -600
    assert power.wallbox_power == 11000
    assert power.wallbox_solar_power == 4200
    assert power.autarky == 26
    assert power.self_consumption == 82
    assert power.battery_soc == 87
    assert power.emergency_power_status is EmergencyPowerStatus.INACTIVE
    assert (
        power.ems_status == EmsStatus.EMERGENCY_POWER_READY | EmsStatus.FEED_IN_LIMITED
    )


async def test_dc_strings(station: E3dcPowerStation) -> None:
    await station.async_update_readings()

    assert list(station.dc_strings) == [1, 2, 3]
    first, second, third = station.dc_strings.values()
    assert (first.voltage, first.current, first.power) == (612, 4.5, 2754)
    assert (second.voltage, second.current, second.power) == (598, 4.3, 2571)
    assert (third.voltage, third.current, third.power) == (0, 0, 0)


async def test_wallboxes(station: E3dcPowerStation) -> None:
    await station.async_update_readings()

    [(number, wallbox)] = station.wallboxes.configured.items()
    assert number == 0
    assert wallbox.slot == 0
    assert wallbox.charging_allowed is True
    assert wallbox.solar_mode is True
    assert wallbox.charging_aborted is False
    assert wallbox.charging is True
    assert wallbox.type2_locked is True
    assert wallbox.type2_plugged is True
    assert wallbox.one_phase is False
    assert station.wallboxes.slots[1].available is False


@pytest.mark.parametrize(
    ("number", "name"),
    # In the order the manual lists the bits
    enumerate(
        (
            "available",
            "solar_mode",
            "charging_aborted",
            "charging",
            "type2_locked",
            "type2_plugged",
            "schuko_on",
            "schuko_plugged",
            "schuko_locked",
            "relay_16a_1p",
            "relay_16a_3p",
            "relay_32a_3p",
            "one_phase",
        )
    ),
)
async def test_wallbox_control_bits(
    station: E3dcPowerStation,
    mock_modbus_unit: MockModbusUnit,
    number: int,
    name: str,
) -> None:
    assert WallboxControl[name.upper()] == 1 << number
    mock_modbus_unit.holding[register(40088)] = 1 << number

    await station.async_update_readings()

    wallbox = station.wallboxes.slots[0]
    assert [
        flag.name.lower()
        for flag in WallboxControl
        if flag.name and getattr(wallbox, flag.name.lower())
    ] == [name]


async def test_wallbox_writes_change_only_their_bit(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    await station.async_update_readings()
    wallbox = station.wallboxes.slots[0]

    await wallbox.async_write_charging_allowed(False)
    assert mock_modbus_unit.holding[register(40088)] == 0b0000000111111
    await wallbox.async_write_one_phase(True)
    assert mock_modbus_unit.holding[register(40088)] == 0b1000000111111
    await wallbox.async_write_solar_mode(False)
    assert mock_modbus_unit.holding[register(40088)] == 0b1000000111101


async def test_power_meters_prefer_the_32_bit_powers(
    station: E3dcPowerStation,
) -> None:
    await station.async_update_readings()

    root = station.power_meter_readings[0]
    assert root.meter_type is PowerMeterType.ROOT
    assert root.is_installed
    assert (root.power_l1, root.power_l2, root.power_l3) == (-40000, 150, 100)
    assert not station.power_meter_readings[1].is_installed
    assert station.power_meter_readings[2].meter_type is None
    assert station.wide_power_meters is not None
    assert station.wide_power_meters.sg_ready_status is SgReadyStatus.BLOCKED


async def test_an_unknown_sg_ready_value_is_none(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    seed(mock_modbus_unit)
    mock_modbus_unit.holding[register(40137)] = 0
    station = E3dcPowerStation(mock_modbus_unit)
    await station.async_update_readings()

    assert station.wide_power_meters is not None
    assert station.wide_power_meters.sg_ready_status is None


async def test_power_meters_fall_back_to_16_bits(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    seed(mock_modbus_unit)
    mock_modbus_unit.fail_read(register(40137), IllegalDataAddressError())
    station = E3dcPowerStation(mock_modbus_unit)
    await station.async_update_readings()

    assert station.wide_power_meters is None
    assert "wide_power_meters" not in station.readings_components
    root = station.power_meter_readings[0]
    assert (root.power_l1, root.power_l2, root.power_l3) == (-200, 150, 100)


def test_power_meter_readings_cover_every_slot(station: E3dcPowerStation) -> None:
    assert list(station.power_meter_readings) == list(range(8))


async def test_slot_0_and_connected_inverters_are_polled(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    connect_inverter(mock_modbus_unit, 2)
    await station.async_update_readings()

    assert list(_inverters(station)) == [0, 2]
    assert _inverters(station)[2].voltage_l1 == 230.2
    inverter = _inverters(station)[0]
    assert inverter.is_connected
    assert inverter.apparent_power_l1 == 1800
    assert inverter.active_power_l1 == 1750
    assert inverter.voltage_l1 == 230.1
    assert inverter.current_l1 == 7.83
    assert inverter.frequency == 50.01
    assert inverter.dc_power_1 == 2754
    assert inverter.dc_voltage_1 == 612.0
    assert inverter.dc_current_1 == 4.5


async def test_an_inverter_connected_after_setup_is_found_by_the_rescan(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    await station.async_update_readings()
    connect_inverter(mock_modbus_unit, 1)
    await station.async_update_readings()
    assert list(_inverters(station)) == [0]

    assert await station.async_find_inverters()
    await station.async_update_readings()

    assert list(_inverters(station)) == [0, 1]
    assert _inverters(station)[1].voltage_l1 == 230.2


async def test_a_refused_inverter_slot_is_found_once_it_answers(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    seed(mock_modbus_unit)
    connect_inverter(mock_modbus_unit, 7)
    mock_modbus_unit.fail_read(
        register(inverter_registers(7).start), IllegalDataAddressError()
    )
    station = E3dcPowerStation(mock_modbus_unit)
    await station.async_update_readings()
    assert list(_inverters(station)) == [0]
    assert not await station.async_find_inverters()

    mock_modbus_unit.fail_read(register(inverter_registers(7).start), None)

    assert await station.async_find_inverters()
    assert list(_inverters(station)) == [0, 7]


async def test_the_rescan_reads_only_the_slots_left_out(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    connect_inverter(mock_modbus_unit, 1)
    await station.async_ensure_setup()
    inverters = station.inverters
    mock_modbus_unit.read_events.clear()

    assert not await station.async_find_inverters()

    # Slots 2 to 7, one read each
    assert len(mock_modbus_unit.read_events) == 6
    assert station.inverters is inverters


async def test_overlapping_rescans_keep_each_others_inverters(
    station: E3dcPowerStation,
    mock_modbus_unit: MockModbusUnit,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await station.async_ensure_setup()
    connect_inverter(mock_modbus_unit, 2)
    slot_2 = register(inverter_registers(2).start)
    gate = asyncio.Event()
    paused = asyncio.Event()
    read = mock_modbus_unit.read_holding_registers

    async def pause_first_slot_2_read(address: int, count: int) -> list[int]:
        if address == slot_2 and not paused.is_set():
            paused.set()
            await gate.wait()
        return await read(address, count)

    monkeypatch.setattr(
        mock_modbus_unit, "read_holding_registers", pause_first_slot_2_read
    )
    # The first rescan sees slot 1 empty, then waits at slot 2
    first = asyncio.create_task(station.async_find_inverters())
    await paused.wait()
    connect_inverter(mock_modbus_unit, 1)
    assert await station.async_find_inverters()
    gate.set()

    assert not await first
    assert list(_inverters(station)) == [0, 1, 2]


async def test_a_sleeping_inverter_stays_polled(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    connect_inverter(mock_modbus_unit, 1)
    await station.async_update_readings()

    connect_inverter(mock_modbus_unit, 1, voltage=0)
    await station.async_update_readings()

    assert list(_inverters(station)) == [0, 1]
    assert not _inverters(station)[1].is_connected


async def test_battery_limits(station: E3dcPowerStation) -> None:
    await station.async_update_readings()

    limits = station.battery_limits
    assert limits is not None
    assert limits.max_charge_power == 9000
    assert limits.max_discharge_power == -9000
    assert limits.remaining_energy == 7800
    assert limits.full_charge_energy == 10500


async def test_zeroed_battery_limits_are_not_polled(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    # Seen on an E3/DC one with firmware H20_2026_44
    seed(mock_modbus_unit)
    seed(mock_modbus_unit, {40202: [1, 0], 40204: [0, 0], 40206: [0, 0], 40208: [0, 0]})
    station = E3dcPowerStation(mock_modbus_unit)
    report = await station.async_update()

    assert report.complete
    assert station.battery_limits is None
    assert "battery_limits" not in station.readings_components


async def test_settings(station: E3dcPowerStation) -> None:
    report = await station.async_update_settings()

    assert report.updated == {"grid_control", "battery_control"}
    grid = station.grid_control
    battery = station.battery_control
    assert grid is not None
    assert battery is not None
    assert grid.feed_in_limit == 5000
    assert grid.active_power_failsafe_timeout == 30
    assert grid.reactive_power_failsafe_timeout == 45
    assert battery.remote_control_disabled is False


async def test_device_driven_status_is_a_reading(station: E3dcPowerStation) -> None:
    report = await station.async_update_readings()

    assert {"grid_status", "inverter_mode_control"} <= report.updated
    status = station.grid_status
    mode = station.inverter_mode_control
    assert status is not None
    assert mode is not None
    assert status.power_output_ready is True
    assert mode.inverter_mode is InverterMode.IDLE_OFF_GRID_POWER_SAVE


async def test_settings_never_read_write_only_registers(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    await station.async_ensure_setup()
    mock_modbus_unit.read_events.clear()
    await station.async_update_settings()

    write_only = {register(n) for n in (*range(40189, 40194), 40195, 40197, 40198)}
    for event in mock_modbus_unit.read_events:
        read = set(range(event.address, event.address + event.count))
        assert not read & write_only


async def test_old_firmware_has_no_control_blocks(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    seed(mock_modbus_unit)
    for index in (40186, 40199, 40200, 40202):
        mock_modbus_unit.fail_read(register(index), IllegalDataAddressError())
    station = E3dcPowerStation(mock_modbus_unit)
    report = await station.async_update()

    assert report.complete
    assert station.settings_components == ()
    assert "battery_limits" not in station.readings_components


@pytest.mark.parametrize(
    ("refused", "settings", "readings"),
    [
        pytest.param(
            (40200,),
            ("grid_control", "battery_control"),
            ("battery_limits",),
            id="battery_control_without_inverter_mode",
        ),
        pytest.param(
            (40199, 40200),
            ("grid_control",),
            ("battery_limits",),
            id="battery_limits_without_battery_control",
        ),
        pytest.param(
            (40202,),
            ("grid_control", "battery_control"),
            ("inverter_mode_control",),
            id="battery_control_without_battery_limits",
        ),
    ],
)
async def test_partial_firmware(
    mock_modbus_unit: MockModbusUnit,
    refused: tuple[int, ...],
    settings: tuple[str, ...],
    readings: tuple[str, ...],
) -> None:
    seed(mock_modbus_unit)
    for index in refused:
        mock_modbus_unit.fail_read(register(index), IllegalDataAddressError())
    station = E3dcPowerStation(mock_modbus_unit)
    report = await station.async_update()

    assert report.complete
    assert station.settings_components == settings
    assert set(readings) <= set(station.readings_components)


async def test_a_failed_component_keeps_the_rest(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    await station.async_update_readings()
    mock_modbus_unit.fail_read(register(40105), IllegalDataAddressError())
    report = await station.async_update_readings()

    assert set(report.failed) == {"power_meters"}
    assert "power" in report.updated


async def test_a_dead_link_raises(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    await station.async_update_readings()
    mock_modbus_unit.fail_requests(ModbusConnectionError())
    with pytest.raises(ModbusConnectionError):
        await station.async_update_readings()


async def test_a_silent_device_raises(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    await station.async_update_readings()
    mock_modbus_unit.fail_requests(ModbusTimeoutError())
    with pytest.raises(ModbusTimeoutError):
        await station.async_update_readings()


async def test_a_poll_costs_one_read_per_block(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    await station.async_ensure_setup()
    mock_modbus_unit.read_events.clear()
    await station.async_update_readings()

    # power, DC strings, wallboxes, meters, wide meters, grid status, inverter
    # mode, battery limits, and the device's own inverter
    assert len(mock_modbus_unit.read_events) == 9


async def test_raw_dump_covers_every_component(
    station: E3dcPowerStation,
) -> None:
    raw = await station.async_read_raw()

    holding = raw["holding"]
    for index in (40001, 40068, 40088, 40096, 40105, 40137, 40186, 40199, 40202, 41000):
        assert register(index) in holding


def _inverters(station: E3dcPowerStation) -> Inverters:
    assert station.inverters is not None
    return station.inverters


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(IllegalDataAddressError(), id="refused"),
        pytest.param(ModbusTimeoutError(), id="timeout"),
    ],
)
async def test_stale_32_bit_meter_values_lose(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit, error: Exception
) -> None:
    await station.async_update_readings()
    assert station.power_meter_readings[0].power_l1 == -40000

    mock_modbus_unit.fail_read(register(40137), error)
    report = await station.async_update_readings()

    assert "wide_power_meters" in report.failed
    assert station.power_meter_readings[0].power_l1 == -200


async def test_concurrent_polls_set_up_once(
    station: E3dcPowerStation, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    setup = station._async_setup

    async def counted() -> None:
        nonlocal calls
        calls += 1
        # Let the other poll run while this setup is in progress
        await asyncio.sleep(0)
        await setup()

    monkeypatch.setattr(station, "_async_setup", counted)
    await asyncio.gather(
        station.async_update_readings(), station.async_update_settings()
    )

    assert calls == 1


async def test_detect_maps_a_refused_identity_to_not_an_e3dc(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    mock_modbus_unit.fail_read(register(40001), IllegalDataAddressError())
    with pytest.raises(NotAnE3dcError) as err:
        await E3dcPowerStation.async_detect(mock_modbus_unit)

    assert err.value.magic is None
    assert isinstance(err.value, E3dcError)


async def test_leaves_the_timeout_alone_without_one(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    E3dcPowerStation(mock_modbus_unit)

    assert mock_modbus_unit.required_timeout is None


async def test_an_inverter_can_disconnect(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    await station.async_update_readings()
    assert _inverters(station)[0].is_connected

    seed(mock_modbus_unit, {41018: 0, 41019: 0, 41020: 0})
    await station.async_update_readings()

    assert not _inverters(station)[0].is_connected


async def test_a_middle_inverter_slot_refusing_keeps_the_others(
    mock_modbus_unit: MockModbusUnit, caplog: pytest.LogCaptureFixture
) -> None:
    seed(mock_modbus_unit)
    for slot in range(1, 8):
        connect_inverter(mock_modbus_unit, slot)
    mock_modbus_unit.fail_read(
        register(inverter_registers(3).start), IllegalDataAddressError()
    )
    station = E3dcPowerStation(mock_modbus_unit)
    with caplog.at_level(logging.INFO):
        await station.async_update_readings()

    assert list(_inverters(station)) == [0, 1, 2, 4, 5, 6, 7]
    assert "refuses inverter slot 3 (registers 41102-41135)" in caplog.text


async def test_no_inverter_slot_answering(mock_modbus_unit: MockModbusUnit) -> None:
    seed(mock_modbus_unit)
    for slot in range(8):
        mock_modbus_unit.fail_read(
            register(inverter_registers(slot).start), IllegalDataAddressError()
        )
    station = E3dcPowerStation(mock_modbus_unit)
    report = await station.async_update_readings()

    assert station.inverters is None
    assert "inverters" not in station.readings_components
    assert report.complete
    mock_modbus_unit.read_events.clear()
    assert not await station.async_find_inverters()
    assert not mock_modbus_unit.read_events


async def test_a_zero_timeout_is_passed_through(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    E3dcPowerStation(mock_modbus_unit, timeout=0)

    assert mock_modbus_unit.required_timeout == 0


async def test_detect_settles_the_optional_blocks(
    mock_modbus_unit: MockModbusUnit,
) -> None:
    seed(mock_modbus_unit)
    station = await E3dcPowerStation.async_detect(mock_modbus_unit)

    assert station.settings_components == ("grid_control", "battery_control")
    assert "battery_limits" in station.readings_components


async def test_a_missing_block_is_logged_at_info(
    mock_modbus_unit: MockModbusUnit, caplog: pytest.LogCaptureFixture
) -> None:
    seed(mock_modbus_unit)
    mock_modbus_unit.fail_read(register(40199), IllegalDataAddressError())
    with caplog.at_level(logging.INFO):
        await E3dcPowerStation.async_detect(mock_modbus_unit)

    assert "refuses BatteryControl (registers 40199-40199)" in caplog.text


async def test_a_failed_wallbox_write_names_the_slot(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    await station.async_update_readings()
    mock_modbus_unit.fail_write(register(40088), IllegalDataValueError())

    with pytest.raises(IllegalDataValueError) as err:
        await station.wallboxes.slots[0].async_write_schuko_on(True)

    assert "writing schuko_on of wallbox 0" in err.value.__notes__


@pytest.mark.parametrize(
    "error",
    [ServerDeviceFailureError(), ModbusTimeoutError()],
    ids=["exception_code_4", "timeout"],
)
async def test_an_additional_slot_failing_otherwise_is_absent(
    mock_modbus_unit: MockModbusUnit, error: Exception
) -> None:
    seed(mock_modbus_unit)
    connect_inverter(mock_modbus_unit, 1)
    mock_modbus_unit.fail_read(register(inverter_registers(1).start), error)
    station = E3dcPowerStation(mock_modbus_unit)
    report = await station.async_update_readings()

    assert 1 not in _inverters(station)
    assert report.complete


async def test_slot_0_timing_out_fails_setup(mock_modbus_unit: MockModbusUnit) -> None:
    seed(mock_modbus_unit)
    mock_modbus_unit.fail_read(register(41000), ModbusTimeoutError())
    station = E3dcPowerStation(mock_modbus_unit)

    with pytest.raises(ModbusTimeoutError):
        await station.async_update_readings()


async def test_public_polls_track_meter_freshness(
    station: E3dcPowerStation, mock_modbus_unit: MockModbusUnit
) -> None:
    await station.async_update_readings()
    mock_modbus_unit.fail_read(register(40137), IllegalDataAddressError())

    await station.async_poll(["wide_power_meters"])

    assert station.power_meter_readings[0].power_l1 == -200


async def test_meter_listeners_see_this_polls_freshness(
    station: E3dcPowerStation,
) -> None:
    await station.async_ensure_setup()
    seen: list[int | None] = []
    for component in (station.wide_power_meters, station.power_meters):
        assert component is not None
        component.add_update_listener(
            lambda: seen.append(station.power_meter_readings[0].power_l1)
        )

    await station.async_update_readings()

    assert seen == [-40000, -40000]


async def test_close_stops_listening_to_the_connection(
    station: E3dcPowerStation, mock_modbus_connection: MockModbusConnection
) -> None:
    await station.async_ensure_setup()
    assert station.battery_control is not None
    await station.battery_control.async_write_battery_power(1000)
    station.close()

    mock_modbus_connection.simulate_connection_lost()

    assert station.battery_control.battery_power_setpoint == 1000
