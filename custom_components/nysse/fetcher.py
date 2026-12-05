"""Fetches data from the Nysse GTFS API.

All file and SQLite work happens in executor threads. Nothing in this module
may block the Home Assistant event loop, and a slow or unreachable GTFS server
must never stall sensor updates once a timetable database exists.
"""

import asyncio
from collections.abc import Callable
from contextlib import closing
import csv
from datetime import UTC, datetime, timedelta
import io
import logging
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, NamedTuple
import zipfile

import aiohttp
from dateutil import parser

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.util.dt as dt_util

from .const import DOMAIN, GTFS_URL

_LOGGER = logging.getLogger(__name__)

FETCHER_KEY = (
    f"{DOMAIN}_fetcher"  # not under hass.data[DOMAIN]: that dict is keyed by entry_id
)
GTFS_FILENAME = "extended_gtfs_tampere.zip"
DB_FILENAME = "database.db"

# Seconds between checks for a new GTFS file, and between retries after a failure.
GTFS_CHECK_INTERVAL = 3600
GTFS_RETRY_INTERVAL = 300

# No cap on total download time, but give up if the connection or the stream stalls.
GTFS_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=60)

_TABLES = {
    "stops": ("stop_id", "stop_name", "stop_lat", "stop_lon"),
    "trips": ("trip_id", "route_id", "service_id", "trip_headsign", "direction_id"),
    "calendar": (
        "service_id",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
        "start_date",
        "end_date",
    ),
    "stop_times": (
        "trip_id",
        "arrival_time",
        "departure_time",
        "stop_id",
        "stop_sequence",
    ),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS stops (
    stop_id TEXT PRIMARY KEY,
    stop_name TEXT,
    stop_lat TEXT,
    stop_lon TEXT
);
CREATE TABLE IF NOT EXISTS trips (
    trip_id TEXT PRIMARY KEY,
    route_id TEXT,
    service_id TEXT,
    trip_headsign TEXT,
    direction_id TEXT
);
CREATE TABLE IF NOT EXISTS calendar (
    service_id TEXT PRIMARY KEY,
    monday TEXT,
    tuesday TEXT,
    wednesday TEXT,
    thursday TEXT,
    friday TEXT,
    saturday TEXT,
    sunday TEXT,
    start_date TEXT,
    end_date TEXT
);
CREATE TABLE IF NOT EXISTS stop_times (
    trip_id TEXT,
    arrival_time TIME,
    departure_time TIME,
    stop_id TEXT,
    stop_sequence TEXT,
    PRIMARY KEY(trip_id, arrival_time)
);
"""

# Every departure query filters by stop_id. Without this index SQLite scans the
# whole stop_times table (millions of rows) for each query.
_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_stop_times_stop_departure "
    "ON stop_times (stop_id, departure_time)"
)


class DatabaseMissingError(Exception):
    """Raised when the timetable database file does not exist."""


class StopTime(NamedTuple):
    """Represents a stop time for a transit route.

    Attributes:
        route_id: The ID of the route.
        trip_headsign: The destination or headsign for the trip.
        departure_time: The scheduled departure time.
        aimed_departure_time: The aimed departure time from real-time data.
        delay: The delay in seconds, if any.
        delta_days: The number of days offset from today.
        realtime: Whether this data is from real-time sources.
    """

    route_id: str
    trip_headsign: str
    departure_time: datetime
    aimed_departure_time: datetime | None
    delay: int | None
    delta_days: int
    realtime: bool


class Fetcher:
    """Fetch and manage the Nysse GTFS data.

    Holds the lock, the check timer and the cached state for the whole
    integration, so there must be exactly one per Home Assistant instance.
    Use get_fetcher() instead of constructing it directly.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the fetcher with the Home Assistant instance."""
        self._hass = hass
        self._fetch_lock = asyncio.Lock()
        self._next_check = (
            0.0  # time.monotonic() value before which no GTFS check is made
        )
        self._db_ready_flag: bool | None = None
        self._refresh_task: asyncio.Task | None = None
        self._gtfs_last_update: datetime | None = None

        # Touched from executor threads.
        self._index_lock = threading.Lock()
        self._index_ready = False

    # ---------------------------------------------------------------------------
    # Synchronous helpers. Only call these from an executor thread.
    # ---------------------------------------------------------------------------

    @staticmethod
    def _get_dir_path() -> Path:
        dir_path = Path(__file__).resolve().parent.parent.parent / "www" / DOMAIN
        dir_path.mkdir(parents=True, exist_ok=True)
        return dir_path

    def _update_gtfs_last_update(self) -> None:
        try:
            file_path = self._get_dir_path() / GTFS_FILENAME
            if file_path.is_file():
                modified_utc = datetime.fromtimestamp(file_path.stat().st_mtime, tz=UTC)
                self._gtfs_last_update = dt_util.as_local(modified_utc)
            else:
                self._gtfs_last_update = None
        except OSError:
            self._gtfs_last_update = None

    def _ensure_index(self, conn: sqlite3.Connection) -> None:
        """Create the stop_times index on databases built by older versions."""
        if self._index_ready:
            return
        with self._index_lock:
            if self._index_ready:
                return
            conn.execute(_INDEX_SQL)
            conn.commit()
            self._index_ready = True

    def _open_db(self) -> sqlite3.Connection | None:
        """Open the timetable database, or return None if there isn't one yet."""
        db_path = self._get_dir_path() / DB_FILENAME
        if not db_path.is_file():
            return None
        conn = sqlite3.connect(db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            self._ensure_index(conn)
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def _db_ready(self) -> bool:
        """Return True if a usable timetable database exists."""
        try:
            conn = self._open_db()
            if conn is None:
                return False
            with closing(conn):
                row = conn.execute("SELECT 1 FROM stops LIMIT 1").fetchone()
            self._update_gtfs_last_update()
        except sqlite3.Error:
            return False
        return row is not None

    def _conditional_headers(self) -> dict[str, str]:
        """Headers for a conditional GET, or none to force a full download."""
        file_path = self._get_dir_path() / GTFS_FILENAME
        if (
            not file_path.is_file()
            or not (self._get_dir_path() / DB_FILENAME).is_file()
        ):
            return {}
        modified = datetime.fromtimestamp(file_path.stat().st_mtime, tz=UTC)
        return {"If-Modified-Since": modified.strftime("%a, %d %b %Y %H:%M:%S GMT")}

    def _load_table(
        self,
        conn: sqlite3.Connection,
        archive: zipfile.ZipFile,
        table: str,
        columns: tuple[str, ...],
    ) -> None:
        """Stream one GTFS file from the zip into its table without holding it in memory."""
        placeholders = ", ".join("?" * len(columns))
        sql = (
            f"INSERT OR REPLACE INTO {table} ({', '.join(columns)}) "  # noqa: S608
            f"VALUES ({placeholders})"
        )
        with archive.open(f"{table}.txt") as raw:
            reader = csv.DictReader(
                io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
            )
            cursor = conn.executemany(
                sql, (tuple(row[col] for col in columns) for row in reader)
            )
        _LOGGER.debug("Inserted %s rows into %s", cursor.rowcount, table)

    def _build_database(self, zip_path: Path, db_path: Path) -> None:
        """Build a complete timetable database from a GTFS zip."""
        db_path.unlink(missing_ok=True)
        conn = sqlite3.connect(db_path)
        try:
            # The file is thrown away on failure, so durability is not needed.
            conn.execute("PRAGMA journal_mode = OFF")
            conn.execute("PRAGMA synchronous = OFF")
            conn.executescript(_SCHEMA)
            with zipfile.ZipFile(zip_path) as archive:
                for table, columns in _TABLES.items():
                    self._load_table(conn, archive, table, columns)
            conn.execute(_INDEX_SQL)
            conn.commit()
        finally:
            conn.close()

    def _install_gtfs(self, content: bytes) -> None:
        """Write the downloaded zip, build a new database next to the old one and swap.

        Sensors keep reading the old database until the swap, so a rebuild never
        leaves them with empty tables or a locked file.
        """
        dir_path = self._get_dir_path()
        zip_tmp = dir_path / f"{GTFS_FILENAME}.tmp"
        db_tmp = dir_path / f"{DB_FILENAME}.tmp"
        try:
            zip_tmp.write_bytes(content)
            self._build_database(zip_tmp, db_tmp)
            db_tmp.replace(dir_path / DB_FILENAME)
            self._index_ready = True  # the new database is built with the index
            zip_tmp.replace(dir_path / GTFS_FILENAME)
        finally:
            zip_tmp.unlink(missing_ok=True)
            db_tmp.unlink(missing_ok=True)
        self._update_gtfs_last_update()

    def _get_stops(self) -> list[dict]:
        conn = self._open_db()
        if conn is None:
            raise DatabaseMissingError
        with closing(conn):
            return [dict(row) for row in conn.execute("SELECT * FROM stops")]

    def _get_route_ids(self, stop_id: str) -> list[str]:
        conn = self._open_db()
        if conn is None:
            raise DatabaseMissingError
        with closing(conn):
            rows = conn.execute(
                """
                SELECT DISTINCT route_id
                FROM trips
                WHERE trip_id IN (
                    SELECT trip_id
                    FROM stop_times
                    WHERE stop_id = ?
                )
                """,
                (stop_id,),
            ).fetchall()
        return [row[0] for row in rows]

    def _get_stop_times(
        self, stop_id: str, route_ids: list[str], amount: int, from_time: datetime
    ) -> list[StopTime]:
        conn = self._open_db()
        if conn is None:
            raise DatabaseMissingError
        with closing(conn):
            today = dt_util.now().strftime("%Y%m%d")
            weekday = datetime.strptime(today, "%Y%m%d").strftime("%A").lower()
            stop_times: list[StopTime] = []
            delta_days = 0
            start_time = from_time.strftime("%H:%M:%S")
            while len(stop_times) < amount:
                rows = conn.execute(
                    f"""
                    SELECT route_id, trip_headsign, departure_time
                    FROM stop_times
                    JOIN trips ON stop_times.trip_id = trips.trip_id
                    JOIN calendar ON trips.service_id = calendar.service_id
                    WHERE stop_id = ?
                    AND trips.route_id IN ({",".join(["?"] * len(route_ids))})
                    AND calendar.{weekday} = '1'
                    AND calendar.start_date <= ?
                    AND calendar.end_date >= ?
                    AND departure_time > ?
                    ORDER BY departure_time
                    LIMIT ?
                    """,  # noqa: S608
                    [stop_id, *route_ids, today, today, start_time, amount],
                ).fetchall()

                for route_id, trip_headsign, departure_time_str in rows:
                    row_delta_days = delta_days
                    hours, minutes, seconds = map(int, departure_time_str.split(":"))

                    if hours > 23:
                        hours -= 24
                        row_delta_days += 1

                    valid_time_str = f"{hours:02}:{minutes:02}:{seconds:02}"
                    departure_time = dt_util.as_local(parser.parse(valid_time_str))

                    stop_times.append(
                        StopTime(
                            route_id,
                            trip_headsign,
                            departure_time,
                            None,
                            None,
                            row_delta_days,
                            False,
                        )
                    )

                if len(stop_times) >= amount:
                    break
                # If there are no more stop times for today, move to the next day
                delta_days += 1
                if delta_days == 7:
                    _LOGGER.debug(
                        "Not enough departures found. Consider decreasing the amount of requested departures"
                    )
                    break
                next_day = datetime.strptime(today, "%Y%m%d") + timedelta(days=1)
                today = next_day.strftime("%Y%m%d")
                weekday = next_day.strftime("%A").lower()
                start_time = "00:00:00"
        return stop_times[:amount]

    # ---------------------------------------------------------------------------
    # Async API
    # ---------------------------------------------------------------------------

    async def _refresh_gtfs(self) -> None:
        """Check for a newer GTFS file and rebuild the database if there is one.

        Never raises. Failures are logged and retried after GTFS_RETRY_INTERVAL.
        """
        async with self._fetch_lock:
            if time.monotonic() < self._next_check:
                return  # Someone else just checked or failed; don't hammer the server

            interval = GTFS_RETRY_INTERVAL
            content: bytes | None = None
            try:
                headers = await self._hass.async_add_executor_job(
                    self._conditional_headers
                )
                _LOGGER.debug("Fetching GTFS data from %s", GTFS_URL)
                session = async_get_clientsession(self._hass)
                async with session.get(
                    GTFS_URL, headers=headers, timeout=GTFS_TIMEOUT
                ) as response:
                    if response.status == 200:
                        content = await response.read()
                    elif response.status == 304:
                        _LOGGER.debug("GTFS data has not been updated")
                        interval = GTFS_CHECK_INTERVAL
                    else:
                        _LOGGER.error(
                            "Error fetching GTFS data: Status %s", response.status
                        )

                if content is not None:
                    _LOGGER.info(
                        "Downloaded new GTFS data, rebuilding timetable database"
                    )
                    await self._hass.async_add_executor_job(self._install_gtfs, content)
                    _LOGGER.info("Timetable database rebuilt")
                    interval = GTFS_CHECK_INTERVAL
                if interval == GTFS_CHECK_INTERVAL:
                    self._db_ready_flag = True
            except (
                aiohttp.ClientError,
                OSError,  # includes TimeoutError
                sqlite3.Error,
                zipfile.BadZipFile,
                csv.Error,
                KeyError,
                UnicodeError,
            ) as err:
                _LOGGER.error(
                    "Error updating GTFS data: %s %s", type(err).__name__, err
                )
            finally:
                self._next_check = time.monotonic() + interval

    async def _async_ensure_gtfs(self) -> None:
        """Make sure a timetable database exists and is refreshed in the background.

        Only the very first download (no database yet) is awaited. After that the
        hourly check runs as a background task, so a slow GTFS server can no longer
        delay sensor updates.
        """
        if self._db_ready_flag is None:
            self._db_ready_flag = await self._hass.async_add_executor_job(
                self._db_ready
            )

        if not self._db_ready_flag:
            await self._refresh_gtfs()
            return

        if time.monotonic() >= self._next_check and (
            self._refresh_task is None or self._refresh_task.done()
        ):
            self._refresh_task = self._hass.async_create_background_task(
                self._refresh_gtfs(), "Nysse GTFS refresh"
            )

    def get_gtfs_last_update(self) -> datetime | None:
        """Return when the GTFS zip was last downloaded, as a local datetime.

        Cached value; performs no I/O, so it is safe to call from the event loop.
        """
        return self._gtfs_last_update

    async def _query[T](self, func: Callable[..., T], default: T, *args: Any) -> T:
        """Run a database query in the executor.

        If the database has disappeared since the last check (for example the
        files in www/nysse were deleted while Home Assistant kept running),
        forget the cached state and download it again before retrying once.
        """
        await self._async_ensure_gtfs()
        try:
            return await self._hass.async_add_executor_job(func, *args)
        except DatabaseMissingError:
            if not self._db_ready_flag:
                # Already known to be missing; _async_ensure_gtfs rate-limits retries
                return default
            _LOGGER.warning("Timetable database is missing, trying to rebuild it")
            self._db_ready_flag = False
            self._next_check = 0.0
            self._index_ready = False
            await self._async_ensure_gtfs()
        try:
            return await self._hass.async_add_executor_job(func, *args)
        except DatabaseMissingError:
            return default

    async def get_stops(self) -> list[dict]:
        """Get all the stops.

        Returns:
            list: A list of dicts with stop_id, stop_name, stop_lat and stop_lon.

        """
        return await self._query(self._get_stops, [])

    async def get_route_ids(self, stop_id: str) -> list[str]:
        """Get the route IDs for a given stop ID.

        Args:
            hass: The Home Assistant instance.
            stop_id (str): The ID of the stop.

        Returns:
            list: A list of route IDs associated with the stop.

        """
        return await self._query(self._get_route_ids, [], stop_id)

    async def get_stop_times(
        self, stop_id: str, route_ids: list[str], amount: int, from_time: datetime
    ) -> list[StopTime]:
        """Get the stop times for a given stop ID, route IDs, and amount.

        Args:
            hass: The Home Assistant instance.
            stop_id (str): The ID of the stop.
            route_ids (list): A list of route IDs.
            amount (int): The maximum number of stop times to retrieve.
            from_time (datetime): The starting time to filter the stop times.

        Returns:
            list: A list of stop times.

        """
        return await self._query(
            self._get_stop_times, [], stop_id, route_ids, amount, from_time
        )


def get_fetcher(hass: HomeAssistant) -> Fetcher:
    """Return the single Fetcher shared by the config flow and all sensors."""
    if (fetcher := hass.data.get(FETCHER_KEY)) is None:
        fetcher = hass.data[FETCHER_KEY] = Fetcher(hass)
    return fetcher
