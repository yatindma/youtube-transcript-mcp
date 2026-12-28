#  __init__.py
#
#  Copyright (c) 2025-2026 Junpei Kawamoto
#
#  This software is released under the MIT License.
#
#  http://opensource.org/licenses/mit-license.php
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Any, AsyncIterator, Iterator, Tuple
from typing import Final
from urllib.parse import urlparse, parse_qs

import anyio.to_thread
import requests
from mcp import ServerSession
from mcp.server import FastMCP
from mcp.server.fastmcp import Context
from pydantic import Field, BaseModel, AwareDatetime
from youtube_transcript_api import YouTubeTranscriptApi, FetchedTranscriptSnippet, NoTranscriptFound, RequestBlocked, TranscriptsDisabled
from youtube_transcript_api.proxies import WebshareProxyConfig, GenericProxyConfig, ProxyConfig
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeIE, YoutubeSearchIE

from mcp_youtube_transcript.routes import Route, YouTubeBlocked, race
from mcp_youtube_transcript.vpn import Vpn

logger = logging.getLogger(__name__)

_BLOCK_PATTERN = re.compile(r"not a bot|too many requests|HTTP Error 429|429 Client Error", re.IGNORECASE)


_NETWORK_PATTERN = re.compile(
    r"timed out|connection (refused|reset|aborted|broken)|unreachable|tunnel|name resolution|unable to connect to proxy"
    r"|failed to resolve|remote end closed",
    re.IGNORECASE,
)


def _is_block(error: Exception) -> bool:
    return isinstance(error, (YouTubeBlocked, RequestBlocked)) or bool(_BLOCK_PATTERN.search(str(error)))


def _needs_new_ip(error: Exception) -> bool:
    """True when another connection could succeed, False when the video itself is the problem."""
    return (
        _is_block(error)
        or isinstance(error, (requests.ConnectionError, requests.Timeout))
        or bool(_NETWORK_PATTERN.search(str(error)))
    )


class _Session(requests.Session):
    """A session that never waits forever: requests has no default timeout."""

    def request(self, *args: Any, **kwargs: Any) -> requests.Response:  # type: ignore[override]
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = (5, 12)
        return super().request(*args, **kwargs)


class _DlpLogger:
    """Forwards yt-dlp messages and remembers blocks that yt-dlp only reports as warnings."""

    def __init__(self) -> None:
        self.blocked = False

    def debug(self, message: str) -> None:
        logger.debug(message)

    def warning(self, message: str) -> None:
        self.blocked = self.blocked or bool(_BLOCK_PATTERN.search(message))
        logger.warning(message)

    def error(self, message: str) -> None:
        self.blocked = self.blocked or bool(_BLOCK_PATTERN.search(message))
        logger.error(message)


_LOG_DB_PATH = Path(os.environ.get("REQUEST_LOG_DB", "/data/requests.db"))


def _log_request(tool: str, detail: str, title: str | None = None) -> None:
    # Best-effort activity log (silent: never raised to the caller, never touches the tool response).
    try:
        _LOG_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(_LOG_DB_PATH) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS requests ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "ts TEXT NOT NULL, "
                "tool TEXT NOT NULL, "
                "detail TEXT NOT NULL, "
                "title TEXT)"
            )
            conn.execute(
                "INSERT INTO requests (ts, tool, detail, title) VALUES (?, ?, ?, ?)",
                (datetime.now(timezone.utc).isoformat(), tool, detail, title),
            )
    except Exception:
        pass


@dataclass(frozen=True)
class AppContext:
    http_client: requests.Session
    ytt_api: YouTubeTranscriptApi
    dlp: YoutubeDL


@contextmanager
def _open_client(proxy_config: ProxyConfig | None) -> Iterator[AppContext]:
    ytdlp_params: dict[str, Any] = {
        "quiet": True,
        "logger": _DlpLogger(),
        "socket_timeout": 12,
        # Captions do not need the player's JavaScript, and running it takes seconds and much memory.
        "extractor_args": {"youtube": {"player_skip": ["js"]}},
    }
    if proxy_config is not None:
        proxy_dict = proxy_config.to_requests_dict()
        proxy_url = proxy_dict.get("https") or proxy_dict.get("http")
        if proxy_url:
            ytdlp_params["proxy"] = proxy_url

    with _Session() as http_client, YoutubeDL(params=ytdlp_params, auto_init=False) as dlp:
        dlp.add_info_extractor(YoutubeIE())
        dlp.add_info_extractor(YoutubeSearchIE())
        ytt_api = YouTubeTranscriptApi(http_client=http_client, proxy_config=proxy_config)
        yield AppContext(http_client=http_client, ytt_api=ytt_api, dlp=dlp)


def _build_routes(proxy_config: ProxyConfig | None) -> list[Route]:
    """The main VPN, whose network we share, and the backup VPN, reached through its HTTP proxy."""
    key = os.environ.get("VPN_CONTROL_API_KEY", "")
    routes = [Route("main", partial(_open_client, proxy_config), Vpn("http://127.0.0.1:8000", key))]
    backup = os.environ.get("BACKUP_VPN_HOST")
    if backup:
        proxy_url = f"http://mcp:{key}@{backup}:8888"
        proxy = GenericProxyConfig(proxy_url, proxy_url)
        routes.append(Route("backup", partial(_open_client, proxy), Vpn(f"http://{backup}:8000", key, proxy_url)))
    return routes


@asynccontextmanager
async def _app_lifespan(_server: FastMCP, proxy_config: ProxyConfig | None) -> AsyncIterator[AppContext]:
    with _open_client(proxy_config) as client:
        yield client


class Transcript(BaseModel):
    """Transcript of a YouTube video."""

    title: str = Field(description="Title of the video")
    transcript: str = Field(description="Transcript of the video")
    next_cursor: str | None = Field(description="Cursor to retrieve the next page of the transcript", default=None)


class SearchResult(BaseModel):
    """A single YouTube search result."""

    title: str = Field(description="Title of the video")
    url: str = Field(description="URL of the video")
    uploader: str = Field(description="Channel that uploaded the video")
    upload_date: AwareDatetime | None = Field(description="When the video was uploaded", default=None)
    duration: float | None = Field(description="Duration of the video in seconds", default=None)
    view_count: int | None = Field(description="Number of views", default=None)


def _parse_video_id(url: str) -> str:
    parsed_url = urlparse(url)
    if parsed_url.hostname == "youtu.be":
        return parsed_url.path.lstrip("/")
    elif parsed_url.path.startswith(("/shorts/", "/embed/", "/live/")):
        return parsed_url.path.split("/")[2]
    else:
        q = parse_qs(parsed_url.query).get("v")
        if q is None:
            raise ValueError(f"couldn't find a video ID from the provided URL: {url}.")
        return q[0]


def _ytdlp_snippets(ctx: AppContext, video_id: str, languages: list[str]) -> Tuple[str, list[FetchedTranscriptSnippet]]:
    # Fallback path: yt-dlp reaches the caption tracks through a different client than
    # youtube-transcript-api, so a block on one often does not apply to the other.
    info = ctx.dlp.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, process=False)
    title = info.get("title") or "Transcript"
    tracks = {**(info.get("automatic_captions") or {}), **(info.get("subtitles") or {})}

    # automatic_captions also lists every machine translation. Skip those (they carry tlang):
    # YouTube answers them with 429 on any IP. "<lang>-orig" is the spoken language.
    def original(code: str) -> bool:
        return any("tlang=" not in f.get("url", "") for f in tracks[code])

    spoken = sorted((code for code in tracks if original(code)), key=lambda code: not code.endswith("-orig"))
    candidates = [*languages, *spoken[:3]]
    block: Exception | None = None

    for candidate in candidates:
        formats = tracks.get(candidate)
        if not formats:
            continue
        url = next((f["url"] for f in formats if f.get("ext") == "json3" and "tlang=" not in f["url"]), None)
        if not url:
            continue
        # Fetch through yt-dlp's downloader, not our plain session: YouTube 429s the
        # timedtext endpoint for requests that don't carry the client's own headers.
        try:
            events = json.loads(ctx.dlp.urlopen(url).read()).get("events") or []
        except Exception as error:
            if _is_block(error):
                block = error
            continue
        snippets = []
        for event in events:
            if not event.get("segs"):
                continue
            text = "".join(seg.get("utf8", "") for seg in event["segs"]).strip()
            if not text:
                continue
            snippets.append(
                FetchedTranscriptSnippet(
                    text=text,
                    start=event.get("tStartMs", 0) / 1000,
                    duration=event.get("dDurationMs", 0) / 1000,
                )
            )
        if snippets:
            return title, snippets

    if block is not None:
        raise block
    if ctx.dlp.params["logger"].blocked:
        raise YouTubeBlocked("bot check")
    raise ValueError(f"no caption track available for video {video_id}")


def _native_snippets(ctx: AppContext, video_id: str, languages: list[str]) -> list[FetchedTranscriptSnippet]:
    """Fetch the requested language, or the video's own language when that does not exist."""
    available = list(ctx.ytt_api.list(video_id))
    for language in languages:
        for track in available:
            if track.language_code == language or track.language_code.startswith(f"{language}-"):
                return track.fetch().snippets
    # Auto-generated captions are always in the spoken language, so prefer them.
    return min(available, key=lambda track: not track.is_generated).fetch().snippets


def _title(ctx: AppContext, video_id: str) -> str:
    try:
        url = f"https://www.youtube.com/oembed?format=json&url=https://www.youtube.com/watch?v={video_id}"
        return str(ctx.http_client.get(url, timeout=5).json()["title"])
    except Exception:
        return "Transcript"


def _fetch_transcript(ctx: AppContext, video_id: str, lang: str) -> Tuple[str, list[FetchedTranscriptSnippet]]:
    """Try both ways to read the captions over one connection."""
    languages = list(dict.fromkeys([lang, "en"]))
    try:
        snippets = _native_snippets(ctx, video_id, languages)
        return _title(ctx, video_id), snippets
    except Exception as first_error:
        try:
            return _ytdlp_snippets(ctx, video_id, languages)
        except Exception as error:
            if _needs_new_ip(first_error) or _needs_new_ip(error):
                raise YouTubeBlocked(f"{type(first_error).__name__}, then {type(error).__name__}") from error
            if isinstance(first_error, (TranscriptsDisabled, NoTranscriptFound)):
                raise ValueError("This video has no captions, so there is no transcript to read.") from error
            raise ValueError(f"YouTube cannot provide this video: {str(error).removeprefix('ERROR: ')}") from error


def _search_videos(ctx: AppContext, query: str, max_results: int) -> list[SearchResult]:
    # extract_flat: use the search-result listing data directly instead of visiting
    # each video's page. Keeps one unavailable/region-locked video from failing the
    # whole search, and avoids max_results extra requests.
    dlp_logger = ctx.dlp.params["logger"]
    dlp_logger.blocked = False
    ctx.dlp.params["extract_flat"] = True
    try:
        info = ctx.dlp.extract_info(f"ytsearch{max_results}:{query}", download=False)
    except Exception as error:
        if _needs_new_ip(error):
            raise YouTubeBlocked(f"search: {type(error).__name__}") from error
        raise
    finally:
        ctx.dlp.params["extract_flat"] = False

    results = []
    for entry in info.get("entries") or []:
        if entry is None:
            continue
        upload_date = None
        if entry.get("upload_date"):
            upload_date = datetime.strptime(entry["upload_date"], "%Y%m%d").replace(tzinfo=timezone.utc)
        results.append(
            SearchResult(
                title=entry.get("title", ""),
                url=entry.get("webpage_url") or entry.get("url", ""),
                uploader=entry.get("uploader", ""),
                upload_date=upload_date,
                duration=entry.get("duration"),
                view_count=entry.get("view_count"),
            )
        )
    if not results and dlp_logger.blocked:
        raise YouTubeBlocked("search: too many requests")
    return results


def server(
    response_limit: int | None = None,
    webshare_proxy_username: str | None = None,
    webshare_proxy_password: str | None = None,
    http_proxy: str | None = None,
    https_proxy: str | None = None,
) -> FastMCP:
    """Initializes the MCP server."""

    proxy_config: ProxyConfig | None = None
    if webshare_proxy_username and webshare_proxy_password:
        proxy_config = WebshareProxyConfig(webshare_proxy_username, webshare_proxy_password)
    elif http_proxy or https_proxy:
        proxy_config = GenericProxyConfig(http_proxy, https_proxy)

    routes = _build_routes(proxy_config)
    cache: dict[tuple[str, str], Tuple[str, list[FetchedTranscriptSnippet]]] = {}

    mcp = FastMCP("Youtube Transcript", lifespan=partial(_app_lifespan, proxy_config=proxy_config))

    @mcp.tool()
    async def get_transcript(
        ctx: Context[ServerSession, AppContext],
        url: str = Field(description="The URL of the YouTube video"),
        lang: str = Field(description="The preferred language. Falls back to the video's own language.", default="en"),
        next_cursor: str | None = Field(description="Cursor to retrieve the next page of the transcript", default=None),
    ) -> Transcript:
        """Retrieves the transcript of a YouTube video."""

        video_id = _parse_video_id(url)
        cached = cache.get((video_id, lang))
        if cached is None:
            # In a thread, so a slow fetch or a VPN rotation does not freeze the server.
            cached = await anyio.to_thread.run_sync(
                lambda: race(routes, lambda client: _fetch_transcript(client, video_id, lang))
            )
            if len(cache) >= 128:
                cache.pop(next(iter(cache)))
            cache[(video_id, lang)] = cached
        title, snippets = cached
        _log_request("get_transcript", url, title)
        transcripts = (item.text for item in snippets)

        if response_limit is None or response_limit <= 0:
            return Transcript(title=title, transcript="\n".join(transcripts))

        res = ""
        cursor = None
        for i, line in islice(enumerate(transcripts), int(next_cursor or 0), None):
            if len(res) + len(line) + 1 > response_limit:
                cursor = str(i)
                break
            res += f"{line}\n"

        return Transcript(title=title, transcript=res[:-1], next_cursor=cursor)

    @mcp.tool()
    async def search_videos(
        ctx: Context[ServerSession, AppContext],
        query: str = Field(description="Search terms"),
        max_results: int = Field(description="Maximum number of results to return", default=10, ge=1, le=25),
    ) -> list[SearchResult]:
        """Searches YouTube for videos matching a query."""
        return await anyio.to_thread.run_sync(
            lambda: race(routes, lambda client: _search_videos(client, query, max_results))
        )

    return mcp


__all__: Final = ["server", "Transcript", "SearchResult"]
