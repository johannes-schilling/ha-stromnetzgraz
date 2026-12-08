"""Support for StromNetz Graz sensors."""
from __future__ import annotations

import asyncio
from datetime import timedelta, datetime, timezone
import logging
import pandas
import numpy

import aiohttp

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
try:  # Fix: newer Home Assistant requires mean_type / unit_class in metadata
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # older Home Assistant
    StatisticMeanType = None
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    UnitOfEnergy,
    CONF_BASE,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import PlatformNotReady
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from sngraz import SNGrazMeter, SNGrazInstallation
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

ICON = "mdi:lightning-bolt-circle"
SCAN_INTERVAL = timedelta(hours=6)
MIN_TIME_BETWEEN_UPDATES = timedelta(hours=6)
PARALLEL_UPDATES = 0


SENSORS: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="lastMeterConsumption",
        name="Meter Consumption",
        icon="mdi:lightning-bolt-circle",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="lastMeterReading",
        name="Meter Reading",
        icon="mdi:meter-electric",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the StromNetz Graz sensor."""

    conn = hass.data[DOMAIN]

    entities: list[SNGrazSensor] = []

    base_readings = entry.data.get(CONF_BASE)
    if not base_readings:
        base_readings = {}

    # This fills in all installations and meters
    try:
        await conn.update_info()
    except asyncio.TimeoutError as err:
        _LOGGER.error("Timeout connecting to API: %s ", err)
        raise PlatformNotReady() from err
    except aiohttp.ClientError as err:
        _LOGGER.error("Error connecting to API: %s ", err)
        raise PlatformNotReady() from err

    for installation in conn.get_installations():
        _LOGGER.debug(f"Got installation {installation._installation_id}")
        coordinator: SNGrazDataCoordinator | None = None

        for meter in installation.get_meters():
            _LOGGER.debug(f"Got meter {meter.id}")
            if str(meter.id) not in base_readings:
                # Fix: some meters deliver no meter readings (MR) at all, only
                # consumption values. Fall back to 0 = consumption-only mode.
                if (base_reading := await meter.get_first_reading()) is None:
                    _LOGGER.warning(
                        "no meter reading (MR) available for %s, using consumption values only",
                        meter.id,
                    )
                    base_reading = 0
                base_readings[str(meter.id)] = base_reading

                data = {**entry.data, CONF_BASE: base_readings}
                hass.config_entries.async_update_entry(entry, data=data)

            if coordinator is None:
                _LOGGER.debug(f"creating new coordinator")
                coordinator = SNGrazDataCoordinator(hass, installation)
            for entity_description in SENSORS:
                _LOGGER.debug(f"adding entity")
                entities.append(
                    SNGrazSensor(meter, installation, coordinator, entity_description)
                )

    async_add_entities(entities, True)


class SNGrazSensor(SensorEntity, CoordinatorEntity["SNGrazDataCoordinator"]):
    """Representation of a Stromnetz Graz sensor (= meter)."""

    def __init__(
        self,
        meter: SNGrazMeter,
        installation: SNGrazInstallation,
        coordinator: SNGrazDataCoordinator,
        entity_description: SensorEntityDescription,
    ):
        """Initialize the sensor."""
        super().__init__(coordinator=coordinator)

        self._meter: SNGrazMeter = meter
        self._installation: SNGrazInstallation = installation

        self.entity_description = entity_description
        self._attr_unique_id = f"{self._installation.customer_id}_{self._meter.id}_{self.entity_description.key}"
        self._attr_name = f"{entity_description.name} {self._meter.id}"
        self._device_name = self._meter._short_name

    @property
    def native_value(self):
        """Return the value of the sensor."""
        return getattr(self._meter, self.entity_description.key)

    @property
    def device_info(self):
        """Return the device_info of the device."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._meter.id)},
            name=self._device_name,
            manufacturer="Stromnetz Graz",
        )


class SNGrazDataCoordinator(DataUpdateCoordinator):
    """Handle Stromnetz Graz data and insert statistics."""

    def __init__(self, hass, installation: SNGrazInstallation):
        """Initialize the data handler."""
        super().__init__(
            hass,
            _LOGGER,
            name="Stromnetz Graz Sensor",
            update_interval=timedelta(hours=1),
        )
        self._installation: SNGrazInstallation = installation

    async def _async_update_data(self):
        """Update data via API."""
        await self._installation.fetch_consumption_data()
        await self._insert_statistics()

    async def _insert_statistics(self):
        """Insert statistics (Fix: built from summed consumption values, no meter reading needed)."""
        for meter in self._installation.get_meters():
            if not meter._data:
                continue

            statistic_id = f"{DOMAIN}:energy_consumption_{meter.id}"

            last_stats = await get_instance(self.hass).async_add_executor_job(
                get_last_statistics, self.hass, 1, statistic_id, True, {"sum"}
            )
            if not last_stats:
                _LOGGER.info(
                    f"first time for {meter._short_name}, trying to get up to five years"
                )
                _data = await meter.get_historic_data(5 * 365)
                _sum = 0.0
                last_time = None
            else:
                _data = meter._data
                last = last_stats[statistic_id][0]
                _sum = float(last.get("sum") or 0.0)
                last_time = last["start"]
                if isinstance(last_time, (int, float)):
                    last_time = datetime.fromtimestamp(last_time, tz=timezone.utc)
                elif last_time.tzinfo is None:
                    last_time = last_time.replace(tzinfo=timezone.utc)

            if not _data:
                continue
            df = pandas.DataFrame(_data)
            if "CONSUMP" not in df.columns:
                _LOGGER.warning(f"no consumption values for {meter._short_name}")
                continue

            # A reading at 9:00 belongs to the 8:00-9:00 hour
            df["readTime"] = df["readTime"] - timedelta(seconds=1)
            df["CONSUMP"] = pandas.to_numeric(df["CONSUMP"], errors="coerce")
            grouped = df.groupby(pandas.Grouper(freq="h", key="readTime"))["CONSUMP"]
            hourly = pandas.DataFrame({"sum": grouped.sum(min_count=1), "count": grouped.count()}).dropna()

            # quarter-hourly meters: only take complete hours (4 values),
            # otherwise a half-filled hour would be frozen in the statistics
            needed = 4 if meter._opt_state == "OptIn" else 1

            statistics = []
            for start, row in hourly.iterrows():
                if row["count"] < needed:
                    continue
                start = start.to_pydatetime().replace(minute=0, second=0, microsecond=0)
                if start.tzinfo is None:
                    start = start.replace(tzinfo=timezone.utc)
                if last_time is not None and start <= last_time:
                    continue
                consump = float(row["sum"])
                _sum += consump
                statistics.append(StatisticData(start=start, state=consump, sum=_sum))

            metadata = StatisticMetaData(
                has_mean=False,
                has_sum=True,
                name=f"{meter._short_name} Consumption",
                source=DOMAIN,
                statistic_id=statistic_id,
                unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            )
            if StatisticMeanType is not None:
                metadata["mean_type"] = StatisticMeanType.NONE
                metadata["unit_class"] = "energy"
            _LOGGER.info(f"adding {len(statistics)} entries to {statistic_id}")
            async_add_external_statistics(self.hass, metadata, statistics)
