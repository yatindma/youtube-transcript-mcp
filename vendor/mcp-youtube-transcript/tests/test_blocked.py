from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from youtube_transcript_api import RequestBlocked

import mcp_youtube_transcript as m
from mcp_youtube_transcript import vpn


@pytest.fixture
def rotate(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock(return_value=True)
    monkeypatch.setattr(vpn, "rotate_ip", mock)
    return mock


@pytest.mark.parametrize(
    "error, expected",
    [
        (RequestBlocked("x"), True),
        (Exception("Sign in to confirm you’re not a bot."), True),
        (Exception("HTTP Error 429: Too Many Requests"), True),
        (Exception("429 Client Error: Too Many Requests for url"), True),
        (Exception("Sign in to confirm your age"), False),
        (Exception("Video unavailable"), False),
    ],
)
def test_is_block(error: Exception, expected: bool) -> None:
    assert m._is_block(error) is expected


def test_retries_on_new_ip(rotate: MagicMock) -> None:
    call = MagicMock(side_effect=[m.YouTubeBlocked("b"), m.YouTubeBlocked("b"), "ok"])
    assert m._with_new_ip_on_block(MagicMock(), call) == "ok"
    assert rotate.call_count == 2


def test_gives_up_after_limit(rotate: MagicMock) -> None:
    call = MagicMock(side_effect=m.YouTubeBlocked("b"))
    with pytest.raises(m.YouTubeBlocked):
        m._with_new_ip_on_block(MagicMock(), call)
    assert call.call_count == m.MAX_ATTEMPTS


def test_other_errors_do_not_rotate(rotate: MagicMock) -> None:
    with pytest.raises(ValueError):
        m._with_new_ip_on_block(MagicMock(), MagicMock(side_effect=ValueError("no captions")))
    rotate.assert_not_called()


def test_empty_search_after_429_is_a_block() -> None:
    log = m._DlpLogger()

    def extract(*_: Any, **__: Any) -> dict[str, Any]:
        log.warning("HTTP Error 429: Too Many Requests")
        return {"entries": []}

    ctx: Any = SimpleNamespace(dlp=SimpleNamespace(params={"logger": log}, extract_info=extract))
    with pytest.raises(m.YouTubeBlocked):
        m._search_videos(ctx, "q", 3)


def test_rotation_limit_and_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setenv("VPN_CONTROL_API_KEY", "k")
    monkeypatch.setattr(vpn, "_rotations", [])
    monkeypatch.setattr(vpn, "_call", lambda *a: calls.append(a[2]["status"]))
    monkeypatch.setattr(vpn, "_wait_until_online", lambda: True)
    assert all(vpn.rotate_ip() for _ in range(vpn.MAX_ROTATIONS_PER_HOUR))
    assert calls[:2] == ["stopped", "running"]
    assert vpn.rotate_ip() is False
