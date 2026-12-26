"""Changes the VPN exit IP through gluetun's control server.

The VPN tunnel is restarted inside the running gluetun container. The network namespace
survives, so the MCP process and the client's open request survive too, and the request
can be retried on the new IP.
"""

from __future__ import annotations

import logging
import os
import time

import requests

logger = logging.getLogger(__name__)

MAX_ROTATIONS_PER_HOUR = 8
READY_TIMEOUT = 30.0

_rotations: list[float] = []


def _call(method: str, path: str, body: dict[str, str] | None = None) -> dict[str, object]:
    url = os.environ.get("VPN_CONTROL_URL", "http://127.0.0.1:8000")
    response = requests.request(
        method, url + path, json=body, headers={"X-API-Key": os.environ["VPN_CONTROL_API_KEY"]}, timeout=15
    )
    response.raise_for_status()
    result: dict[str, object] = response.json()
    return result


def _wait_until_online() -> bool:
    deadline = time.monotonic() + READY_TIMEOUT
    while time.monotonic() < deadline:
        try:
            requests.get("https://www.youtube.com/generate_204", timeout=4).raise_for_status()
            return True
        except requests.RequestException:
            time.sleep(1)
    return False


def rotate_ip() -> bool:
    """Reconnect the VPN to another server. Returns False when that was not possible."""
    if not os.environ.get("VPN_CONTROL_API_KEY"):
        return False

    now = time.monotonic()
    _rotations[:] = [t for t in _rotations if now - t < 3600]
    if len(_rotations) >= MAX_ROTATIONS_PER_HOUR:
        logger.warning("hourly VPN rotation limit reached, keeping the current IP")
        return False
    _rotations.append(now)

    try:
        try:
            _call("PUT", "/v1/vpn/status", {"status": "stopped"})
        finally:
            # Always bring the tunnel back, even if the stop call failed.
            _call("PUT", "/v1/vpn/status", {"status": "running"})
    except requests.RequestException as error:
        logger.warning("VPN rotation failed: %s", error)
        return False

    online = _wait_until_online()
    logger.info("VPN rotated, online=%s, took %.1fs", online, time.monotonic() - now)
    return online
