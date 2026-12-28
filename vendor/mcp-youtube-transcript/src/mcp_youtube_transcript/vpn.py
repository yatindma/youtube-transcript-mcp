"""Changes the exit IP of a gluetun VPN container through its control server.

The tunnel restarts inside the running container, so the MCP process and the client's open
request survive, and the request can be retried on the new IP.
"""

from __future__ import annotations

import logging
import threading
import time

import requests

logger = logging.getLogger(__name__)

# NordVPN refuses every login of the account for a while (AUTH_FAILED) after too many
# reconnects, which takes all routes down. So reconnect rarely, and pause after a failure.
MAX_ROTATIONS_PER_HOUR = 8
PAUSE_AFTER_FAILURE = 300.0
# A good server is online within 5 seconds. Some NordVPN servers never answer, so move on.
READY_TIMEOUT = 10.0
MAX_RECONNECTS = 2


class Vpn:
    # Shared by all VPNs, because they share one NordVPN account.
    paused_until = 0.0

    def __init__(self, control_url: str, api_key: str, proxy_url: str | None = None) -> None:
        self.generation = 0
        self._control_url = control_url
        self._api_key = api_key
        self._proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        self._rotations: list[float] = []
        self._lock = threading.Lock()

    def rotate(self, seen_generation: int) -> bool:
        """Move to a new IP, unless another request already did so since seen_generation."""
        with self._lock:
            if self.generation != seen_generation:
                return True
            if not self._api_key:
                logger.warning("no VPN control key is set, cannot change the IP")
                return False
            now = time.monotonic()
            if now < Vpn.paused_until:
                logger.warning("VPN logins failed recently, keeping the current IP")
                return False
            self._rotations = [t for t in self._rotations if now - t < 3600]
            if len(self._rotations) >= MAX_ROTATIONS_PER_HOUR:
                logger.warning("hourly VPN rotation limit reached, keeping the current IP")
                return False
            self._rotations.append(now)
            self.generation += 1

            online = False
            for _ in range(MAX_RECONNECTS):
                try:
                    self._reconnect()
                except requests.RequestException as error:
                    logger.warning("VPN control call failed: %s", type(error).__name__)
                    return False
                online = self._wait_until_online()
                if online:
                    break
                logger.warning("VPN server did not answer, trying another one")
            if not online:
                Vpn.paused_until = time.monotonic() + PAUSE_AFTER_FAILURE
            logger.info("VPN rotated, online=%s, took %.1fs", online, time.monotonic() - now)
            return online

    def _reconnect(self) -> None:
        try:
            self._set_status("stopped")
        finally:
            # Always bring the tunnel back, even if the stop call failed.
            self._set_status("running")

    def _set_status(self, status: str) -> None:
        requests.put(
            f"{self._control_url}/v1/vpn/status",
            json={"status": status},
            headers={"X-API-Key": self._api_key},
            timeout=10,
        ).raise_for_status()

    def _wait_until_online(self) -> bool:
        deadline = time.monotonic() + READY_TIMEOUT
        while time.monotonic() < deadline:
            try:
                # A plain IP on purpose: a DNS lookup without a tunnel hangs past any timeout.
                # A dead tunnel behind the proxy answers 5xx or fails, a live one reaches 1.1.1.1.
                requests.head("https://1.1.1.1/", proxies=self._proxies, timeout=2)
                return True
            except requests.RequestException:
                time.sleep(0.5)
        return False
