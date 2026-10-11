"""Toscana Sanità Constants."""

import logging
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.const import Platform

DOMAIN = "toscana_sanita"
LOGGER = logging.getLogger(__package__)

PLATFORMS = [
    Platform.CALENDAR,
]

CONF_CF = "cf"
CONF_NRE = "nre"
CONF_TEAM = "team"
CONF_PHONE = "phone"
CONF_SERVICE = "service"
CONF_DATA = "data"

CONF_FIRST_DATE = "first_date"
CONF_LAST_DATE = "last_date"
CONF_FIRST_TIME = "first_time"
CONF_LAST_TIME = "last_time"
CONF_ADDRESS = "address"
CONF_RANGE_IN_KM = "range_in_km"

STEP_USER = "user"
STEP_SERVICE = "service"
STEP_INIT = "init"

SERVICE_ZEROCODE = "zerocode"
SERVICE_CUP_ONLINE = "cup_online"

EVENT_NEW_CALENDAR_EVENT = f"{DOMAIN}_new_calendar_event"

DEFAULT_REFRESH_INTERVAL = 60  # minutes
DEFEAULT_ZONE_INFO = ZoneInfo("Europe/Rome")


def to_unique_id(data: dict[str, Any]) -> str:
    """Return the first NRE of a config value, as unique id."""
    nre = data[CONF_NRE]
    return nre[0] if isinstance(nre, list) else nre
