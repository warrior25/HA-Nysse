"""Platform for sensor integration."""

import asyncio
from datetime import datetime, timedelta
import json
import logging
import sqlite3
from typing import Any

from dateutil import parser
from dateutil.parser import ParserError
import isodate

from homeassistant import config_entries
from homeassistant.components.sensor import SensorEntity
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
import homeassistant.util.dt as dt_util

from .const import (
    CONF_LINES,
    CONF_STATION,
    DEFAULT_ICON,
    DOMAIN,
    MAX,
    PLATFORM_NAME,
    REALTIME,
    SERVICE_ALERTS_URL,
    STOP_URL,
    TIMELIMIT,
    TRAM_LINES,
    UPDATE_INTERVAL,
)
from .fetcher import StopTime, get_fetcher
from .network import get

_LOGGER = logging.getLogger(__name__)

# Applies to alerts sensor
SCAN_INTERVAL = timedelta(minutes=5)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Setups sensors from a config entry created in the integrations UI."""
    sensors = []
    config_data = {**config_entry.data, **config_entry.options}

    # Needed up front so the entity name (and entity_id) contain the stop name.
    # Reads the local database only, unless this is the very first run.
    stops = await get_fetcher(hass).get_stops()

    configs = hass.data[DOMAIN]
    if len(configs) > 0 and config_entry.entry_id == next(iter(configs)):
        sensors.append(ServiceAlertSensor())

    sensors.append(
        NysseSensor(
            hass,
            config_data[CONF_STATION],
            config_data.get(MAX.name, MAX.default),
            config_data.get(TIMELIMIT.name, TIMELIMIT.default),
            config_data[CONF_LINES],
            config_data.get(REALTIME.name, REALTIME.default),
            config_data.get(UPDATE_INTERVAL.name, UPDATE_INTERVAL.default),
            stops,
        )
    )

    # No update_before_add: the first update runs in the background (see
    # async_added_to_hass) so a slow API cannot hold up platform setup.
    async_add_entities(sensors)


class NysseSensor(SensorEntity):
    """Representation of a Sensor."""

    _attr_should_poll = False

    def __init__(
        self,
        hass: HomeAssistant,
        stop_code: str,
        maximum: float,
        timelimit: float,
        lines: list[str],
        use_realtime: bool,
        scan_interval: float,
        stops: list[dict],
    ) -> None:
        """Initialize the sensor."""
        self._hass = hass
        self._stop_code = stop_code
        self._max_items = int(maximum)
        self._timelimit = int(timelimit)
        self._lines = lines
        self._use_realtime = use_realtime
        self._scan_interval = timedelta(seconds=int(scan_interval))

        self._journeys = []
        self._stop_names = self._index_stops(stops)
        self._all_data = []
        self._unsub_refresh: CALLBACK_TYPE | None = None
        self._update_lock = asyncio.Lock()

        self._last_update_time: datetime | None = None

        self._fetcher = get_fetcher(hass)

    @staticmethod
    def _index_stops(stops: list[dict]) -> dict[str, str]:
        return {stop["stop_id"]: stop["stop_name"] for stop in stops}

    async def async_added_to_hass(self) -> None:
        """Set up the periodic update callback for this sensor."""
        self._unsub_refresh = async_track_time_interval(
            self.hass,
            self._async_handle_interval,
            self._scan_interval,
        )
        # First update runs as a background task
        self.async_schedule_update_ha_state(True)

    async def async_will_remove_from_hass(self) -> None:
        """Cancel periodic updates when the sensor is removed."""
        if self._unsub_refresh is not None:
            self._unsub_refresh()
            self._unsub_refresh = None

    async def _async_handle_interval(self, now: datetime) -> None:
        """Handle scheduled updates."""
        if self._update_lock.locked():
            _LOGGER.debug(
                "%s: Previous update is still running, skipping this one",
                self._stop_code,
            )
            return
        await self.async_update_ha_state(True)

    def _remove_unwanted_departures(self, departures: list[StopTime]) -> list[StopTime]:
        try:
            removed_departures_count = 0

            # Remove unwanted departures based on departure time and line number
            for departure in departures[:]:
                departure_local = dt_util.as_local(departure.departure_time)
                if (
                    departure_local
                    < self._last_update_time + timedelta(minutes=self._timelimit)
                    or departure.route_id not in self._lines
                ):
                    departures.remove(departure)
                    removed_departures_count += 1

            if removed_departures_count > 0:
                _LOGGER.debug(
                    "%s: Removed %s stale or unwanted departures",
                    self._stop_code,
                    removed_departures_count,
                )

            return departures[: self._max_items]
        except (KeyError, TypeError, OSError) as err:
            _LOGGER.info(
                "%s: Failed to process realtime departures: %s",
                self._stop_code,
                err,
            )
            return []

    async def _fetch_departures(self) -> list[StopTime] | None:
        try:
            url = STOP_URL.format(self._stop_code)
            _LOGGER.debug(
                "%s: Fectching departures from %s",
                self._stop_code,
                url + "&indent=yes",
            )
            data = await get(self._hass, url)
            if not data:
                _LOGGER.warning(
                    "%s: Nysse API error: failed to fetch realtime data: no data received from %s",
                    self._stop_code,
                    url,
                )
                return None
            unformatted_departures = json.loads(data)
            return self._format_departures(unformatted_departures)
        except (OSError, ValueError) as err:
            _LOGGER.error("%s: Failed to fetch realtime data: %s", self._stop_code, err)
            return None

    def _format_departures(self, departures) -> list[StopTime]:
        body = departures.get("body", {}).get(self._stop_code, [])
        formatted_data: list[StopTime] = []
        for departure in body:
            try:
                formatted_departure = StopTime(
                    departure["lineRef"],
                    self._get_stop_name(departure["destinationShortName"]),
                    parser.parse(departure["call"]["expectedDepartureTime"]),
                    parser.parse(departure["call"]["aimedDepartureTime"]),
                    self._delay_to_display_format(departure["delay"]),
                    0,
                    True,
                )
                formatted_data.append(formatted_departure)
            except (KeyError, ParserError) as err:
                _LOGGER.info(
                    "%s: Failed to process realtime departure: %s",
                    self._stop_code,
                    err,
                )
                continue
        return formatted_data

    async def async_update(self) -> None:
        """Fetch new state data for the sensor."""
        async with self._update_lock:
            await self._async_update()

    async def _async_update(self) -> None:
        try:
            self._last_update_time = dt_util.now()

            if not self._stop_names:
                _LOGGER.debug("Getting stops")
                self._stop_names = self._index_stops(await self._fetcher.get_stops())

            departures: list[StopTime] = []
            if self._use_realtime:
                departures = await self._fetch_departures() or []
                departures = self._remove_unwanted_departures(departures)

            if len(departures) < self._max_items:
                self._journeys = await self._fetcher.get_stop_times(
                    self._stop_code,
                    self._lines,
                    self._max_items,
                    self._last_update_time + timedelta(minutes=self._timelimit),
                )
                for journey in self._journeys[:]:
                    for departure in departures:
                        if (
                            journey.departure_time == departure.aimed_departure_time
                            and journey.route_id == departure.route_id
                        ):
                            self._journeys.remove(journey)
            else:
                self._journeys.clear()

            self._all_data = self._data_to_display_format(departures + self._journeys)[
                : self._max_items
            ]

            _LOGGER.debug(
                "%s: Got %s valid departures and %s valid journeys",
                self._stop_code,
                len(departures),
                len(self._journeys),
            )
        except (OSError, sqlite3.Error) as err:
            _LOGGER.error("%s: Failed to update sensor: %s", self._stop_code, err)

    def _data_to_display_format(self, data: list[StopTime]) -> list[dict[str, Any]]:
        try:
            formatted_data = []
            for item in data:
                departure = {
                    "destination": item.trip_headsign,
                    "line": item.route_id,
                    "departure": item.departure_time.strftime("%H:%M"),
                    "time_to_station": self._time_to_station(item),
                    "icon": self._get_line_icon(item.route_id),
                    "realtime": item.realtime,
                }
                if item.aimed_departure_time is not None:
                    departure["aimed_departure"] = item.aimed_departure_time.strftime(
                        "%H:%M"
                    )
                if item.delay is not None:
                    departure["delay"] = item.delay
                formatted_data.append(departure)
            return sorted(formatted_data, key=lambda x: x["time_to_station"])
        except (OSError, ValueError) as err:
            _LOGGER.debug("%s: Failed to format data:  %s", self._stop_code, err)
            return []

    def _get_line_icon(self, line_no: str) -> str:
        if line_no in TRAM_LINES:
            return "mdi:tram"
        return "mdi:bus"

    def _time_to_station(self, item: StopTime) -> int:
        try:
            departure_local = dt_util.as_local(item.departure_time)
            if item.delta_days > 0:
                departure_local += timedelta(days=item.delta_days)
            next_departure_time = (departure_local - self._last_update_time).seconds
            return int(next_departure_time / 60)
        except OSError as err:
            _LOGGER.debug(
                "%s: Failed to calculate time to station: %s",
                self._stop_code,
                err,
            )
            return 0

    def _delay_to_display_format(self, item) -> int:
        try:
            delay = isodate.parse_duration(item)
            return int(delay.total_seconds())
        except (OSError, ValueError) as err:
            _LOGGER.debug(
                "%s: Failed to format delay: %s",
                self._stop_code,
                err,
            )
            return 0

    def _get_stop_name(self, stop_id) -> str:
        return self._stop_names.get(stop_id, "unknown stop")

    @property
    def unique_id(self) -> str:
        """Unique id for the sensor."""
        return PLATFORM_NAME + "_" + self._stop_code

    @property
    def name(self) -> str:
        """Return the name of the sensor."""
        stop_name = self._get_stop_name(self._stop_code)
        return f"{stop_name} ({self._stop_code})"

    @property
    def icon(self) -> str:
        """Icon of the sensor."""
        return DEFAULT_ICON

    @property
    def state(self) -> str:
        """Return the state of the sensor."""
        if len(self._all_data) > 0:
            return self._all_data[0]["departure"]
        return "unknown"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Sensor attributes."""
        return {
            "last_refresh": self._last_update_time,
            "departures": self._all_data,
            "station_name": self._get_stop_name(self._stop_code),
            "station_id": self._stop_code,
            "timetable_last_update": self._fetcher.get_gtfs_last_update(),
        }


class ServiceAlertSensor(SensorEntity):
    """Representation of a service alert sensor."""

    def __init__(self) -> None:
        """Initialize the sensor."""
        self._last_update = ""
        self._alerts = []

    def _timestamp_to_local(self, timestamp):
        try:
            utc = dt_util.utc_from_timestamp(int(str(timestamp)[:10]))
            return dt_util.as_local(utc)
        except OSError as err:
            _LOGGER.error("Failed to convert timestamp to local time: %s", err)
            return ""

    async def _fetch_service_alerts(self):
        try:
            _LOGGER.debug("Fetching service alerts from %s", SERVICE_ALERTS_URL)
            data = await get(self.hass, SERVICE_ALERTS_URL)
            if not data:
                _LOGGER.warning(
                    "Nysse API error: failed to fetch service alerts: no data received from %s",
                    SERVICE_ALERTS_URL,
                )
                return None
            json_data = json.loads(data)

            self._last_update = self._timestamp_to_local(
                json_data["header"]["timestamp"]
            )

            alerts = []
            for item in json_data["entity"]:
                start_time = self._timestamp_to_local(
                    item["alert"]["active_period"][0]["start"]
                )
                end_time = self._timestamp_to_local(
                    item["alert"]["active_period"][0]["end"]
                )
                description = item["alert"]["description_text"]["translation"][0][
                    "text"
                ]

                formatted_alert = {
                    "description": description,
                    "start": start_time,
                    "end": end_time,
                }
                alerts.append(formatted_alert)
        except KeyError, IndexError, TypeError:
            return []
        except (OSError, ValueError) as err:
            _LOGGER.error("Failed to fetch service alerts: %s", err)
            return None

        return alerts

    async def async_update(self) -> None:
        """Fetch new state data for the sensor."""
        alerts = await self._fetch_service_alerts()
        # Keep the last known alerts if the API could not be reached
        if alerts is not None:
            self._alerts = alerts

    async def async_added_to_hass(self) -> None:
        """Run the first update in the background instead of blocking setup."""
        self.async_schedule_update_ha_state(True)

    @property
    def unique_id(self) -> str:
        """Unique id for the sensor."""
        return "service_alerts"

    @property
    def name(self) -> str:
        """Return the name of the sensor."""
        return "Nysse Service Alerts"

    @property
    def icon(self) -> str:
        """Icon of the sensor."""
        return "mdi:bus-alert"

    @property
    def state(self) -> str:
        """Return the state of the sensor."""
        try:
            return len(self._alerts)
        except TypeError:
            return 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Sensor attributes."""
        return {
            "last_refresh": self._last_update,
            "alerts": self._alerts,
        }
