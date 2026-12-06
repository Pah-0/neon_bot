"""Optional HTTP status API (STATUS_API_PORT).

Meant to sit behind nginx or another reverse proxy; disabled unless
STATUS_API_PORT is set.
"""

import base64
import os
import platform
import time
import traceback

from aiohttp import web

from bot import LOGS, bot, conf, uptime


def _uptime_str(seconds):
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = []
    if days:
        parts.append(f"{days}d")
    if days or hours:
        parts.append(f"{hours}h")
    if days or hours or minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)


def status_payload():
    uptime_secs = int(time.time() - uptime)
    return {
        "ok": bot.is_connected,
        "connected": bot.is_connected,
        "version": bot.version,
        "branch": bot.repo_branch,
        "uptime": _uptime_str(uptime_secs),
        "uptime_seconds": uptime_secs,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(uptime)),
        "pid": os.getpid(),
        "python": platform.python_version(),
    }


async def status_handler(_request):
    return web.json_response(status_payload())


async def _own_picture_url(me):
    """One of the bot's own profile picture URLs, or None.

    Own accounts can be addressed by LID or phone-number JID, and the
    preview/non-preview variants fail differently, so try the combinations.
    """
    from neonize.proto.Neonize_pb2 import GetProfilePictureParams
    from neonize.utils import JIDToNonAD

    error = None
    # AD-JIDs have no avatar and are rejected with 400 by WhatsApp
    own_jids = [JIDToNonAD(j) for j in (getattr(me, "LID", None), me.JID) if j]
    for preview in (True, False):
        params = GetProfilePictureParams(Preview=preview)
        for own_jid in own_jids:
            try:
                info = await bot.client.get_profile_picture(own_jid, params)
                url = getattr(info, "URL", None)
                if url:
                    return url
            except Exception as exc:
                error = exc
    if error is not None:
        # Hidden, unset or privacy-restricted: the site falls back to initials
        LOGS.info(f"No profile picture for the status API: {error!r}")
    return None


async def profile_payload():
    """The bot's current pushname and profile picture (as a data URL)."""
    me = bot.client.me or await bot.client.get_me()
    picture = None
    url = await _own_picture_url(me)
    try:
        if url:
            async with bot.requests.get(url) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    content_type = resp.headers.get("Content-Type", "image/jpeg")
                    picture = (
                        f"data:{content_type};base64," + base64.b64encode(data).decode()
                    )
    except Exception as exc:
        LOGS.info(f"Could not download the profile picture: {exc!r}")
    return {"pushname": me.PushName, "picture": picture}


async def profile_handler(_request):
    if not bot.is_connected:
        return web.json_response({"error": "not connected"}, status=503)
    return web.json_response(await profile_payload())


async def health_handler(_request):
    """For load balancer / reverse proxy checks: 503 while disconnected."""
    ok = bot.is_connected
    return web.json_response(
        {"status": "ok" if ok else "disconnected"},
        status=200 if ok else 503,
    )


async def start_status_server():
    """Start the status API if STATUS_API_PORT is set."""
    if not conf.STATUS_API_PORT:
        return
    app = web.Application()
    app.router.add_get("/", status_handler)
    app.router.add_get("/status", status_handler)
    app.router.add_get("/health", health_handler)
    app.router.add_get("/profile", profile_handler)
    try:
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, conf.STATUS_API_HOST, conf.STATUS_API_PORT)
        await site.start()
        bot.status_runner = runner
        LOGS.info(
            "Status API listening on "
            f"http://{conf.STATUS_API_HOST}:{conf.STATUS_API_PORT}"
        )
    except Exception:
        # A status API must never stop the bot from running
        details = traceback.format_exc()
        LOGS.error(f"Could not start the status API:\n{details}")


async def stop_status_server():
    if bot.status_runner is None:
        return
    runner, bot.status_runner = bot.status_runner, None
    try:
        await runner.cleanup()
    except Exception:
        LOGS.error(traceback.format_exc())
