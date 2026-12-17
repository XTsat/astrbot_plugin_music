import asyncio
import base64
import json
import random
import re
import time
import uuid
from io import BytesIO
from pathlib import Path
from typing import Any

import botpy.message
import botpy.errors
from botpy.http import Route
from PIL import Image as PILImage

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.core.message.components import (
    ActionRow,
    Button,
    File,
    Image,
    Music,
    Plain,
    Record,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)

from .ark_card import ArkCard
from .config import PluginConfig
from .lyrics_renderer import LyricsRenderer
from .model import Song
from .music_service import MusicService
from .platform import BaseMusicPlayer
from .song_renderer import CardRenderer

UNICODE_ESCAPE_PATTERN = re.compile(r"\\u([0-9a-fA-F]{4})")
COMMENT_NOISE_PATTERN = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\ue000-\uf8ff]")
COMMENT_EMOJI_PATTERN = re.compile(r"\[[a-zA-Z]+\]e\d+\[/[a-zA-Z]+\]|(?:e\d{6})+")

SELECT_BUTTON_LIMIT = 25
_COVER_CONCURRENCY = 5


def clean_comment_text(content: str) -> str:
    """还原转义序列并清理评论里的控制符与私用区字符。"""
    content = UNICODE_ESCAPE_PATTERN.sub(lambda m: chr(int(m.group(1), 16)), content)
    # 合并代理对，丢弃孤立代理项，避免残留半截字符
    content = content.encode("utf-16", "surrogatepass").decode("utf-16", "ignore")
    content = COMMENT_NOISE_PATTERN.sub("", content)
    content = COMMENT_EMOJI_PATTERN.sub("", content)
    return re.sub(r"\[[^\]]*]", "", content).replace("\\n", "\n").strip()


class MenuDeliveryUnknown(Exception):
    """A menu send may have been delivered, so it must not be retried."""


class MusicSender:
    # QQ rejects a proactive group message with this wording. botpy keeps only the
    # response message and drops the business code, so the wording is what matches;
    # the code is kept in case a future botpy surfaces it.
    _QQ_PROACTIVE_DENIED_MARKERS = ("40034105", "主动消息")

    def __init__(
        self,
        config: PluginConfig,
        lyrics_renderer: LyricsRenderer,
        song_renderer: CardRenderer,
        music_service: MusicService,
    ):
        """Create message presentation using the plugin's shared music service.

        Args:
            config: Plugin configuration.
            lyrics_renderer: Renderer for lyric images.
            song_renderer: Renderer for candidate menus.
            music_service: Service owned and managed by the plugin lifecycle.
        """
        self.cfg = config
        self.lyrics_renderer = lyrics_renderer
        self.song_renderer = song_renderer
        self.music_service = music_service
        self.ark_card = ArkCard(config)
        self._cover_request_slots = asyncio.Semaphore(_COVER_CONCURRENCY)
        self._selection_message_ids: dict[str, str | int] = {}
        self._selection_contexts: dict[str, dict[str, Any]] = {}
        self._selection_active: dict[str, str] = {}
        self._selection_locks: dict[str, asyncio.Lock] = {}
        self._selection_timers: dict[str, asyncio.Task[None]] = {}

    async def close(self) -> None:
        """Release resources owned by the sender."""
        timers = list(self._selection_timers.values())
        self._selection_timers.clear()
        for timer in timers:
            timer.cancel()
        if timers:
            await asyncio.gather(*timers, return_exceptions=True)
        self._selection_contexts.clear()
        self._selection_active.clear()
        await self.ark_card.close()

    @staticmethod
    def _format_time(duration_ms):
        duration = duration_ms // 1000

        hours = duration // 3600
        minutes = (duration % 3600) // 60
        seconds = duration % 60

        if hours > 0:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        else:
            return f"{minutes:02d}:{seconds:02d}"

    async def _recall_qqofficial_message(
        self, event: QQOfficialMessageEvent, message_id: str
    ) -> None:
        source = event.message_obj.raw_message
        route_path = None
        route_params = {}

        if isinstance(source, botpy.message.GroupMessage):
            route_path = "/v2/groups/{group_openid}/messages/{message_id}"
            route_params["group_openid"] = source.group_openid
        elif isinstance(source, botpy.message.C2CMessage):
            route_path = "/v2/users/{openid}/messages/{message_id}"
            route_params["openid"] = source.author.user_openid
        elif isinstance(source, botpy.message.DirectMessage):
            route_path = "/dms/{guild_id}/messages/{message_id}"
            route_params["guild_id"] = source.guild_id
        elif isinstance(source, botpy.message.Message):
            await event.bot.api.recall_message(
                channel_id=source.channel_id,
                message_id=message_id,
            )
            return

        if route_path:
            await event.bot.api._http.request(
                Route(
                    "DELETE",
                    route_path,
                    message_id=message_id,
                    **route_params,
                )
            )

    @staticmethod
    def selection_key(event: AstrMessageEvent) -> str:
        return f"{event.unified_msg_origin}:{event.get_sender_id()}"

    def _get_selection_lock(self, key: str) -> asyncio.Lock:
        """Return the per-sender lock that serializes candidate menus."""
        lock = self._selection_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._selection_locks[key] = lock
        return lock

    async def _expire_selection(
        self, event: AstrMessageEvent, selection_id: str
    ) -> None:
        """Drop a selection when its click window ends, unless it is being handled."""
        await asyncio.sleep(self.cfg.search_config.timeout)
        self._selection_timers.pop(selection_id, None)
        context = self._selection_contexts.get(selection_id)
        if context is not None and not context["handled"]:
            self._clear_selection(event, selection_id)

    def begin_selection(self, event: AstrMessageEvent) -> str:
        """Reserve the current selection ID as soon as a valid request arrives.

        Args:
            event: The new song request.

        Returns:
            The ID used to track the search and any resulting menu.
        """
        self.cancel_pending_selection(event)
        selection_id = uuid.uuid4().hex
        self._selection_active[self.selection_key(event)] = selection_id
        return selection_id

    def is_current_selection(self, event: AstrMessageEvent, selection_id: str) -> bool:
        return self._selection_active.get(self.selection_key(event)) == selection_id

    def cancel_pending_selection(
        self, event: AstrMessageEvent, selection_id: str | None = None
    ) -> None:
        """Release a request that is searching or waiting for a choice.

        Args:
            event: The request's conversation and sender.
            selection_id: The specific request to release, or the current request.
        """
        if selection_id is None:
            selection_id = self._selection_active.get(self.selection_key(event))
        if selection_id is not None and not self._selection_contexts.get(
            selection_id, {}
        ).get("handled"):
            self._clear_selection(event, selection_id)

    def _register_selection(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
        selection_id: str,
    ) -> None:
        """Store the candidates for the current request.

        Args:
            event: The event that requested the menu.
            songs: Candidate songs in display order.
            player: The music player that found the songs.
            selection_id: The reserved ID for this request.
        """
        self._selection_contexts[selection_id] = {
            "event": event,
            "songs": songs,
            "player": player,
            "handled": False,
            "expires_at": None,
            "message_id": None,
        }

    def _get_selection(self, selection_id: str) -> dict[str, Any] | None:
        """Return a selection context that has not expired."""
        context = self._selection_contexts.get(selection_id)
        if context is None:
            return None
        if context["expires_at"] is None or context["expires_at"] > time.monotonic():
            return context
        if not context["handled"]:
            self._clear_selection(context["event"], selection_id)
        return None

    def _clear_selection(self, event: AstrMessageEvent, selection_id: str) -> None:
        key = self.selection_key(event)
        if self._selection_active.get(key) == selection_id:
            self._selection_active.pop(key)
        self._selection_contexts.pop(selection_id, None)
        timer = self._selection_timers.pop(selection_id, None)
        if timer is not None:
            timer.cancel()

    async def _recall_selection_message(
        self, event: AstrMessageEvent, message_id: str | int | None
    ) -> None:
        if message_id is None:
            return

        try:
            if isinstance(event, AiocqhttpMessageEvent):
                await event.bot.delete_msg(message_id=int(message_id))
            elif isinstance(event, QQOfficialMessageEvent):
                await self._recall_qqofficial_message(event, str(message_id))
        except Exception as e:
            logger.warning(f"Failed to recall song selection message: {e}")

    async def handle_selection_button(self, event: AstrMessageEvent) -> None:
        """Handle a framework button click on a portable song selection."""
        interaction = event.get_button_interaction()
        if interaction is None:
            return
        action_id = str(interaction.action_id or "")
        if not action_id.startswith("music_select_"):
            return
        data = interaction.data if isinstance(interaction.data, dict) else {}
        selection_id = str(data.get("selection_id") or "")
        context = self._get_selection(selection_id)
        if context and context["event"].get_sender_id() != event.get_sender_id():
            return
        if (
            not context
            or context.get("handled")
            or not self.is_current_selection(context["event"], selection_id)
        ):
            await event.send(event.plain_result("选歌已过期，请重新点歌"))
            event.stop_event()
            return
        index = data.get("index")
        if isinstance(index, int) and 1 <= index <= len(context["songs"]):
            await self.finish_selection(
                event,
                context["player"],
                context["songs"][index - 1],
                selection_id,
            )
        event.stop_event()

    async def finish_selection(
        self,
        event: AstrMessageEvent,
        player: BaseMusicPlayer,
        song: Song,
        selection_id: str,
        modes: list[str] | None = None,
    ) -> None:
        """Claim the selection and release it after sending the chosen song.

        Args:
            event: The event that chose the song.
            player: The source of the chosen song.
            song: The selected candidate.
            selection_id: The ID of the menu being handled.
            modes: An optional override for the default send modes.
        """
        context = self._selection_contexts.get(selection_id)
        if (
            context is None
            or context["handled"]
            or not self.is_current_selection(context["event"], selection_id)
        ):
            return
        context["handled"] = True
        try:
            await self.send_song(event, player, song, modes, selection_id)
        finally:
            self._clear_selection(context["event"], selection_id)

    async def _build_cover_map(
        self, player: BaseMusicPlayer, cover_urls: list[str]
    ) -> dict[str, PILImage.Image]:
        """Download and decode candidate covers using their source adapter.

        Args:
            player: Adapter responsible for downloading the covers.
            cover_urls: Cover image URLs to decode.

        Returns:
            Successfully decoded covers keyed by their original URL.
        """
        cover_map: dict[str, PILImage.Image] = {}

        async def fetch_cover(cover_url: str) -> None:
            try:
                async with self._cover_request_slots:
                    data = await player.download_cover(cover_url)
                if data:
                    with PILImage.open(BytesIO(data)) as image:
                        cover_map[cover_url] = image.convert("RGB")
            except Exception as exc:
                logger.warning(f"Failed to load cover {cover_url}: {exc}")

        await asyncio.gather(*(fetch_cover(url) for url in dict.fromkeys(cover_urls)))
        return cover_map

    @staticmethod
    async def send_msg(event: AiocqhttpMessageEvent, payloads: dict) -> int | None:
        if event.is_private_chat():
            payloads["user_id"] = event.get_sender_id()
            result = await event.bot.api.call_action("send_private_msg", **payloads)
        else:
            payloads["group_id"] = event.get_group_id()
            result = await event.bot.api.call_action("send_group_msg", **payloads)
        return result.get("message_id")

    @classmethod
    def _qq_proactive_denied(cls, exc: Exception) -> bool:
        """Whether QQ definitely rejected a proactive group message."""
        text = str(exc)
        return any(marker in text for marker in cls._QQ_PROACTIVE_DENIED_MARKERS)

    async def _send_qqofficial_menu(
        self,
        event: QQOfficialMessageEvent,
        chain: MessageChain,
        selection_id: str | None = None,
    ) -> str | int | None:
        """Send a QQ Official group menu, falling back to a passive reply."""
        platform = getattr(event.bot, "platform", None)
        if platform is not None:
            # The adapter caches inbound user messages in the same map, so a send
            # that never reports its own ID would otherwise hand back the user's.
            before = getattr(platform, "_session_last_message_id", {}).get(
                event.session_id
            )
            try:
                await platform.send_by_session(event.session, chain)
                sent = getattr(platform, "_session_last_message_id", {}).get(
                    event.session_id
                )
                return sent if sent != before else None
            except botpy.errors.ServerError as exc:
                # botpy raises this only for a non-2xx response, so the send was
                # definitely rejected. A timeout returns None instead of raising.
                if not self._qq_proactive_denied(exc):
                    raise
                if selection_id is not None and not self.is_current_selection(
                    event, selection_id
                ):
                    # A newer request replaced this menu while the send was
                    # pending; posting it now would show a stale candidate list.
                    return None
                logger.info(
                    "Proactive group menu denied, using a passive reply: %s", exc
                )
        try:
            await event.send(chain)
        except Exception as exc:
            # AstrBot retried the passive reply as a proactive send before this
            # surfaced, so the menu may already be in the chat. Raising signals
            # the caller to stop trying further menu modes.
            raise MenuDeliveryUnknown(
                f"passive menu outcome unknown: {exc}"
            ) from exc
        return self._sent_message_id(event.get_extra("qq_send_result"))

    async def send_selection(
        self,
        event: AstrMessageEvent,
        text: str,
        *,
        track: bool = True,
        selection_id: str | None = None,
    ) -> str | int | None:
        """Send and track a text selection message for later recall.

        Args:
            event: Message event receiving the selection.
            text: Complete selection prompt and candidate list.
            track: Store the ID for callers that manage their own selection.
            selection_id: The request this menu belongs to, when known.

        Returns:
            The message ID when the platform provides it.
        """
        message_id: str | int | None = None
        if isinstance(event, AiocqhttpMessageEvent):
            payloads = {"message": [{"type": "text", "data": {"text": text}}]}
            message_id = await self.send_msg(event, payloads)
        elif isinstance(event, QQOfficialMessageEvent):
            message_id = await self._send_qqofficial_menu(
                event,
                MessageChain(chain=[Plain(text=text)]),
                selection_id,
            )
        else:
            await event.send(event.plain_result(text))

        if track and message_id is not None:
            self._selection_message_ids[self.selection_key(event)] = message_id
        return message_id

    async def _send_song_selection_text(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
        selection_id: str | None = None,
    ) -> str | int | None:
        lins = [f"【{player.platform.display_name}】"]
        for index, song in enumerate(songs):
            lins.append(f"{index + 1}. {song.name} - {song.artists or ''}")
        msg = "\n".join(lins)
        return await self.send_selection(
            event, msg, track=False, selection_id=selection_id
        )

    async def _send_selection_button_row(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
        selection_id: str,
    ) -> str | int | None:
        """Send the numbered song menu through the framework button API.

        Args:
            event: The event requesting the menu.
            songs: Candidate songs in display order.
            player: The source of the candidates.
            selection_id: The callback ID shared by the menu buttons.

        Returns:
            The sent message ID, when available.
        """
        lines = [f"【{player.platform.display_name}】"]
        buttons = []
        for index, song in enumerate(songs[:SELECT_BUTTON_LIMIT], 1):
            lines.append(f"{index}. {song.name} - {song.artists or ''}")
            buttons.append(
                Button(
                    id=f"music_select_{index}",
                    label=str(index),
                    action=Button.CallbackAction(
                        data={"selection_id": selection_id, "index": index}
                    ),
                )
            )
        rows = [
            ActionRow(
                buttons=buttons[start : start + 5],
                action_timeout=self.cfg.search_config.timeout,
            )
            for start in range(0, len(buttons), 5)
        ]
        return await self._send_portable_selection(
            event,
            MessageChain(chain=[Plain(text="\n".join(lines)), *rows]),
            selection_id,
        )

    async def _send_portable_selection(
        self,
        event: AstrMessageEvent,
        chain: MessageChain,
        selection_id: str | None = None,
    ) -> str | int | None:
        """Send a portable button chain and return the message ID it produces."""
        if isinstance(event, QQOfficialMessageEvent):
            return await self._send_qqofficial_menu(event, chain, selection_id)
        await event.send(chain)
        return self._sent_message_id(event.get_extra("qq_send_result"))

    @staticmethod
    def _sent_message_id(result: Any) -> str | int | None:
        """Read a message ID from a platform send result."""
        if isinstance(result, dict):
            message_id = result.get("message_id") or result.get("id")
        else:
            message_id = getattr(result, "message_id", None) or getattr(
                result, "id", None
            )
        return message_id if isinstance(message_id, (str, int)) else None

    async def _send_song_selection_image(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer | None = None,
        selection_id: str | None = None,
    ) -> str | int | None:
        async def fetch_missing_cover(source: BaseMusicPlayer, song: Song) -> Song:
            if song.cover_url:
                return song
            try:
                async with self._cover_request_slots:
                    return await source.fetch_extra(song)
            except Exception as exc:
                logger.warning(
                    f"Failed to fetch cover metadata for song {song.id}: {exc}"
                )
                return song

        song_items = songs
        if player is not None:
            song_items = await asyncio.gather(
                *(fetch_missing_cover(player, song) for song in songs)
            )

        cover_urls = [song.cover_url for song in song_items if song.cover_url]
        cover_map = await self._build_cover_map(player, cover_urls) if player else {}
        image_bytes = await self.song_renderer.render_song_list_image(
            song_items, cover_map
        )

        if isinstance(event, AiocqhttpMessageEvent):
            payloads = {
                "message": [
                    {
                        "type": "image",
                        "data": {
                            "file": f"base64://{base64.b64encode(image_bytes).decode()}",
                        },
                    }
                ]
            }
            message_id = await self.send_msg(event, payloads)
        elif isinstance(event, QQOfficialMessageEvent):
            message_id = await self._send_qqofficial_menu(
                event,
                MessageChain(chain=[Image.fromBytes(image_bytes)]),
                selection_id,
            )
        else:
            await event.send(MessageChain(chain=[Image.fromBytes(image_bytes)]))
            message_id = None

        return message_id

    async def send_song_selection(
        self,
        event: AstrMessageEvent,
        songs: list[Song],
        player: BaseMusicPlayer,
        selection_id: str,
    ) -> str | None:
        """Send the next supported menu while the song request is current.

        Args:
            event: The event requesting the menu.
            songs: The candidate songs.
            player: The source of the candidates.
            selection_id: The ID reserved when the command arrived.

        Returns:
            The selected mode, if a current menu is available.
        """
        async with self._get_selection_lock(self.selection_key(event)):
            if not self.is_current_selection(event, selection_id):
                return None
            self._register_selection(event, songs, player, selection_id)
            for mode in ("button", "image", "text"):
                if mode not in self.cfg.search_config.select_modes:
                    continue
                if not self.is_current_selection(event, selection_id):
                    return None
                try:
                    if mode == "button":
                        if (
                            event.get_platform_name()
                            not in self.cfg.send_config.button_platforms
                        ):
                            continue
                        message_id = await self._send_selection_button_row(
                            event, songs, player, selection_id
                        )
                    elif mode == "image":
                        message_id = await self._send_song_selection_image(
                            event, songs, player, selection_id
                        )
                    else:
                        message_id = await self._send_song_selection_text(
                            event, songs, player, selection_id
                        )
                except MenuDeliveryUnknown as e:
                    # The menu may already be in the chat; another mode would
                    # post a second copy, so stop instead of falling through.
                    logger.warning(f"Song selection mode '{mode}' outcome unknown: {e}")
                    return None
                except Exception as e:
                    logger.warning(f"Song selection mode '{mode}' failed: {e}")
                    continue
                selection = self._selection_contexts.get(selection_id)
                if selection is not None:
                    selection["message_id"] = message_id
                    if mode == "button" and not selection["handled"]:
                        selection["expires_at"] = (
                            time.monotonic() + self.cfg.search_config.timeout
                        )
                        self._selection_timers[selection_id] = asyncio.create_task(
                            self._expire_selection(event, selection_id)
                        )
                return mode if self.is_current_selection(event, selection_id) else None

        logger.error("All configured song selection modes failed")
        return None

    async def _send_card(
        self, event: AiocqhttpMessageEvent, player: BaseMusicPlayer, song: Song
    ) -> bool:
        """发卡片"""
        card_type = song.card_type
        # 原生卡片实测支持性太差，故注释掉
        if not song.audio_url:
            logger.warning(f"Cannot send a music card without audio URL: {song.source}")
            return False
        if event.get_platform_name() == "wechat_native":
            # WeChat Native turns a Music component into a native music card.
            try:
                await event.send(
                    MessageChain(
                        chain=[
                            Music(
                                _type=card_type or "custom",
                                url=song.page_url or song.audio_url,
                                audio=song.audio_url,
                                title=song.name or "",
                                content=song.artists or "",
                                image=song.cover_url or "",
                            )
                        ]
                    )
                )
                return True
            except ValueError as e:
                # Rejected before anything was posted, e.g. cards disabled.
                logger.warning(f"WeChat music card rejected: {e}")
                return False
            except Exception as e:
                status = getattr(e, "status", None)
                if getattr(e, "state", None) in ("failed", "cancelled") or (
                    isinstance(status, int)
                    and 400 <= status < 500
                    and status not in (408, 429)
                ):
                    logger.warning(f"WeChat music card send failed: {e}")
                    return False
                # Native may already have delivered the card; another mode
                # would send the song twice.
                logger.warning(
                    f"WeChat music card outcome unknown, not falling back: {e}"
                )
                return True
        music_data = {
            "type": card_type or "custom",
            "url": song.page_url or song.audio_url,
            "audio": song.audio_url,
            "title": song.name or "",
            "content": song.artists or "",
            "image": song.cover_url or "",
        }

        payloads = {"message": [{"type": "music", "data": music_data}]}
        try:
            await self.send_msg(event, payloads)
            return True
        except Exception as e:
            logger.warning(f"Native music card send failed: {e}")
            return False

    async def _send_ark_card(
        self, event: AiocqhttpMessageEvent, player: BaseMusicPlayer, song: Song
    ) -> bool:
        """发送签名音乐卡片。"""
        ark = await self.ark_card.fetch(player, song)
        if not ark:
            return False
        data = json.dumps(ark, ensure_ascii=False)
        payloads = {"message": [{"type": "json", "data": {"data": data}}]}
        try:
            await self.send_msg(event, payloads)
            return True
        except Exception as exc:
            logger.warning(f"Ark music card send failed: {type(exc).__name__}")
            return False

    async def _send_record_link(self, event: AstrMessageEvent, audio_url: str) -> bool:
        try:
            if (
                isinstance(event, AiocqhttpMessageEvent)
                and self.cfg.send_config.onebot_direct_audio is not False
            ):
                payloads = {
                    "message": [{"type": "record", "data": {"file": audio_url}}]
                }
                return await self.send_msg(event, payloads) is not None
            seg = Record.fromURL(audio_url)
            await event.send(event.chain_result([seg]))
            return True
        except Exception as e:
            logger.error(f"Record link send failed: {e}")
            return False

    async def _send_record_local(
        self, event: AstrMessageEvent, file_path: Path
    ) -> bool:
        try:
            if (
                isinstance(event, AiocqhttpMessageEvent)
                and self.cfg.send_config.onebot_direct_audio is not False
            ):
                # OneBot must be able to access this path, such as through a shared mount.
                payloads = {
                    "message": [
                        {
                            "type": "record",
                            "data": {"file": file_path.resolve().as_uri()},
                        }
                    ]
                }
                return await self.send_msg(event, payloads) is not None
            seg = Record.fromFileSystem(str(file_path.resolve()))
            await event.send(event.chain_result([seg]))
            return True
        except Exception as e:
            logger.error(f"Local voice send failed: {e}")
            return False

    async def _send_file_link(
        self, event: AstrMessageEvent, audio_url: str, file_name: str
    ) -> bool:
        try:
            seg_url = File(name=file_name, url=audio_url)
            await event.send(event.chain_result([seg_url]))
            return True
        except Exception as e_url:
            logger.error(f"File link send failed: {e_url}")
            return False

    async def _send_file_local(
        self, event: AstrMessageEvent, file_path: Path, file_name: str
    ) -> bool:
        try:
            seg = File(name=file_name, file=str(file_path.resolve()))
            await event.send(event.chain_result([seg]))
            return True
        except Exception as e:
            logger.error(f"Local file send failed: {e}")
            return False

    async def _send_text(self, event: AstrMessageEvent, audio_url: str) -> bool:
        """发文本"""
        try:
            await event.send(event.plain_result(audio_url))
            return True
        except Exception as e:
            logger.error(f"文本模式发送歌曲失败: {e}")
            return False

    async def send_comment(
        self, event: AstrMessageEvent, player: BaseMusicPlayer, song: Song
    ) -> bool:
        """Fetch popular comments through the service and send a random comment.

        Args:
            event: Message event receiving the comment.
            player: Source that provided the selected song.
            song: Song whose popular comment should be sent.

        Returns:
            Whether a comment was successfully sent.
        """
        song = await self.music_service.fetch_comments(player, song)
        if not song.comments:
            return False
        try:
            content = clean_comment_text(
                random.choice(song.comments).get("content", "")
            )
            if not content:
                return False
            await event.send(event.plain_result(content))
            return True
        except Exception:
            return False

    async def send_lyrics(
        self, event: AstrMessageEvent, player: BaseMusicPlayer, song: Song
    ) -> bool:
        """发歌词"""
        if not song.lyrics:
            await player.fetch_lyrics(song)
        if song.lyrics:
            await player.resolve_lyrics(song)
        if not song.lyrics:
            logger.error(f"【{song.name}】歌词获取失败")
            return False
        try:
            image = await asyncio.to_thread(
                self.lyrics_renderer.draw_lyrics, song.lyrics
            )
            await event.send(MessageChain(chain=[Image.fromBytes(image)]))
            return True
        except Exception as e:
            logger.error(f"【{song.name}】歌词渲染/发送失败: {e}")
            return False

    def _get_sender(self, mode: str):
        return {
            "native_card": self._send_card,
            "ark_card": self._send_ark_card,
        }.get(mode)

    def _is_mode_supported(self, mode: str, event: AstrMessageEvent) -> bool:
        platform = event.get_platform_name()
        match mode:
            case "text":
                return True
            case "native_card":
                return platform in ("aiocqhttp", "wechat_native")
            case "ark_card":
                return platform == "aiocqhttp"
            case "record_link" | "record_local":
                return platform not in self.cfg.send_config.record_unsupported
            case "file_link" | "file_local":
                return platform not in self.cfg.send_config.file_unsupported
            case _:
                return False

    async def send_song(
        self,
        event: AstrMessageEvent,
        player: BaseMusicPlayer,
        song: Song,
        modes: list[str] | None = None,
        selection_id: str | None = None,
    ) -> tuple[bool, bool]:
        key = self.selection_key(event)
        tracked_message_id = (
            self._selection_message_ids.get(key) if selection_id is None else None
        )
        target_modes = modes or self.cfg.send_config.send_modes
        needs_audio = any(
            m not in ("native_card", "ark_card", "text") for m in target_modes
        )

        if not song.audio_url or not song.cover_url:
            song = await player.fetch_extra(song)

        if (
            needs_audio
            and not song.audio_url
            and target_modes
            and target_modes[0] != "native_card"
        ):
            await event.send(event.plain_result(f"【{song.name}】音频获取失败"))
            return False, False

        logger.debug(
            f"{event.get_sender_name()}（{event.get_sender_id()}）点歌："
            f"{player.platform.display_name} -> {song.name}_{song.artists}"
            f"音频链接：{song.audio_url}, 封面链接：{song.cover_url}"
        )
        sent = False
        target_modes = modes if modes is not None else self.cfg.send_config.send_modes

        for mode in target_modes:
            if (
                mode == "native_card"
                and not song.card_type
                and event.get_platform_name() != "wechat_native"
            ):
                logger.debug(
                    f"{player.platform.name} does not support card sending; skipping"
                )
                continue
            if mode == "ark_card" and not (self.cfg.send_config.ark_key or "").strip():
                logger.debug("Ark card API key is not configured; skipping")
                continue
            if not self._is_mode_supported(mode, event):
                logger.debug(f"{mode} 不支持，跳过")
                continue

            try:
                if mode == "record_link":
                    ok = bool(song.audio_url) and await self._send_record_link(
                        event, song.audio_url
                    )
                elif mode == "record_local":
                    file_path = await player.download_audio(song, quality="standard")
                    if not file_path:
                        logger.error(f"【{song.name}】下载失败")
                        ok = False
                    else:
                        ok = await self._send_record_local(event, file_path)
                elif mode == "file_link":
                    ok = bool(song.audio_url) and await self._send_file_link(
                        event,
                        song.audio_url,
                        f"{song.name}_{song.artists}.mp3",
                    )
                elif mode == "file_local":
                    file_path = await player.download_audio(
                        song, quality=getattr(player.platform_cfg, "quality", None)
                    )
                    if not file_path:
                        logger.error(f"【{song.name}】下载失败")
                        ok = False
                    else:
                        ok = await self._send_file_local(
                            event,
                            file_path,
                            f"{song.name}_{song.artists}{file_path.suffix}",
                        )
                elif mode == "text":
                    ok = bool(song.audio_url) and await self._send_text(
                        event, song.audio_url
                    )
                else:
                    sender = self._get_sender(mode)
                    if not sender:
                        continue
                    ok = await sender(event, player, song)  # type: ignore
            except Exception as e:
                logger.error(f"{mode} 发送异常: {e}")
                ok = False

            if ok:
                logger.debug(f"{mode} 发送成功")
                sent = True
                break
            else:
                logger.debug(f"{mode} 发送失败，尝试下一种")

        if not sent:
            await event.send(event.plain_result("歌曲发送失败"))
            return False, False

        try:
            await self.music_service.store.record_play(player.platform.name, song)
        except Exception:
            logger.exception("Failed to record music history after sending a song")

        recall_event = event
        recall_message_id: str | int | None = None
        if selection_id is None:
            if self._selection_message_ids.get(key) == tracked_message_id:
                recall_message_id = self._selection_message_ids.pop(key, None)
        else:
            selection = self._selection_contexts.get(selection_id)
            if selection is not None:
                recall_event = selection["event"]
                recall_message_id = selection.get("message_id")
            self._clear_selection(recall_event, selection_id)
        if self.cfg.search_config.recall_select:
            await self._recall_selection_message(recall_event, recall_message_id)

        comment_sent = False
        if self.cfg.send_config.enable_comments:
            comment_sent = await self.send_comment(event, player, song)

        if self.cfg.send_config.enable_lyrics:
            await self.send_lyrics(event, player, song)

        return True, comment_sent

    async def send_audio(
        self,
        event: AstrMessageEvent,
        *,
        path: Path | None = None,
        url: str | None = None,
        name: str = "",
        artist: str = "",
    ) -> bool:
        """Send an existing audio resource through the configured fallback chain.

        Args:
            event: Message event receiving the audio.
            path: Existing local audio file. The caller retains ownership.
            url: Publicly accessible audio URL.
            name: Display name used for file messages.
            artist: Optional artist used for file messages.

        Returns:
            Whether one compatible send mode succeeded.

        Raises:
            ValueError: If neither a valid local path nor URL is provided.
        """
        file_path = Path(path).resolve() if path is not None else None
        audio_url = (url or "").strip()
        if file_path is not None and not file_path.is_file():
            raise ValueError(f"Audio file does not exist: {file_path}")
        if file_path is None and not audio_url:
            raise ValueError("A local audio path or public URL is required")

        base_name = "_".join(part for part in (name.strip(), artist.strip()) if part)
        if not base_name:
            base_name = file_path.stem if file_path is not None else "audio"
        suffix = file_path.suffix if file_path is not None else ".mp3"
        file_name = f"{base_name}{suffix}"

        for mode in self.cfg.send_config.send_modes:
            if not self._is_mode_supported(mode, event):
                logger.debug(f"{mode} is unsupported on this platform; skipping")
                continue
            try:
                if mode == "record_local" and file_path is not None:
                    sent = await self._send_record_local(event, file_path)
                elif mode == "record_link" and audio_url:
                    sent = await self._send_record_link(event, audio_url)
                elif mode == "file_local" and file_path is not None:
                    sent = await self._send_file_local(event, file_path, file_name)
                elif mode == "file_link" and audio_url:
                    sent = await self._send_file_link(event, audio_url, file_name)
                elif mode == "text" and audio_url:
                    sent = await self._send_text(event, audio_url)
                else:
                    continue
            except Exception as exc:
                logger.error(f"{mode} audio send failed: {exc}")
                sent = False
            if sent:
                logger.debug(f"{mode} audio send succeeded")
                message_id = self._selection_message_ids.pop(
                    self.selection_key(event), None
                )
                if self.cfg.search_config.recall_select:
                    await self._recall_selection_message(event, message_id)
                return True

        await event.send(event.plain_result("音频发送失败"))
        return False
