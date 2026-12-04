"""The top-level object for an E3/DC home power station."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

from modbus_connection import (
    IllegalDataAddressError,
    IllegalFunctionError,
    ModbusExceptionError,
    ModbusTimeoutError,
)
from modbus_connection.model import Component, Device, Raw, read_optional

from .control import (
    BatteryControl,
    BatteryLimits,
    ControlState,
    GridControl,
    GridStatus,
    InverterModeControl,
)
from .enums import PowerMeterType
from .errors import NotAnE3dcError
from .identity import Identity
from .inverter import (
    INVERTER_COUNT,
    INVERTER_STRIDE,
    Inverter,
    Inverters,
    inverter_registers,
)
from .meters import PowerMeters, WidePowerMeters
from .model import UpdateReport
from .power import DcStrings, PowerFlows
from .wallbox import Wallboxes

if TYPE_CHECKING:
    from modbus_connection import ModbusUnit

_LOGGER = logging.getLogger(__name__)

# The manual allows at most 10 requests per second.
MESSAGE_SPACING = 0.1

# The 32-bit meters come before the 16-bit ones, so that both are marked
# fresh when the 16-bit block's listeners run.
READINGS = (
    "power",
    "dc_strings",
    "wallboxes",
    "wide_power_meters",
    "power_meters",
    "grid_status",
    "inverter_mode_control",
    "battery_limits",
    "inverters",
)
SETTINGS = ("grid_control", "battery_control")


@dataclass(frozen=True, slots=True)
class PowerMeterReading:
    """One meter slot, with the 32-bit phase powers where the device has them."""

    number: int
    meter_type: PowerMeterType | None
    power_l1: int | None
    power_l2: int | None
    power_l3: int | None

    @property
    def is_installed(self) -> bool:
        """Whether a meter is configured in this slot."""
        return self.meter_type not in (None, PowerMeterType.NOT_USED)


class E3dcPowerStation(Device):
    """An E3/DC home power station in Simple Mode, reached through a ``ModbusUnit``."""

    def __init__(self, unit: ModbusUnit, *, timeout: float | None = None) -> None:
        """Set up the sub-systems."""
        super().__init__(unit)
        if timeout is not None:
            unit.require_timeout(timeout)
        unit.set_message_spacing(MESSAGE_SPACING)

        self.identity = Identity(unit)
        self.power = PowerFlows(unit)
        self.dc_strings = DcStrings(unit)
        self.wallboxes = Wallboxes(unit)
        self.power_meters = PowerMeters(unit)

        # Filled in by setup when this device's firmware serves them.
        self.wide_power_meters: WidePowerMeters | None = None
        self.grid_status: GridStatus | None = None
        self.grid_control: GridControl | None = None
        self.battery_control: BatteryControl | None = None
        self.inverter_mode_control: InverterModeControl | None = None
        self.battery_limits: BatteryLimits | None = None
        self.inverters: Inverters | None = None
        # Whether any inverter slot answered, so the firmware has the block
        self._inverter_block_served = False

        self._setup_lock = asyncio.Lock()
        self._wide_meters_fresh = False
        self._control_state = ControlState()
        self._stop_watching_connection = unit.on_connection_lost(self._forget_setpoints)

    @classmethod
    async def async_detect(
        cls, unit: ModbusUnit, *, timeout: float | None = None
    ) -> Self:
        """Build the device, read its identity and settle which blocks it serves.

        Raises ``NotAnE3dcError`` when the device is not in E3DC mode. A device
        whose setup fails is closed before the error is raised.
        """
        device = cls(unit, timeout=timeout)
        try:
            await device.async_ensure_setup()
        except BaseException:
            device.close()
            raise
        return device

    def close(self) -> None:
        """Stop listening to the unit's connection, for a device no longer used."""
        self._stop_watching_connection()

    @property
    def serial_number(self) -> str | None:
        """The serial number, once the identity block has been read."""
        return self.identity.serial_number

    @property
    def model(self) -> str | None:
        """The model name, once the identity block has been read."""
        return self.identity.model

    @property
    def readings_components(self) -> tuple[str, ...]:
        """Reading component names this device polls; partial before setup."""
        return tuple(name for name in READINGS if getattr(self, name) is not None)

    @property
    def settings_components(self) -> tuple[str, ...]:
        """Settings component names this device polls; empty before setup."""
        return tuple(name for name in SETTINGS if getattr(self, name) is not None)

    @property
    def power_meter_readings(self) -> dict[int, PowerMeterReading]:
        """All eight meter slots, keyed by slot.

        The 32-bit phase powers win only when they refreshed in the last poll
        that read them. The 16-bit values and the meter types are from the
        last poll the 16-bit block answered.
        """
        readings: dict[int, PowerMeterReading] = {}
        for number, narrow in enumerate(self.power_meters.meters):
            powers = (narrow.power_l1, narrow.power_l2, narrow.power_l3)
            if self.wide_power_meters is not None and self._wide_meters_fresh:
                wide = self.wide_power_meters.meters[number]
                wide_powers = (wide.power_l1, wide.power_l2, wide.power_l3)
                if None not in wide_powers:
                    powers = wide_powers
            readings[number] = PowerMeterReading(number, narrow.meter_type, *powers)
        return readings

    async def async_ensure_setup(self) -> None:
        """Run setup once, even when several polls start at the same time."""
        async with self._setup_lock:
            await super().async_ensure_setup()

    async def _async_setup(self) -> None:
        """Check the magic value and settle which optional blocks the firmware has."""
        if self.identity.magic is None:
            await self._async_read_identity()
        elif not self.identity.is_e3dc:
            raise NotAnE3dcError(self.identity.magic)

        unit = self.modbus_unit
        self.wide_power_meters = await self._async_probe(WidePowerMeters(unit))
        if self.wide_power_meters is not None:
            self._wide_meters_fresh = True
            self.wide_power_meters.add_update_listener(self._note_wide_meters_fresh)
        self.grid_status = await self._async_probe(GridStatus(unit))
        # The control components share one state, which must be in place
        # before the probe reads the feed-in limit into it
        grid_control = GridControl(unit)
        battery_control = BatteryControl(unit)
        battery_limits = BatteryLimits(unit)
        for component in (grid_control, battery_control, battery_limits):
            component.state = self._control_state
        self.grid_control = await self._async_probe(grid_control)
        self.battery_control = await self._async_probe(battery_control)
        self.inverter_mode_control = await self._async_probe(InverterModeControl(unit))
        self.battery_limits = await self._async_probe(battery_limits)
        if (
            self.battery_limits is not None
            and not self.battery_limits.full_charge_energy
        ):
            # Some firmware answers the block, but only with zeros
            _LOGGER.info(
                "Power station %s reports no battery capacity in BatteryLimits "
                "(registers 40203-40210), so it is not polled",
                self.serial_number,
            )
            self.battery_limits = None
        await self._async_find_inverters()
        _LOGGER.debug(
            "Power station %s, model %s, firmware %s; readings: %s; settings: %s",
            self.serial_number,
            self.model,
            self.identity.firmware_release,
            ", ".join(self.readings_components),
            ", ".join(self.settings_components) or "nothing",
        )

    async def _async_probe[C: Component](self, component: C) -> C | None:
        """Read an optional block once, or log that the firmware lacks it."""
        if (found := await read_optional(component)) is None:
            ranges = ", ".join(
                f"{low + 1}-{high + 1}" for low, high in component.register_ranges or ()
            )
            _LOGGER.info(
                "Power station %s refuses %s (registers %s), so it is not polled",
                self.serial_number,
                type(component).__name__,
                ranges or "as declared",
            )
        return found

    async def _async_read_identity(self) -> None:
        """Read the identity block, or raise ``NotAnE3dcError`` for a foreign device."""
        try:
            await self.identity.async_update(notify=False)
        except (IllegalDataAddressError, IllegalFunctionError) as err:
            # A device in SunSpec mode refuses the identity block
            raise NotAnE3dcError(None) from err
        if not self.identity.is_e3dc:
            raise NotAnE3dcError(self.identity.magic)

    async def _async_find_inverters(self) -> None:
        """Keep slot 0 and every additional inverter slot with an inverter.

        Until a slot answers, only a refusal means a slot is absent. After
        that, any refusal or timeout of a slot means it is absent for now.
        """
        found: dict[int, Inverter] = {}
        for number in range(INVERTER_COUNT):
            absent: tuple[type[Exception], ...] = (
                (ModbusExceptionError, ModbusTimeoutError)
                if self._inverter_block_served
                else (IllegalDataAddressError, IllegalFunctionError)
            )
            inverter = await self._async_read_inverter_slot(
                number, absent, logging.INFO
            )
            if inverter is None:
                continue
            self._inverter_block_served = True
            if self._has_inverter(number, inverter, logging.INFO):
                found[number] = inverter
        self._set_inverters(found)

    async def async_find_inverters(self) -> bool:
        """Look again at the inverter slots that ``inverters`` leaves out.

        Returns whether ``inverters`` changed. Does nothing on firmware that
        refused every inverter slot during setup.
        """
        await self.async_ensure_setup()
        if not self._inverter_block_served:
            return False
        found: dict[int, Inverter] = {}
        for number in range(INVERTER_COUNT):
            if number in (self.inverters or {}):
                continue
            inverter = await self._async_read_inverter_slot(
                number, (ModbusExceptionError, ModbusTimeoutError), logging.DEBUG
            )
            if inverter is not None and self._has_inverter(
                number, inverter, logging.DEBUG
            ):
                found[number] = inverter
        # Merge into the current slots, which an overlapping rescan may have changed
        current = dict(self.inverters or {})
        added = {n: inverter for n, inverter in found.items() if n not in current}
        if added:
            self._set_inverters(current | added)
        return bool(added)

    async def _async_read_inverter_slot(
        self, number: int, absent: tuple[type[Exception], ...], level: int
    ) -> Inverter | None:
        """Read one inverter slot, or ``None`` if it raises one of ``absent``."""
        inverter = Inverter(self.modbus_unit, base_offset=number * INVERTER_STRIDE)
        try:
            await inverter.async_update()
        except absent as err:
            registers = inverter_registers(number)
            _LOGGER.log(
                level,
                "Power station %s refuses inverter slot %d (registers %d-%d): %s",
                self.serial_number,
                number,
                registers[0],
                registers[-1],
                err,
            )
            return None
        return inverter

    def _has_inverter(self, number: int, inverter: Inverter, level: int) -> bool:
        """Whether a slot that answered holds an inverter.

        Slot 0 is the device's own inverter. An empty additional slot may
        answer with zeros, so it counts once it reports a grid voltage.
        """
        if number == 0 or inverter.is_connected:
            return True
        _LOGGER.log(
            level,
            "Power station %s reports no grid voltage on inverter slot %d, "
            "so it is not polled",
            self.serial_number,
            number,
        )
        return False

    def _set_inverters(self, found: dict[int, Inverter]) -> None:
        """Poll the ``found`` inverter slots from now on."""
        self.inverters = (
            Inverters(self.modbus_unit, dict(sorted(found.items()))) if found else None
        )

    def _forget_setpoints(self) -> None:
        """Forget every setpoint, because the device may have dropped them."""
        self._control_state.clear_battery()
        if self.grid_control is not None:
            self.grid_control.clear_setpoints()

    def _note_wide_meters_fresh(self) -> None:
        """Mark the 32-bit meter values fresh, before any other listener runs."""
        self._wide_meters_fresh = True

    async def async_poll(
        self, names: Iterable[str], report: UpdateReport | None = None
    ) -> UpdateReport:
        """Poll ``names``, forgetting first whether the 32-bit meters were fresh."""
        names = tuple(names)
        if "wide_power_meters" in names:
            self._wide_meters_fresh = False
        return await super().async_poll(names, report)

    async def async_update_readings(self) -> UpdateReport:
        """Refresh what the device measures and reports on its own.

        That is the power flows, DC strings, wallboxes, power meters, the power
        output and inverter mode status, the battery limits and the inverters.
        """
        await self.async_ensure_setup()
        return await self.async_poll(READINGS)

    async def async_update_settings(self) -> UpdateReport:
        """Refresh the feed-in limit, the failsafe timeouts and the 40199 flag.

        These change only when something writes them.
        """
        await self.async_ensure_setup()
        return await self.async_poll(SETTINGS)

    async def async_update(self) -> UpdateReport:
        """Refresh readings and settings together in one report."""
        await self.async_ensure_setup()
        return await self.async_poll((*READINGS, *SETTINGS))

    async def async_read_raw(self, names: Iterable[str] | None = None) -> Raw:
        """Every register this device reads, undecoded, for diagnostics."""
        if names is None:
            names = ("identity", *READINGS, *SETTINGS)
        return await super().async_read_raw(names)
