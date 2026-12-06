from neonize.aioze.events import CallEndedEv, CallPlaybackFinishedEv
from neonize.utils.enum import ClientType

from . import asyncio  # noqa  # pylint: disable=unused-import
from . import (
    LOGS,
    ConnectedEv,
    DisconnectedEv,
    GroupInfoEv,
    JoinedGroupEv,
    LoggedOutEv,
    MessageEv,
    NewAClient,
    PairStatusEv,
    bot,
    conf,
    sys,
    time,
    traceback,
)
from .startup.after import on_startup
from .utils.db_utils import restore_wa_db
from .utils.events import CONCURRENT_AUTO, POLL, Event, event_handler, on_message
from .utils.os_utils import re_x
from .utils.sudo_button_utils import poll_as_button_handler
from .workers.handlers.afk import activate_afk, afk_helper
from .workers.handlers.ani import airing, anime
from .workers.handlers.call import (
    call_end,
    call_play,
    on_call_ended,
    on_playback_finished,
)
from .workers.handlers.chatbot import add_chatbot_handler
from .workers.handlers.community_log import community_log
from .workers.handlers.dev import bash, eval_message, get_logs
from .workers.handlers.fun import automeme, getmeme
from .workers.handlers.game import werewolf_handler, werewolf_restriction_handler
from .workers.handlers.genshin import farm, gift_codes
from .workers.handlers.guard import autolock, captcha
from .workers.handlers.hoyo import hoyo_search, wuwa
from .workers.handlers.lookup import fic, imdb, manga, novel
from .workers.handlers.manage import (
    auto_del_as_mute,
    ban,
    delete,
    disable,
    disable_amr,
    disable_auto_delete_all_tags,
    enable,
    enable_amr,
    enable_auto_delete_all_tags,
    grt_toggle,
    nsfw_block,
    pause_handler,
    reddit_handler,
    restart_handler,
    rss_handler,
    setname,
    sudoers,
    unban,
    update_handler,
    ytdl_disable,
    ytdl_enable,
)
from .workers.handlers.media_dl import youtube_reply
from .workers.handlers.members import add, gban, gunban, kick
from .workers.handlers.moderation import (
    antilink,
    del_pfilter,
    pfilter,
    pfilters,
    resetwarns,
    warn,
    warnlimit,
    warns,
)
from .workers.handlers.objection import insession, render_objection
from .workers.handlers.profile import gi_profile, hsr_profile, zzz_profile
from .workers.handlers.quote import quote
from .workers.handlers.role import roles
from .workers.handlers.stuff import (
    game_cmds,
    gc_info,
    getcmds,
    hello,
    lookup_cmds,
    manage_cmds,
    up,
)
from .workers.handlers.tldr import eli5, razor, tldr
from .workers.handlers.translate import auto_translate, autotranslate
from .workers.handlers.wa import gc_handler, handle_self_join, sticker_reply

## Client Event Handlers ##


@bot.client.event(ConnectedEv)
async def on_connected(_: NewAClient, __: ConnectedEv):
    bot.is_connected = True


@bot.client.event(PairStatusEv)
async def on_paired(_: NewAClient, message: PairStatusEv):
    LOGS.info(message)


@bot.client.event(LoggedOutEv)
async def on_logout(_: NewAClient, __: LoggedOutEv):
    LOGS.info("Bot has been logged out.")
    LOGS.info("Restarting…")
    time.sleep(10)
    re_x()


@bot.client.event(DisconnectedEv)
async def _(_: NewAClient, __: DisconnectedEv):
    if not bot.is_connected:
        LOGS.info("Restarting…")
        time.sleep(1)
        re_x()


@bot.client.event(MessageEv)
async def _(client: NewAClient, message: MessageEv):
    await on_message(client, message)


@bot.client.event(CallEndedEv)
async def _(client: NewAClient, message: CallEndedEv):
    await on_call_ended(message)


@bot.client.event(CallPlaybackFinishedEv)
async def _(client: NewAClient, message: CallPlaybackFinishedEv):
    await on_playback_finished(message)


@bot.client.event(GroupInfoEv)
async def _(client: NewAClient, message: GroupInfoEv):
    await gc_handler(message)


@bot.client.event(JoinedGroupEv)
async def _(client: NewAClient, message: JoinedGroupEv):
    LOGS.info("JoinedGroupEv:")
    await handle_self_join(message)
    # LOGS.info(message)
    bot.temp1 = message


## Bot Event Handlers ##
## FILTERED ##


@bot.register("start")
async def _(client: NewAClient, message: Event):
    await event_handler(message, hello)


@bot.register("pause")
async def _(client: NewAClient, message: Event):
    await event_handler(message, pause_handler)


@bot.register("logs")
async def _(client: NewAClient, message: Event):
    await event_handler(message, get_logs)


@bot.register("ping")
async def _(client: NewAClient, message: Event):
    await event_handler(message, up)


@bot.register("eval")
async def _(client: NewAClient, message: Event):
    await event_handler(message, eval_message, bot.client, require_args=True)


@bot.register("bash")
async def _(client: NewAClient, message: Event):
    await event_handler(message, bash, require_args=True)


@bot.register("call")
async def _(client: NewAClient, message: Event):
    await event_handler(message, call_play)


@bot.register("endcall")
async def _(client: NewAClient, message: Event):
    await event_handler(message, call_end)


@bot.register("autotranslate")
async def _(client: NewAClient, message: Event):
    await event_handler(message, autotranslate, client)


@bot.register("tldr")
async def _(client: NewAClient, message: Event):
    await event_handler(message, tldr, client)


@bot.register("eli5")
async def _(client: NewAClient, message: Event):
    await event_handler(message, eli5, client)


@bot.register("razor")
async def _(client: NewAClient, message: Event):
    await event_handler(message, razor, client)


@bot.register("meme")
async def _(client: NewAClient, message: Event):
    await event_handler(message, getmeme)


@bot.register("automeme")
async def _(client: NewAClient, message: Event):
    await event_handler(message, automeme, bot.client)


@bot.register("roles")
async def _(client: NewAClient, message: Event):
    await event_handler(message, roles, client)


@bot.register("werewolf")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("ww")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("lynch")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("id")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("shoot")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("vote")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("votes")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("retract")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("abstain")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("fstop")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("myrole")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("wwstats")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("wwrank")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("wwrankings")
async def _(client: NewAClient, message: Event):
    await event_handler(message, werewolf_handler, client)


@bot.register("cmds")
async def _(client: NewAClient, message: Event):
    await event_handler(message, getcmds)


@bot.register("games")
async def _(client: NewAClient, message: Event):
    await event_handler(message, game_cmds)


@bot.register("lookup")
async def _(client: NewAClient, message: Event):
    await event_handler(message, lookup_cmds)


@bot.register("manage")
async def _(client: NewAClient, message: Event):
    await event_handler(message, manage_cmds)


@bot.register("afk")
async def _(client: NewAClient, message: Event):
    await event_handler(message, activate_afk)


@bot.register("rss")
async def _(client: NewAClient, message: Event):
    await event_handler(message, rss_handler, require_args=True)


@bot.register("reddit")
async def _(client: NewAClient, message: Event):
    await event_handler(message, reddit_handler, require_args=True)


@bot.register("gicodes")
async def _(client: NewAClient, message: Event):
    await event_handler(message, gift_codes, client)


@bot.register("quote")
async def _(client: NewAClient, message: Event):
    await event_handler(message, quote, client)


@bot.register("farm")
async def _(client: NewAClient, message: Event):
    await event_handler(message, farm, client)


@bot.register("search")
async def _(client: NewAClient, message: Event):
    await event_handler(message, hoyo_search, client)


@bot.register("wuwa")
async def _(client: NewAClient, message: Event):
    await event_handler(message, wuwa, client)


@bot.register("gi")
async def _(client: NewAClient, message: Event):
    await event_handler(message, gi_profile, client)


@bot.register("hsr")
async def _(client: NewAClient, message: Event):
    await event_handler(message, hsr_profile, client)


@bot.register("zzz")
async def _(client: NewAClient, message: Event):
    await event_handler(message, zzz_profile, client)


@bot.register("anime")
async def _(client: NewAClient, message: Event):
    await event_handler(message, anime, require_args=True)


@bot.register("airing")
async def _(client: NewAClient, message: Event):
    await event_handler(message, airing, require_args=True)


@bot.register("manga")
async def _(client: NewAClient, message: Event):
    await event_handler(message, manga, client)


@bot.register("imdb")
async def _(client: NewAClient, message: Event):
    await event_handler(message, imdb, client)


@bot.register("novel")
async def _(client: NewAClient, message: Event):
    await event_handler(message, novel, client)


@bot.register("fic")
async def _(client: NewAClient, message: Event):
    await event_handler(message, fic, client)


@bot.register("ban")
async def _(client: NewAClient, message: Event):
    await event_handler(message, ban)


@bot.register("unban")
async def _(client: NewAClient, message: Event):
    await event_handler(message, unban)


@bot.register("gc_info")
async def _(client: NewAClient, message: Event):
    await event_handler(message, gc_info, bot.client)


@bot.register("greetings")
async def _(client: NewAClient, message: Event):
    await event_handler(message, grt_toggle, bot.client, require_args=True)


@bot.register("kick")
async def _(client: NewAClient, message: Event):
    await event_handler(message, kick, bot.client)


@bot.register("gban")
async def _(client: NewAClient, message: Event):
    await event_handler(message, gban, bot.client)


@bot.register("gunban")
async def _(client: NewAClient, message: Event):
    await event_handler(message, gunban, bot.client)


@bot.register("add")
async def _(client: NewAClient, message: Event):
    await event_handler(message, add, bot.client)


@bot.register("communitylog")
async def _(client: NewAClient, message: Event):
    await event_handler(message, community_log, bot.client)


@bot.register("antilink")
async def _(client: NewAClient, message: Event):
    await event_handler(message, antilink, bot.client)


@bot.register("autolock")
async def _(client: NewAClient, message: Event):
    await event_handler(message, autolock, bot.client)


@bot.register("pfilter")
async def _(client: NewAClient, message: Event):
    await event_handler(message, pfilter, bot.client)


@bot.register("pfilters")
async def _(client: NewAClient, message: Event):
    await event_handler(message, pfilters, bot.client)


@bot.register("del_pfilter")
async def _(client: NewAClient, message: Event):
    await event_handler(message, del_pfilter, bot.client)


@bot.register("warn")
async def _(client: NewAClient, message: Event):
    await event_handler(message, warn, bot.client)


@bot.register("warns")
async def _(client: NewAClient, message: Event):
    await event_handler(message, warns, bot.client)


@bot.register("resetwarns")
async def _(client: NewAClient, message: Event):
    await event_handler(message, resetwarns, bot.client)


@bot.register("warnlimit")
async def _(client: NewAClient, message: Event):
    await event_handler(message, warnlimit, bot.client)


@bot.register("captcha")
async def _(client: NewAClient, message: Event):
    await event_handler(message, captcha, bot.client)


@bot.register("mute")
async def _(client: NewAClient, message: Event):
    await event_handler(message, auto_del_as_mute, bot.client)


@bot.register("sudo")
async def _(client: NewAClient, message: Event):
    await event_handler(message, sudoers, bot.client)


@bot.register("setname")
async def _(client: NewAClient, message: Event):
    await event_handler(message, setname, bot.client)


@bot.register("disable")
async def _(client: NewAClient, message: Event):
    await event_handler(message, disable, bot.client)


@bot.register("enable")
async def _(client: NewAClient, message: Event):
    await event_handler(message, enable, bot.client)


@bot.register("disable_atd")
async def _(client: NewAClient, message: Event):
    await event_handler(message, disable_auto_delete_all_tags, bot.client)


@bot.register("enable_atd")
async def _(client: NewAClient, message: Event):
    await event_handler(message, enable_auto_delete_all_tags, bot.client)


@bot.register("amr_enable")
async def _(client: NewAClient, message: Event):
    await event_handler(message, enable_amr, bot.client)


@bot.register("amr_disable")
async def _(client: NewAClient, message: Event):
    await event_handler(message, disable_amr, bot.client)


@bot.register("ytdl_disable")
async def _(client: NewAClient, message: Event):
    await event_handler(message, ytdl_disable, bot.client)


@bot.register("ytdl_enable")
async def _(client: NewAClient, message: Event):
    await event_handler(message, ytdl_enable, bot.client)


@bot.register("nsfw_block")
async def _(client: NewAClient, message: Event):
    await event_handler(message, nsfw_block, bot.client, require_args=True)


@bot.register("del")
async def _(client: NewAClient, message: Event):
    await event_handler(message, delete, bot.client)


@bot.register("update")
async def _(client: NewAClient, message: Event):
    await event_handler(message, update_handler)


@bot.register("insession")
async def _(client: NewAClient, message: Event):
    await event_handler(message, insession)


@bot.register("renderobj")
async def _(client: NewAClient, message: Event):
    await event_handler(message, render_objection)


@bot.register("restart")
async def _(client: NewAClient, message: Event):
    await event_handler(message, restart_handler)


## ALL ##


add_chatbot_handler()


@bot.register(CONCURRENT_AUTO)
async def _(client: NewAClient, message: Event):
    await sticker_reply(message, None, client)


@bot.register(CONCURRENT_AUTO)
async def _(client: NewAClient, message: Event):
    await youtube_reply(message, None, client)


@bot.register(CONCURRENT_AUTO)
async def _(client: NewAClient, message: Event):
    await afk_helper(message, None, client)


@bot.register(CONCURRENT_AUTO)
async def _(client: NewAClient, message: Event):
    await auto_translate(message, None, client)


@bot.register(CONCURRENT_AUTO)
async def delete_werewolf_media(client: NewAClient, event: Event):
    """Delete media sent by playing members during an active werewolf game."""
    game = bot.current_games_dict.get("werewolf", {}).get(event.chat.id)
    if not game or game.waiting or game.ended:
        return

    # Only delete if sender is a player (alive or dead)
    sender = event.from_user.id
    if sender not in game.player_ids:
        return

    # Check if media (image, ptt, or video)
    if not (event.image or event.ptv or event.video):
        return

    # Delete the message
    try:
        await event.delete()
    except Exception:
        pass


@bot.register(CONCURRENT_AUTO)
async def _(client: NewAClient, message: Event):
    await werewolf_restriction_handler(client, message)


@bot.register(POLL)
async def _(client: NewAClient, message: Event):
    await poll_as_button_handler(message)


########### Start ############


async def start_bot():
    try:
        if len(sys.argv) != 3:
            await restore_wa_db()
        payload = b""
        if conf.PH_NUMBER:
            payload = bot.client.prepare_pair_phone_payload(
                conf.PH_NUMBER,
                show_push_notification=True,
                client_type=ClientType.ANDROID if conf.FORCE_ANDROID_CLIENT else None,
            )
        await bot.client.connect(payload)
        await on_startup()
        await bot.client.idle()
    except Exception:
        LOGS.critical(traceback.format_exc())
        LOGS.critical("Cannot recover from error, exiting…")
        sys.exit(1)


asyncio.run(start_bot())
