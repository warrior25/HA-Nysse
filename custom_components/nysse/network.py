"""HTTP helpers for the Nysse API."""

import logging

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

REQUEST_TIMEOUT = 15
_LOGGER = logging.getLogger(__name__)


async def get(hass: HomeAssistant, url: str) -> str | None:
    """Http GET helper. Returns the body, or None on any failure."""
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            url,
            headers={"Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
        ) as response:
            if response.status == 200:
                return await response.text()
            _LOGGER.debug("Incorrect status for GET %s: %s", url, response.status)
    except (aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.debug("GET %s failed: %s %s", url, type(err).__name__, err)
    return None
