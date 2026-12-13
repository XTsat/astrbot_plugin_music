from __future__ import annotations

from types import SimpleNamespace

import pytest
from astrbot.core.message.components import Music, Plain
from astrbot.core.message.message_event_result import MessageChain

from core.model import Song
from core.sender import MusicSender


class FakeEvent:
    unified_msg_origin = "wechat_native:FriendMessage:peer"

    def __init__(self, platform: str, error: Exception | None = None) -> None:
        self.platform = platform
        self.error = error
        self.sent = []

    def get_platform_name(self) -> str:
        return self.platform

    def get_sender_id(self) -> str:
        return "user"

    def get_sender_name(self) -> str:
        return "user"

    def plain_result(self, text: str):
        return MessageChain(chain=[Plain(text)])

    async def send(self, message) -> None:
        # Only the music card fails; later fallback messages go through.
        if self.error and isinstance(message.chain[0], Music):
            raise self.error
        self.sent.append(message)


class NativeAPIError(Exception):
    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"Native API HTTP {status}")


class SendError(Exception):
    def __init__(self, state: str) -> None:
        self.state = state
        super().__init__(f"Native send requires inspection: {state}")


def make_sender() -> MusicSender:
    sender = object.__new__(MusicSender)
    sender.cfg = SimpleNamespace(
        send_config=SimpleNamespace(
            record_unsupported=[],
            file_unsupported=[],
            ark_key="",
            enable_comments=False,
            enable_lyrics=False,
        ),
        search_config=SimpleNamespace(recall_select=False),
    )
    sender._selection_message_ids = {}

    async def record_play(platform, song) -> None:
        pass

    sender.music_service = SimpleNamespace(
        store=SimpleNamespace(record_play=record_play)
    )
    return sender


class FakePlayer:
    platform = SimpleNamespace(name="netease", display_name="网易云")

    async def fetch_extra(self, song: Song) -> Song:
        return song


async def send_song(event: FakeEvent, song: Song) -> list:
    """Send through native_card with a text fallback; return what was sent."""
    sent, _ = await make_sender().send_song(
        event, FakePlayer(), song, modes=["native_card", "text"]
    )
    assert sent
    return [type(message.chain[0]) for message in event.sent]


def make_song(**fields) -> Song:
    values = {
        "id": "1",
        "card_type": "163",
        "name": "晴天",
        "artists": "周杰伦",
        "cover_url": "https://cdn.example/sunny.jpg",
        "page_url": "https://music.163.com/song?id=1",
        "audio_url": "https://cdn.example/sunny.mp3",
    }
    return Song(**{**values, **fields})


@pytest.mark.parametrize(
    ("platform", "supported"),
    [("aiocqhttp", True), ("wechat_native", True), ("telegram", False)],
)
def test_native_card_platforms(platform: str, supported: bool) -> None:
    event = FakeEvent(platform)
    assert make_sender()._is_mode_supported("native_card", event) is supported
    assert make_sender()._is_mode_supported("ark_card", event) is (
        platform == "aiocqhttp"
    )


@pytest.mark.asyncio
async def test_wechat_native_card_sends_music_component() -> None:
    event = FakeEvent("wechat_native")
    assert await make_sender()._send_card(event, None, make_song())
    [message] = event.sent
    [component] = message.chain
    assert isinstance(component, Music)
    assert (
        component.url,
        component.audio,
        component.title,
        component.content,
        component.image,
    ) == (
        "https://music.163.com/song?id=1",
        "https://cdn.example/sunny.mp3",
        "晴天",
        "周杰伦",
        "https://cdn.example/sunny.jpg",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [ValueError("rejected"), NativeAPIError(400), SendError("failed")],
)
async def test_rejected_wechat_card_falls_back_to_next_mode(error) -> None:
    event = FakeEvent("wechat_native", error)
    assert await send_song(event, make_song()) == [Plain]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [TimeoutError(), NativeAPIError(503), SendError("needs_review")],
)
async def test_unconfirmed_wechat_card_is_not_sent_again(error) -> None:
    event = FakeEvent("wechat_native", error)
    assert await send_song(event, make_song()) == []


@pytest.mark.asyncio
async def test_wechat_card_does_not_need_card_type() -> None:
    event = FakeEvent("wechat_native")
    assert await send_song(event, make_song(card_type=None)) == [Music]


@pytest.mark.asyncio
async def test_qq_card_still_needs_card_type(monkeypatch) -> None:
    async def send_msg(event, payloads):
        raise AssertionError("a card was sent")

    monkeypatch.setattr(MusicSender, "send_msg", staticmethod(send_msg))
    event = FakeEvent("aiocqhttp")
    assert await send_song(event, make_song(card_type=None)) == [Plain]


@pytest.mark.asyncio
async def test_card_without_audio_is_skipped() -> None:
    event = FakeEvent("wechat_native")
    assert not await make_sender()._send_card(event, None, make_song(audio_url=None))
    assert event.sent == []


@pytest.mark.asyncio
async def test_aiocqhttp_card_payload_is_unchanged(monkeypatch) -> None:
    calls = []

    async def send_msg(event, payloads):
        calls.append(payloads)
        return 1

    monkeypatch.setattr(MusicSender, "send_msg", staticmethod(send_msg))
    assert await make_sender()._send_card(FakeEvent("aiocqhttp"), None, make_song())
    assert calls == [
        {
            "message": [
                {
                    "type": "music",
                    "data": {
                        "type": "163",
                        "url": "https://music.163.com/song?id=1",
                        "audio": "https://cdn.example/sunny.mp3",
                        "title": "晴天",
                        "content": "周杰伦",
                        "image": "https://cdn.example/sunny.jpg",
                    },
                }
            ]
        }
    ]
