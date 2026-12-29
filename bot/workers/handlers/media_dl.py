import asyncio
import os
import re
from pathlib import Path

from clean_links.clean import clean_url
from urlextract import URLExtract

from bot.config import bot, conf
from bot.pkgs.insta_dl import is_valid_instagram_url
from bot.pkgs.pinterest_dl import is_valid_pinterest_url
from bot.pkgs.reddit_dl import (
    is_reddit_share_url,
    is_valid_reddit_url,
    resolve_share_url,
)
from bot.pkgs.snapchat_dl import is_valid_snapchat_url
from bot.pkgs.spotify_dl import (
    get_spotify_collection,
    is_spotify_collection,
    is_valid_spotify_url,
    resolve_spotify_short_url,
)
from bot.pkgs.tiktok_dl import is_valid_tiktok_url, resolve_short_url
from bot.pkgs.twitter_dl import is_valid_twitter_url
from bot.utils.bot_utils import image_to_png, read_binary, sync_to_async
from bot.utils.buttons import choose, sender_ids
from bot.utils.db_utils import save2db2
from bot.utils.events import Event
from bot.utils.log_utils import group_logger, log, logger
from bot.utils.media_dl_utils import Listener as MediaListener
from bot.utils.media_dl_utils import MediaHelper as MediaDLHelper
from bot.utils.msg_utils import (
    chat_is_allowed,
    extract_bracketed_prefix,
    user_is_admin,
    user_is_privileged,
    wrap_lines_with_asterisks,
)
from bot.utils.os_utils import dir_exists, file_exists, s_remove, size_of
from bot.utils.ytdl_utils import (
    DummyListener,
    YoutubeDLHelper,
    get_video_name,
    is_supported,
    is_valid_trim_args,
    spotify_to_ytmusic,
)

# Items sent per Spotify playlist or album, or yt-dlp playlist, link; each is a
# download. "#all" in the message lifts it (Spotify's embed page lists at most
# 100 tracks).
MAX_PLAYLIST_ITEMS = 25
ALL_TRACKS_RE = re.compile(r"(?<!\S)#all(?!\S)", re.IGNORECASE)
SELECT_RE = re.compile(r"(?<!\S)#select(?!\S)", re.IGNORECASE)
NOSELECT_RE = re.compile(r"(?<!\S)#noselect(?!\S)", re.IGNORECASE)
# How long #select buttons wait for the sender before the default quality
# is downloaded anyway
SELECT_TIMEOUT = 120


def _select_enabled(text: str, media_dl_gc: bool = False) -> bool:
    """
    Whether to offer quality buttons for a message: #select asks for them,
    the media_dl_gc group option (see quality_buttons below) makes them
    the default in that group, and #noselect always opts the message out.
    """
    if NOSELECT_RE.search(text or ""):
        return False
    return bool(media_dl_gc or SELECT_RE.search(text or ""))


async def _choose_quality(event: Event, options: dict[str, str]) -> str | None:
    """
    Ask event's sender to pick one of options ({key: label}) with buttons;
    their key, or None on timeout/failure (callers then use the default).
    Only the sender of the original message may press. Both prompt forms
    quote that message: the native buttons carry its ContextInfo, and
    quoted is passed on for the poll fallback too.
    """
    if len(options) <= 1:
        return next(iter(options), None)
    try:
        return await choose(
            event.chat.jid,
            f"*Select a quality.* (only you can pick; the default is"
            f" downloaded if nobody picks within {SELECT_TIMEOUT}s)",
            options,
            users=sender_ids(event),
            poll_user=event.from_user.id,
            quoted=event.message,
            timeout=SELECT_TIMEOUT,
        )
    except Exception:
        await logger(Exception)
        return None


def _available_heights(result: dict) -> list[int]:
    """The distinct video heights a yt-dlp result offers, tallest first"""
    heights = {
        fmt["height"]
        for fmt in result.get("formats") or []
        if fmt.get("height") and fmt.get("vcodec") not in (None, "none")
    }
    if not heights and result.get("height"):
        heights = {result["height"]}
    return sorted(heights, reverse=True)


def _is_audio_only(result: dict) -> bool:
    """Whether a yt-dlp result has audio but no video in any of its formats"""
    formats = result.get("formats") or []
    if formats:
        has_audio = any(fmt.get("acodec") not in (None, "none") for fmt in formats)
        has_video = any(fmt.get("vcodec") not in (None, "none") for fmt in formats)
        return has_audio and not has_video
    return result.get("acodec") not in (None, "none") and result.get("vcodec") == "none"


async def folder_upload(
    folder: str, event: Event, audio: bool, image: bool, listener: DummyListener
):
    if not dir_exists(folder):
        return
    status_msg = await event.reply("Uploading folder...")
    for path, subdirs, files in os.walk(folder):
        subdirs.sort()
        if not files:
            if not os.listdir(path):
                continue
        if "yt-dlp-thumb" in path:
            continue
        i = len(files)
        t = 1
        for name in sorted(files):

            if listener.is_cancelled:
                await status_msg.edit("*Upload has been cancelled!*")
                return

            name_, ext_ = os.path.splitext(name)
            base_name = get_video_name(name_)
            file = os.path.join(path, name)
            await status_msg.edit(f"[{t}/{i}]\nUploading *{name}*…")

            file_sz = size_of(file)
            if file_sz > 2 << 30:
                await event.reply(f"*{name} too large to upload.*")
                await asyncio.sleep(3)
                continue
            if file_sz >= 100000000:
                # The file keeps its own name; the bold title is the caption
                event = await event.reply_document(file, name, f"*{base_name}*")
            elif ext_ in (".png", ".jpg", ".jpeg", ".webp") and (
                image or name_.startswith(path.split("/", maxsplit=2)[-1])
            ):
                file = await image_to_png(file)
                event = await event.reply_photo(file, f"*{name_}*")
            elif audio and file.endswith("mp3"):
                photo = await get_audio_thumbnail(file)
                reply = await event.reply_photo(photo, f"*{base_name}*")
                event = await reply.reply_audio(file)
            elif file.endswith("mp4"):
                event = await event.reply_video(file, f"*{base_name}*")
            await asyncio.sleep(3)
            t += 1
    await status_msg.delete()


async def get_audio_thumbnail(file):
    for x in ["webp", "jpg", "png"]:
        image = file[:-3] + x
        if file_exists(image):
            break
    else:
        return None

    webp = await read_binary(image)
    return await image_to_png(webp)


async def youtube_reply(event: Event, args: str, client):
    """
    Auto downloader (not a command). Only runs in chats where ytdl is enabled
    (see ytdl_enable); ignores edited messages.
    Downloads and uploads media from supported links in a message: any site
    supported by yt-dlp (generic pages only for facebook.com and
    foreversongs.com), plus Instagram,
    Pinterest, Reddit, Snapchat, TikTok and Twitter/X, which use dedicated
    downloaders first and fall back to yt-dlp. Snapchat takes Spotlight,
    public story, story snap and highlight links (the first 30 snaps of a
    story or highlight). Reddit blocks the server, so Reddit posts are looked
    up in Arctic Shift's archive (a few minutes behind) and their video,
    images or gallery fetched from Reddit's media servers; removed posts are
    refused. Share links (/s/) are resolved through reddit.com, sending any
    Reddit cookies in .cookies.txt (where Reddit blocks the server, only a
    login gets through); if that fails, the bot asks for the full link.
    YouTube Music links are sent as mp3, YouTube posts as images, playlists
    (their first 25 entries; #all for all) as a folder upload. Links whose
    media is audio only (e.g. ForeverSongs songs) are sent as mp3 audio
    too, instead of being converted to a video with no video stream.
    Files over 100MB are sent as documents.
    Spotify track links are looked up on YouTube Music and sent as mp3;
    playlist and album links send their first 25 tracks that way (#all for up
    to 100).

    Message options:
        #no_ytdl - Skip this message
        #yt-dlp-only - Only use yt-dlp (no dedicated downloaders)
        #all - Send every entry of a playlist, or track of a Spotify
               playlist or album, not just the first 25
               (Spotify lists at most 100)
        #select - Send buttons of every available video quality for only
               the sender to pick from; if the sender doesn't pick one
               within 120 seconds the default quality is sent. In groups
               with quality_buttons on (see quality_buttons) the buttons
               are the default for every message
        #noselect - Don't send quality buttons for this message (overrides
               both #select and media_dl_gc)
        (1080p), (480p), (360p), (270p), (240p), (144p) - Video quality (default 720p)
        [start-end] - At the start of the message, trim the video,
                      e.g. [00:30-01:15] or [30-75]
    """
    try:
        if not event.text:
            return
        if event.is_edit:
            return
        if "#no_ytdl" in event.text.casefold():
            return
        if event.chat.is_group and not chat_is_allowed(event):
            return
        if not bot.group_dict.get(event.chat.id, {}).get("ytdl"):
            return
        trimmed = False
        extractor = URLExtract()
        text = args or event.text
        select_quality = _select_enabled(
            text, bot.group_dict.get(event.chat.id, {}).get("media_dl_gc", False)
        )
        urls = extractor.find_urls(text)
        only_use_ytdl = "#yt-dlp-only" in event.text
        max_items = None if ALL_TRACKS_RE.search(event.text) else MAX_PLAYLIST_ITEMS
        if not urls:
            return
        supported_links = []
        for url in urls:
            if "www.tiktok.com/tiktoklite" in url:
                continue
            url = clean_url(url)
            if url in supported_links:
                continue
            extractors_checkers = [
                is_supported,
                is_valid_spotify_url,
                is_valid_instagram_url,
                is_valid_pinterest_url,
                is_valid_reddit_url,
                is_valid_snapchat_url,
                is_valid_tiktok_url,
                is_valid_twitter_url,
            ]
            if only_use_ytdl:
                del extractors_checkers[2:]
            for check in extractors_checkers:
                if check(url):
                    supported_links.append(url)
                    break
        if not supported_links:
            return
        job = list(supported_links)
        t_args = extract_bracketed_prefix(text)

        async def _send(
            ytdl: YoutubeDLHelper, file: str, playlist: bool, audio: bool, image: bool
        ):
            if not playlist:
                if not file_exists(file):
                    raise Exception(f"File: {file} not found!")
                file_sz = size_of(file)
                if file_sz > 2 << 30:
                    return await event.reply(
                        "*Upload failed, Media is too large!*\nTry with lower quality."
                    )
                if file_sz > 100000000:
                    return await event.reply_document(
                        file, Path(file).name, f"*{get_video_name(ytdl.base_name)}*"
                    )
                log(e=f"Uploading {file}…")
                base_name = get_video_name(ytdl.base_name)
                if not (audio or image):
                    await event.reply_video(file, f"*{base_name}*")
                elif image:
                    file: bytes = await image_to_png(file)
                    await event.reply_photo(file, f"*{base_name}*")
                else:
                    photo = await get_audio_thumbnail(file)
                    if photo:
                        reply = await event.reply_photo(photo, f"*{base_name}*")
                        await reply.reply_audio(file)
                    else:
                        await event.reply_audio(file)
            else:
                await folder_upload(ytdl.folder, event, audio, image, ytdl._listener)

        while job:
            ytdl = None
            try:
                if is_valid_spotify_url(job[0]):
                    job[0] = await resolve_spotify_short_url(job[0])
                    if is_spotify_collection(job[0]):
                        collection = await get_spotify_collection(job[0])
                        tracks = collection.tracks[:max_items]
                        if not tracks:
                            await event.reply(
                                f"*No tracks found in Spotify {collection.kind}.*"
                            )
                            job.pop(0)
                            continue
                        note = f"*Spotify {collection.kind}: {collection.name}*\n"
                        # The embed page lists at most 100 tracks
                        total = len(collection.tracks)
                        more = "+" if total >= 100 else ""
                        if total > len(tracks):
                            note += (
                                f"Sending the first {len(tracks)} of {total}{more}"
                                " tracks. Add #all to the message for all of them."
                            )
                        else:
                            note += f"Sending {len(tracks)} track(s)."
                            if more:
                                note += " Spotify only lists the first 100."
                        await event.reply(note)
                        # A trim range is for one video, not every track
                        t_args = None
                        # Each track then goes through the track path below
                        job[0:1] = tracks
                        continue
                    job[0] = await spotify_to_ytmusic(job[0])
                if is_reddit_share_url(job[0]):
                    try:
                        job[0] = await resolve_share_url(job[0], ".cookies.txt")
                    except Exception:
                        # Reddit blocks the server, and there's no Reddit
                        # login in the cookie file to get past it
                        await logger(Exception)
                        await event.reply(
                            "*Couldn't open that Reddit share link.*\nOpen it"
                            " and send the link it goes to (…/comments/…)"
                            " instead."
                        )
                        job.pop(0)
                        continue
                alt_listener = listener = MediaListener(job[0])
                tryAlt = False

                if only_use_ytdl:
                    pass
                elif is_valid_tiktok_url(listener.link):
                    tryAlt = listener.is_tiktok = True
                elif is_valid_instagram_url(listener.link):
                    tryAlt = listener.is_insta = True
                elif is_valid_pinterest_url(listener.link):
                    tryAlt = listener.is_pintrest = True
                elif is_valid_reddit_url(listener.link):
                    tryAlt = listener.is_reddit = True
                elif is_valid_snapchat_url(listener.link):
                    tryAlt = listener.is_snapchat = True
                elif is_valid_twitter_url(listener.link):
                    tryAlt = listener.is_twitter = True
                if tryAlt:
                    try:
                        if await media_reply(
                            event, listener, t_args, select_quality=select_quality
                        ):
                            job.pop(0)
                            continue
                    except Exception:
                        await logger(Exception)
                        await event.react("↩️")
                audio = image = False
                twi = False
                is_tiktok = False
                _format = "bv*[ext=mp4][vcodec~='h264|avc1'][filesize<100M][height<={0}]+ba[ext=m4a]/b[ext=mp4][vcodec~='h264|avc1'][filesize<100M][height<={0}] / bv*+ba/b"
                _alt_format = "bv*[ext=mp4][vcodec~='h264|avc1'][height<={0}]+ba/b[ext=mp4][vcodec~='h264|avc1'][height<={0}] / bv*+ba/b"
                _img_format = "best"
                listener = DummyListener(job[0])
                ytdl = YoutubeDLHelper(listener)
                if max_items:
                    # One more than is sent, to tell whether a playlist has more;
                    # also spares extracting the rest of a long playlist
                    ytdl.opts["playlistend"] = max_items + 1
                quality = ""
                if "music" in listener.link:
                    audio = True
                    _format = _alt_format = "ba/b-mp3{0}/b"
                    ytdl.opts.setdefault("postprocessors", []).append(
                        {
                            "key": "FFmpegExtractAudio",
                            "preferredcodec": "mp3",
                            # "preferredquality": rate,
                        }
                    )
                    ytdl._ext = ".mp3"
                elif "youtube.com/post/" in listener.link:
                    _format = _alt_format = _img_format
                    listener.is_ytp = image = True
                elif "shorts" in listener.link and "(720p)" in text:
                    quality = "1280"
                else:
                    for qua in ["1080", "480", "360", "270", "240", "144"]:
                        if f"({qua}p)" in text:
                            quality = qua
                            break
                    else:
                        quality = "720"
                if alt_listener.is_tiktok:
                    try:
                        url = await resolve_short_url(listener.link, ".cookies.txt")
                        if url:
                            listener.link = url
                    except Exception:
                        log(Exception)
                try:
                    result = await sync_to_async(ytdl.extract_meta_data)
                except ValueError as w:
                    await group_logger(e=w, warning=True)
                    await asyncio.sleep(1)
                    job.pop(0)
                    continue
                if result.get("is_live") or result.get("live_status") == "live":
                    return await event.reply("*It's a Live video XD*")
                playlist = "entries" in result
                if max_items:
                    ytdl.opts["playlistend"] = max_items
                    if playlist and len(list(result["entries"])) > max_items:
                        await event.reply(
                            f"*Playlist: {result.get('title') or 'Untitled'}*\n"
                            f"Sending the first {max_items} entries. Add #all to"
                            " the message for all of them."
                        )
                if not (playlist or audio or image) and _is_audio_only(result):
                    # Audio with no video anywhere (e.g. a ForeverSongs
                    # song, reached through the generic extractor): send
                    # it as mp3 audio like a YouTube Music link, instead
                    # of converting it to a video with no video stream.
                    audio = True
                    quality = ""
                    _format = _alt_format = "ba/b-mp3{0}/b"
                    ytdl.opts.setdefault("postprocessors", []).append(
                        {
                            "key": "FFmpegExtractAudio",
                            "preferredcodec": "mp3",
                        }
                    )
                    ytdl._ext = ".mp3"
                if not (trimmed or playlist) and t_args:
                    trimmed = True
                    if not is_valid_trim_args(t_args, total_dur=result.get("duration")):
                        (
                            await event.reply(f"{t_args} is not a valid trim argument!")
                            if "-" in t_args or t_args.replace(":", "").isdigit()
                            else None
                        )
                        t_args = None
                if result.get("extractor").casefold() != "youtube":
                    _format = _alt_format
                elif audio:
                    listener.is_ytm = True
                if result.get("extractor").casefold() == "twitter":
                    twi = True
                elif result.get("extractor").casefold() == "tiktok":
                    is_tiktok = True
                if select_quality and not (playlist or audio or image):
                    # Buttons for every height on offer; no pick (or a
                    # failed prompt) keeps the quality worked out above
                    heights = _available_heights(result)
                    if len(heights) > 1:
                        options = {
                            str(h): f"{h}p"
                            + (" (default)" if str(h) == quality else "")
                            for h in heights
                        }
                        if chosen := await _choose_quality(event, options):
                            quality = chosen
                await event.react("📥")
                await ytdl.add_download(
                    f"ytdl/{event.chat.id}:{event.id}",
                    _format.format(quality),
                    playlist,
                    event,
                    trim_args=t_args,
                    twi=twi,
                    is_tiktok=is_tiktok,
                )
                if not ytdl.download_is_complete:
                    await event.react("")
                    if (
                        not listener.user_cancelled
                        and listener.is_cancelled
                        and listener.error
                    ):
                        await event.reply(
                            f"*Download Error:*\n\nLink: {listener.link}\nError: "
                            + listener.error
                        )
                    job.pop(0)
                    await ytdl.clean_up()
                    s_remove(ytdl.folder, folders=True)
                    continue
                await event.react("📤")
                file = f"{ytdl.folder}/{ytdl.name}"
                await _send(ytdl, file, playlist, audio, image)
                await ytdl.clean_up()
                s_remove(ytdl.folder, folders=True)
                await event.react("")
                job.pop(0)
            except Exception:
                await logger(Exception)
                await event.react("🙊")
                if ytdl:
                    await ytdl.clean_up()
                job.pop(0)
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def media_reply(event, listener, t_args=None, select_quality=False) -> bool:
    async def _quality_selector(options, default_key=None):
        # #select: only the sender may pick; None leaves the default variant
        return await _choose_quality(event, options)

    media_dl = MediaDLHelper(
        listener, quality_selector=_quality_selector if select_quality else None
    )
    async with event.react("📥"):
        downloads = await media_dl.add_download(
            f"media_dl/{event.chat.id}:{event.id}",
            event,
            trim_args=t_args,
        )
        if not (media_dl.download_is_complete or downloads):
            await media_dl.clean_up()
            s_remove(media_dl.folder, folders=True)
            await event.react("💥")
            return listener.user_cancelled
    msg = event
    album_files = []
    caption = ""
    single_dl = len(downloads) == 1
    async with event.react("📤"):
        for file in downloads:
            file_name = file.local_path
            if not file_exists(file_name):
                await logger(e=f"File: {file_name} not found!", error=True)
                continue
            file_sz = size_of(file_name)
            if file_sz > 2 << 30:
                await event.reply(
                    "*Upload failed, Video is too large!*\nTry with lower quality."
                )
                continue
            caption = wrap_lines_with_asterisks(file.caption)
            log(e=f"Uploading {file_name}…")
            if file_sz > 100000000:
                msg = await msg.reply_document(
                    file_name, Path(file_name).name, caption=caption
                )
                continue

            if file.media_type == "video":
                if single_dl:
                    msg = await msg.reply_video(file_name, caption)
                    await asyncio.sleep(3)  # avoid spam
                else:
                    album_files.append(file_name)
            elif file.media_type == "image":
                if single_dl:
                    msg = await msg.reply_photo(file_name, caption)
                    await asyncio.sleep(3)  # avoid spam
                else:
                    album_files.append(file_name)
            elif file.media_type == "gif":
                msg = await msg.reply_gif(file_name, caption, as_gif=True)
                await asyncio.sleep(3)  # avoid spam
            else:
                await logger(e=f"Unknown media type: {file.media_type}", error=True)
        if len(album_files) > 0:
            await msg.reply_album(album_files, caption)
    await media_dl.clean_up()
    s_remove(media_dl.folder, folders=True)
    return True


async def quality_buttons(event, args, client):
    """
    [Owner | Sudo | Admin] Turn quality buttons on or off by default for
    every auto-download in this group (the media_dl_gc group option).
    Group only, per group; download groups that help people grab media
    usually want this on. When on, downloads start with the #select
    buttons unless the sender opts that message out with #noselect.
    With no argument, shows the current state.
    Arguments:
        on/enable | off/disable
    """
    if not event.chat.is_group:
        return await event.react("🚫")
    user = event.from_user.id
    try:
        group_info = await client.get_group_info(event.chat.jid)
        if not user_is_privileged(user) and not user_is_admin(
            user, group_info.Participants
        ):
            return await event.react("🚫")
        word = (args or "").strip().casefold()
        settings = bot.group_dict.setdefault(event.chat.id, {})
        if not word:
            state = "on" if settings.get("media_dl_gc") else "off"
            return await event.reply(
                f"*Quality buttons by default are {state} in this group.*\n"
                f"Use `{conf.CMD_PREFIX}quality_buttons on|off` to change"
                " it; senders can opt a message out with #noselect."
            )
        if word not in ("on", "enable", "off", "disable"):
            return await event.reply(quality_buttons.__doc__)
        enable = word in ("on", "enable")
        if enable == bool(settings.get("media_dl_gc")):
            return await event.reply(
                f"*Quality buttons by default are already "
                f"{'on' if enable else 'off'} in this group.*"
            )
        settings["media_dl_gc"] = enable
        await save2db2(bot.group_dict, "groups")
        return await event.reply(
            f"*Quality buttons by default are now "
            f"{'enabled' if enable else 'disabled'} in this group.*"
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


bot.add_handler(quality_buttons, "quality_buttons")
bot.add_handler(quality_buttons, "media_dl_gc")
