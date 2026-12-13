from __future__ import annotations

import asyncio
import hashlib
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse


def _ensure_astrbot_stubs() -> None:
    """Provide minimal module stubs when running unit tests outside AstrBot."""
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        aiohttp_mod = types.ModuleType("aiohttp")

        class _ClientTimeout:
            def __init__(self, total=None, sock_connect=None, sock_read=None):
                self.total = total
                self.sock_connect = sock_connect
                self.sock_read = sock_read

        class _ClientError(Exception):
            pass

        aiohttp_mod.ClientTimeout = _ClientTimeout
        aiohttp_mod.ClientError = _ClientError
        aiohttp_mod.ClientSession = object
        aiohttp_mod.ClientResponse = object
        sys.modules["aiohttp"] = aiohttp_mod

    try:
        import aiofiles  # noqa: F401
    except ImportError:
        aiofiles_mod = types.ModuleType("aiofiles")

        class _AsyncFile:
            def __init__(self, path, mode):
                self._f = open(path, mode)

            async def write(self, data: bytes):
                return self._f.write(data)

            async def close(self):
                self._f.close()

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                self._f.close()
                return False

        async def _async_open(path, mode="rb"):
            return _AsyncFile(path, mode)

        aiofiles_mod.open = _async_open
        sys.modules["aiofiles"] = aiofiles_mod

    if "core.platform" not in sys.modules:
        try:
            import qrcode  # noqa: F401
        except ImportError:
            core_pkg = types.ModuleType("core")
            core_pkg.__path__ = [str(REPO_ROOT / "core")]  # type: ignore[attr-defined]
            sys.modules.setdefault("core", core_pkg)
            plat_pkg = types.ModuleType("core.platform")
            plat_pkg.__path__ = [str(REPO_ROOT / "core" / "platform")]  # type: ignore[attr-defined]
            sys.modules["core.platform"] = plat_pkg

    if "astrbot" in sys.modules:
        return
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    api_mod.logger = SimpleNamespace(
        debug=lambda *a, **kw: None,
        info=lambda *a, **kw: None,
        warning=lambda *a, **kw: None,
        error=lambda *a, **kw: None,
    )
    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod

    core_mod = types.ModuleType("astrbot.core")
    cfg_pkg = types.ModuleType("astrbot.core.config")
    cfg_mod = types.ModuleType("astrbot.core.config.astrbot_config")
    cfg_mod.AstrBotConfig = dict
    star_pkg = types.ModuleType("astrbot.core.star")
    ctx_mod = types.ModuleType("astrbot.core.star.context")
    ctx_mod.Context = object
    utils_pkg = types.ModuleType("astrbot.core.utils")
    path_mod = types.ModuleType("astrbot.core.utils.astrbot_path")
    path_mod.get_astrbot_plugin_data_path = lambda: "."
    path_mod.get_astrbot_plugin_path = lambda: "."
    path_mod.get_astrbot_temp_path = lambda: "."
    sys.modules.update(
        {
            "astrbot.core": core_mod,
            "astrbot.core.config": cfg_pkg,
            "astrbot.core.config.astrbot_config": cfg_mod,
            "astrbot.core.star": star_pkg,
            "astrbot.core.star.context": ctx_mod,
            "astrbot.core.utils": utils_pkg,
            "astrbot.core.utils.astrbot_path": path_mod,
        }
    )


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_ensure_astrbot_stubs()

from core.config import MusicPlayerConfig  # noqa: E402
from core.platform.subsonic import SubsonicMusic  # noqa: E402


class _FakeHeaders(dict):
    pass


class _FakeContent:
    def __init__(self, chunks: list[bytes], *, abort_with: BaseException | None = None):
        self._chunks = chunks
        self._abort_with = abort_with

    async def iter_chunked(self, _size: int):
        for idx, chunk in enumerate(self._chunks):
            if self._abort_with is not None and idx == 1:
                raise self._abort_with
            yield chunk


class _FakeResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        json_data: dict | None = None,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
        abort_with: BaseException | None = None,
    ):
        self.status = status
        self._json_data = json_data
        self.headers = _FakeHeaders(headers or {})
        self.content = _FakeContent(chunks or [], abort_with=abort_with)

    async def json(self, content_type=None):
        del content_type
        return self._json_data

    async def read(self) -> bytes:
        return b"".join(self.content._chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeSession:
    def __init__(self, responder):
        self._responder = responder
        self.calls: list[str] = []

    def get(self, url: str, **_kwargs):
        self.calls.append(url)
        return self._responder(url)

    async def close(self):
        return None


def _make_player(
    tmp_dir: Path,
    *,
    base_url: str = "http://127.0.0.1:4533",
    username: str = "tester",
    password: str = "secret123",
    quality: str = "sq",
) -> SubsonicMusic:
    players = MusicPlayerConfig(
        [
            {
                "__template_key": "subsonic",
                "enable": True,
                "priority": 90,
                "trigger_words": ["Subsonic点歌"],
                "base_url": base_url,
                "username": username,
                "password": password,
                "quality": quality,
                "proxy": "",
            }
        ]
    )
    cfg = SimpleNamespace(players=players, temp_dir=tmp_dir)
    return SubsonicMusic(cfg)  # type: ignore[arg-type]


class TestSubsonicMusic(unittest.IsolatedAsyncioTestCase):
    def test_rest_root_and_auth_params(self) -> None:
        with TemporaryDirectory() as tmp:
            p1 = _make_player(Path(tmp), base_url="http://127.0.0.1:9527/sub/")
            self.assertEqual(p1._rest_root(), "http://127.0.0.1:9527/sub/rest")

            p2 = _make_player(Path(tmp), base_url="http://127.0.0.1:4533/rest")
            self.assertEqual(p2._rest_root(), "http://127.0.0.1:4533/rest")

            auth = p1._auth_params()
            self.assertEqual(auth["u"], "tester")
            expected = hashlib.md5(f"secret123{auth['s']}".encode()).hexdigest()
            self.assertEqual(auth["t"], expected)

    async def test_fetch_songs_and_lyrics(self) -> None:
        def responder(url: str):
            ep = urlparse(url).path.rsplit("/", 1)[-1]
            if ep == "search3.view":
                return _FakeResponse(
                    json_data={
                        "subsonic-response": {
                            "status": "ok",
                            "searchResult3": {
                                "song": [
                                    {
                                        "id": "track-1",
                                        "title": "Sample Song",
                                        "artist": "Sample Artist",
                                        "duration": 215,
                                        "coverArt": "cov-1",
                                        "suffix": "flac",
                                        "bitRate": 999,
                                    }
                                ]
                            },
                        }
                    }
                )
            if ep == "getLyricsBySongId.view":
                return _FakeResponse(
                    json_data={
                        "subsonic-response": {
                            "status": "ok",
                            "lyricsList": {
                                "structuredLyrics": [
                                    {
                                        "line": [
                                            {"start": 12500, "value": "First line"},
                                            {"start": 25000, "value": "Second line"},
                                        ]
                                    }
                                ]
                            },
                        }
                    }
                )
            raise AssertionError(f"Unexpected endpoint: {url}")

        with TemporaryDirectory() as tmp:
            player = _make_player(Path(tmp), quality="hq")
            player.session = _FakeSession(responder)  # type: ignore[assignment]
            songs = await player.fetch_songs("Sample Song", limit=5)
            self.assertEqual(len(songs), 1)
            song = songs[0]
            self.assertEqual(song.id, "track-1")
            self.assertEqual(song.source, "subsonic")
            self.assertEqual(song.duration, 215000)
            self.assertEqual(song.quality, "FLAC 999kbps")
            self.assertIn("maxBitRate=320", song.audio_url or "")
            parsed = parse_qs(urlparse(song.audio_url or "").query)
            self.assertEqual(parsed["id"], ["track-1"])
            self.assertIn("getCoverArt.view", song.cover_url or "")
            cover_qs = parse_qs(urlparse(song.cover_url or "").query)
            self.assertEqual(cover_qs["id"], ["cov-1"])

            song.audio_url = None
            await player.fetch_extra(song)
            self.assertIn("stream.view", song.audio_url or "")

            await player.fetch_lyrics(song)
            self.assertIn("[00:12.50]First line", song.lyrics or "")
            self.assertIn("[00:25.00]Second line", song.lyrics or "")

            # Single-object line in structuredLyrics
            def single_line_responder(url: str):
                ep = urlparse(url).path.rsplit("/", 1)[-1]
                if ep == "getLyricsBySongId.view":
                    return _FakeResponse(
                        json_data={
                            "subsonic-response": {
                                "status": "ok",
                                "lyricsList": {
                                    "structuredLyrics": {
                                        "line": {"start": 5000, "value": "Solo line"}
                                    }
                                },
                            }
                        }
                    )
                raise AssertionError(f"Unexpected endpoint: {url}")

            song.lyrics = None
            player.session = _FakeSession(single_line_responder)  # type: ignore[assignment]
            await player.fetch_lyrics(song)
            self.assertEqual(song.lyrics, "[00:05.00]Solo line")

    def test_suffix_from_magic_adts_vs_mp3(self) -> None:
        self.assertEqual(SubsonicMusic._suffix_from_magic(b"\xff\xf1\x50\x80"), ".aac")
        self.assertEqual(SubsonicMusic._suffix_from_magic(b"\xff\xf9\x50\x80"), ".aac")
        self.assertEqual(SubsonicMusic._suffix_from_magic(b"\xff\xfb\x90\x64"), ".mp3")
        self.assertEqual(SubsonicMusic._suffix_from_magic(b"\xff\xe3\x18\xc4"), ".mp3")
        self.assertEqual(SubsonicMusic._suffix_from_magic(b"ID3\x04\x00"), ".mp3")

    async def test_download_audio_magic_and_error_handling(self) -> None:
        with TemporaryDirectory() as tmp:
            player = _make_player(Path(tmp))
            flac_payload = b"fLaC" + b"\x00" * 5000
            player.session = _FakeSession(  # type: ignore[assignment]
                lambda _url: _FakeResponse(
                    headers={"Content-Type": "audio/mpeg"},
                    chunks=[flac_payload],
                )
            )
            songs = await _make_song(player)
            out = await player.download_audio(songs)
            self.assertIsNotNone(out)
            assert out is not None
            self.assertEqual(out.suffix, ".flac")
            self.assertTrue(out.is_file())

            # Short valid track (< 4096 bytes) should succeed
            player.session = _FakeSession(  # type: ignore[assignment]
                lambda _url: _FakeResponse(
                    headers={"Content-Type": "audio/aac"},
                    chunks=[b"\xff\xf1\x50\x80" + b"\x00" * 64],
                )
            )
            short_out = await player.download_audio(songs)
            self.assertIsNotNone(short_out)
            assert short_out is not None
            self.assertEqual(short_out.suffix, ".aac")

            # Reject HTML, XML, and unrecognized octet-stream payloads
            for hdrs, body in [
                ({"Content-Type": "text/html"}, b"<html>error</html>"),
                (
                    {"Content-Type": "application/octet-stream"},
                    b"<!DOCTYPE html><html>not audio</html>" + b" " * 100,
                ),
                (
                    {"Content-Type": "application/octet-stream"},
                    b"<?xml version='1.0' encoding='UTF-8'?><subsonic-response/>",
                ),
                (
                    {"Content-Type": "application/octet-stream"},
                    b"not valid audio bytes at all",
                ),
            ]:
                player.session = _FakeSession(  # type: ignore[assignment]
                    lambda _url, _h=hdrs, _b=body: _FakeResponse(
                        headers=_h, chunks=[_b]
                    )
                )
                self.assertIsNone(await player.download_audio(songs))

            # CancelledError mid-stream must clean up partial temp file and re-raise
            existing = set(Path(tmp).iterdir())
            player.session = _FakeSession(  # type: ignore[assignment]
                lambda _url: _FakeResponse(
                    headers={"Content-Type": "audio/mpeg"},
                    chunks=[b"ID3" + b"\x00" * 64, b"\x00" * 64],
                    abort_with=asyncio.CancelledError(),
                )
            )
            with self.assertRaises(asyncio.CancelledError):
                await player.download_audio(songs)
            self.assertEqual(set(Path(tmp).iterdir()), existing)


async def _make_song(player: SubsonicMusic):
    from core.model import Song

    return Song(
        id="track-1",
        source="subsonic",
        name="Sample Song",
        artists="Sample Artist",
        audio_url=player._build_url("stream.view", {"id": "track-1"}),
        note="mp3",
    )


if __name__ == "__main__":
    unittest.main()
