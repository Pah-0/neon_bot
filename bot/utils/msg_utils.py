import argparse
import asyncio
import html
import logging
import re
import time
import traceback
from functools import partial

from bs4 import BeautifulSoup
from neonize.utils.enum import Presence

from bot import jid
from bot.config import bot, conf
from bot.others.exceptions import ArgumentParserError

from .bot_utils import post_to_tgph, set_name

# isort: off
from .events import (
    Event,  # noqa  # pylint: disable=unused-import
    construct_event,  # noqa: F401
    construct_message,  # noqa: F401
    construct_msg_and_evt,  # noqa: F401
    dd_media,  # noqa: F401
    download_media,  # noqa: F401
    event_handler,  # noqa: F401
    function_dict,  # noqa: F401
    patch_msg_sender,  # noqa: F401
)

# isort: on

from .log_utils import logger

_log_ = logging.getLogger(__name__)


def chat_is_allowed(event: Event):
    if conf.ALLOWED_CHATS and event.chat.id not in conf.ALLOWED_CHATS:
        return False
    if not event.chat.is_group:
        # IGNORE_PM doesn't apply to chats listed in ALLOWED_CHATS
        return bool(conf.ALLOWED_CHATS) or not bot.ignore_pm
    else:
        return not bot.group_dict.get(event.chat.id, {}).get("disabled", False)


def find_role_mentions(text, roles):
    """
    Finds specified role mentions in text and checks if they're plural (end with 's')
    Args:
        text: Input string to search
        roles: List of role base names (e.g., ['mod', 'admin', 'all', 'everyone'])
    Returns:
        List of tuples: (matched_role, is_plural)
    """
    if not roles:
        return []
    role_map = {role.lower(): role for role in roles}
    sorted_roles = sorted(roles, key=len, reverse=True)
    pattern = (
        r"(?<!\w)@("
        + "|".join(re.escape(role) for role in sorted_roles)
        + r")(s)?(?!\w)"
    )
    regex = re.compile(pattern, re.IGNORECASE)
    results = []
    for match in regex.finditer(text):
        base_role = match.group(1)  # The base role without @ or s
        plural_suffix = match.group(2)  # 's' if present, None otherwise
        role_key = base_role.lower()
        if role_key in role_map:
            original_role = role_map[role_key]
            is_plural = plural_suffix is not None
            results.append((original_role, is_plural))
    return results


def get_afk_status(user: str) -> dict:
    """The user's AFK record, or {} when not AFK.

    Cleared records are stored as False (see afk_helper), so anything that
    is not a dict counts as not AFK here.
    """
    afk = bot.user_dict.get(user, {}).get("afk", {})
    return afk if isinstance(afk, dict) else {}


def get_mentioned(text: str):
    return [jid.group(1) for jid in re.finditer(r"@([0-9]{5,16}|0)", text)]


def tag_all_users_in_role(members: list) -> str:
    tags = ""
    for member in members:
        tags += f"@{member} "
    return tags.rstrip()


def tag_admins(members: list) -> str:
    tags = ""
    for member in members:
        if member.IsAdmin:
            tags += f"@{member.JID.User} "
    return tags.rstrip()


def tag_owners() -> str:
    tags = ""
    for user in conf.OWNER:
        tags += f"@{user} "
    return tags.rstrip()


def tag_sudoers() -> str:
    tags = ""
    for user in bot.user_dict.get("sudoers", set()):
        tags += f"@{user} "
    return tags.rstrip()


def tag_users(members: list) -> str:
    tags = ""
    for member in members:
        tags += f"@{member.JID.User} "
    return tags.rstrip()


def user_is_admin(user: str, members: list) -> bool:
    for member in members:
        # user must be non-empty: unset JID fields have an empty User
        if user and user in (member.JID.User, member.LID.User, member.PhoneNumber.User):
            return member.IsAdmin


def user_is_afk(user: str) -> bool:
    return bool(get_afk_status(user))


def as_expiry(value) -> float | None:
    """A stored ban expiry as a timestamp, or None when it's permanent/unset"""
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def ban_expired(entry: dict) -> bool:
    """Whether a user's ban (its ban_until, if any) has run out"""
    until = as_expiry(entry.get("ban_until"))
    return until is not None and until <= time.time()


def user_is_allowed(user: str | int) -> bool:
    user = str(user)
    if user in conf.BANNED_USERS:
        return False
    entry = bot.user_dict.get(user, {})
    if not (entry.get("banned", False) or entry.get("fbanned", False)):
        return True
    # A timed ban (ban_until) stops counting once it has run out
    return ban_expired(entry)


def user_is_banned_by_ownr(user: str | int) -> bool:
    user = str(user)
    if user in conf.BANNED_USERS:
        return True
    entry = bot.user_dict.get(user, {})
    return bool(entry.get("fbanned", False)) and not ban_expired(entry)


def user_is_dev(user: str) -> bool:
    user = int(user)
    return user in conf.DEV


def user_is_owner(user: str | int) -> bool:
    user = str(user)
    return user in conf.OWNER


def user_is_privileged(user) -> bool:
    return user_is_owner(user) or user_is_sudoer(user)


def user_is_sudoer(user: str | int) -> bool:
    user = str(user)
    return bot.user_dict.get(user, {}).get("sudoer", False)


async def get_user_info(user_id: str, server: str = "s.whatsapp.net"):
    jid_ = jid.build_jid(user_id, server)
    info = await bot.client.contact.get_contact(jid_)
    if not info.Found:
        try:
            jid_ = (
                await bot.client.get_pn_from_lid(jid_)
                if jid_.Server == "lid"
                else await bot.client.get_lid_from_pn(jid_)
            )
            info = await bot.client.contact.get_contact(jid_)
        except Exception:
            pass
    # A name an owner or sudoer set takes the place of the WhatsApp one
    if named := set_name(user_id, jid_.User):
        info.PushName = info.FullName = named["name"]
    return info


async def send_presence(online=True):
    presence = Presence.AVAILABLE if online else Presence.UNAVAILABLE
    return await bot.client.send_presence(presence)


def wrap_lines_with_asterisks(text: str) -> str:
    lines = []
    for line in text.split("\n"):
        stripped = line.strip()
        lines.append(f"*{stripped}*" if stripped else line)
    return "\n".join(lines)


def sanitize_text(text: str, truncate=True) -> str:
    if not text:
        return text
    text = BeautifulSoup(text, "html.parser").text
    return (text[:900] + "…") if len(text) > 900 and truncate else text


def is_adult_rated(text: str) -> bool:
    """Return True if text flags content as adult-rated / explicit / mature.

    Tolerates markdown emphasis (*...*), the ➤ bullet prefix, and case
    differences so variants like "*ADULT RATED:* True" or "➤ *MATURE:* Yes"
    are all caught. Only positive flags block; "False"/"No"/other ratings
    are not matched.
    """
    if not text:
        return False
    normalized = re.sub(r"[*➤]", "", text)
    normalized = re.sub(r"\s+", " ", normalized).strip().lower()
    return any(
        flag in normalized
        for flag in ("adult rated: true", "mature: yes", "rating: explicit")
    )


async def parse_and_send_rss(data: dict, chat_ids: list = None):
    try:
        author = data.get("author")
        chats = chat_ids or conf.RSS_CHAT.split()
        pics = data.get("pic", []) or []
        content = data.get("content")
        summary = sanitize_text(data.get("summary"))
        tgh_link = ""
        title = data.get("title")
        url = data.get("link")
        # auth_text = f" by {author}" if author else str()
        caption = f"*{title}*"
        if not content:
            caption += f"\n\n*Feed Link:* {url}\n"
        caption += f"\n> {summary.strip()}" if summary else ""
        if content:
            if len(content) > 65536:
                content = (
                    content[:65430]
                    + "<strong>...<strong><br><br><strong>(TRUNCATED DUE TO CONTENT EXCEEDING MAX LENGTH)<strong>"
                )
            try:
                tgh_link = (await post_to_tgph(title, content, author, url))["url"]
                caption += f"\n\n*Telegraph:* {tgh_link}\n*Feed Link:* {url}"
            except Exception:
                _log_.error(traceback.format_exc())
                caption += f"\n\n*Feed Link:* {url}"
        expanded_chat = []
        for chat in chats:
            (
                expanded_chat.append(chat)
                if chat
                else expanded_chat.extend(conf.RSS_CHAT.split())
            )
        func_list = []
        for chat in expanded_chat:
            top_chat = chat.split(":")
            chat, server = (
                map(str, top_chat)
                if len(top_chat) > 1
                else (str(top_chat[0]), "s.whatsapp.net")
            )
            func = send_rss(caption, chat, pics, server, data["pin"])
            func_list.append(func)
        await asyncio.gather(*func_list)
    except Exception:
        await logger(Exception)


async def parse_and_send_reddit(data: dict, chat_ids: list = None):
    """Send Reddit posts without Telegraph."""
    try:
        author = data.get("author")
        chats = chat_ids or conf.RSS_CHAT.split()
        pics = data.get("pic", []) or []
        content = format_reddit_text(data.get("content", ""))
        title = format_reddit_text(data.get("title", ""))
        url = data.get("link")
        pin = data.get("pin", False)

        caption = f"*{title}*"
        if author:
            caption += f"\n> submitted by /u/{author}"
        caption += "\n\n"
        if content:
            caption += content[:4000]
            caption += f"\n\n*Link:* {url}"
        else:
            caption += f"*Link:* {url}"

        expanded_chat = []
        for chat in chats:
            (
                expanded_chat.append(chat)
                if chat
                else expanded_chat.extend(conf.RSS_CHAT.split())
            )
        func_list = []
        for chat in expanded_chat:
            top_chat = chat.split(":")
            chat, server = (
                map(str, top_chat)
                if len(top_chat) > 1
                else (str(top_chat[0]), "s.whatsapp.net")
            )
            func = send_rss(caption, chat, pics, server, pin)
            func_list.append(func)
        await asyncio.gather(*func_list)
    except Exception:
        await logger(Exception)


def format_reddit_text(text: str) -> str:
    """Convert common Reddit Markdown escapes/formatting to WhatsApp text."""
    text = html.unescape(text or "")
    text = re.sub(r"\\([\\`*_{}\[\]()#+.!|>~-])", r"\1", text)
    text = re.sub(r"(?<!\*)\*(?!\*)([^*\n]+?)\*(?!\*)", r"_\1_", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text, flags=re.DOTALL)
    text = re.sub(r"~~(.+?)~~", r"~\1~", text, flags=re.DOTALL)
    return re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", text)


async def send_rss(caption: str, chat: str, pics, server: str, pin: bool = False):
    try:
        len_pic = len(pics)
        if len_pic > 1:
            i = 0

            send_media = bot.client.send_image
            if pics[0].endswith(".jpg"):
                pass
            elif pics[0].endswith(".gif"):
                send_media = bot.client.send_video

            rep = await send_media(
                jid.build_jid(chat, server=server),
                pics[0],
                caption,
            )
            message = construct_message(
                chat, bot.client.me.JID.User, rep.ID, "image", server=server
            )
            msg = construct_event(message)
            if pin:
                try:
                    await msg.pin(86400)
                except Exception:
                    pass
            remaining_pics = pics[1:]
            if len(remaining_pics) == 1:
                img = remaining_pics[0]
                reply_media = msg.reply_photo
                if img.endswith(".gif"):
                    reply_media = msg.reply_gif
                return await reply_media(img)
            for i in range(0, len(remaining_pics), 100):
                chunk = remaining_pics[i : i + 100]
                msg = await msg.reply_album(chunk)
        elif pics:
            send_media = bot.client.send_image
            if pics[0].endswith(".gif"):
                send_media = bot.client.send_video
            chat_jid = jid.build_jid(chat, server)
            resp = await send_media(
                chat_jid,
                pics[0],
                caption,
            )
            if pin:
                try:
                    await bot.client.pin_message(
                        chat_jid, bot.client.me.JID, resp.ID, 86400
                    )
                except Exception:
                    pass
        else:
            chat_jid = jid.build_jid(chat, server)
            resp = await bot.client.send_message(
                chat_jid,
                caption,
                link_preview=True,
            )
            if pin:
                try:
                    await bot.client.pin_message(
                        chat_jid, bot.client.me.JID, resp.ID, 86400
                    )
                except Exception:
                    pass
    except Exception:
        await logger(Exception)


async def clean_reply(event, reply, func, *args, **kwargs):
    clas = reply if reply else event
    func = getattr(clas, func)
    pfunc = partial(func, *args, **kwargs)
    return await pfunc()


DURATION_UNITS = {
    "s": 1,
    "sec": 1,
    "secs": 1,
    "second": 1,
    "seconds": 1,
    "m": 60,
    "min": 60,
    "mins": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "wk": 604800,
    "wks": 604800,
    "week": 604800,
    "weeks": 604800,
}
DURATION_TOKEN_RE = re.compile(r"(\d+)\s*([a-z]+)")
# Longer than this, ban forever instead of picking a date
MAX_DURATION = 100 * 365 * 86400


def parse_duration(text: str) -> int | None:
    """
    Seconds in a duration like 30m, 2h, 7d or 1d12h, or None. Months and
    years aren't taken, since their length varies.
    """
    if not text:
        return None
    text = text.strip().lower()
    total, pos = 0, 0
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        match = DURATION_TOKEN_RE.match(text, pos)
        if not match or match.group(2) not in DURATION_UNITS:
            return None
        total += int(match.group(1)) * DURATION_UNITS[match.group(2)]
        pos = match.end()
    return total if 0 < total <= MAX_DURATION else None


def format_duration(seconds: int) -> str:
    """A duration in seconds as 1d12h30m15s, largest units first"""
    parts = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= size:
            parts.append(f"{seconds // size}{unit}")
            seconds %= size
    return "".join(parts) or "0s"


class ThrowingArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ArgumentParserError(message)


def line_split(line):
    return [t.strip("\"'") for t in re.findall(r'[^\s"]+|"[^"]*"', line)]


def get_args(*args, to_parse: str, get_unknown=False):
    parser = ThrowingArgumentParser(
        description="parse command flags", exit_on_error=False, add_help=False
    )
    for arg in args:
        if isinstance(arg, list):
            if len(arg) > 2:
                parser.add_argument(arg[0], arg[1], action=arg[2], required=False)
            else:
                parser.add_argument(arg[0], action=arg[1], required=False)
        else:
            parser.add_argument(arg, type=str, required=False)
    try:
        flag, unknowns = parser.parse_known_args(line_split(to_parse))
    except argparse.ArgumentError as e:
        # e.g. a flag like -d with no value: argparse raises this itself
        # rather than going through ThrowingArgumentParser.error
        raise ArgumentParserError(str(e)) from e
    if get_unknown:
        unknown = " ".join(map(str, unknowns))
        return flag, unknown
    return flag


def extract_bracketed_prefix(s: str) -> str | None:
    """
    Match string starting with [text] and capture the text
    """
    match = re.match(r"^\[(.*?)\]", s)
    return match.group(1) if match else None
