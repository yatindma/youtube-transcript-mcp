"""Runs a YouTube job over several VPN connections at once and returns the first answer."""

from __future__ import annotations

import logging
import queue
import threading
import time
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence, TypeVar

from mcp_youtube_transcript.vpn import Vpn

logger = logging.getLogger(__name__)

T = TypeVar("T")

MAX_ATTEMPTS = 3
TIME_LIMIT = 50.0
# How long the other route may still win after one route reports a final error.
GRACE = 4.0


class YouTubeBlocked(Exception):
    """The connection failed or YouTube refused our IP address. Another IP may work."""


@dataclass
class Route:
    name: str
    open: Callable[[], AbstractContextManager[Any]]
    vpn: Vpn
    # Few parallel requests per IP, so a burst does not look like a bot.
    slots: threading.Semaphore = field(default_factory=lambda: threading.Semaphore(4))


def _run(route: Route, job: Callable[[Any], T], stop: threading.Event, results: queue.Queue[Any]) -> None:
    tried = 0
    while tried < MAX_ATTEMPTS and not stop.is_set():
        tried += 1
        generation = route.vpn.generation
        try:
            with route.slots, route.open() as client:
                if stop.is_set():
                    return
                results.put(("ok", job(client)))
                return
        except YouTubeBlocked as error:
            logger.warning("route %s failed (attempt %d of %d): %s", route.name, tried, MAX_ATTEMPTS, error)
            # Also when the other route has won: the next request then finds a working IP here.
            if not route.vpn.rotate(generation):
                break
        except Exception as error:
            results.put(("error", error))
            return
    results.put(("blocked", tried))


def race(routes: Sequence[Route], job: Callable[[Any], T]) -> T:
    """Run job on every route at once. A blocked route moves to a new IP and tries again."""
    started = time.monotonic()
    deadline = started + TIME_LIMIT
    stop = threading.Event()
    results: queue.Queue[Any] = queue.Queue()
    for route in routes:
        threading.Thread(target=_run, args=(route, job, stop, results), daemon=True).start()

    final_error: Exception | None = None
    try:
        for _ in routes:
            try:
                kind, value = results.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if kind == "ok":
                return value  # type: ignore[no-any-return]
            if kind == "error":
                final_error = final_error or value
                deadline = min(deadline, time.monotonic() + GRACE)
    finally:
        stop.set()

    if final_error is not None:
        raise final_error
    raise YouTubeBlocked(
        f"Could not get this from YouTube. Tried {len(routes)} VPN connections with up to {MAX_ATTEMPTS} "
        f"IP addresses each for {time.monotonic() - started:.0f}s, and YouTube refused all of them. "
        "Try again in a few minutes."
    )
