import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests
from youtube_transcript_api import RequestBlocked

import mcp_youtube_transcript as m
from mcp_youtube_transcript import routes as r
from mcp_youtube_transcript import vpn


def _route(name: str, rotates: bool = True) -> r.Route:
    control = MagicMock(generation=0)
    control.rotate.return_value = rotates
    return r.Route(name, lambda: nullcontext(name), control)


@pytest.mark.parametrize(
    "error, expected",
    [
        (RequestBlocked("x"), True),
        (Exception("Sign in to confirm you’re not a bot."), True),
        (Exception("HTTP Error 429: Too Many Requests"), True),
        (requests.ConnectTimeout("x"), True),
        (Exception("Read timed out."), True),
        (Exception("Sign in to confirm your age"), False),
        (Exception("Video unavailable"), False),
    ],
)
def test_needs_new_ip(error: Exception, expected: bool) -> None:
    assert m._needs_new_ip(error) is expected


def test_fastest_route_wins() -> None:
    def job(name: str) -> str:
        time.sleep(1 if name == "a" else 0)
        return name

    started = time.monotonic()
    assert r.race([_route("a"), _route("b")], job) == "b"
    assert time.monotonic() - started < 0.5


def test_blocked_route_is_hidden_and_healed() -> None:
    a, b = _route("a"), _route("b")

    def job(name: str) -> str:
        if name == "a":
            raise r.YouTubeBlocked("bot")
        time.sleep(0.1)
        return name

    assert r.race([a, b], job) == "b"
    a.vpn.rotate.assert_called_with(0)  # type: ignore[attr-defined]


def test_both_blocked_then_new_ip_works() -> None:
    calls: list[str] = []

    def job(name: str) -> str:
        calls.append(name)
        if len(calls) <= 2:
            raise r.YouTubeBlocked("bot")
        return "ok"

    assert r.race([_route("a"), _route("b")], job) == "ok"


def test_everything_blocked_gives_one_clear_message() -> None:
    job = MagicMock(side_effect=r.YouTubeBlocked("bot"))
    with pytest.raises(r.YouTubeBlocked, match="Tried 2 VPN connections"):
        r.race([_route("a"), _route("b")], job)
    assert job.call_count == 2 * r.MAX_ATTEMPTS


def test_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(r, "TIME_LIMIT", 0.2)
    with pytest.raises(r.YouTubeBlocked):
        r.race([_route("a")], lambda _: time.sleep(2))


def test_final_error_does_not_rotate(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = _route("a"), _route("b")
    with pytest.raises(ValueError, match="no captions"):
        r.race([a, b], MagicMock(side_effect=ValueError("no captions")))
    a.vpn.rotate.assert_not_called()  # type: ignore[attr-defined]


def test_empty_search_after_429_is_a_block() -> None:
    log = m._DlpLogger()

    def extract(*_: Any, **__: Any) -> dict[str, Any]:
        log.warning("HTTP Error 429: Too Many Requests")
        return {"entries": []}

    ctx: Any = SimpleNamespace(dlp=SimpleNamespace(params={"logger": log}, extract_info=extract))
    with pytest.raises(m.YouTubeBlocked):
        m._search_videos(ctx, "q", 3)


def test_dead_vpn_server_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    v = vpn.Vpn("u", "k")
    monkeypatch.setattr(v, "_reconnect", reconnect := MagicMock())
    monkeypatch.setattr(v, "_wait_until_online", MagicMock(side_effect=[False, True]))
    assert v.rotate(0) is True
    assert reconnect.call_count == 2


def test_parallel_requests_rotate_once(monkeypatch: pytest.MonkeyPatch) -> None:
    v = vpn.Vpn("u", "k")
    monkeypatch.setattr(v, "_reconnect", reconnect := MagicMock())
    monkeypatch.setattr(v, "_wait_until_online", lambda: True)
    threads = [threading.Thread(target=v.rotate, args=(0,)) for _ in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert reconnect.call_count == 1


def test_failed_login_pauses_every_vpn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vpn.Vpn, "paused_until", 0.0)
    a, b = vpn.Vpn("a", "k"), vpn.Vpn("b", "k")
    monkeypatch.setattr(a, "_reconnect", MagicMock())
    monkeypatch.setattr(a, "_wait_until_online", lambda: False)
    monkeypatch.setattr(b, "_reconnect", reconnect := MagicMock())
    assert a.rotate(0) is False
    assert b.rotate(0) is False
    reconnect.assert_not_called()


def test_rotation_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    v = vpn.Vpn("u", "k")
    monkeypatch.setattr(v, "_reconnect", MagicMock())
    monkeypatch.setattr(v, "_wait_until_online", lambda: True)
    assert all(v.rotate(v.generation) for _ in range(vpn.MAX_ROTATIONS_PER_HOUR))
    assert v.rotate(v.generation) is False


def _track(code: str, generated: bool) -> Any:
    return SimpleNamespace(
        language_code=code, is_generated=generated, fetch=lambda: SimpleNamespace(snippets=[code])
    )


@pytest.mark.parametrize(
    "tracks, expected",
    [
        ([_track("fr", False), _track("hi", True)], "hi"),
        ([_track("hi", True), _track("en-GB", False)], "en-GB"),
        ([_track("de", False)], "de"),
    ],
)
def test_falls_back_to_spoken_language(tracks: list[Any], expected: str) -> None:
    ctx: Any = SimpleNamespace(ytt_api=SimpleNamespace(list=lambda _: tracks))
    assert m._native_snippets(ctx, "v", ["en"]) == [expected]


def test_ytdlp_skips_translations() -> None:
    def track(url: str) -> list[dict[str, str]]:
        return [{"ext": "json3", "url": url}]

    urlopen = MagicMock()
    urlopen.return_value.read.return_value = b'{"events": [{"segs": [{"utf8": "namaste"}]}]}'
    # No "language" on purpose: yt-dlp leaves it out when it could not read the formats.
    info = {"title": "T", "automatic_captions": {"en": track("u?tlang=en"), "hi-orig": track("u")}}
    ctx: Any = SimpleNamespace(dlp=SimpleNamespace(extract_info=lambda *_, **__: info, urlopen=urlopen))
    title, snippets = m._ytdlp_snippets(ctx, "v", ["en"])
    assert (title, snippets[0].text) == ("T", "namaste")
    urlopen.assert_called_once_with("u")
