"""The Stromnetz Graz integration."""
from __future__ import annotations

import asyncio
import logging
import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.const import (
    CONF_USERNAME,
    CONF_PASSWORD,
)

from sngraz import StromNetzGraz, InvalidLogin
from .const import DOMAIN

# --- Fix: readingsAvailableSince nicht auf volle Stunde abrunden (sonst HTTP 400) ---
import datetime as _dt
from sngraz.sngraz import SNGrazMeter as _SNGrazMeter

async def _fixed_get_first_reading_date(self):
    if not self._first_reading_date:
        resp = await self._sn_inst._sn.query(
            "getMeterReadingMetaData", {"meterPointId": self.id}
        )
        if resp is None:
            _LOGGER.error("Could not get meter meta data: API query failed")
            return None
        self._first_reading_date = _dt.datetime.fromisoformat(
            resp.get("readingsAvailableSince")
        ).replace(tzinfo=self._sn_inst._sn.time_zone)
    return self._first_reading_date

_SNGrazMeter._get_first_reading_date = _fixed_get_first_reading_date
# --- Ende Fix ---

PLATFORMS = [Platform.SENSOR]
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Stromnetz Graz from a config entry."""

    conn = StromNetzGraz(entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD])

    hass.data[DOMAIN] = conn

    try:
        await conn.authenticate()
    except asyncio.TimeoutError as err:
        raise ConfigEntryNotReady from err
    except aiohttp.ClientError as err:
        _LOGGER.error("Error connecting: %s ", err)
        return False
    except InvalidLogin as err:
        _LOGGER.error("Invalid Auth: %s", err)
        return False
    except Exception as exp:
        _LOGGER.error("Failed to login. %s", exp)
        return False

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_update_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Update options."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await hass.data[DOMAIN].close_connection()

    return unload_ok
