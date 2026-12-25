import asyncio
import datetime
import itertools
import json
import time
from inspect import getdoc

from feedparser import parse as feedparse

from bot import bot, conf, jid, reddit_dict_lock, rss_dict_lock
from bot.others.exceptions import ArgumentParserError
from bot.utils.bot_utils import list_to_str, set_name, split_text
from bot.utils.db_utils import save2db2
from bot.utils.events import Event
from bot.utils.group_utils import mute_expiries, prune_expired_mutes, uncount_messages
from bot.utils.log_utils import logger
from bot.utils.msg_store import get_messages
from bot.utils.msg_utils import (
    as_expiry,
    chat_is_allowed,
    event_handler,
    format_duration,
    get_args,
    get_user_info,
    parse_duration,
    user_is_admin,
    user_is_allowed,
    user_is_banned_by_ownr,
    user_is_owner,
    user_is_privileged,
    user_is_sudoer,
)
from bot.utils.os_utils import PR_STATE_FILE, re_x, restart_already_handled, updater
from bot.utils.reddit_utils import schedule_reddit
from bot.utils.rss_utils import schedule_rss, scheduler
from bot.utils.runtime import shutdown_services
from bot.utils.user_utils import target_user
from bot.workers.auto.schedule import reddit_scheduler


async def restart_handler(event, args, client):
    """
    [Owner | Sudo] Restart the bot.
    Prefer update, which also pulls the latest changes before restarting.
    Arguments: None
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return await event.react("🚫")
    # The command can come back after the restart; act on it only once
    if restart_already_handled(event.chat.id, event.id):
        return
    try:
        rst = await event.reply("*Restarting Please Wait…*")
        message = f"{rst.chat.id}:{rst.id}:{rst.chat.server}"
        await shutdown_services()
        re_x("restart", message)
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def update_handler(event, args, client):
    """
    [Owner | Sudo] Pull the latest bot update and restart.
    While a PR is being tested, this goes back to the main code.
    Arguments:
        -pr <number> - Switch to a pull request's code to test it. If the bot
            crashes while on it, it goes back to the main code by itself.
        -pr - Show the pull request being tested
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return await event.react("🚫")
    # The command can come back after the restart; act on it only once
    if restart_already_handled(event.chat.id, event.id):
        return
    try:
        flag, _, pr = (args or "").strip().partition(" ")
        if flag and flag != "-pr":
            return await event.reply(getdoc(update_handler))
        if flag == "-pr" and not pr:
            if not PR_STATE_FILE.is_file():
                return await event.reply("*Not testing a pull request.*")
            state = json.loads(PR_STATE_FILE.read_text())
            return await event.reply(
                f"*Testing PR #{state['pr']}* ({state.get('sha', '?')})"
            )
        if flag == "-pr":
            if not pr.strip().lstrip("#").isdigit():
                return await event.reply("*Give the pull request's number.*")
            pr = int(pr.strip().lstrip("#"))
            reply = await event.reply(f"*Switching to PR #{pr}…*")
            PR_STATE_FILE.write_text(
                json.dumps(
                    {"pr": pr, "msg": f"{reply.chat.id}:{reply.id}:{reply.chat.server}"}
                )
            )
            await shutdown_services()
            return updater(reply, mode="prtest")
        # Plain update: leave any PR being tested
        PR_STATE_FILE.unlink(missing_ok=True)
        upt_mess = "*Updating…*"
        reply = await event.reply(f"{upt_mess}")
        await shutdown_services()
        updater(reply)
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def pause_handler(event, args, client):
    """
    [Owner] Pause or unpause the bot. While paused, the bot ignores non-owners.
    Arguments:
        on/enable - Pause the bot
        off/disable - Unpause the bot
        (none) - Show whether the bot is paused
    """
    try:
        if not user_is_owner(event.from_user.id):
            return await event.react("🚫")
        if not args:
            msg = f"Bot is currently {'paused' if bot.paused else 'unpaused'}."
            return await event.reply(msg)
        if args.casefold() in ("on", "enable"):
            if bot.paused:
                return await event.reply("Bot already paused.")
            bot.paused = True
            return await event.reply("Bot has been paused.")
        elif args.casefold() in ("off", "disable"):
            if not bot.paused:
                return await event.reply("Bot already unpaused.")
            bot.paused = False
            return await event.reply("Bot has been unpaused.")
        else:
            return await event.reply(f"{pause_handler.__doc__}")
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def rss_handler(event, args, client):
    """
    [Owner | Sudo] Manage RSS feed subscriptions.
    Arguments (only the first matching flag is used, in this order):
        -d TITLE - Delete a subscribed feed
        -e TITLE [options] - Edit a subscribed feed
        -g TITLE AMOUNT - Get the latest AMOUNT items of a feed
        -l - List subscribed feeds
        -s LINK -t TITLE [options] - Subscribe to a feed

    Send a flag alone or with -h for its help.
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return await event.react("🚫")
    arg, args = get_args(
        ["-d", "store_true"],
        ["-e", "store_true"],
        ["-g", "store_true"],
        ["-l", "store_true"],
        ["-s", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not (arg.d or arg.e or arg.g or arg.l or arg.s):
        return await event.reply(f"{rss_handler.__doc__}")
    if arg.d:
        await event_handler(
            event, del_rss, client, True, default_args=args, use_default_args=True
        )
    elif arg.e:
        await event_handler(event, rss_editor, client, True, default_args=args)
    elif arg.g:
        await event_handler(event, rss_get, client, True, default_args=args)
    elif arg.l:
        await event_handler(event, rss_list, client, default_args=args)
    elif arg.s:
        await event_handler(event, rss_sub, client, True, default_args=args)


async def rss_list(event, args, client):
    """
    [Owner | Sudo] List subscribed RSS feeds with their settings.
    Arguments: None
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return
    if not bot.rss_dict:
        return await event.reply(
            "*No subscriptions!*",
        )
    list_feed = ""
    pre_event = event

    def parse_filter(ftr: str):
        if not ftr:
            return None
        return ", ".join(["(" + ", ".join(map(str, sublist)) + ")" for sublist in ftr])

    async with rss_dict_lock:
        for i, (title, data) in zip(itertools.count(1), list(bot.rss_dict.items())):
            list_feed += f"\n\n{i}. *Title:* {title}\n*Feed Url:* {
                data['link']}\n"
            list_feed += f"*Chat:* {list_to_str(data['chat']) or 'Default'}\n"
            list_feed += f"*Include filter:* {parse_filter(data['inf'])}\n"
            list_feed += f"*Exclude filter:* {parse_filter(data['exf'])}\n"
            list_feed += f"*Pin Messages:* {data.get('pin_messages', False)}\n"
            list_feed += f"*Paused:* {data['paused']}"

    lmsg = split_text(list_feed.strip("\n"), "\n\n", True)
    for i, msg in zip(itertools.count(1), lmsg):
        msg = f"*Your subscriptions* #{i}" + msg
        pre_event = await pre_event.reply(msg, quote=True)
        await asyncio.sleep(5)


async def rss_get(event, args, client):
    """
    [Owner | Sudo] Get the links of the latest items in a subscribed RSS feed.
    Usage: rss -g TITLE AMOUNT
    Arguments:
        TITLE - Title used when subscribing
        AMOUNT - Number of items to get (or pass it with -a AMOUNT, needed if TITLE has spaces)
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return
    arg, args = get_args(
        "-a",
        ["-g", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not arg.a:
        if len(args.split()) != 2:
            return await event.reply(f"{rss_get.__doc__}")
        args, arg.a = args.split()
    if not arg.a.isdigit():
        return await event.reply("Second argument must be a digit.")

    title = args
    count = int(arg.a)
    data = bot.rss_dict.get(title)
    if not (data and count > 0):
        return await event.reply(f"{rss_get.__doc__}")
    try:
        imsg = await event.reply(
            f"Getting the last *{count}* item(s) from {title}...",
            quote=True,
        )
        pre_event = imsg
        rss_d = feedparse(data["link"])
        item_info = ""
        for item_num in range(count):
            try:
                link = rss_d.entries[item_num]["links"][1]["href"]
            except IndexError:
                link = rss_d.entries[item_num]["link"]
            item_info += f"*Name:* {
                rss_d.entries[item_num]['title'].replace(
                    '>', '').replace(
                    '<', '')}\n"
            item_info += f"*Link:* {link}\n\n"
        for msg in split_text(item_info, "\n\n"):
            pre_event = await pre_event.reply(msg, quote=True)
            await asyncio.sleep(2)
        await imsg.edit(
            f"Here are the last *{count}* item(s) from {title}:",
        )
    except IndexError:
        await imsg.edit("Parse depth exceeded. Try again with a lower value.")
    except Exception as e:
        await logger(Exception)
        await event.reply(f"error! - {str(e)}")


async def rss_editor(event, args, client):
    """
    [Owner | Sudo] Edit a subscribed RSS feed.
    Usage: rss -e TITLE [options]
    Options (at least one required):
        -l LINK - Change the feed link
        --chat CHATS - Chat ids to send feeds to, space separated. Use . for this chat and default for RSS_CHAT
        --inf FILTER - Only send items matching these keywords*
        --exf FILTER - Skip items matching these keywords*
        --pin - Pin each feed message when sent
        --nopin - Stop pinning feed messages
        -p - Pause the feed
        -r - Resume the feed

    *Filter format: "x or y|z" (or = either value, | = and). Pass disable or off to clear a filter.
    Wrap values containing spaces in double quotes.
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return
    arg, args = get_args(
        "-l",
        "--exf",
        "--inf",
        "--chat",
        ["-e", "store_true"],
        ["-p", "store_true"],
        ["-r", "store_true"],
        ["--pin", "store_true"],
        ["--nopin", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not args:
        return await event.reply("Please pass the title of the rss item to edit")
    if not (data := bot.rss_dict.get(args)):
        return await event.reply(f"Could not find rss with title - {args}.")
    if not (
        arg.l
        or arg.exf
        or arg.inf
        or arg.p
        or arg.r
        or arg.chat
        or arg.pin
        or arg.nopin
    ):
        return await event.reply("Please supply at least one additional argument.")

    if arg.l:
        data["link"] = arg.l
    if arg.chat:
        _default = False
        data["chat"] = []
        for chat in arg.chat.split():
            if chat == ".":
                chat = f"{event.chat.id}:{event.chat.server}"
            if chat.casefold() != "default":
                data["chat"].append(chat)
            else:
                if _default:
                    continue
                data["chat"].append(None)
                _default = True
    if arg.exf:
        exf_lists = []
        if arg.exf.casefold() not in ("disable", "off"):
            filters_list = arg.exf.split("|")
            for x in filters_list:
                y = x.split(" or ")
                exf_lists.append(y)
        data["exf"] = exf_lists
    if arg.inf:
        inf_lists = []
        if arg.inf.casefold() not in ("disable", "off"):
            filters_list = arg.inf.split("|")
            for x in filters_list:
                y = x.split(" or ")
                inf_lists.append(y)
        data["inf"] = inf_lists
    if arg.p:
        data["paused"] = True
    elif arg.r:
        data["allow_rss_spam"] = True
        data["paused"] = False
        if scheduler.state == 2:
            scheduler.resume()
        elif not scheduler.running:
            schedule_rss()
            scheduler.start()
    if arg.pin or arg.nopin:
        data["pin_messages"] = arg.pin if not arg.nopin else False
    await save2db2(bot.rss_dict, "rss")
    await event.reply(
        f"Edited rss configurations for rss feed with title - {args} successfully!"
    )


async def del_rss(event, args, client):
    """
    [Owner | Sudo] Unsubscribe from an RSS feed.
    Usage: rss -d TITLE
    Arguments:
        TITLE - Title of the subscribed feed to remove
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return
    if not bot.rss_dict.get(args):
        return await event.reply(f"'{args}' not found in list of subscribed rss feeds!")
    bot.rss_dict.pop(args)
    msg = f"Succesfully removed '{args}' from subscribed feeds!"
    await save2db2(bot.rss_dict, "rss")
    await event.reply(msg)
    await logger(e=msg)


async def reddit_handler(event, args, client):
    """
    [Owner | Sudo] Manage Reddit subreddit subscriptions.
    Arguments (only the first matching flag is used, in this order):
        -d TITLE - Unsubscribe from a subscribed subreddit
        -l - List subscribed subreddits
        -s SUBREDDIT -t TITLE [options] - Subscribe to a subreddit
        -e TITLE [options] - Edit a subscribed subreddit
    Options (for -s and -e):
        --top - Show top posts (sort=hot)
        --hot - Show hot posts (sort=hot)
        --new - Always show new posts (skip last_feed check)
        --pin - Pin each feed message
        --nopin - Stop pinning feed messages
        -p - Pause the feed
        --chat CHATS - Chat ids to send feeds to
        --inf FILTER - Only send items matching these keywords
        --exf FILTER - Skip items matching these keywords
        -t TITLE - Change the title
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return await event.react("🚫")
    arg, args = get_args(
        ["-d", "store_true"],
        ["-l", "store_true"],
        ["-s", "store_true"],
        ["-e", "store_true"],
        ["-p", "store_true"],
        ["--pin", "store_true"],
        ["--nopin", "store_true"],
        ["--top", "store_true"],
        ["--hot", "store_true"],
        ["--new", "store_true"],
        "--chat",
        "--inf",
        "--exf",
        "-t",
        to_parse=args,
        get_unknown=True,
    )
    if not (arg.d or arg.l or arg.s or arg.e):
        return await event.reply(f"{reddit_handler.__doc__}")
    if arg.d:
        await event_handler(
            event, reddit_rem, client, True, default_args=args, use_default_args=True
        )
    elif arg.l:
        await event_handler(event, reddit_list, client, default_args=args)
    elif arg.s:
        await event_handler(event, reddit_sub, client, True, default_args=args)
    elif arg.e:
        await event_handler(event, reddit_editor, client, True, default_args=args)


async def reddit_sub(event, args, client):
    """
    [Owner | Sudo] Subscribe to a Reddit subreddit.
    Usage: reddit -s SUBREDDIT -t TITLE [options]
    Arguments:
        SUBREDDIT - Subreddit name (e.g. genshin_memepact) [required]
        -t TITLE - Unique title for the feed [required]
        --chat CHATS - Chat ids to send feeds to, space separated. Use . for this chat and default for RSS_CHAT (default: RSS_CHAT)
        --inf FILTER - Only send items matching these keywords*
        --exf FILTER - Skip items matching these keywords*
        --pin - Pin each feed message when sent
        -p - Add the feed paused

    *Filter format: "x or y|z" (or = either value, | = and)
    Wrap values containing spaces in double quotes.
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return
    arg, args = get_args(
        "-t",
        "--exf",
        "--inf",
        "--chat",
        ["-p", "store_true"],
        ["--pin", "store_true"],
        ["-s", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not (arg.t and args):
        return await event.reply(f"{reddit_sub.__doc__}")
    subreddit = args
    title = arg.t

    if bot.reddit_dict.get(title):
        return await event.reply(
            f"This title *{title}* has already been subscribed!. *Please choose another title!*",
        )
    inf_lists = []
    exf_lists = []
    chat = []
    if arg.chat:
        _default = False
        for chat_ in arg.chat.split():
            chat_ = f"{
                event.chat.id}:{
                event.chat.server}" if chat_ == "." else chat_
            if chat_.casefold() != "default":
                chat.append(chat_)
            else:
                if _default:
                    continue
                chat.append(None)
                _default = True
    if not inf_lists:
        inf_lists = [[]]
    if not exf_lists:
        exf_lists = [[]]
    sort = "new"
    if arg.top:
        sort = "top"
    elif arg.hot:
        sort = "hot"
    bot.reddit_dict[title] = {
        "subreddit": subreddit,
        "last_feed": None,
        "last_title": None,
        "chat": chat if chat else [conf.RSS_CHAT],
        "inf": inf_lists,
        "exf": exf_lists,
        "paused": arg.p,
        "pin_messages": arg.pin,
        "allow_rss_spam": False,
        "sort": sort,
        "force_new": bool(arg.new),
    }
    await save2db2(bot.reddit_dict, "reddit")
    if not arg.p:
        if reddit_scheduler.state == 2:
            reddit_scheduler.resume()
        elif not reddit_scheduler.running:
            schedule_reddit()
            reddit_scheduler.start()
    msg = "*Subscribed!*"
    msg += f"\n*Title:* {title}"
    msg += f"\n*Subreddit:* {subreddit}"
    msg += f"\n*Chat:-* {arg.chat or 'Default'}"
    msg += f"\n*Filters:-*\ninf: {arg.inf}\nexf: {arg.exf}"
    msg += f"\n*Pin Messages:-* {arg.pin}"
    msg += f"\n*Paused:-* {arg.p}"
    await event.reply(msg, quote=True)
    await logger(e=msg)


async def reddit_rem(event, args, client):
    """
    [Owner | Sudo] Unsubscribe from a Reddit subreddit subscription.
    Usage: reddit -d TITLE
    Arguments:
        TITLE - Title of the subscribed subreddit to remove
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return
    if not bot.reddit_dict.get(args):
        return await event.reply(f"'{args}' not found in list of subscribed reddits!")
    bot.reddit_dict.pop(args)
    msg = f"Succesfully removed '{args}' from subscribed reddits!"
    await save2db2(bot.reddit_dict, "reddit")
    await event.reply(msg)
    await logger(e=msg)


async def reddit_list(event, args, client):
    """
    [Owner | Sudo] List subscribed Reddit subreddits with their settings.
    Arguments: None
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return
    if not bot.reddit_dict:
        return await event.reply(
            "*No subscriptions!*",
        )
    list_feed = ""

    def parse_filter(ftr: str):
        if not ftr:
            return None
        return ", ".join(["(" + ", ".join(map(str, sublist)) + ")" for sublist in ftr])

    async with reddit_dict_lock:
        pre_event = event
        for i, (title, data) in zip(itertools.count(1), list(bot.reddit_dict.items())):
            list_feed += (
                f"\n\n{i}. *Title:* {title}\n*Subreddit:* {data['subreddit']}\n"
            )
            list_feed += f"*Chat:* {list_to_str(data['chat']) or 'Default'}\n"
            list_feed += f"*Include filter:* {parse_filter(data['inf'])}\n"
            list_feed += f"*Exclude filter:* {parse_filter(data['exf'])}\n"
            list_feed += f"*Sort:* {data.get('sort', 'new')}\n"
            if data.get("force_new"):
                list_feed += "*Always New:* Yes\n"
            list_feed += f"*Pin Messages:* {data.get('pin_messages', False)}\n"
            list_feed += f"*Paused:* {data['paused']}"

    lmsg = split_text(list_feed.strip("\n"), "\n\n", True)
    for i, msg in zip(itertools.count(1), lmsg):
        msg = f"*Your subscriptions* #{i}" + msg
        pre_event = await pre_event.reply(msg, quote=True)
        await asyncio.sleep(5)


async def reddit_editor(event, args, client):
    """
    [Owner | Sudo] Edit a subscribed Reddit subreddit subscription.
    Usage: reddit -e TITLE [options]
    Options (at least one required):
        --chat CHATS - Chat ids to send feeds to, space separated. Use . for this chat and default for RSS_CHAT
        --inf FILTER - Only send items matching these keywords*
        --exf FILTER - Skip items matching these keywords*
        --pin - Pin each feed message when sent
        --nopin - Stop pinning feed messages
        -p - Pause the feed
        -r - Resume the feed
        -t TITLE - Change the title
        --top - Set sort to top
        --hot - Set sort to hot
        --new - Set sort to new and force new posts to show

    *Filter format: "x or y|z" (or = either value, | = and). Pass disable or off to clear a filter.
    Wrap values containing spaces in double quotes.
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return
    arg, args = get_args(
        "-t",
        "--exf",
        "--inf",
        "--chat",
        ["-e", "store_true"],
        ["-p", "store_true"],
        ["-r", "store_true"],
        ["--pin", "store_true"],
        ["--nopin", "store_true"],
        ["--top", "store_true"],
        ["--hot", "store_true"],
        ["--new", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not args:
        return await event.reply("Please pass the title of the reddit item to edit")
    if not (data := bot.reddit_dict.get(args)):
        return await event.reply(f"Could not find reddit with title - {args}.")
    if not (
        arg.t
        or arg.exf
        or arg.inf
        or arg.p
        or arg.r
        or arg.chat
        or arg.pin
        or arg.nopin
        or arg.top
        or arg.hot
        or arg.new
    ):
        return await event.reply("Please supply at least one additional argument.")

    if arg.t:
        del bot.reddit_dict[args]
        bot.reddit_dict[arg.t] = data
    if arg.chat:
        _default = False
        data["chat"] = []
        for chat in arg.chat.split():
            if chat == ".":
                chat = f"{event.chat.id}:{event.chat.server}"
            if chat.casefold() != "default":
                data["chat"].append(chat)
            else:
                if _default:
                    continue
                data["chat"].append(None)
                _default = True
    if arg.exf:
        exf_lists = []
        if arg.exf.casefold() not in ("disable", "off"):
            filters_list = arg.exf.split("|")
            for x in filters_list:
                y = x.split(" or ")
                exf_lists.append(y)
        data["exf"] = exf_lists
    if arg.inf:
        inf_lists = []
        if arg.inf.casefold() not in ("disable", "off"):
            filters_list = arg.inf.split("|")
            for x in filters_list:
                y = x.split(" or ")
                inf_lists.append(y)
        data["inf"] = inf_lists
    if arg.p:
        data["paused"] = True
    elif arg.r:
        data["allow_rss_spam"] = True
        data["paused"] = False
        if reddit_scheduler.state == 2:
            reddit_scheduler.resume()
        elif not reddit_scheduler.running:
            schedule_reddit()
            reddit_scheduler.start()
    if arg.pin or arg.nopin:
        data["pin_messages"] = arg.pin if not arg.nopin else False
    if arg.top:
        data["sort"] = "top"
    elif arg.hot:
        data["sort"] = "hot"
    elif arg.new:
        data["sort"] = "new"
        data["force_new"] = True
    await save2db2(bot.reddit_dict, "reddit")
    await event.reply(
        f"Edited reddit configurations for reddit subscription with title - {args} successfully!"
    )


async def rss_sub(event, args, client):
    """
    [Owner | Sudo] Subscribe to an RSS feed.
    Usage: rss -s LINK -t TITLE [options]
    Arguments:
        LINK - RSS feed link [required]
        -t TITLE - Unique title for the feed [required]
        --chat CHATS - Chat ids to send feeds to, space separated. Use . for this chat and default for RSS_CHAT (default: RSS_CHAT)
        --inf FILTER - Only send items matching these keywords*
        --exf FILTER - Skip items matching these keywords*
        --pin - Pin each feed message when sent
        -p - Add the feed paused

    *Filter format: "x or y|z" (or = either value, | = and)
    Wrap values containing spaces in double quotes.
    """
    user = event.from_user.id
    if not user_is_owner(user):
        if not user_is_sudoer(user):
            return
    arg, args = get_args(
        "-t",
        "--exf",
        "--inf",
        "--chat",
        ["-p", "store_true"],
        ["-s", "store_true"],
        ["--pin", "store_true"],
        to_parse=args,
        get_unknown=True,
    )
    if not (arg.t and args):
        return await event.reply(f"{rss_sub.__doc__}")
    feed_link = args
    title = arg.t

    if bot.rss_dict.get(title):
        return await event.reply(
            f"This title *{title}* has already been subscribed!. *Please choose another title!*",
        )
    inf_lists = []
    exf_lists = []
    msg = ""
    # if arg.chat:
    # arg.chat = int(arg.chat)
    if arg.inf:
        filters_list = arg.inf.split("|")
        for x in filters_list:
            y = x.split(" or ")
            inf_lists.append(y)
    if arg.exf:
        filters_list = arg.exf.split("|")
        for x in filters_list:
            y = x.split(" or ")
            exf_lists.append(y)
    try:
        rss_d = feedparse(feed_link)
        last_title = rss_d.entries[0]["title"]
        msg += "*Subscribed!*"
        msg += f"\n*Title:* {title}\n*Feed Url:* {feed_link}"
        msg += f"\n*latest record for* {rss_d.feed.title}:"
        msg += f"\nName: {last_title.replace('>', '').replace('<', '')}"
        try:
            last_link = rss_d.entries[0]["links"][1]["href"]
        except IndexError:
            last_link = rss_d.entries[0]["link"]
        msg += f"\nLink:- {last_link}"
        msg += f"\n*Chat:-* {arg.chat or 'Default'}"
        msg += f"\n*Filters:-*\ninf: {arg.inf}\nexf: {arg.exf}"
        msg += f"\n*Pin Messages:-* {arg.pin}"
        msg += f"\n*Paused:-* {arg.p}"
        chat = []
        if arg.chat:
            _default = False
            for chat_ in arg.chat.split():
                chat_ = (
                    f"{event.chat.id}:{event.chat.server}" if chat_ == "." else chat_
                )
                if chat_.casefold() != "default":
                    chat.append(chat_)
                else:
                    if _default:
                        continue
                    chat.append(None)
                    _default = True
        async with rss_dict_lock:
            bot.rss_dict[title] = {
                "link": feed_link,
                "last_feed": last_link,
                "last_title": last_title,
                "chat": chat,
                "inf": inf_lists,
                "exf": exf_lists,
                "paused": arg.p,
                "pin_messages": arg.pin,
            }
        await logger(
            e="Rss Feed Added:"
            f"\nby:- {event.from_user.id}"
            f"\ntitle:- {title}"
            f"\nlink:- {feed_link}"
            f"\nchat:- {arg.chat}"
            f"\ninclude filter:- {arg.inf}"
            f"\nexclude filter:- {arg.exf}"
            f"\npaused:- {arg.p}"
            f"\npin_messages:- {arg.pin}"
        )
    except (IndexError, AttributeError) as e:
        emsg = f"The link: {feed_link} doesn't seem to be a RSS feed or it's region-blocked!"
        return await event.reply(emsg + "\nError: " + str(e))
    except Exception as e:
        await logger(Exception)
        return await event.reply("Error: " + str(e))
    await save2db2(bot.rss_dict, "rss")
    if msg:
        await event.reply(msg, quote=True)
    if arg.p:
        return
    if scheduler.state == 2:
        scheduler.resume()
    elif not scheduler.running:
        schedule_rss()
        scheduler.start()


async def ban(event: Event, args, client):
    """
    [Owner | Sudo] Ban a user from using the bot.
    Sudoers cannot ban the owner or other sudoers.
    Arguments:
        user_id/@mention - User to ban, or reply to the user's message
        -d duration - Ban for that long instead of forever, like 30m, 2h,
            7d or 1d12h

    user_id: phone number with country code (with leading +, no spaces) or lid if known
    """
    user = event.from_user.id
    if not user_is_privileged(user):
        return await event.react("🚫")
    try:
        try:
            flags, args = get_args("-d", to_parse=args or "", get_unknown=True)
        except ArgumentParserError:
            return await event.reply(getdoc(ban))
        seconds = until = None
        if flags.d is not None:
            if not (seconds := parse_duration(flags.d)):
                return await event.reply(
                    f"*{flags.d} isn't a duration*: use e.g. 30m, 2h, 7d or "
                    "1d12h with -d, or leave it off to ban forever.*"
                )
            until = time.time() + seconds
        if args and not (args := args.lstrip("@")).lstrip("+").isdigit():
            return await event.reply("*Please supply a valid id to ban*")
        elif not (args or event.reply_to_message):
            return await event.reply(
                "*Reply to a message or supply an id to ban the user from using the bot.*"
            )
        _id = ban_id = args or event.reply_to_message.from_user.id
        if (args and args.startswith("+")) or not event.lid_address:
            _id = _id.lstrip("+")
            lid = await bot.client.get_lid_from_pn(jid.build_jid(_id, "s.whatsapp.net"))
            ban_id = lid.User
        if user_is_owner(ban_id):
            return await event.reply("*Why?*")
        if user_is_sudoer(ban_id):
            return await event.reply(
                f"@{ban_id} *is a Sudoer.*", mentions_are_lids=True
            )
        if not user_is_allowed(ban_id):
            return await event.reply(
                f"@{ban_id} *has already been banned from using the bot.*",
                mentions_are_lids=True,
            )
        entry = bot.user_dict.setdefault(ban_id, {})
        if user_is_owner(user):
            entry.update(fbanned=True, bannedby=user)
        else:
            entry.update(banned=True, bannedby=user)
        if until:
            entry["ban_until"] = until
        else:
            # Forever: a leftover expiry from an old timed ban must not apply
            entry.pop("ban_until", None)
        await save2db2(bot.user_dict, "users")
        if until:
            when = datetime.datetime.fromtimestamp(until).strftime("%Y-%m-%d %H:%M")
            return await event.reply(
                f"@{ban_id} *has been banned from using the bot for "
                f"{format_duration(seconds)} (until {when}).*",
                mentions_are_lids=True,
            )
        return await event.reply(
            f"@{ban_id} *has been banned from using the bot.*",
            mentions_are_lids=True,
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def unban(event: Event, args, client):
    """
    [Owner | Sudo] Lift a user's ban from using the bot.
    Only the owner can unban users banned by the owner.
    Arguments:
        user_id/@mention - User to unban, or reply to the user's message

    user_id: phone number with country code (with leading +, no spaces) or lid if known
    """
    user = event.from_user.id
    if not user_is_privileged(user):
        return await event.react("🚫")
    try:
        if args and not (args := args.lstrip("@")).lstrip("+").isdigit():
            return await event.reply("*Please supply a valid id to unban*")
        elif not (args or event.reply_to_message):
            return await event.reply(
                "*Reply to a message or supply an id to unban the user from using the bot.*"
            )
        _id = ban_id = args or event.reply_to_message.from_user.id
        if (args and args.startswith("+")) or not event.lid_address:
            _id = _id.lstrip("+")
            lid = await bot.client.get_lid_from_pn(jid.build_jid(_id, "s.whatsapp.net"))
            ban_id = lid.User
        if user_is_owner(ban_id):
            return await event.reply("*Why?*")
        if user_is_sudoer(ban_id):
            return await event.reply(
                f"@{ban_id} *is a Sudoer.*",
                mentions_are_lids=True,
            )
        if user_is_allowed(ban_id):
            return await event.reply(
                f"@{ban_id} *was never banned from using the bot.*",
                mentions_are_lids=True,
            )
        if user_is_banned_by_ownr(ban_id) and not user_is_owner(user):
            return await event.reply(
                "*You're currently not allowed to unban users banned by owner.*",
                mentions_are_lids=True,
            )
        entry = bot.user_dict.setdefault(ban_id, {})
        if user_is_banned_by_ownr(ban_id):
            entry.update(fbanned=False, bannedby="")
        else:
            entry.update(banned=False, bannedby="")
        entry.pop("ban_until", None)
        await save2db2(bot.user_dict, "users")
        return await event.reply(
            f"@{ban_id} *ban has been lifted.*",
            mentions_are_lids=True,
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def disable(event, args, client):
    """
    [Owner | Sudo | Admin] Disable bot replies in this group. Group only.
    Arguments: None
    """
    if not event.chat.is_group:
        return await event.react("🚫")
    try:
        no = "https://media1.tenor.com/m/DUHB3rClTaUAAAAd/no-pernalonga.gif"
        user = event.from_user.id
        group_info = await client.get_group_info(event.chat.jid)
        if not user_is_privileged(user):
            if not user_is_admin(user, group_info.Participants):
                return await event.reply_sticker(
                    no,
                    name="Seriously though, No.",
                    packname="N.",
                )
        chat_id = event.chat.id
        chat_name = group_info.GroupName.Name
        if not chat_is_allowed(event):
            return await event.reply(
                "Bot has already been disabled in this Group chat."
            )
        bot.group_dict.setdefault(chat_id, {}).update(disabled=True)
        await save2db2(bot.group_dict, "groups")
        await event.reply(f"Successfully disabled bot replies in group: *{chat_name}*")
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def enable(event, args, client):
    """
    [Owner | Sudo | Admin] Re-enable bot replies in this group. Group only.
    Arguments: None
    """
    if not event.chat.is_group:
        return await event.react("🚫")
    try:
        no = "https://media1.tenor.com/m/DUHB3rClTaUAAAAd/no-pernalonga.gif"
        user = event.from_user.id
        group_info = await client.get_group_info(event.chat.jid)
        if not user_is_privileged(user):
            if not user_is_admin(user, group_info.Participants):
                return await event.reply_sticker(
                    no,
                    name="Seriously though, No.",
                    packname="N.",
                )
        chat_id = event.chat.id
        chat_name = group_info.GroupName.Name
        if chat_is_allowed(event):
            return await event.reply("Bot is already enabled in this Group chat.")
        bot.group_dict.setdefault(chat_id, {}).update(disabled=False)
        await save2db2(bot.group_dict, "groups")
        await event.reply(f"Successfully enabled bot replies in group: *{chat_name}*")
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def list_sudoers(event, args, client):
    """
    List the names of all sudoers.
    """
    msg = ""
    for user in bot.user_dict.get("sudoers", set()):
        info = await get_user_info(user, "lid")
        name = info.FullName or info.PushName
        msg += f"\n- {name}"
    if not msg:
        resp = "*No sudoers found.*"
    else:
        resp = f"*List of sudoers:*{msg}"

    for text in split_text(resp):
        event = await event.reply(text)


async def sudoers(event, args, client):
    """
    [Owner] View or modify the sudoers list. With no arguments, lists sudoers.
    Arguments:
        -a user_id/@mention - Add a user to sudoers
        -rm user_id/@mention - Remove a user from sudoers
        -c - Clear all sudoers
    With -a or -rm you can reply to the user's message instead of passing an id.

    user_id: phone number with country code (with leading +, no spaces) or lid if known
    """
    user = event.from_user.id
    if not user_is_owner(user):
        return await event.react("🚫")
    try:
        if not args:
            return await list_sudoers(event, args, client)
        arg, args = get_args(
            ["-a", "store_true"],
            ["-rm", "store_true"],
            ["-c", "store_true"],
            to_parse=args,
            get_unknown=True,
        )
        if arg.a:
            msg1 = "*Please supply a valid id to add to sudoers*"
            msg2 = "*Reply to a message or supply an id to add the user to sudoers.*"
        elif arg.rm:
            msg1 = "*Please supply a valid id to remove from sudoers*"
            msg2 = (
                "*Reply to a message or supply an id to remove the user from sudoers.*"
            )
        elif arg.c:
            if not (s := bot.user_dict.get("sudoers")):
                return await event.reply("No sudoers found.")
            for user in s:
                bot.user_dict.setdefault(user, {}).update(sudoer=False)
            s.clear()
            await save2db2(bot.user_dict, "users")
            return await event.reply("*Cleared all sudoers*")
        else:
            return await event.reply(getdoc(sudoers))
        if args and not (args := args.lstrip("@")).lstrip("+").isdigit():
            return await event.reply(msg1)
        elif not (args or event.reply_to_message):
            return await event.reply(msg2)
        _id = su_id = args or event.reply_to_message.from_user.id
        if (args and args.startswith("+")) or not event.lid_address:
            _id = _id.lstrip("+")
            lid = await bot.client.get_lid_from_pn(jid.build_jid(_id, "s.whatsapp.net"))
            su_id = lid.User
        if user_is_owner(su_id):
            return await event.reply("*Why?*")
        if arg.a:
            if user_is_sudoer(su_id):
                return await event.reply(
                    f"@{su_id} *is already a Sudoer.*",
                    mentions_are_lids=True,
                )
            bot.user_dict.setdefault(su_id, {}).update(sudoer=True)
            bot.user_dict.setdefault("sudoers", set()).add(su_id)
        if arg.rm:
            if not user_is_sudoer(su_id):
                return await event.reply(
                    f"@{su_id} *is not a Sudoer.*",
                    mentions_are_lids=True,
                )
            bot.user_dict.setdefault(su_id, {}).update(sudoer=False)
            bot.user_dict.setdefault("sudoers", set()).discard(su_id)
        await save2db2(bot.user_dict, "users")
        await event.reply(
            f"@{su_id} *has been successfully {'added to' if arg.a else 'removed from'} sudoers.*",
            mentions_are_lids=True,
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


# How long a set display name can be
NAME_MAX = 40


async def setname(event, args, client):
    """
    [Owner | Sudo] Set the name the bot calls someone by, in place of their
    WhatsApp name, everywhere it names people (rankings, quotes, AFK...).
    Usage:
        setname <name> - replying to their message
        setname @user <name> (or their +number) - without a reply
        setname -rm - replying, or with @user/+number: back to their WhatsApp name
        setname - replying, or with @user/+number: show the name set for them
    A name set by an owner can only be changed or removed by an owner, and
    sudoers can't rename owners.
    """
    user = event.from_user.id
    if not user_is_privileged(user):
        return await event.react("🚫")
    try:
        arg, args = get_args(
            ["-rm", "store_true"], to_parse=args or "", get_unknown=True
        )
        lid, number, name = await target_user(event, args.strip())
        if not lid:
            return await event.reply(getdoc(setname))
        names = bot.user_dict.setdefault("names", {})
        current = set_name(lid, number)
        if not (name or arg.rm):
            if not current:
                return await event.reply(
                    f"*No name is set for* @{lid}.", mentions_are_lids=True
                )
            setter = "an owner" if current.get("by_owner") else "a sudoer"
            return await event.reply(
                f"@{lid} *is called* {current['name']} *(set by {setter}).*",
                mentions_are_lids=True,
            )
        owner = user_is_owner(user)
        if not owner:
            if current and current.get("by_owner"):
                return await event.reply(
                    "*That name was set by an owner; only an owner can change it.*"
                )
            if user_is_owner(lid) or (number and user_is_owner(number)):
                return await event.reply("*Only an owner can rename an owner.*")
        if arg.rm:
            if not current:
                return await event.reply(
                    f"*No name is set for* @{lid}.", mentions_are_lids=True
                )
            for key in (lid, number):
                names.pop(key, None)
            await save2db2(bot.user_dict, "users")
            return await event.reply(
                f"@{lid} *is back to their WhatsApp name.*", mentions_are_lids=True
            )
        name = " ".join(name.split())
        if len(name) > NAME_MAX:
            return await event.reply(f"*Names can be at most {NAME_MAX} characters.*")
        entry = {"name": name, "by_owner": owner}
        # Under both ids, since chats know people by either
        for key in (lid, number):
            if key:
                names[key] = entry
        await save2db2(bot.user_dict, "users")
        await event.reply(
            f"@{lid} *will now be called* {name}.", mentions_are_lids=True
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def delete(event: Event, args, client):
    """
    [Owner | Sudo | Admin] Delete the replied message. Group only; reply required.
    If the bot is not a group admin, only its own messages can be deleted.
    Arguments: None
    """
    if not event.chat.is_group:
        return await event.react("🚫")
    try:
        group_info = await client.get_group_info(event.chat.jid)
        user = event.from_user.id
        if not user_is_privileged(user):
            if not user_is_admin(user, group_info.Participants):
                return await event.react("🚫")
        if not (reply := event.reply_to_message):
            return await event.reply("Reply to a  message to delete.")
        me = bot.client.me = await client.get_me()
        if not user_is_admin(
            me.JID.User, group_info.Participants
        ) and reply.from_user.id not in {me.JID.User, me.LID.User}:
            return await event.reply("Reply to one of *my* messages to delete.")
        await reply.delete()
        uncount_messages(await get_messages(event.chat.id, reply.id))
        await event.react("✅")
    except Exception:
        await logger(Exception)
        await event.react("✖️")


async def ytdl_enable(event, args, client):
    """
    Enable automatic YouTube/media link downloads in this chat.
    In groups, only Owner, Sudo or group admins can use it.
    Arguments: None
    """
    user = event.from_user.id
    if not user_is_privileged(user):
        if not chat_is_allowed(event):
            return
        if not user_is_allowed(user):
            return await event.react("⛔")
    try:
        chat_id = event.chat.id
        chat_name = None
        if event.chat.is_group:
            no = "https://media1.tenor.com/m/DUHB3rClTaUAAAAd/no-pernalonga.gif"
            group_info = await client.get_group_info(event.chat.jid)
            if not user_is_privileged(user):
                if not user_is_admin(user, group_info.Participants):
                    return await event.reply_sticker(
                        no,
                        name="Seriously though, No.",
                        packname="N.",
                    )

            chat_name = group_info.GroupName.Name
        if bot.group_dict.get(chat_id, {}).get("ytdl"):
            return await event.reply("Ytdl is already enabled in this chat.")
        bot.group_dict.setdefault(chat_id, {}).update(ytdl=True)
        await save2db2(bot.group_dict, "groups")
        await event.reply(
            f"*Successfully enabled ytdl in {f'group: {chat_name.strip()}' if chat_name else 'pm.'}*"
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def ytdl_disable(event, args, client):
    """
    Disable automatic YouTube/media link downloads in this chat.
    In groups, only Owner, Sudo or group admins can use it.
    Arguments: None
    """
    user = event.from_user.id
    if not user_is_privileged(user):
        if not chat_is_allowed(event):
            return
        if not user_is_allowed(user):
            return await event.react("⛔")
    try:
        chat_id = event.chat.id
        chat_name = None
        if event.chat.is_group:
            no = "https://media1.tenor.com/m/DUHB3rClTaUAAAAd/no-pernalonga.gif"
            group_info = await client.get_group_info(event.chat.jid)
            if not user_is_privileged(user):
                if not user_is_admin(user, group_info.Participants):
                    return await event.reply_sticker(
                        no,
                        name="Seriously though, No.",
                        packname="N.",
                    )

            chat_name = group_info.GroupName.Name
        if not bot.group_dict.get(chat_id, {}).get("ytdl"):
            return await event.reply("Ytdl is already disabled in this chat.")
        bot.group_dict.setdefault(chat_id, {}).update(ytdl=False)
        await save2db2(bot.group_dict, "groups")
        await event.reply(
            f"*Successfully disabled ytdl in {f'group: {chat_name.strip()}' if chat_name else 'pm.'}*"
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def disable_amr(event, args, client):
    """
    [Owner | Sudo | Admin] Disable automatic message ranking in this group. Group only.
    Arguments: None
    """
    if not event.chat.is_group:
        return await event.react("🚫")
    try:
        no = "https://media1.tenor.com/m/DUHB3rClTaUAAAAd/no-pernalonga.gif"
        user = event.from_user.id
        group_info = await client.get_group_info(event.chat.jid)
        if not user_is_privileged(user):
            if not user_is_admin(user, group_info.Participants):
                return await event.reply_sticker(
                    no,
                    name="Seriously though, No.",
                    packname="N.",
                )
        chat_id = event.chat.id
        chat_name = group_info.GroupName.Name
        group_info = bot.group_dict.get(chat_id, {})
        if not group_info.get("msg_chat"):
            return await event.reply(
                "This Group chat already has auto message ranking disabled."
            )
        bot.group_dict.setdefault(chat_id, {}).update(msg_chat=False)
        await save2db2(bot.group_dict, "groups")
        await event.reply(
            f"Successfully disabled auto message ranking in group: *{chat_name}*"
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def enable_amr(event, args, client):
    """
    [Owner | Sudo | Admin] Enable automatic message ranking in this group. Group only.
    The ranking is posted and reset each week (weekly), or posted weekly and reset in the first week of each month (monthly).
    Arguments:
        weekly/monthly - Reset period (default: weekly). Pass it again to change the period.
    """
    if not event.chat.is_group:
        return await event.react("🚫")
    try:
        no = "https://media1.tenor.com/m/DUHB3rClTaUAAAAd/no-pernalonga.gif"
        user = event.from_user.id
        group_info = await client.get_group_info(event.chat.jid)
        if not user_is_privileged(user):
            if not user_is_admin(user, group_info.Participants):
                return await event.reply_sticker(
                    no,
                    name="Seriously though, No.",
                    packname="N.",
                )
        chat_id = event.chat.id
        chat_name = group_info.GroupName.Name
        group_info = bot.group_dict.get(chat_id, {})
        if group_info.get("msg_chat") and not args:
            return await event.reply(
                "This Group chat already has auto message ranking enabled."
            )
        if not args or args.casefold() not in ("weekly", "monthly"):
            args = "weekly"
        group_info = bot.group_dict.setdefault(chat_id, {})
        group_info.update(msg_chat=True)
        ranking = group_info.setdefault("msg_ranking", {})
        ranking["period"] = args.casefold()
        # The final standings' dates start here
        ranking.setdefault("since", datetime.date.today().isoformat())

        await save2db2(bot.group_dict, "groups")
        await event.reply(
            f"Successfully enabled auto message ranking in group: *{chat_name}*"
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def grt_toggle(event, args, client):
    """
    [Owner | Sudo | Admin] Turn greetings on or off in this group. Group only.
    Arguments:
        on/enable - Enable greetings
        off/disable - Disable greetings
    """
    if not event.chat.is_group:
        return await event.react("🚫")
    try:
        no = "https://media1.tenor.com/m/DUHB3rClTaUAAAAd/no-pernalonga.gif"
        user = event.from_user.id
        group_info = await client.get_group_info(event.chat.jid)
        if not user_is_privileged(user):
            if not user_is_admin(user, group_info.Participants):
                return await event.reply_sticker(
                    no,
                    name="Seriously though, No.",
                    packname="N.",
                )
        disable = enable = False
        if args.casefold() in ("on", "enable"):
            enable = True
        elif args.casefold() in ("off", "disable"):
            disable = True
        else:
            return await event.reply(f"Unknown args: {args}")
        chat_id = event.chat.id
        chat_name = group_info.GroupName.Name
        group_info = bot.group_dict.get(chat_id, {})
        if enable and group_info.get("greetings"):
            return await event.reply("This Group chat already has greetings enabled.")
        elif disable and not group_info.get("greetings"):
            return await event.reply("This Group chat already has greetings disabled.")
        bot.group_dict.setdefault(chat_id, {}).update(greetings=enable)
        await save2db2(bot.group_dict, "groups")
        await event.reply(
            f"Successfully {'enabled' if enable else 'disabled'} greetings in group: *{chat_name}*"
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def nsfw_block(event, args, client):
    """
    [Owner | Sudo | Admin] Turn NSFW blocking on or off in this group.
    Group only; overrides the global BLOCK_NSFW setting for this chat.
    Arguments:
        on/enable - Enable NSFW blocking (block adult-rated content)
        off/disable - Disable NSFW blocking (allow adult-rated content)
    """
    if not event.chat.is_group:
        return await event.react("🚫")
    try:
        no = "https://media1.tenor.com/m/DUHB3rClTaUAAAAd/no-pernalonga.gif"
        user = event.from_user.id
        group_info = await client.get_group_info(event.chat.jid)
        if not user_is_privileged(user):
            if not user_is_admin(user, group_info.Participants):
                return await event.reply_sticker(
                    no,
                    name="Seriously though, No.",
                    packname="N.",
                )
        disable = enable = False
        if args.casefold() in ("on", "enable"):
            enable = True
        elif args.casefold() in ("off", "disable"):
            disable = True
        else:
            return await event.reply(f"Unknown args: {args}")
        chat_id = event.chat.id
        chat_name = group_info.GroupName.Name
        group_info = bot.group_dict.get(chat_id, {})
        if enable and group_info.get("nsfw", True):
            return await event.reply("NSFW blocking is already enabled in this group.")
        elif disable and not group_info.get("nsfw", True):
            return await event.reply("NSFW blocking is already disabled in this group.")
        bot.group_dict.setdefault(chat_id, {}).update(nsfw=enable)
        await save2db2(bot.group_dict, "groups")
        await event.reply(
            f"Successfully {'enabled' if enable else 'disabled'} NSFW blocking in group: *{chat_name}*"
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def enable_auto_delete_all_tags(event, args, client):
    """
    [Owner | Sudo | Admin] Auto-delete @all/@everyone tags sent by non-admins in this group. Group only; the bot must be a group admin.
    Arguments: None
    """
    if not event.chat.is_group:
        return await event.react("🚫")
    try:
        no = "https://media1.tenor.com/m/DUHB3rClTaUAAAAd/no-pernalonga.gif"
        user = event.from_user.id
        group_info = await client.get_group_info(event.chat.jid)
        if not user_is_privileged(user):
            if not user_is_admin(user, group_info.Participants):
                return await event.reply_sticker(
                    no,
                    name="Seriously though, No.",
                    packname="N.",
                )

        if not user_is_admin(bot.client.me.JID.User, group_info.Participants):
            return await event.reply("*I need to be admin for that to work*")
        chat_id = event.chat.id
        chat_name = group_info.GroupName.Name
        group_info = bot.group_dict.get(chat_id, {})
        if group_info.get("auto_del_all_tags"):
            return await event.reply(
                "This Group chat already has auto @all deletion enabled."
            )
        group_info = bot.group_dict.setdefault(chat_id, {})
        group_info.update(auto_del_all_tags=True)

        await save2db2(bot.group_dict, "groups")
        await event.reply(
            f"Successfully enabled auto @all deletion in group: *{chat_name}*"
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def disable_auto_delete_all_tags(event, args, client):
    """
    [Owner | Sudo | Admin] Stop auto-deleting @all/@everyone tags in this group. Group only.
    Arguments: None
    """
    if not event.chat.is_group:
        return await event.react("🚫")
    try:
        no = "https://media1.tenor.com/m/DUHB3rClTaUAAAAd/no-pernalonga.gif"
        user = event.from_user.id
        group_info = await client.get_group_info(event.chat.jid)
        if not user_is_privileged(user):
            if not user_is_admin(user, group_info.Participants):
                return await event.reply_sticker(
                    no,
                    name="Seriously though, No.",
                    packname="N.",
                )
        chat_id = event.chat.id
        chat_name = group_info.GroupName.Name
        group_info = bot.group_dict.get(chat_id, {})
        if not group_info.get("auto_del_all_tags"):
            return await event.reply(
                "This Group chat already has auto @all deletion disabled."
            )
        group_info = bot.group_dict.setdefault(chat_id, {})
        group_info.update(auto_del_all_tags=False)

        await save2db2(bot.group_dict, "groups")
        await event.reply(
            f"Successfully disabled auto @all deletion in group: *{chat_name}*"
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


def members_to_set(members) -> set:
    s = set()
    for member in members:
        s.add(member.JID.User)
    return s


async def auto_del_as_mute(event: Event, args: str, client):
    """
    [Owner | Sudo | Admin] Mute members by auto-deleting their messages in this group. Group only.
    With no arguments, lists muted members.
    Arguments:
        -a user_id/@mention ... - Mute one or more members (the bot must be a group admin)
        -rm user_id/@mention ... - Unmute one or more members
        -role <role_name> - Mute every member of a role; with -rm, unmute it
        -except <role_name> - Mute everyone who isn't in the role; with -rm, stop.
            With more than one such role, members of any of them can talk.
        -d duration - Mute only for that long instead of forever, like 30m,
            2h, 7d or 1d12h (direct and role mutes). Muting someone already
            muted with -d changes the timer; without -d it makes the mute
            permanent again
        -c - Clear the muted list and all role mutes
    With -a or -rm you can reply to the member's message instead of passing ids.
    Owner, sudoers and group admins cannot be muted, by name or through a role.

    user_id: phone number with country code (with leading +, no spaces) or lid if known
    """
    if not event.chat.is_group:
        return await event.react("🚫")

    user = event.from_user.id
    group_info = await client.get_group_info(event.chat.jid)
    if not user_is_privileged(user) and not user_is_admin(
        user, group_info.Participants
    ):
        return await event.react("🚫")
    if not args:
        return await list_muted(event, args, client)
    try:
        arg, args = get_args(
            ["-a", "store_true"],
            ["-rm", "store_true"],
            ["-c", "store_true"],
            "-role",
            "-except",
            "-d",
            to_parse=args,
            get_unknown=True,
        )
    except ArgumentParserError:
        return await event.reply(getdoc(auto_del_as_mute))
    seconds = until = None
    if arg.d is not None:
        if arg.rm or arg.c:
            return await event.reply(
                "*-d only applies when muting someone, not with -rm or -c.*"
            )
        if not (seconds := parse_duration(arg.d)):
            return await event.reply(
                f"*{arg.d} isn't a duration*: use e.g. 30m, 2h, 7d or "
                "1d12h with -d, or leave it off to mute forever.*"
            )
        until = time.time() + seconds
    if arg.role or getattr(arg, "except"):
        return await mute_role(event, arg, group_info, until, seconds)
    if arg.a:
        if not user_is_admin(bot.client.me.JID.User, group_info.Participants):
            return await event.reply("*I need to be admin for that to work*")
        msg1 = "*Please supply a valid id to add to the muted list*"
        msg2 = (
            "*Reply to a message or supply an id to add the user to to the muted list.*"
        )
    elif arg.rm:
        msg1 = "*Please supply a valid id to remove from the muted list*"
        msg2 = "*Reply to a message or supply an id to remove the user from the muted list.*"
    elif arg.c:
        pass
    else:
        return await event.reply(getdoc(auto_del_as_mute))
    try:
        if not arg.c and args and not (args := args.lstrip("@")).lstrip("+").isdigit():
            return await event.reply(msg1)
        elif not (arg.c or args or event.reply_to_message):
            return await event.reply(msg2)
        members = members_to_set(group_info.Participants)
        chat_id = event.chat.id
        gc_dict: dict = bot.group_dict.setdefault(chat_id, {})
        muted: set = gc_dict.setdefault("muted", set())
        expiries = mute_expiries(chat_id)
        pruned = prune_expired_mutes(chat_id)
        modified = []

        async def process(args: str):
            mu_id = args
            if (args and args.startswith("+")) or not event.lid_address:
                mu_id = args.lstrip("+")
                lid = await bot.client.get_lid_from_pn(
                    jid.build_jid(mu_id, "s.whatsapp.net")
                )
                mu_id = lid.User
            if mu_id not in members:
                return await event.reply(
                    f"@{mu_id} *is not a member of this group.*",
                    mentions_are_lids=True,
                )
            if user_is_privileged(mu_id) or user_is_admin(
                mu_id, group_info.Participants
            ):
                return await event.reply("*Why?*")
            was_muted = mu_id in muted
            if arg.a:
                if was_muted and until is None and mu_id not in expiries:
                    return await event.reply(
                        f"@{mu_id} *is already muted.*",
                        mentions_are_lids=True,
                    )
                muted.add(mu_id)
                if until:
                    expiries[mu_id] = until
                else:
                    # Forever: a leftover timer must not unmute them early
                    expiries.pop(mu_id, None)
            elif arg.rm:
                if not was_muted:
                    return await event.reply(
                        f"@{mu_id} *is not muted.*",
                        mentions_are_lids=True,
                    )
                muted.remove(mu_id)
                expiries.pop(mu_id, None)

            span = ""
            if arg.a and until:
                when = datetime.datetime.fromtimestamp(until).strftime("%Y-%m-%d %H:%M")
                span = f" for {format_duration(seconds)} (until {when})"
            modified.append(0)
            if arg.a and was_muted:
                await event.reply(
                    f"@{mu_id} *'s mute has been updated{span}.*",
                    mentions_are_lids=True,
                )
            else:
                await event.reply(
                    f"@{mu_id} *has been successfully {'added to' if arg.a else 'removed from'} the mute list{span}.*",
                    mentions_are_lids=True,
                )

        if arg.c:
            muted.clear()
            expiries.clear()
            gc_dict.pop("muted_roles", None)
            gc_dict.pop("muted_roles_until", None)
            gc_dict.pop("mute_except_roles", None)
            gc_dict.pop("mute_except_roles_until", None)
            await save2db2(bot.group_dict, "groups")
            return await event.reply("*Cleared the muted list and role mutes*")
        for user in args.split() or [event.reply_to_message.from_user.id]:
            try:
                user = user.lstrip("@")
                await process(user)
            except Exception:
                await event.reply(f"Could not handle user with id: {user}")
        if modified or pruned:
            await save2db2(bot.group_dict, "groups")
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def mute_role(event: Event, arg, group_info, until=None, seconds=None):
    """Mutes or unmutes a role's members (-role), or everyone outside a role (-except)"""
    try:
        except_role = getattr(arg, "except")
        if arg.role and except_role:
            return await event.reply("*Use -role or -except, not both.*")
        name = (arg.role or except_role).casefold()
        key = "muted_roles" if arg.role else "mute_except_roles"
        gc_dict: dict = bot.group_dict.setdefault(event.chat.id, {})
        names: set = gc_dict.setdefault(key, set())
        expiries = mute_expiries(event.chat.id, key)
        pruned = prune_expired_mutes(event.chat.id, key)
        who = (
            f"members of role *{name}*"
            if arg.role
            else f"everyone outside role *{name}*"
        )
        if arg.rm:
            if name not in names:
                if pruned:
                    await save2db2(bot.group_dict, "groups")
                return await event.reply(f"*Messages from {who} aren't being deleted.*")
            names.discard(name)
            expiries.pop(name, None)
            await save2db2(bot.group_dict, "groups")
            return await event.reply(f"*Messages from {who} are no longer deleted.*")
        if name not in gc_dict.get("roles", {}):
            return await event.reply(f"*Role with name: {name} doesn't exist!*")
        if not user_is_admin(bot.client.me.JID.User, group_info.Participants):
            return await event.reply("*I need to be admin for that to work*")
        if name in names and until is None and name not in expiries:
            return await event.reply(f"*Messages from {who} are already deleted.*")
        names.add(name)
        if until:
            expiries[name] = until
        else:
            expiries.pop(name, None)
        await save2db2(bot.group_dict, "groups")
        span = ""
        if until:
            when = datetime.datetime.fromtimestamp(until).strftime("%Y-%m-%d %H:%M")
            span = f" for {format_duration(seconds)} (until {when})"
        others = len(names) - 1
        also = (
            f"\n_Members of {others} other exempt role(s) can still talk._"
            if except_role and others
            else ""
        )
        await event.reply(
            f"*Messages from {who} will be deleted{span}.*\n"
            f"_Admins, owner and sudoers are never muted._{also}"
        )
    except Exception:
        await logger(Exception)
        await event.react("❌")


async def list_muted(event: Event, args: str | None, client):
    try:
        chat_id = event.chat.id
        group_info: dict = bot.group_dict.setdefault(chat_id, {})
        pruned = (
            prune_expired_mutes(chat_id)
            or prune_expired_mutes(chat_id, "muted_roles")
            or prune_expired_mutes(chat_id, "mute_except_roles")
        )
        if pruned:
            try:
                await save2db2(bot.group_dict, "groups")
            except Exception:
                await logger(Exception)
        muted: set = group_info.get("muted") or set()

        def span(until) -> str:
            exp = as_expiry(until)
            if exp is None or exp <= time.time():
                return ""
            return f" (expires in {format_duration(int(exp - time.time()))})"

        expiries = group_info.get("mute_until") or {}
        msg = ""
        for user in muted:
            info = await get_user_info(user, "lid")
            name = info.FullName or info.PushName
            msg += f"\n- {name}{span(expiries.get(user))}"
        if not msg:
            resp = "*No members were muted.*"
        else:
            resp = f"*List of muted members:*{msg}"
        if muted_roles := group_info.get("muted_roles"):
            role_expiries = group_info.get("muted_roles_until") or {}
            resp += "\n\n*Muted roles:*" + "".join(
                f"\n- {r}{span(role_expiries.get(r))}" for r in muted_roles
            )
        if except_roles := group_info.get("mute_except_roles"):
            role_expiries = group_info.get("mute_except_roles_until") or {}
            resp += "\n\n*Everyone is muted except members of:*" + "".join(
                f"\n- {r}{span(role_expiries.get(r))}" for r in except_roles
            )

        for text in split_text(resp):
            event = await event.reply(text)
    except Exception:
        await logger(Exception)
        await event.react("❌")
