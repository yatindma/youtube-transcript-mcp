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
import threading
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache, partial
from itertools import islice
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Tuple, TypeVar
from typing import Final
from urllib.parse import urlparse, parse_qs

import anyio.to_thread
import requests
from bs4 import BeautifulSoup
from mcp import ServerSession
from mcp.server import FastMCP
from mcp.server.fastmcp import Context
from pydantic import Field, BaseModel, AwareDatetime
from youtube_transcript_api import YouTubeTranscriptApi, FetchedTranscriptSnippet, RequestBlocked
from youtube_transcript_api.proxies import WebshareProxyConfig, GenericProxyConfig, ProxyConfig
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeIE, YoutubeSearchIE

from mcp_youtube_transcript import vpn

logger = logging.getLogger(__name__)

T = TypeVar("T")

MAX_ATTEMPTS = 3

# One YouTube call at a time: a VPN rotation cuts every request in flight.
_youtube_lock = threading.Lock()

_BLOCK_PATTERN = re.compile(r"not a bot|too many requests|HTTP Error 429|429 Client Error", re.IGNORECASE)


class YouTubeBlocked(Exception):
    """YouTube refused the request because of our IP address."""


def _is_block(error: Exception) -> bool:
    return isinstance(error, (YouTubeBlocked, RequestBlocked)) or bool(_BLOCK_PATTERN.search(str(error)))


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


@asynccontextmanager
async def _app_lifespan(_server: FastMCP, proxy_config: ProxyConfig | None) -> AsyncIterator[AppContext]:
    ytdlp_params: dict[str, Any] = {"quiet": True, "logger": _DlpLogger()}
    if proxy_config is not None:
        proxy_dict = proxy_config.to_requests_dict()
        proxy_url = proxy_dict.get("https") or proxy_dict.get("http")
        if proxy_url:
            ytdlp_params["proxy"] = proxy_url

    with requests.Session() as http_client, YoutubeDL(params=ytdlp_params, auto_init=False) as dlp:
        dlp.add_info_extractor(YoutubeIE())
        dlp.add_info_extractor(YoutubeSearchIE())
        ytt_api = YouTubeTranscriptApi(http_client=http_client, proxy_config=proxy_config)
        yield AppContext(http_client=http_client, ytt_api=ytt_api, dlp=dlp)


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


def _with_new_ip_on_block(ctx: AppContext, call: Callable[[], T]) -> T:
    """Run call; when YouTube blocks our IP, switch the VPN to a new one and run it again."""
    with _youtube_lock:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return call()
            except YouTubeBlocked:
                logger.warning("YouTube blocked this IP (attempt %d of %d)", attempt, MAX_ATTEMPTS)
                if attempt == MAX_ATTEMPTS or not vpn.rotate_ip():
                    raise
                # Drop cookies and pooled connections that belong to the old IP.
                ctx.http_client.cookies.clear()
                ctx.http_client.close()
                ctx.dlp.cookiejar.clear()
                ctx.dlp.close()
    raise AssertionError("unreachable")


def _ytdlp_snippets(ctx: AppContext, video_id: str, languages: list[str]) -> Tuple[str, list[FetchedTranscriptSnippet]]:
    # Fallback path: yt-dlp reaches the caption tracks through a different client than
    # youtube-transcript-api, so a block on one often does not apply to the other.
    info = ctx.dlp.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, process=False)
    title = info.get("title") or "Transcript"
    tracks = {**(info.get("automatic_captions") or {}), **(info.get("subtitles") or {})}

    # automatic_captions lists every machine-translated language, so only the requested
    # languages and the video's own are worth trying — anything else is a translation.
    candidates = [*languages, info.get("language") or ""]

    for candidate in candidates:
        formats = tracks.get(candidate)
        if not formats:
            continue
        url = next((f["url"] for f in formats if f.get("ext") == "json3"), None)
        if not url:
            continue
        # Fetch through yt-dlp's downloader, not our plain session: YouTube 429s the
        # timedtext endpoint for requests that don't carry the client's own headers.
        try:
            events = json.loads(ctx.dlp.urlopen(url).read()).get("events") or []
        except Exception as error:
            if _is_block(error):
                raise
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

    raise ValueError(f"no caption track available for video {video_id}")


@lru_cache
def _get_transcript_snippets(ctx: AppContext, video_id: str, lang: str) -> Tuple[str, list[FetchedTranscriptSnippet]]:
    if lang == "en":
        languages = ["en"]
    else:
        languages = [lang, "en"]

    try:
        page = ctx.http_client.get(
            f"https://www.youtube.com/watch?v={video_id}", headers={"Accept-Language": ",".join(languages)}
        )
        page.raise_for_status()
        soup = BeautifulSoup(page.text, "html.parser")
        title = soup.title.string if soup.title and soup.title.string else "Transcript"

        transcripts = ctx.ytt_api.fetch(video_id, languages=languages)
        return title, transcripts.snippets
    except Exception as first_error:
        try:
            return _ytdlp_snippets(ctx, video_id, languages)
        except Exception as error:
            if _is_block(first_error) or _is_block(error):
                raise YouTubeBlocked("YouTube is blocking the server's IP address, try again in a minute") from error
            raise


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
        if _is_block(error):
            raise YouTubeBlocked("YouTube is blocking the server's IP address, try again in a minute") from error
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
        raise YouTubeBlocked("YouTube is blocking the server's IP address, try again in a minute")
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

    mcp = FastMCP("Youtube Transcript", lifespan=partial(_app_lifespan, proxy_config=proxy_config))

    @mcp.tool()
    async def get_transcript(
        ctx: Context[ServerSession, AppContext],
        url: str = Field(description="The URL of the YouTube video"),
        lang: str = Field(description="The preferred language for the transcript", default="en"),
        next_cursor: str | None = Field(description="Cursor to retrieve the next page of the transcript", default=None),
    ) -> Transcript:
        """Retrieves the transcript of a YouTube video."""

        app = ctx.request_context.lifespan_context
        video_id = _parse_video_id(url)
        # In a thread, so a slow fetch or a VPN rotation does not freeze the server.
        title, snippets = await anyio.to_thread.run_sync(
            lambda: _with_new_ip_on_block(app, lambda: _get_transcript_snippets(app, video_id, lang))
        )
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
        app = ctx.request_context.lifespan_context
        return await anyio.to_thread.run_sync(
            lambda: _with_new_ip_on_block(app, lambda: _search_videos(app, query, max_results))
        )

    return mcp


__all__: Final = ["server", "Transcript", "SearchResult"]
