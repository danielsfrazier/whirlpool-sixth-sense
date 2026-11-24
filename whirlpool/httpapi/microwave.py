"""Microwave on the HTTP (legacy) API.

Built-in microwaves such as the W9 MWO (``ddm_cooking_bi_mwo_*`` data models)
report the same attribute layout as the HTTP ovens, but with the ``Mwo_``
prefix instead of ``OvenUpperCavity_``. The status codes below were captured
on a real W9 MWO (DDM_COOKING_BI_MWO_SELF_CLEAN_STEAM_TOURMALINE_V2) while
starting, pausing (door opened), resuming and finishing a cycle; codes 1 and 8
come from the W11I MW161 (DDM_COOKING_BI_MWO_SELF_CLEAN_STEAM_INDIGO_V2, #191). Recipes,
hood light color and quiet mode are not exposed by this API, so those parts of
the contract report unsupported.

Over-the-range microwaves (DDM_COOKING_MHC76_V1, e.g. Whirlpool WMH78019HZ, #243)
also report the hood fan and cooktop light as ``Hood_*`` attributes. Built-in
microwaves can report these attributes too (as "0"), so hood support comes from
the data model, not from the attributes. The values were captured from a
WMH78019HZ05 with each level set on the appliance panel.
"""

import logging
from typing import override

import aiohttp

from ..auth import Auth
from ..backendselector import BackendSelector
from ..microwave import (
    HoodFanSpeed,
    HoodLightColor,
    HoodLightLevel,
    MicrowaveCavityState,
    MicrowaveDoorStatus,
    Recipe,
)
from ..microwave import (
    Microwave as BaseMicrowave,
)
from ..types import ApplianceInfo
from .appliance import Appliance
from .oven import KitchenTimer

LOGGER = logging.getLogger(__name__)

ATTR_PREFIX = "Mwo_"

ATTR_CONTROL_LOCK = "Sys_OperationSetControlLock"
ATTR_SABBATH_MODE = "Sys_OperationSetSabbathModeEnabled"
ATTR_TEMP_UNITS = "Sys_DisplaySetTempUnits"

ATTR_STATUS_STATE = ATTR_PREFIX + "OperationStatusState"
ATTR_COOK_TIME_STATE = ATTR_PREFIX + "OperationStatusCookTimeState"
ATTR_DOOR_OPEN = ATTR_PREFIX + "OperationStatusDoorOpen"
ATTR_LIGHT = ATTR_PREFIX + "DisplaySetLightOn"
ATTR_DISPLAY_TEMP = ATTR_PREFIX + "DisplayStatusDisplayTemp"
ATTR_TURNTABLE = ATTR_PREFIX + "CycleSetTurntable"
ATTR_COOK_POWER_WATTS = ATTR_PREFIX + "CycleSetCookPowerWatts"
ATTR_COOK_TIME_SET = ATTR_PREFIX + "TimeSetCookTimeSet"
ATTR_COOK_TIME_REMAINING = ATTR_PREFIX + "TimeStatusCookTimeRemaining"
ATTR_COOK_TIME_ELAPSED = ATTR_PREFIX + "TimeStatusCycleTimeElapsed"
ATTR_ODOMETER = ATTR_PREFIX + "CycleStatusOdometer"
ATTR_SET_OPERATIONS = ATTR_PREFIX + "OperationSetOperations"

ATTR_HOOD_FAN_SPEED = "Hood_OperationSetExhaustFanSpeed"
ATTR_HOOD_LIGHT = "Hood_OperationSetSurfaceLight"

# WMH78019HZ05 (#243): the panel has four fan speeds. "1" and "3" were never
# reported. The top speed maps to Boost because the contract has no
# medium-high step, so the four speeds stay distinct.
HOOD_FAN_SPEED_MAP = {
    "0": HoodFanSpeed.Off,
    "2": HoodFanSpeed.Low,
    "4": HoodFanSpeed.Medium,
    "5": HoodFanSpeed.High,
    "6": HoodFanSpeed.Boost,
}
HOOD_FAN_SPEED_TO_ATTR = {v: k for k, v in HOOD_FAN_SPEED_MAP.items()}

# WMH78019HZ05 (#243): the cooktop light has two levels
HOOD_LIGHT_LEVEL_MAP = {
    "0": HoodLightLevel.Off,
    "2": HoodLightLevel.Low,
    "4": HoodLightLevel.High,
}
HOOD_LIGHT_LEVEL_TO_ATTR = {v: k for k, v in HOOD_LIGHT_LEVEL_MAP.items()}

ATTRVAL_STATE_IDLE = "0"
ATTRVAL_STATE_STARTING = "1"  # starting / preheating
ATTRVAL_STATE_PROGRAMMING = "2"  # cycle being set up, a few seconds before start
ATTRVAL_STATE_COOKING = "4"
# Door open, with or without a cycle in progress: see get_cavity_state()
ATTRVAL_STATE_DOOR_OPEN = "7"
# Waiting for the user, e.g. preheat target reached
ATTRVAL_STATE_WAITING = "8"
ATTRVAL_STATE_COMPLETED = "13"  # shown for a few seconds at the end of a cycle
ATTRVAL_OPERATION_CANCEL = "1"  # same code as the HTTP oven cavity

CAVITY_STATE_MAP = {
    ATTRVAL_STATE_IDLE: MicrowaveCavityState.Idle,
    ATTRVAL_STATE_STARTING: MicrowaveCavityState.Cooking,
    ATTRVAL_STATE_PROGRAMMING: MicrowaveCavityState.Idle,
    ATTRVAL_STATE_COOKING: MicrowaveCavityState.Cooking,
    ATTRVAL_STATE_WAITING: MicrowaveCavityState.Paused,
    ATTRVAL_STATE_COMPLETED: MicrowaveCavityState.Completed,
}

# Cook timer states that mean a cycle is in progress. With the door open (state 7)
# the cook timer tells a paused cycle from an idle microwave. "1" (running) is
# included because the timer can lag behind the door opening.
COOK_TIMER_IN_CYCLE = {"1", "2"}
# Cook timer states that mean no cycle is in progress
COOK_TIMER_NOT_IN_CYCLE = {"0", "3"}

# Same values as the AWS IoT microwave, so callers don't need per-backend handling
COOK_TIMER_STATE_MAP = {
    "0": "stopped",
    "1": "running",
    "2": "paused",
    "3": "completed",
}

# "1" is not mapped: it looks like a panel preference, values stay in Celsius
TEMP_UNITS_MAP = {"0": "C"}


class Microwave(BaseMicrowave, Appliance):
    def __init__(
        self,
        backend_selector: BackendSelector,
        auth: Auth,
        session: aiohttp.ClientSession,
        appliance_info: ApplianceInfo,
        has_hood: bool = False,
    ):
        super().__init__(backend_selector, auth, session, appliance_info)
        # From the data model, so it doesn't depend on the attributes reported
        # (or on the first data fetch succeeding)
        self._has_hood = has_hood

    @override
    def get_cavity_state(self) -> MicrowaveCavityState | None:
        state_raw = self._get_attribute(ATTR_STATUS_STATE)
        if state_raw is None:
            return None
        if state_raw == ATTRVAL_STATE_DOOR_OPEN:
            timer_raw = self._get_attribute(ATTR_COOK_TIME_STATE)
            if timer_raw in COOK_TIMER_IN_CYCLE:
                return MicrowaveCavityState.Paused
            if timer_raw in COOK_TIMER_NOT_IN_CYCLE:
                return MicrowaveCavityState.Idle
            # Missing or unknown timer state: can't tell paused from idle
            LOGGER.debug("Unknown cook timer state with door open: %s", timer_raw)
            return None
        state = CAVITY_STATE_MAP.get(state_raw)
        if state is None:
            LOGGER.debug("Unknown microwave state: %s", state_raw)
        return state

    @override
    def get_door_status(self) -> MicrowaveDoorStatus | None:
        door_open = self.attr_value_to_bool(self._get_attribute(ATTR_DOOR_OPEN))
        if door_open is None:
            return None
        return MicrowaveDoorStatus.Open if door_open else MicrowaveDoorStatus.Closed

    @override
    def get_door_locked(self) -> bool | None:
        return None

    @override
    def get_cavity_light(self) -> bool | None:
        return self.attr_value_to_bool(self._get_attribute(ATTR_LIGHT))

    @override
    async def set_cavity_light(self, on: bool) -> bool:
        return await self.send_attributes({ATTR_LIGHT: self.bool_to_attr_value(on)})

    @override
    def get_display_temperature(self) -> float | None:
        reported_temp = self._get_int_attribute(ATTR_DISPLAY_TEMP)
        if reported_temp is None or reported_temp == 0:
            return None
        # 1/10ths of a degree, like the HTTP ovens
        return reported_temp / 10

    @override
    def get_display_temperature_unit(self) -> str | None:
        return TEMP_UNITS_MAP.get(self._get_attribute(ATTR_TEMP_UNITS) or "")

    @override
    def get_turntable_enabled(self) -> bool | None:
        return self.attr_value_to_bool(self._get_attribute(ATTR_TURNTABLE))

    @override
    def get_active_recipe_id(self) -> str | None:
        return None

    @override
    def get_recipe_execution_state(self) -> str | None:
        return None

    @override
    async def set_cook(
        self,
        recipe: Recipe,
        duration_seconds: int,
        power_level: int | None = None,
    ) -> bool:
        LOGGER.error("Starting a cook cycle is not supported on the HTTP API")
        return False

    @override
    async def stop_cook(self) -> bool:
        return await self.send_attributes(
            {ATTR_SET_OPERATIONS: ATTRVAL_OPERATION_CANCEL}
        )

    @override
    def get_mwo_power_level(self) -> int | None:
        # The HTTP API reports the power in watts, not as a percentage
        return None

    # TODO: add to parent
    def get_cook_power_watts(self) -> int | None:
        return self._get_int_attribute(ATTR_COOK_POWER_WATTS)

    @override
    def get_cook_timer_state(self) -> str | None:
        state_raw = self._get_attribute(ATTR_COOK_TIME_STATE)
        if state_raw is None:
            return None
        state = COOK_TIMER_STATE_MAP.get(state_raw)
        if state is None:
            LOGGER.debug("Unknown microwave cook timer state: %s", state_raw)
        return state

    @override
    def get_cook_timer_total_seconds(self) -> int | None:
        return self._get_int_attribute(ATTR_COOK_TIME_SET)

    @override
    def get_cook_timer_time_complete(self) -> int | None:
        return None

    # TODO: add to parent
    def get_cook_time_remaining(self) -> int | None:
        return self._get_int_attribute(ATTR_COOK_TIME_REMAINING)

    # TODO: add to parent
    def get_cook_time_elapsed(self) -> int | None:
        return self._get_int_attribute(ATTR_COOK_TIME_ELAPSED)

    # TODO: add to parent
    def get_cycle_count(self) -> int | None:
        return self._get_int_attribute(ATTR_ODOMETER)

    # TODO: add to parent
    def get_kitchen_timer(self, timer_id: int = 1) -> KitchenTimer:
        return KitchenTimer(appliance=self, timer_id=timer_id)

    @override
    def get_hood_light_level(self) -> HoodLightLevel | None:
        if not self._has_hood:
            return None
        level_raw = self._get_attribute(ATTR_HOOD_LIGHT)
        if level_raw is None:
            return None
        level = HOOD_LIGHT_LEVEL_MAP.get(level_raw)
        if level is None:
            LOGGER.debug("Unknown hood light level: %s", level_raw)
        return level

    @override
    async def set_hood_light_level(self, level: HoodLightLevel) -> bool:
        if not self.supports_hood_light_level():
            LOGGER.error("This microwave has no hood light")
            return False
        level_raw = HOOD_LIGHT_LEVEL_TO_ATTR.get(level)
        if level_raw is None:
            LOGGER.error("Unsupported hood light level: %s", level)
            return False
        return await self.send_attributes({ATTR_HOOD_LIGHT: level_raw})

    @override
    def get_hood_light_color(self) -> HoodLightColor | None:
        return None

    @override
    async def set_hood_light_color(self, color: HoodLightColor) -> bool:
        LOGGER.error("Hood light color is not supported on the HTTP API")
        return False

    @override
    def get_hood_fan_speed(self) -> HoodFanSpeed | None:
        if not self._has_hood:
            return None
        speed_raw = self._get_attribute(ATTR_HOOD_FAN_SPEED)
        if speed_raw is None:
            return None
        speed = HOOD_FAN_SPEED_MAP.get(speed_raw)
        if speed is None:
            LOGGER.debug("Unknown hood fan speed: %s", speed_raw)
        return speed

    @override
    async def set_hood_fan_speed(self, speed: HoodFanSpeed) -> bool:
        if not self.supports_hood_fan():
            LOGGER.error("This microwave has no hood fan")
            return False
        speed_raw = HOOD_FAN_SPEED_TO_ATTR.get(speed)
        if speed_raw is None:
            LOGGER.error("Unsupported hood fan speed: %s", speed)
            return False
        return await self.send_attributes({ATTR_HOOD_FAN_SPEED: speed_raw})

    @override
    def get_remote_start_enabled(self) -> bool | None:
        return None

    @override
    def get_control_locked(self) -> bool | None:
        return self.attr_value_to_bool(self._get_attribute(ATTR_CONTROL_LOCK))

    @override
    async def set_control_locked(self, on: bool) -> bool:
        return await self.send_attributes(
            {ATTR_CONTROL_LOCK: self.bool_to_attr_value(on)}
        )

    @override
    def get_quiet_mode(self) -> bool | None:
        return None

    @override
    async def set_quiet_mode(self, on: bool) -> bool:
        LOGGER.error("Quiet mode is not supported on the HTTP API")
        return False

    @override
    def get_sabbath_mode(self) -> bool | None:
        return self.attr_value_to_bool(self._get_attribute(ATTR_SABBATH_MODE))

    @override
    async def set_sabbath_mode(self, on: bool) -> bool:
        return await self.send_attributes(
            {ATTR_SABBATH_MODE: self.bool_to_attr_value(on)}
        )

    @override
    def supports_hood_fan(self) -> bool:
        return self._has_hood

    @override
    def supports_hood_light_level(self) -> bool:
        return self._has_hood

    @override
    def supports_hood_light_color(self) -> bool:
        return False

    @override
    def supports_quiet_mode(self) -> bool:
        return False

    @override
    def supports_control_lock(self) -> bool:
        return True

    @override
    def supports_sabbath_mode(self) -> bool:
        return True
