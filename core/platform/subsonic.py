import asyncio
import hashlib
import secrets
import uuid
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlencode

import aiofiles
import aiohttp

from astrbot.api import logger

from ..config import PluginConfig
from ..model import Platform, Song
from .base import BaseMusicPlayer


class SubsonicMusic(BaseMusicPlayer):
    """Generic Subsonic / OpenSubsonic music source adapter (Navidrome, LXServer, etc.)."""

    platform: ClassVar[Platform] = Platform(
        name="subsonic",
        display_name="Subsonic",
    )
    supported_audio_qualities: ClassVar[tuple[str, ...]] = (
        "standard",
        "hq",
        "sq",
        "hires",
    )
    API_VERSION = "1.16.1"
    CLIENT_NAME = "astrbot_plugin_music"
    _CONTENT_TYPE_SUFFIX: ClassVar[dict[str, str]] = {
        "audio/flac": ".flac",
        "audio/x-flac": ".flac",
        "audio/mpeg": ".mp3",
        "audio/mp3": ".mp3",
        "audio/mp4": ".m4a",
        "audio/x-m4a": ".m4a",
        "audio/m4a": ".m4a",
        "audio/aac": ".aac",
        "audio/ogg": ".ogg",
        "audio/x-ogg": ".ogg",
        "audio/opus": ".opus",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
    }
    _ALLOWED_SUFFIXES: ClassVar[frozenset[str]] = frozenset(
        {".mp3", ".flac", ".mflac", ".m4a", ".aac", ".ogg", ".opus", ".wav"}
    )
    _NON_AUDIO_CONTENT_TYPES: ClassVar[frozenset[str]] = frozenset(
        {"text/html", "application/json", "text/xml", "application/xml", "text/plain"}
    )

    def __init__(self, config: PluginConfig):
        """Configure the Subsonic adapter with server endpoint and credentials.

        Args:
            config: Shared music plugin configuration.
        """
        super().__init__(config)
        self.base_url = (
            getattr(self.platform_cfg, "base_url", None) or ""
        ).strip().rstrip("/")
        self.username = (getattr(self.platform_cfg, "username", None) or "").strip()
        self.password = getattr(self.platform_cfg, "password", None) or ""

    def _rest_root(self) -> str:
        """Return the normalized Subsonic REST base URL."""
        if not self.base_url:
            return ""
        if self.base_url.endswith("/rest"):
            return self.base_url
        return f"{self.base_url}/rest"

    def _auth_params(self) -> dict[str, str]:
        """Build salted MD5 token authentication parameters for Subsonic API."""
        salt = secrets.token_hex(6)
        token = hashlib.md5(f"{self.password}{salt}".encode()).hexdigest()
        return {
            "u": self.username,
            "t": token,
            "s": salt,
            "v": self.API_VERSION,
            "c": self.CLIENT_NAME,
            "f": "json",
        }

    def _build_url(
        self, endpoint: str, extra: dict[str, Any] | None = None
    ) -> str:
        """Construct an authenticated Subsonic REST endpoint URL."""
        root = self._rest_root()
        if not root:
            return ""
        params = self._auth_params()
        if extra:
            for key, value in extra.items():
                if value is not None and value != "":
                    params[key] = str(value)
        return f"{root}/{endpoint}?{urlencode(params)}"

    def _stream_params(
        self, song_id: str, quality: str | None = None
    ) -> dict[str, Any]:
        """Build `stream.view` query parameters based on configured quality."""
        params: dict[str, Any] = {"id": song_id}
        resolved_quality = (
            quality or getattr(self.platform_cfg, "quality", None) or "sq"
        ).strip().lower()
        if resolved_quality == "standard":
            params["maxBitRate"] = 128
        elif resolved_quality == "hq":
            params["maxBitRate"] = 320
        return params

    async def _request_json(
        self, endpoint: str, extra: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Send one Subsonic REST request and return the inner `subsonic-response`."""
        if not self.base_url or not self.username:
            logger.warning("Subsonic base_url or username is not configured; skipping.")
            return None

        url = self._build_url(endpoint, extra)
        session = self._get_session()
        proxy = getattr(self.platform_cfg, "proxy", None) or None
        try:
            async with session.get(
                url,
                headers=self.HEADERS,
                proxy=proxy,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                if response.status != 200:
                    logger.warning(
                        f"Subsonic {endpoint} returned HTTP {response.status}"
                    )
                    return None
                payload = await response.json(content_type=None)
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError) as exc:
            logger.warning(f"Subsonic {endpoint} failed: {exc}")
            return None

        if not isinstance(payload, dict):
            return None
        sub_resp = payload.get("subsonic-response")
        if not isinstance(sub_resp, dict):
            return None
        if sub_resp.get("status") != "ok":
            logger.warning(f"Subsonic {endpoint} error: {sub_resp.get('error')}")
            return None
        return sub_resp

    async def fetch_songs(
        self,
        keyword: str,
        limit: int = 5,
        extra: str | None = None,
    ) -> list[Song]:
        """Search songs via OpenSubsonic `search3.view`.

        Args:
            keyword: Song title or artist search string.
            limit: Maximum number of songs to return.
            extra: Unused platform routing parameter.

        Returns:
            Matching normalized ``Song`` objects.
        """
        del extra
        query = keyword.strip()
        if not query or limit <= 0:
            return []

        sub_resp = await self._request_json(
            "search3.view",
            {"query": query, "songCount": limit, "artistCount": 0, "albumCount": 0},
        )
        if not sub_resp:
            return []

        search_result = sub_resp.get("searchResult3") or {}
        raw_songs = search_result.get("song") or []
        if isinstance(raw_songs, dict):
            raw_songs = [raw_songs]
        if not isinstance(raw_songs, list):
            return []

        songs: list[Song] = []
        for item in raw_songs[:limit]:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            song_id = str(item["id"])
            title = str(item.get("title") or "").strip()
            artist = str(item.get("artist") or "").strip()
            duration_sec = item.get("duration")
            duration_ms = (
                int(duration_sec) * 1000
                if isinstance(duration_sec, (int, float)) and duration_sec > 0
                else None
            )
            cover_id = str(item.get("coverArt") or "").strip()
            suffix = str(item.get("suffix") or "").strip().lower().lstrip(".")
            bitrate = item.get("bitRate")
            quality_label = " ".join(
                part
                for part in (
                    suffix.upper() if suffix else "",
                    f"{bitrate}kbps" if bitrate else "",
                )
                if part
            ) or None
            songs.append(
                Song(
                    id=song_id,
                    source=self.platform.name,
                    name=title or song_id,
                    artists=artist,
                    duration=duration_ms,
                    cover_url=(
                        self._build_url("getCoverArt.view", {"id": cover_id, "size": 400})
                        if cover_id
                        else None
                    ),
                    audio_url=self._build_url(
                        "stream.view", self._stream_params(song_id)
                    ),
                    quality=quality_label,
                    note=suffix or None,
                )
            )
        return songs

    async def fetch_extra(self, song: Song) -> Song:
        """Populate missing streaming URL metadata for a Subsonic song."""
        if not song.audio_url and song.id and self.base_url and self.username:
            song.audio_url = self._build_url(
                "stream.view", self._stream_params(song.id)
            )
        return song

    async def fetch_comments(self, song: Song) -> Song:
        """Subsonic has no comment endpoint; return song with empty comments list."""
        if song.comments is None:
            song.comments = []
        return song

    async def fetch_lyrics(self, song: Song) -> Song:
        """Fetch synced or plain lyrics via OpenSubsonic endpoints."""
        if song.lyrics:
            return song

        if song.id:
            sub_resp = await self._request_json(
                "getLyricsBySongId.view", {"id": song.id}
            )
            if sub_resp:
                lyrics_list = sub_resp.get("lyricsList") or {}
                structured = lyrics_list.get("structuredLyrics") or []
                if isinstance(structured, dict):
                    structured = [structured]
                if isinstance(structured, list):
                    for block in structured:
                        if not isinstance(block, dict):
                            continue
                        formatted: list[str] = []
                        raw_lines = block.get("line") or []
                        if isinstance(raw_lines, dict):
                            raw_lines = [raw_lines]
                        if not isinstance(raw_lines, list):
                            continue
                        for line in raw_lines:
                            if not isinstance(line, dict):
                                continue
                            value = str(line.get("value") or "").strip()
                            if not value:
                                continue
                            start = line.get("start")
                            if isinstance(start, (int, float)) and start >= 0:
                                ms = int(start)
                                mins, rem = divmod(ms, 60000)
                                secs = (rem % 60000) / 1000.0
                                formatted.append(f"[{mins:02d}:{secs:05.2f}]{value}")
                            else:
                                formatted.append(value)
                        if formatted:
                            song.lyrics = "\n".join(formatted)
                            return song

        if song.name:
            sub_resp = await self._request_json(
                "getLyrics.view",
                {"artist": song.artists or "", "title": song.name},
            )
            if sub_resp:
                text = (sub_resp.get("lyrics") or {}).get("value")
                if isinstance(text, str) and text.strip():
                    song.lyrics = text.strip()
        return song

    @staticmethod
    def _suffix_from_magic(head: bytes) -> str | None:
        """Infer an audio extension from leading magic bytes."""
        if head.startswith(b"fLaC"):
            return ".flac"
        if head.startswith(b"OggS"):
            return ".ogg"
        if head.startswith(b"RIFF") and len(head) >= 12 and head[8:12] == b"WAVE":
            return ".wav"
        if len(head) >= 12 and head[4:8] == b"ftyp":
            return ".m4a"
        if head.startswith(b"ID3"):
            return ".mp3"
        if len(head) >= 2 and head[0] == 0xFF:
            if (head[1] & 0xF6) == 0xF0:
                return ".aac"
            if (head[1] & 0xE0) == 0xE0 and (head[1] & 0x06) != 0x00:
                return ".mp3"
        return None

    @staticmethod
    def _is_error_payload(head: bytes) -> bool:
        """Detect HTML, XML, JSON, or Subsonic API error payloads."""
        stripped = head.lstrip()
        if not stripped:
            return True
        return stripped[:64].lower().startswith(
            (
                b"<?xml",
                b"<!doctype",
                b"<html",
                b"<subsonic-response",
                b"{",
            )
        )

    def _is_valid_audio_start(self, content_type: str, head: bytes) -> bool:
        """Validate leading stream bytes and Content-Type before accepting audio."""
        if self._is_error_payload(head):
            return False
        return bool(self._suffix_from_magic(head)) or content_type.startswith("audio/")

    def _infer_suffix(
        self, content_type: str | None, song: Song, head: bytes = b""
    ) -> str:
        """Determine the best audio file extension using magic bytes, MIME, and note."""
        magic_suffix = self._suffix_from_magic(head)
        if magic_suffix:
            return magic_suffix
        if content_type:
            mime = content_type.split(";", 1)[0].strip().lower()
            if mime in self._CONTENT_TYPE_SUFFIX:
                return self._CONTENT_TYPE_SUFFIX[mime]
        if song.note:
            candidate = "." + song.note.strip().lower().lstrip(".")
            if candidate in self._ALLOWED_SUFFIXES:
                return candidate
        return ".mp3"

    async def download_audio(
        self, song: Song, quality: str | None = None
    ) -> Path | None:
        """Download audio stream from Subsonic `stream.view` with validation.

        Args:
            song: Track to download.
            quality: Optional requested quality tier.

        Returns:
            Local path to the downloaded audio file, or None if invalid/failed.
        """
        stream_url = (
            self._build_url("stream.view", self._stream_params(song.id, quality))
            if song.id and self.base_url and self.username
            else song.audio_url
        )
        if not stream_url:
            return None

        self.cfg.temp_dir.mkdir(parents=True, exist_ok=True)
        proxy = getattr(self.platform_cfg, "proxy", None) or None
        session = self._get_session()
        file_path: Path | None = None
        try:
            async with session.get(
                stream_url,
                headers=self.HEADERS,
                proxy=proxy,
                timeout=aiohttp.ClientTimeout(
                    total=None, sock_connect=15, sock_read=30
                ),
            ) as response:
                if response.status != 200:
                    logger.warning(
                        f"Subsonic audio download failed: HTTP {response.status}"
                    )
                    return None
                content_type = (
                    (response.headers.get("Content-Type") or "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                )
                if content_type in self._NON_AUDIO_CONTENT_TYPES:
                    logger.warning(
                        f"Subsonic stream returned non-audio Content-Type: {content_type}"
                    )
                    return None

                first_chunk = b""
                total_bytes = 0
                out = None
                try:
                    async for chunk in response.content.iter_chunked(8192):
                        if not chunk:
                            continue
                        if out is None:
                            first_chunk += chunk
                            if self._is_error_payload(first_chunk):
                                logger.warning(
                                    "Subsonic stream payload looks like HTML/XML/JSON; aborted."
                                )
                                return None
                            if len(first_chunk) < 16:
                                continue
                            if not self._is_valid_audio_start(
                                content_type, first_chunk[:16]
                            ):
                                logger.warning(
                                    f"Subsonic stream returned unrecognized payload (Content-Type: {content_type})"
                                )
                                return None
                            suffix = self._infer_suffix(
                                content_type, song, first_chunk[:16]
                            )
                            file_path = self.cfg.temp_dir / f"{uuid.uuid4().hex}{suffix}"
                            out = await aiofiles.open(file_path, "wb")
                            await out.write(first_chunk)
                            total_bytes += len(first_chunk)
                        else:
                            await out.write(chunk)
                            total_bytes += len(chunk)
                    if out is None:
                        if not first_chunk or not self._is_valid_audio_start(
                            content_type, first_chunk
                        ):
                            logger.warning(
                                f"Subsonic stream invalid or empty ({len(first_chunk)} bytes)."
                            )
                            return None
                        suffix = self._infer_suffix(content_type, song, first_chunk)
                        file_path = self.cfg.temp_dir / f"{uuid.uuid4().hex}{suffix}"
                        out = await aiofiles.open(file_path, "wb")
                        await out.write(first_chunk)
                        total_bytes = len(first_chunk)
                finally:
                    if out is not None:
                        await out.close()

            if total_bytes == 0:
                if file_path is not None:
                    file_path.unlink(missing_ok=True)
                logger.warning("Subsonic downloaded audio is empty.")
                return None
            return file_path
        except BaseException as exc:
            if file_path is not None:
                file_path.unlink(missing_ok=True)
            if isinstance(exc, asyncio.CancelledError) or not isinstance(exc, Exception):
                raise
            logger.error(f"Subsonic audio download error: {exc}")
            return None
