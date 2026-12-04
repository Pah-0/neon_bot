import asyncio
import html
import logging
import os
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections import deque
from random import uniform

import aiofiles
import aiohttp

from bot import reddit_dict_lock
from bot.config import bot, conf
from bot.workers.auto.schedule import addjob, reddit_scheduler

from .db_utils import save2db2
from .msg_utils import parse_and_send_reddit

_log_ = logging.getLogger(__name__)

_CONCURRENCY = getattr(conf, "REDDIT_CONCURRENCY", 5)
_semaphore = asyncio.Semaphore(_CONCURRENCY)

_HOST_MIN_INTERVAL = getattr(conf, "REDDIT_HOST_MIN_INTERVAL", 15.0)
_host_locks: dict[str, asyncio.Lock] = {}
_host_last_request: dict[str, float] = {}
_reddit_feed_queue: deque[str] = deque()
_reddit_seen_this_run: set[str] = set()

ARCTIC_SHIFT_API = "https://arctic-shift.photon-reddit.com/api/posts/search"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
}
# The tallest video track picked, like the bot's default yt-dlp quality
MAX_HEIGHT = 720


def _host_lock(host: str) -> asyncio.Lock:
    lock = _host_locks.get(host)
    if lock is None:
        lock = asyncio.Lock()
        _host_locks[host] = lock
    return lock


_error_state: dict[str, dict] = {}
BASE_BACKOFF = 5
MAX_BACKOFF = 300
MAX_HEIGHT = 720


def _tracks(mpd: str) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """Parse a DASH playlist and return (video_tracks, audio_tracks)."""
    videos, audio = [], []
    for aset in ET.fromstring(mpd).iter():
        if not aset.tag.endswith("AdaptationSet"):
            continue
        for rep in aset:
            if not rep.tag.endswith("Representation"):
                continue
            base = next((c.text for c in rep if c.tag.endswith("BaseURL")), None)
            if not base:
                continue
            kind = " ".join(
                filter(
                    None,
                    (
                        aset.get("contentType"),
                        aset.get("mimeType"),
                        rep.get("mimeType"),
                    ),
                )
            )
            if "audio" in kind:
                audio.append((int(rep.get("bandwidth") or 0), base.strip()))
            elif rep.get("height"):
                videos.append((int(rep.get("height")), base.strip()))
    return videos, audio


async def _download_file(
    session: aiohttp.ClientSession,
    url: str,
    dest: str,
) -> None:
    """Download a single file to dest."""
    async with session.get(url) as resp:
        resp.raise_for_status()
        async with aiofiles.open(dest, "wb") as f:
            async for chunk in resp.content.iter_chunked(65536):
                await f.write(chunk)


async def _download_v_reddit_video(
    session: aiohttp.ClientSession, base_url: str
) -> str | None:
    """Download a v.redd.it video using DASH/HLS, mux with ffmpeg, return local path."""
    base = f"{base_url}/"
    try:
        async with session.get(base + "DASHPlaylist.mpd") as resp:
            resp.raise_for_status()
            videos, audio = _tracks(await resp.text())
        if not videos:
            return None
        video = max((v for v in videos if v[0] <= MAX_HEIGHT), default=min(videos))
        video_file = base_url + ".video"
        await _download_file(session, urllib.parse.urljoin(base, video[1]), video_file)
        if not audio:
            return video_file
        audio_file = base_url + ".audio"
        await _download_file(
            session, urllib.parse.urljoin(base, max(audio)[1]), audio_file
        )

        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            video_file,
            "-i",
            audio_file,
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            base_url + ".mp4",
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        for f in (video_file, audio_file):
            if os.path.exists(f):
                os.remove(f)
        if proc.returncode != 0:
            return None
        return base_url + ".mp4"
    except Exception:
        for f in (video_file, audio_file):
            if os.path.exists(f):
                os.remove(f)
        return None


def _is_transient_error(exc: Exception | None) -> bool:
    if exc is None:
        return False
    return isinstance(
        exc,
        (
            OSError,
            TimeoutError,
            ConnectionError,
            asyncio.TimeoutError,
            aiohttp.ClientError,
        ),
    )


async def _backoff_sleep(title: str, delay: float | None = None):
    state = _error_state.setdefault(title, {"count": 0})
    state["count"] += 1
    if delay is None:
        delay = min(BASE_BACKOFF * (2 ** (state["count"] - 1)), MAX_BACKOFF)
        delay += uniform(0, delay * 0.1)
    _log_.info(f"Reddit feed '{title}' backing off {
        delay:.1f}s (attempt {
        state['count']})")
    await asyncio.sleep(delay)


def _reset_backoff(title: str):
    _error_state.pop(title, None)


async def _fetch_subreddit_posts(
    subreddit: str, limit: int = 5, sort: str | None = None
):
    host = "arctic-shift.photon-reddit.com"
    async with _host_lock(host):
        elapsed = time.monotonic() - _host_last_request.get(host, 0)
        interval = _HOST_MIN_INTERVAL
        wait = interval - elapsed
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            async with aiohttp.ClientSession(headers=HEADERS) as session:
                params = {"subreddit": subreddit, "limit": limit}
                if sort == "desc":
                    params["sort"] = "desc"
                async with session.get(ARCTIC_SHIFT_API, params=params) as resp:
                    if resp.status == 429:
                        _log_.info(f"Reddit feed '{subreddit}' rate limited (429)")
                        await _backoff_sleep(subreddit)
                        return None
                    if resp.status == 422:
                        _log_.info(f"Reddit feed '{subreddit}' throttled (422)")
                        await _backoff_sleep(subreddit)
                        return None
                    if resp.status >= 500:
                        _log_.info(f"Reddit feed '{subreddit}' returned {
                            resp.status}")
                        await _backoff_sleep(subreddit)
                        return None
                    if resp.status >= 400:
                        _log_.error(f"Reddit feed '{subreddit}' returned {
                            resp.status}")
                        return None
                    data = await resp.json()
        except Exception as e:
            _log_.error(f"Error fetching Reddit feed '{subreddit}': {e}")
            await _backoff_sleep(subreddit)
            return None
        finally:
            _host_last_request[host] = time.monotonic()

    _reset_backoff(subreddit)
    return data.get("data", []) if isinstance(data, dict) else []


async def reddit_monitor():
    if len(bot.reddit_dict) == 0:
        reddit_scheduler.pause()
        return

    items = list(bot.reddit_dict.items())
    active_items = [(title, data) for title, data in items if not data["paused"]]

    if not active_items:
        reddit_scheduler.pause()
        _log_.info("No active reddit feed\nReddit Monitor has been paused!")
        return
    if not conf.RSS_CHAT and not any(
        chat for _, data in active_items for chat in data.get("chat", []) if chat
    ):
        reddit_scheduler.pause()
        _log_.info("No Reddit destination configured; monitor paused.")
        return

    active_by_title = dict(active_items)
    active_titles = set(active_by_title)
    _reddit_feed_queue.extend(
        title for title in active_by_title if title not in _reddit_feed_queue
    )
    _reddit_feed_queue_copy = deque(
        title for title in _reddit_feed_queue if title in active_titles
    )
    _reddit_feed_queue.clear()
    _reddit_feed_queue.extend(_reddit_feed_queue_copy)

    title = _reddit_feed_queue.popleft()
    _reddit_feed_queue.append(title)
    data = active_by_title[title]
    try:
        await process_reddit_feed(title, data)
    except Exception as e:
        _log_.error(f"{e} - Feed Name: {title} - Feed Link: {data['subreddit']}")


async def process_reddit_feed(title: str, data: dict):
    async with _semaphore:
        sort = data.get("sort", "new")
        force_new = data.get("force_new", False)
        posts = await _fetch_subreddit_posts(
            data["subreddit"], sort="desc" if sort == "new" else None
        )
        if posts is None:
            return
        if not posts:
            _log_.info(f"No posts returned for subreddit: {title}")
            return

        _reset_backoff(title)

        try:
            first_post = posts[0]
            last_link = f"https://reddit.com{first_post['permalink']}"
            last_title = first_post["title"]
            if not force_new and (
                data["last_feed"] == last_link or data["last_title"] == last_title
            ):
                return

            if title not in _reddit_seen_this_run:
                data["allow_rss_spam"] = True
                _reddit_seen_this_run.add(title)

            feed_count = 0
            feed_list = []
            while True:
                try:
                    post = posts[feed_count]
                    item_title = post["title"]
                    author = post.get("author")
                    url = f"https://reddit.com{post['permalink']}"
                    content = post.get("selftext", "")
                    summary = content[:500] if content else ""

                    if not force_new and (
                        data["last_feed"] == url or data["last_title"] == item_title
                    ):
                        break
                except IndexError:
                    _log_.info(f"Processed {feed_count} posts for feed: {title}")
                    break

                parse = True
                for flist in data["inf"]:
                    if not flist:
                        continue
                    if all(x not in item_title.lower() for x in flist):
                        parse = False
                        feed_count += 1
                        break
                for flist in data["exf"]:
                    if not flist:
                        continue
                    if any(x in item_title.lower() for x in flist):
                        parse = False
                        feed_count += 1
                        break
                if not parse:
                    continue

                pics, video_url = get_pic_url(post)
                is_video_post = video_url is not None
                media_type = "video" if is_video_post else "image" if pics else "text"

                feed_ = {
                    "author": author,
                    "link": url,
                    "pic": pics,
                    "video_url": video_url,
                    "media_type": media_type,
                    "content": content,
                    "summary": summary,
                    "title": item_title,
                    "pin": data.get("pin_messages", False),
                }
                feed_list.append(feed_)
                feed_count += 1

            for feed_ in reversed(feed_list):
                await _send_with_retry(feed_, data, title)
                await asyncio.sleep(1)

            async with reddit_dict_lock:
                bot.reddit_dict[title].update(
                    {
                        "allow_rss_spam": False,
                        "last_feed": last_link,
                        "last_title": last_title,
                    }
                )
            await save2db2(bot.reddit_dict, "reddit")
            _log_.info(f"Feed Name: {title}")
            _log_.info(f"Last item: {last_link}")

        except Exception as e:
            if _is_transient_error(e):
                await _backoff_sleep(title)
            else:
                _log_.error(
                    f"{e} - Feed Name: {title} - Feed Link: {data['subreddit']}"
                )


async def _send_with_retry(feed_: dict, data: dict, title: str):
    while True:
        try:
            media_type = feed_.get("media_type", "text")
            if media_type == "video":
                await _send_video_post(feed_, data)
            else:
                await parse_and_send_reddit(feed_, data["chat"])
            return
        except Exception as e:
            _log_.error(
                f"{e} - Feed Name: {title} - failed sending item: {feed_.get('title')}"
            )
            return


async def _send_video_post(feed_: dict, data: dict):
    """Send a video post directly with body text as caption, no telegraph."""
    from bot import bot, jid
    from bot.utils.msg_utils import format_reddit_text

    video_url = feed_.get("video_url")
    title = format_reddit_text(feed_.get("title", ""))
    body = feed_.get("content", "") or feed_.get("summary", "")
    if body:
        body = format_reddit_text(body)[:1000]
    link = feed_.get("link", "")
    chats = data.get("chat") or []
    feed_.get("pin", False)

    caption = f"*{title}*"
    author = feed_.get("author", "")
    if author:
        caption += f"\n> submitted by /u/{author}"
    if body:
        caption += f"\n\n{body}"
    if link:
        caption += f"\n\n*Link:* {link}"

    if not video_url:
        return

    # Resolve the media to send: direct CMAF/mp4 URLs work as-is; otherwise
    # download and mux the v.redd.it DASH/HLS tracks locally first.
    media = video_url
    local_file = None
    if not ("CMAF" in video_url or video_url.endswith(".mp4")):
        try:
            async with aiohttp.ClientSession(headers=HEADERS) as session:
                base = video_url.rsplit("/", 1)[0]
                local_file = await _download_v_reddit_video(session, base)
            if local_file and os.path.exists(local_file):
                media = local_file
        except Exception as e:
            _log_.error(f"Failed to download v.reddit video: {e}")
            return

    expanded_chat = []
    for chat in chats:
        if chat:
            expanded_chat.append(chat)
        else:
            expanded_chat.extend(conf.RSS_CHAT.split())

    func_list = []
    for chat in expanded_chat:
        top_chat = chat.split(":")
        if len(top_chat) > 1:
            chat_jid, server = map(str, top_chat)
        else:
            chat_jid, server = str(top_chat[0]), "s.whatsapp.net"
        func_list.append(
            bot.client.send_video(
                jid.build_jid(chat_jid, server=server),
                media,
                caption,
            )
        )
    try:
        await asyncio.gather(*func_list)
    finally:
        if local_file and os.path.exists(local_file):
            os.remove(local_file)


def get_pic_url(post: dict, depth: int = 0) -> tuple[list | None, str | None]:
    """
    Return (image_urls, video_url_or_None).
    If the post is a video (v.redd.it / is_video), video_url is set.
    Otherwise video_url is None and pics contains image URLs.
    Handles single images, previews, galleries and crossposts.
    """
    if depth < 3:
        for parent in post.get("crosspost_parent_list") or []:
            pics, video_url = get_pic_url(parent, depth + 1)
            if pics or video_url:
                return pics, video_url

    pics = []
    video_url = None
    is_video = post.get("is_video", False)
    domain = post.get("domain", "")
    url = post.get("url", "")

    # Check for video via domain or is_video
    if is_video or "v.redd.it" in domain:
        # Extract video URL from media or direct URL
        media = post.get("secure_media") or post.get("media", {}) or {}
        reddit_video = media.get("reddit_video", {}) or {}
        fallback = reddit_video.get("fallback_url", "")
        dash = reddit_video.get("dash_url", "")
        hls = reddit_video.get("hls_url", "")
        # Prefer fallback as direct mp4; otherwise use available parts
        if fallback:
            video_url = fallback
        elif dash:
            video_url = dash
        elif hls:
            video_url = hls
        # If no playable video URL available, do not try to send raw v.redd.it link
        # WhatsApp cannot play DASH/HLS streams directly

    # If not a video, collect image URLs
    if not is_video and "v.redd.it" not in domain:
        # Gallery posts: images live in gallery_data.items + media_metadata
        metadata = post.get("media_metadata") or {}
        for entry in (post.get("gallery_data") or {}).get("items", []):
            meta = metadata.get(entry.get("media_id")) or {}
            if meta.get("status", "valid") != "valid":
                continue
            source = meta.get("s") or {}
            if meta.get("e") == "Image" and source.get("u"):
                # The full-size original, under i.redd.it
                path = urllib.parse.urlparse(html.unescape(source["u"])).path
                pics.append(f"https://i.redd.it/{os.path.basename(path)}")
            elif meta.get("e") == "AnimatedImage" and (
                src := source.get("mp4") or source.get("gif")
            ):
                pics.append(html.unescape(src))
        # Single image post
        if url and any(
            url.endswith(ext) for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp")
        ):
            pics.append(url)
        # Fallback to preview images
        if not pics:
            preview = post.get("preview", {})
            images = preview.get("images", [])
            for img in images:
                source = img.get("source", {})
                img_url = source.get("url")
                if img_url:
                    pics.append(img_url.replace("&amp;", "&"))
    return (pics if pics else None), video_url


def schedule_reddit():
    addjob(
        60,
        reddit_monitor,
        id="reddit",
        name="Reddit",
        target_scheduler=reddit_scheduler,
    )


schedule_reddit()
