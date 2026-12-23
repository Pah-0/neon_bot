from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import os
import warnings
from collections import deque
from collections.abc import Callable

import httpx
from neonize.types import MessageWithContextInfo
from neonize.utils.enum import ChatPresence, ChatPresenceMedia, MediaType
from neonize.utils.message import extract_text, get_message_type

from bot import (
    JID,
    Message,
    MessageEv,
    NewAClient,
    SendResponse,
    base_msg,
    base_msg_info,
    base_msg_source,
    jid,
)
from bot.config import bot, conf
from bot.others.exceptions import StopAutoHandlers, StopHandlers
from bot.types.event import BaseEvent, Chat, User

from .bot_utils import set_name, write_binary
from .log_utils import logger

_log_ = logging.getLogger(__name__)


class Event(BaseEvent):
    def __init__(self):
        super().__init__()
        self.client = bot.client
        self.chat = Chat()
        self.user = User()
        self.alt_user = User()

    def __deepcopy__(self, memo):
        cls = self.__class__
        result = cls.__new__(cls)
        memo[id(self)] = result
        for k, v in self.__dict__.items():
            if k == "client":
                v = None
            setattr(result, k, copy.deepcopy(v, memo))
        return result

    def _construct_media(self, message=None):
        for msg, v in (message or self._message).ListFields():
            if not msg.name.endswith("ContextInfo") and not message:
                self.name = self.short_name = msg.name
            if msg.name.startswith("viewOnce"):
                self.short_name = "viewOnce"
                self.view_once = v
                return self._construct_media(self.view_once.message)
            # The HD copy of a video or image comes wrapped
            if msg.name == "associatedChildMessage":
                return self._construct_media(v.message)
            # Audio stickers wrap their sticker (which carries the audio)
            if msg.name == "audioStickerMessage":
                self.short_name = "audioSticker"
                self.audioSticker = v
                return self._construct_media(v.message)
            if not msg.name.endswith("Message"):
                continue
            s_name = msg.name.split("M")[0]
            setattr(self, s_name, v)
            if not message:
                self.short_name = s_name
            if not hasattr(v, "contextInfo"):
                continue
            self.media = v
            break

    def construct(self, message: MessageEv, add_replied: bool = True) -> Event:
        self.message = message
        msg_info = message.Info
        msg_source = msg_info.MessageSource
        self.outgoing = msg_source.IsFromMe
        if msg_source.AddressingMode == 2 or msg_source.Chat.Server == "lid":
            self.lid_address = True

        # Patch message if it was sent by current user on another device
        if self.outgoing:
            if msg_source.Sender.Server == "lid":
                patch_msg_sender(
                    message,
                    msg_source.Sender,
                    bot.client.me.JID,
                )
            else:
                patch_msg_sender(
                    message,
                    msg_source.Sender,
                    bot.client.me.LID,
                )
        self.chat.construct(msg_source)
        self.alt_user.construct(msg_info, alt=True)
        self.user.construct(msg_info)

        # To do support other message types
        self.id = msg_info.ID
        self.type = msg_info.Type
        self.type = "text" if msg_info.MediaType == "url" else self.type
        self.media_type = msg_info.MediaType
        self._message = message.Message
        self._ext_msg = message.Message.extendedTextMessage
        self._text_msg = message.Message.conversation
        self._short_text = self._text_msg
        self.text = self._ext_msg.text
        self.timestamp = msg_info.Timestamp
        self.text = self.text or self._short_text or None
        self._construct_media()

        if self.protocol:
            if self.protocol.type == 0:
                self.is_revoke = True
                self.revoked_id = self.protocol.key.ID
            if self.protocol.type == 14:
                self.is_edit = True
                self.edited_id = self.protocol.key.ID
                if self.protocol.editedMessage.conversation:
                    self.text = self.protocol.editedMessage.conversation
                else:
                    self.text = (
                        self.protocol.editedMessage.extendedTextMessage.text or None
                    )
                    self._construct_media(self.protocol.editedMessage)
                    self.caption = (
                        extract_text(self.protocol.editedMessage)
                        if not self.text
                        else None
                    )

        self.from_user = copy.deepcopy(
            self.alt_user
            if self.lid_address and not self.alt_user.is_empty
            else self.user
        )
        self.from_user.hid = (
            self.user.id if self.user.server == "lid" else self.alt_user.id
        )
        self.from_user.lid = (
            self.user.jid if self.user.server == "lid" else self.alt_user.jid
        )
        self.user_has_ph = self.from_user.server != "lid"
        # override id & lid_address
        if self.user_has_ph:
            self.from_user.ph = self.from_user.id
            self.from_user.id = self.from_user.hid
            self.lid_address = True
        # A name an owner or sudoer set takes the place of the push name
        if named := set_name(self.from_user.id, getattr(self.from_user, "ph", None)):
            self.from_user.name = named["name"]
        self.caption = (
            (extract_text(self._message) or None)
            if not (self.text or self.is_edit)
            else self.caption
        )
        if media := (self.audio or self.image or self.ptv or self.video):
            self.is_actual_media = True
            self.is_view_once = media.viewOnce
        association = self._message.messageContextInfo.messageAssociation
        if self.media:
            self.message_association = association
            if self.message_association.associationType == 1:
                self.is_album = True
                self.album_id = self.message_association.parentMessageKey.ID
        if association.associationType in HD_ASSOCIATIONS:
            self.hd_parent_id = association.parentMessageKey.ID
        elif self.is_edit and self.protocol.editedMessage.HasField(
            "associatedChildMessage"
        ):
            # Some clients send the HD copy as an edit of the SD message
            self.hd_parent_id = self.edited_id

        self._context_info = (
            self.media.contextInfo
            if add_replied and self.media and self.media.contextInfo.ByteSize()
            else None
        )
        self.reply_to_message = self.get_replied_msg()
        self.is_status = msg_source.Chat.User.casefold() == "status"
        self.constructed = True
        return self

    async def _react(self, emoji: str):
        reaction = await self.client.build_reaction(
            self.chat.jid, self.from_user.jid, self.id, emoji
        )
        return await self.client.send_message(self.chat.jid, reaction)

    def _get_quoted(self) -> MessageEv:
        if not (self.media or self.text):
            return
        quoted = copy.deepcopy(self.message)
        if self.is_edit:
            quoted.Info.ID = self.edited_id
            patch_msg(quoted, copy.deepcopy(self.protocol.editedMessage))
        return quoted

    async def _send_message(
        self,
        chat,
        message,
        link_preview: bool = True,
        ghost_mentions: str | None = None,
        mentions_are_lids: bool = False,
        mentions_are_jids: bool = False,
        add_msg_secret: bool = False,
    ) -> Event:
        mentions_are_not_jids = False if mentions_are_jids else self.lid_address
        if not isinstance(message, str):
            field_name = (
                message.__class__.__name__[0].lower() + message.__class__.__name__[1:]
            )
            message = Message(**{field_name: message})
        await self.send_typing_status()
        response = await self.client.send_message(
            to=chat,
            message=message,
            link_preview=link_preview,
            ghost_mentions=ghost_mentions,
            mentions_are_lids=mentions_are_lids or mentions_are_not_jids,
            add_msg_secret=add_msg_secret,
        )
        await self.send_typing_status(False)
        msg = self.gen_new_msg(response)
        return construct_event(msg)

    async def delete(self):
        await self.client.revoke_message(self.chat.jid, self.from_user.jid, self.id)

    async def download(self, path: str | None = None) -> bytes | None:
        # The quote of an HD video or image is its SD copy; the stored message
        # gets the HD copy's media once that arrives (see store_hd_copies).
        # WhatsApp likewise strips all media fields (url, directPath, keys)
        # from quoted view-once messages, leaving only viewOnce: true, so
        # resolve those from the stored original too.
        if self.is_quoted and self.media:
            is_vo_stub = self.is_view_once and not (
                self.media.directPath or self.media.URL
            )
            if (
                self.media.contextInfo.pairedMediaType in SD_PARENTS or is_vo_stub
            ) and (stored := await self._stored_media()):
                return await stored.download(path)
            if is_vo_stub:
                raise Exception("Couldn't retrieve view once")
        if not (
            self.audio or self.document or self.image or self.sticker or self.video
        ):
            raise Exception("Not a downloadable event!")
        bytes_ = await download_media(self._message)
        if not path:
            return bytes_
        await write_binary(path, bytes_)

    async def _stored_media(self) -> Event | None:
        """This message as stored, if it has media of the same kind"""
        from bot.utils.msg_store import get_messages

        try:
            stored = await get_messages(self.chat.id, self.id, limit=1)
        except Exception:
            await logger(Exception)
            return None
        kind = self.media and self.media.DESCRIPTOR.full_name
        if (
            stored
            and stored[0].media
            and (not kind or stored[0].media.DESCRIPTOR.full_name == kind)
        ):
            return stored[0]
        return None

    async def edit(self, text: str | None = None, message=None) -> Event:
        msg = Message(conversation=text) if text else message
        response = await self.client.edit_message(self.chat.jid, self.id, msg)
        msg = self.gen_new_msg(response)
        return construct_event(msg)

    async def pin(self, seconds: int | None = None):
        await self.client.pin_message(
            self.chat.jid, self.from_user.jid, self.id, seconds
        )

    async def unpin(self):
        await self.client.unpin_message(self.chat.jid, self.from_user.jid, self.id)

    async def _send_reaction(self, emoji: str) -> Event:
        """Internal method to send a reaction."""
        reaction = await self.client.build_reaction(
            self.chat.jid, self.from_user.jid, self.id, emoji
        )
        return await self.client.send_message(self.chat.jid, reaction)

    def react(self, emoji: str):
        """Returns a context manager for async with or can be awaited directly."""
        return self.ReactionContext(self, emoji)

    class ReactionContext:
        def __init__(self, event, emoji):
            self.event = event
            self.emoji = emoji
            self._used = False  # Track if context was properly used

        async def _react(self):
            """Send the reaction and mark it as active."""
            await self.event._react(self.emoji)

        async def _remove(self):
            """Remove the reaction if it was sent."""
            await self.event._react("")

        async def __aenter__(self):
            """Enter context: send reaction."""
            self._used = True
            await self._react()
            return self

        async def __aexit__(self, exc_type, exc_value, traceback):
            """Exit context: remove reaction."""
            await self._remove()

        def __await__(self):
            """Allow direct awaiting: send reaction without removal."""
            self._used = True
            return self._react().__await__()

        def __del__(self):
            """Warn if context was created but never used."""
            if not self._used:
                warnings.warn(
                    "ReactionContext was created but never used. "
                    "Did you forget 'await' or 'async with'?",
                    RuntimeWarning,
                    stacklevel=3,  # Points to the original react() call site
                )

    async def reply(
        self,
        text: str | None = None,
        to: JID = None,
        file: str | bytes | None = None,
        file_name: str | None = None,
        image: str | None = None,
        quote: bool = True,
        link_preview: bool = True,
        reply_privately: bool = False,
        ghost_mentions: str | None = None,
        message: MessageWithContextInfo = None,
        mentions_are_lids: bool = False,
        mentions_are_jids: bool = False,
        add_msg_secret: bool = False,
    ) -> Event:
        if not self.constructed:
            return
        if file:
            return await self.reply_document(
                file, file_name, text, quote, ghost_mentions=ghost_mentions
            )
        if image and file_name:
            return await self.reply_photo(
                image, text, quote, ghost_mentions=ghost_mentions
            )
        text = text or copy.deepcopy(message)
        if not text:
            raise Exception("Specify a text to reply with.")
        quoted = self._get_quoted() if quote else None
        if not quoted:
            return await self._send_message(
                self.chat.jid,
                text,
                link_preview,
                ghost_mentions=ghost_mentions,
                mentions_are_lids=mentions_are_lids,
                mentions_are_jids=mentions_are_jids,
                add_msg_secret=add_msg_secret,
            )
        mentions_are_not_jids = False if mentions_are_jids else self.lid_address

        await self.send_typing_status(privately=reply_privately)
        try:
            response = await self.client.reply_message(
                text,
                quoted,
                to=to,
                link_preview=link_preview,
                reply_privately=reply_privately,
                ghost_mentions=ghost_mentions,
                mentions_are_lids=mentions_are_lids or mentions_are_not_jids,
                add_msg_secret=add_msg_secret,
            )
        except httpx.HTTPStatusError:
            await logger(Exception)
            response = await self.client.reply_message(
                text,
                quoted,
                to=to,
                link_preview=False,
                reply_privately=reply_privately,
                ghost_mentions=ghost_mentions,
                mentions_are_lids=mentions_are_lids or mentions_are_not_jids,
                add_msg_secret=add_msg_secret,
            )
        await self.send_typing_status(False, reply_privately)
        msg = self.gen_new_msg(response, private=reply_privately)
        return construct_event(msg)

    async def reply_album(
        self,
        files: list,
        caption: str | None = None,
        quote: bool = True,
        ghost_mentions: str | None = None,
        mentions_are_lids: bool = False,
        mentions_are_jids: bool = False,
        add_msg_secret: bool = False,
    ) -> Event:
        quoted = self._get_quoted() if quote else None
        mentions_are_not_jids = False if mentions_are_jids else self.lid_address
        responses = await self.client.send_album(
            self.chat.jid,
            files,
            caption,
            quoted=quoted,
            ghost_mentions=ghost_mentions,
            mentions_are_lids=mentions_are_lids or mentions_are_not_jids,
            add_msg_secret=add_msg_secret,
        )
        msg = self.gen_new_msg(responses[0])
        return construct_event(msg)

    async def reply_audio(
        self,
        audio: str | bytes,
        ptt: bool = False,
        quote: bool = True,
        add_msg_secret: bool = False,
    ) -> Event:
        quoted = self._get_quoted() if quote else None

        response = await self.client.send_audio(
            self.chat.jid, audio, ptt, quoted=quoted, add_msg_secret=add_msg_secret
        )
        msg = self.gen_new_msg(response)
        return construct_event(msg)

    async def reply_document(
        self,
        document: str | bytes,
        file_name: str | None = None,
        caption: str | None = None,
        quote: bool = True,
        ghost_mentions: str | None = None,
        mentions_are_lids: bool = False,
        mentions_are_jids: bool = False,
        add_msg_secret: bool = False,
    ) -> Event:
        quoted = self._get_quoted() if quote else None
        _, file_name = (
            os.path.split(document)
            if not file_name and isinstance(document, str)
            else (None, file_name)
        )
        mentions_are_not_jids = False if mentions_are_jids else self.lid_address
        response = await self.client.send_document(
            self.chat.jid,
            document,
            caption,
            filename=file_name,
            quoted=quoted,
            ghost_mentions=ghost_mentions,
            mentions_are_lids=mentions_are_lids or mentions_are_not_jids,
            add_msg_secret=add_msg_secret,
        )
        msg = self.gen_new_msg(response)
        return construct_event(msg)

    async def reply_gif(
        self,
        gif: str | bytes,
        caption: str | None = None,
        quote: bool = True,
        viewonce: bool = False,
        as_gif: bool = True,
        spoiler: bool = False,
        ghost_mentions: str | None = None,
        mentions_are_lids: bool = False,
        mentions_are_jids: bool = False,
        add_msg_secret: bool = False,
    ) -> Event:
        quoted = self._get_quoted() if quote else None
        mentions_are_not_jids = False if mentions_are_jids else self.lid_address
        response = await self.client.send_video(
            self.chat.jid,
            gif,
            caption,
            quoted=quoted,
            viewonce=viewonce,
            gifplayback=as_gif,
            is_gif=True,
            spoiler=spoiler,
            ghost_mentions=ghost_mentions,
            mentions_are_lids=mentions_are_lids or mentions_are_not_jids,
            add_msg_secret=add_msg_secret,
        )
        msg = self.gen_new_msg(response)
        return construct_event(msg)

    async def reply_photo(
        self,
        photo: str | bytes,
        caption: str | None = None,
        quote: bool = True,
        viewonce: bool = False,
        spoiler: bool = False,
        ghost_mentions: str | None = None,
        mentions_are_lids: bool = False,
        mentions_are_jids: bool = False,
        add_msg_secret: bool = False,
    ) -> Event:
        quoted = self._get_quoted() if quote else None
        mentions_are_not_jids = False if mentions_are_jids else self.lid_address

        # A new coroutine for each try: one that was awaited can't be again
        def send_image():
            return self.client.send_image(
                self.chat.jid,
                photo,
                caption,
                quoted=quoted,
                viewonce=viewonce,
                spoiler=spoiler,
                ghost_mentions=ghost_mentions,
                mentions_are_lids=mentions_are_lids or mentions_are_not_jids,
                add_msg_secret=add_msg_secret,
            )

        try:
            response = await send_image()
        except Exception as e:
            if "upload failed with status code 429" not in str(e):
                raise
            _log_.warning(
                "uploading image failed with error 429, sleeping for 10 seconds…"
            )
            await asyncio.sleep(10)
            response = await send_image()
        msg = self.gen_new_msg(response)
        return construct_event(msg)

    async def reply_sticker(
        self,
        file: str | bytes,
        quote: bool = True,
        name: str = "",
        packname: str = "",
        crop: bool = False,
        enforce_not_broken: bool = False,
        animated_gif: bool = False,
        quality: int = 75,
        compression_level: int = 4,
        enforce_full_duration: bool = False,
        min_quality: int = 30,
        trim: float = 0,
        passthrough: bool = False,
        add_msg_secret: bool = False,
    ) -> Event:
        quoted = self._get_quoted() if quote else None
        response = await self.client.send_sticker(
            self.chat.jid,
            file,
            quoted=quoted,
            name=name,
            packname=packname,
            crop=crop,
            enforce_not_broken=enforce_not_broken,
            animated_gif=animated_gif,
            quality=quality,
            compression_level=compression_level,
            enforce_full_duration=enforce_full_duration,
            min_quality=min_quality,
            trim=trim,
            passthrough=passthrough,
            add_msg_secret=add_msg_secret,
        )
        msg = self.gen_new_msg(response)
        return construct_event(msg)

    async def reply_audio_sticker(
        self,
        file: str | bytes,
        audio: str | bytes,
        quote: bool = True,
        name: str = "",
        packname: str = "",
        crop: bool = False,
        enforce_not_broken: bool = False,
        animated_gif: bool = False,
        quality: int = 75,
        compression_level: int = 4,
        enforce_full_duration: bool = True,
        min_quality: int = 30,
        trim: float = 0.0,
        passthrough: bool = False,
        truncate_audio_to_match_sticker: bool = False,
        add_msg_secret: bool = False,
    ) -> Event:
        quoted = self._get_quoted() if quote else None
        response = await self.client.send_audio_sticker(
            self.chat.jid,
            file,
            audio,
            quoted=quoted,
            name=name,
            packname=packname,
            crop=crop,
            enforce_not_broken=enforce_not_broken,
            animated_gif=animated_gif,
            quality=quality,
            compression_level=compression_level,
            enforce_full_duration=enforce_full_duration,
            min_quality=min_quality,
            trim=trim,
            passthrough=passthrough,
            truncate_audio_to_match_sticker=truncate_audio_to_match_sticker,
            add_msg_secret=add_msg_secret,
        )
        msg = self.gen_new_msg(response)
        return construct_event(msg)

    async def reply_audio_stickerpack(
        self,
        files: list,
        audios: list,
        quote: bool = True,
        packname: str = "",
        publisher: str = "",
        crop: bool = False,
        animated_gif: bool = False,
        quality: int = 75,
        compression_level: int = 4,
        enforce_full_duration: bool = True,
        min_quality: int = 30,
        trim: float = 0.0,
        passthrough: bool = False,
        audio_max_seconds: float = 10.0,
        add_msg_secret: bool = False,
    ) -> Event:
        quoted = self._get_quoted() if quote else None
        responses = await self.client.send_audio_stickerpack(
            self.chat.jid,
            files,
            audios,
            quoted=quoted,
            packname=packname,
            publisher=publisher,
            crop=crop,
            animated_gif=animated_gif,
            quality=quality,
            compression_level=compression_level,
            enforce_full_duration=enforce_full_duration,
            min_quality=min_quality,
            trim=trim,
            passthrough=passthrough,
            audio_max_seconds=audio_max_seconds,
            add_msg_secret=add_msg_secret,
        )
        msg = self.gen_new_msg(responses[-1])
        return construct_event(msg)

    async def reply_stickerpack(
        self,
        files: list,
        quote: bool = True,
        packname: str = "",
        publisher: str = "",
        crop: bool = False,
        animated_gif: bool = False,
        quality: int = 75,
        compression_level: int = 4,
        enforce_full_duration: bool = True,
        min_quality: int = 30,
        trim: float = 0.0,
        passthrough: bool = False,
        add_msg_secret: bool = False,
    ) -> Event:
        quoted = self._get_quoted() if quote else None
        responses = await self.client.send_stickerpack(
            self.chat.jid,
            files,
            quoted=quoted,
            packname=packname,
            publisher=publisher,
            crop=crop,
            animated_gif=animated_gif,
            quality=quality,
            compression_level=compression_level,
            enforce_full_duration=enforce_full_duration,
            min_quality=min_quality,
            trim=trim,
            passthrough=passthrough,
            add_msg_secret=add_msg_secret,
        )
        msg = self.gen_new_msg(responses[-1])
        return construct_event(msg)

    async def reply_video(
        self,
        video: str | bytes,
        caption: str | None = None,
        quote: bool = True,
        viewonce: bool = False,
        as_gif: bool = False,
        spoiler: bool = False,
        ghost_mentions: str | None = None,
        mentions_are_lids: bool = False,
        mentions_are_jids: bool = False,
        skip_sidecar: bool = False,
        add_msg_secret: bool = False,
    ) -> Event:
        quoted = self._get_quoted() if quote else None
        mentions_are_not_jids = False if mentions_are_jids else self.lid_address
        response = await self.client.send_video(
            self.chat.jid,
            video,
            caption,
            quoted=quoted,
            viewonce=viewonce,
            gifplayback=as_gif,
            spoiler=spoiler,
            ghost_mentions=ghost_mentions,
            mentions_are_lids=mentions_are_lids or mentions_are_not_jids,
            skip_sidecar=skip_sidecar,
            add_msg_secret=add_msg_secret,
        )
        msg = self.gen_new_msg(response)
        return construct_event(msg)

    async def send_typing_status(self, typing=True, privately=False):
        status = (
            ChatPresence.CHAT_PRESENCE_COMPOSING
            if typing
            else ChatPresence.CHAT_PRESENCE_PAUSED
        )
        chat = self.chat.jid
        if privately:
            chat = self.from_user.jid
        return await self.client.send_chat_presence(
            chat, status, ChatPresenceMedia.CHAT_PRESENCE_MEDIA_TEXT
        )

    async def upload_file(self, file: bytes):
        response = await self.client.upload(file)
        # msg = self.gen_new_msg(response.ID)
        # return construct_event(msg)
        return response

    def gen_new_msg(self, response: SendResponse, private=False) -> MessageEv:
        msg = copy.deepcopy(self.message)
        msg.Info.ID = response.ID
        msg.Info.Pushname = bot.client.me.PushName
        # SendResponse timestamps are in seconds, MessageInfo uses milliseconds
        msg.Info.Timestamp = response.Timestamp * 1000
        patch_msg(msg, response.Message)
        if private:
            msg.Info.MessageSource.Chat.User = self.from_user.id
            msg.Info.MessageSource.Chat.Server = self.from_user.server
        if self.lid_address:
            patch_msg_sender(msg, bot.client.me.LID, bot.client.me.JID)
        else:
            patch_msg_sender(msg, bot.client.me.JID, bot.client.me.LID)
        return msg

    def get_replied_msg(self) -> Event | None:
        if not (self._context_info and self._context_info.stanzaID):
            return
        # Some clients build the quoted context wrong (no "@" in remoteJID
        # or participant, or an empty id): fall back to this chat/the sender
        # instead of crashing event construction for the whole message
        if "@" in (self._context_info.remoteJID or ""):
            chat_id, server = self._context_info.remoteJID.split("@", maxsplit=1)
        else:
            if self._context_info.remoteJID:
                _log_.warning(
                    "unknown remoteJID format: " + str(self._context_info.remoteJID)
                )
            chat_id = self.chat.id
            server = self.chat.server or "s.whatsapp.net"
        participant = participant_server = ""
        if (participant := self._context_info.participant) and "@" in participant:
            participant, participant_server = self._context_info.participant.split(
                "@", maxsplit=1
            )
        elif participant:
            _log_.warning("unknown participant format: " + str(participant))
            participant = ""
        if not participant:
            participant = self.from_user.id or self.user.id
            participant_server = self.from_user.server or self.user.server

        msg = construct_message(
            chat_id,
            participant,
            self._context_info.stanzaID,
            None,
            server,
            participant_server,
            self._context_info.quotedMessage,
        )
        replied = construct_event(msg, False)
        replied.is_quoted = True
        return replied


POLL = None
SEQUENTIAL_AUTO = 0
# MessageAssociation types of the HD copies sent after an SD video or image:
# HD_VIDEO_DUAL_UPLOAD, HD_IMAGE_DUAL_UPLOAD, HEVC_VIDEO_DUAL_UPLOAD,
# AV1_VIDEO_DUAL_UPLOAD, STREAMED_HD_VIDEO_DUAL_UPLOAD
HD_ASSOCIATIONS = {5, 10, 19, 21, 22}
# ContextInfo.pairedMediaType of the SD messages that get an HD copy:
# SD_VIDEO_PARENT, SD_IMAGE_PARENT, HEVC_VIDEO_PARENT, AV1_VIDEO_PARENT,
# STREAMED_VIDEO_PARENT
SD_PARENTS = {1, 3, 7, 9, 11}
CONCURRENT_AUTO = 1
function_dict = {CONCURRENT_AUTO: [], SEQUENTIAL_AUTO: []}
anti_duplicate = deque(maxlen=10000)
# Short names for commands: command -> aliases. They're registered with
# their command, so they're in function_dict wherever commands are looked up
ALIASES = {
    "quote": ["q"],
    "sticker": ["s"],
    "gsticker": ["gs"],
    "stick2img": ["img"],
    "upscale": ["up"],
    "screenshot": ["ss"],
    "mediainfo": ["mi"],
    "msg_ranking": ["rank"],
    "cmds": ["help"],
}


def register(key: str | int | None = 1):
    """A decorator to register event handlers"""

    def dec(fn):
        nonlocal key
        if isinstance(key, int):
            function_dict[key].append(fn)
        elif not key:
            function_dict.update({key: fn})
        else:
            for alias in ALIASES.get(key, ()):
                function_dict[conf.CMD_PREFIX + alias] = fn
            key = conf.CMD_PREFIX + key
            function_dict.update({key: fn})

    return dec


def add_handler(function, command: str | int | None = 1, **kwargs):
    """Adds an handler using the register decorator"""
    if isinstance(command, str):

        async def _(client: NewAClient, event: Event):
            await event_handler(event, function, client, **kwargs)

    else:

        async def _(client: NewAClient, event: Event):
            await function(event, "", client)

    register(command)(_)
    return _


def unregister(key: str | Callable):
    """Unregisters an event handler"""
    if isinstance(key, str):
        for alias in ALIASES.get(key, ()):
            function_dict.pop(conf.CMD_PREFIX + alias, None)
        key = conf.CMD_PREFIX + key
        function_dict.pop(key)
    else:
        function_dict[CONCURRENT_AUTO].remove(key)


bot.add_handler = add_handler
bot.register = register
bot.unregister = unregister


async def on_message(client: NewAClient, message: MessageEv):
    try:
        # await logger(e=message)
        event = construct_event(message)
        if event.pollUpdate:
            return await function_dict[POLL](client, event)

        _id = f"{event.name}:{event.chat.id}:{event.id}"
        if _id in anti_duplicate:
            return
        anti_duplicate.append(_id)
        bot.pending_saved_messages.append(event)
        if event.hd_parent_id:
            # Stored over its SD copy; handlers already saw that one
            return
        if seq_auto := function_dict[SEQUENTIAL_AUTO]:
            for func in seq_auto:
                try:
                    await func(client, event)
                except StopAutoHandlers:
                    return
        if event.type == "text" and event.text:
            command = event.text.split(maxsplit=1)[0] if event.text.strip() else ""
            func = function_dict.get(command)
            if func:
                await func(client, event)
        if not (concurrent_autos := function_dict[CONCURRENT_AUTO]):
            return
        try:
            async with asyncio.TaskGroup() as tg:
                for func in concurrent_autos:
                    tg.create_task(func(client, event))
        except* StopHandlers as se:
            raise se.exceptions[0]
        except* Exception as se:
            raise se.exceptions[0]
    except StopHandlers:
        pass
    except Exception:  # noqa: BLE001
        await logger(e="Unhandled Exception(s):", error=True)
        await logger(Exception)  # why am i passing this again?


def construct_event(message: MessageEv, add_replied=True) -> Event:
    msg = Event()
    return msg.construct(message, add_replied=add_replied)


def construct_message(
    chat_id,
    user_id,
    msg_id,
    text,
    server="s.whatsapp.net",
    userver="s.whatsapp.net",
    Msg=None,
    user_id2=None,
    userver2="lid",
) -> MessageEv:
    if text:
        message = Message(conversation=text)
    else:
        message = Msg

    return base_msg(
        Message=message,
        Info=base_msg_info(
            ID=msg_id,
            MessageSource=base_msg_source(
                Chat=jid.build_jid(chat_id, server),
                Sender=jid.build_jid(user_id, userver),
                SenderAlt=jid.build_jid(user_id2, userver2) if user_id2 else None,
            ),
        ),
    )


def construct_msg_and_evt(*args, **kwargs) -> Event:
    return construct_event(construct_message(*args, **kwargs))


def patch_msg(msg: MessageEv, new_msg: Message):
    temp_msg = msg.__class__(
        Message=new_msg,
        Raw=new_msg,
    )
    msg.Message.Clear()
    msg.Raw.Clear()
    msg.MergeFrom(temp_msg)


def patch_msg_sender(msg: Message, sender: JID, sender_alt: JID):
    msg.Info.MessageSource.MergeFrom(
        msg.Info.MessageSource.__class__(
            Sender=sender,
            SenderAlt=sender_alt,
        )
    )


async def download_media(message: Message) -> bytes:
    # get_message_type doesn't look inside the audio sticker wrapper
    if message.HasField("audioStickerMessage"):
        message = message.audioStickerMessage.message
    item = get_message_type(message)
    media_type = MediaType.from_message(message)

    direct_path = item.directPath
    enc_file_hash = item.fileEncSHA256
    file_hash = item.fileSHA256
    media_key = item.mediaKey
    mms_type = media_type.to_mms()
    return await bot.client.download_media_with_path(
        direct_path,
        enc_file_hash,
        file_hash,
        media_key,
        media_type,
        mms_type,
    )


async def dd_media(item, media_type):
    direct_path = item.directPath
    enc_file_hash = item.fileEncSHA256
    file_hash = item.fileSHA256
    media_key = item.mediaKey
    mms_type = media_type.to_mms()
    return await bot.client.download_media_with_path(
        direct_path,
        enc_file_hash,
        file_hash,
        media_key,
        media_type,
        mms_type,
    )


HELP_FLAGS = frozenset(("--help", "-h"))


async def event_handler(
    event: Event,
    function,
    client: NewAClient | None = None,
    require_args: bool = False,
    disable_help: bool = False,
    split_args: str = " ",
    # False = not chained; str/None = remainder from previous handler
    default_args: str | bool | None = False,
    use_default_args: bool = False,
    replace_args: str | None = None,
):
    sep = None if split_args == " " else split_args
    parts = (event.text or "").split(sep, maxsplit=1)
    args = parts[1].strip() if len(parts) > 1 else ""

    # Chained call: default_args holds what the previous handler left over.
    chained = default_args is not False
    remainder = (default_args or "").strip() if chained else ""

    if use_default_args and chained:
        args = remainder

    show_help = (
        (require_args and not args)
        or (require_args and chained and not remainder)  # chained, nothing left
        or args.casefold() in HELP_FLAGS
        or remainder.casefold() in HELP_FLAGS  # remainder is just -h
    )
    if show_help:
        if disable_help:
            return
        return await event.reply(inspect.getdoc(function) or "No help available.")

    await function(event, replace_args or args, client)
