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

# --- Fix 2: auch geschätzte Werte (Estimated) übernehmen, sonst fehlen ganze Tage ---
from sngraz import sngraz as _sngraz_mod

async def _fixed_fetch_data(self, startTime, endTime):
    if self._opt_state == "OptMiddle":
        interval = "Daily"
        endTime = endTime.replace(hour=0, minute=0)
    elif self._opt_state == "OptIn":
        interval = "QuarterHourly"
    else:
        _LOGGER.warning("Meter is neither OptIn (IME) nor OptMiddle (IMS), no data available")
        return None
    if (first_reading := await self._get_first_reading_date()) is None:
        return None
    if startTime < first_reading:
        startTime = first_reading
    payload = {
        "unitOfConsump": "KWH",
        "interval": interval,
        "meterPointId": self.id,
        "fromDate": startTime.isoformat(timespec="milliseconds"),
        "toDate": endTime.isoformat(timespec="milliseconds"),
    }
    if (resp := await self._sn_inst._sn.query("getMeterReading", payload)) is None:
        _LOGGER.error("Could not get meter readings: API query failed")
        return None
    readings = resp.get("readings") or []
    result = []
    for reading in readings:
        res = {}
        for rv in reading.get("readingValues"):
            if rv.get("readingState") not in ("Valid", "Estimated"):
                continue
            if rv.get("value") is None:
                continue
            res[rv.get("readingType")] = rv.get("value")
        if res == {}:
            continue
        d = reading.get("readTime")
        if d.endswith("Z"):
            d = d[:-1] + "+00:00"
        res["readTime"] = _dt.datetime.fromisoformat(d)
        if "CONSUMP" in res and (
            not self._last_consumption_date or res["readTime"] > self._last_consumption_date
        ):
            self._last_consumption_date = res["readTime"]
            self._last_consumption = res["CONSUMP"]
        if "MR" in res and (
            not self._last_reading_date or res["readTime"] > self._last_reading_date
        ):
            self._last_reading_date = res["readTime"]
            self._last_reading = res["MR"]
        result.append(res)
    return result

_SNGrazMeter._fetch_data = _fixed_fetch_data
# --- Ende Fix 2 ---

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
