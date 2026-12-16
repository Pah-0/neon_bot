import time
from inspect import getdoc

import aiohttp
from neonize.proto.Neonize_pb2 import GetProfilePictureParams
from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import GroupInviteMessage, Message
from neonize.utils.enum import ParticipantChange, ParticipantRequestChange

from bot import bot, jid
from bot.others.exceptions import ArgumentParserError
from bot.utils.db_utils import save2db2
from bot.utils.events import Event
from bot.utils.group_utils import (
    ADD_ERRORS,
    admin_check,
    ban_expiries,
    banned_for,
    bans,
    community_of,
    find_member,
    live_bans,
    member_ids,
    other_ids,
    parse,
    parse_ban_args,
    protected,
    prune_expired_bans,
    record_ban,
    remove,
    tag,
    targets,
)
from bot.utils.log_utils import logger
from bot.utils.msg_utils import (
    as_expiry,
    format_duration,
    parse_duration,
    user_is_admin,
    user_is_privileged,
)


async def kick(event: Event, args, client):
    """
    [Owner | Sudo | Admin] Remove members from this group. Group only; the
    bot must be a group admin. They can rejoin; use gban to keep them out.

    Usage: kick user_id/@mention ... [-c] (or reply to a member's message)
        -c : remove them from every group of this group's community, and
            from the community itself (community admins only)

    user_id: phone number with country code (leading + optional) or lid
    """
    community, rest = parse(args)
    group_info, parent = await admin_check(event, client, community)
    if not group_info:
        return
    ids = targets(event, rest)
    if not ids:
        return await event.reply(getdoc(kick))
    try:
        if community:
            await community_remove(event, client, parent, ids, ban=False)
        else:
            await kick_or_ban(event, client, group_info, ids, ban=False)
    except Exception as e:
        await logger(Exception)
        await event.reply(f"*Error:*\n{e}")


async def kick_or_ban(
    event: Event, client, group_info, ids: list, ban: bool, until: float | None = None
):
    participants = group_info.Participants
    to_remove, notes = [], []
    span = f" for {
        format_duration(
            round(
                until -
                time.time()))}" if until else ""
    for user in ids:
        member = find_member(user, participants)
        if member is None:
            if not ban:
                notes.append(f"*{user} isn't in this group.*")
                continue
            # Banned before they join: keep both their number and LID
            record_ban(event.chat.id, await other_ids(user), until)
            notes.append(f"*{user} isn't in the group, but is banned from it{span}.*")
            continue
        if protected(member, participants):
            notes.append("*Owner, sudoers, group admins and the bot can't be removed.*")
            continue
        if ban:
            record_ban(event.chat.id, member_ids(member), until)
        to_remove.append(member)
    failed = await remove(client, event.chat.jid, to_remove) if to_remove else []
    for member in to_remove:
        mention = tag(member)
        if member in failed:
            notes.append(f"*Couldn't remove* {mention}.")
        elif ban:
            notes.append(f"{mention} *is banned from this group{span}.*")
        else:
            notes.append(f"{mention} *was removed.*")
    if ban:
        await save2db2(bot.group_dict, "groups")
    if notes:
        await event.reply(
            "\n".join(dict.fromkeys(notes)), mentions_are_lids=event.lid_address
        )


async def community_remove(
    event: Event, client, parent, ids: list, ban: bool, until: float | None = None
):
    """
    Removes ids from every group of the community the bot is admin in, then
    from the community itself; with ban, they're kept out of all of them
    """
    span = f" for {
        format_duration(
            round(
                until -
                time.time()))}" if until else ""
    removed = {user: [] for user in ids}
    skipped, protected_ids = [], set()
    # Each user's JID as the groups know it, for removing them from the
    # community
    known = {}
    groups = await client.get_sub_groups(parent)
    for group in groups:
        try:
            info = await client.get_group_info(group.JID)
        except Exception:
            skipped.append(group.GroupName.Name)
            continue
        if not user_is_admin(bot.client.me.JID.User, info.Participants):
            skipped.append(info.GroupName.Name)
            continue
        members = {}
        for user in ids:
            member = find_member(user, info.Participants)
            if member is None:
                continue
            known.setdefault(user, member.JID)
            if protected(member, info.Participants):
                protected_ids.add(user)
                continue
            members[user] = member
        if not members:
            continue
        failed = await remove(client, group.JID, list(members.values()))
        for user, member in members.items():
            if member not in failed:
                removed[user].append(info.GroupName.Name)
    # Out of the community itself too; groups the bot couldn't reach included
    leaving = [
        known.get(u) or jid.build_jid(u, "s.whatsapp.net")
        for u in ids
        if u not in protected_ids
    ]
    if leaving:
        try:
            await client.update_group_participants(
                parent, leaving, ParticipantChange.REMOVE
            )
        except Exception:
            pass
    notes = []
    if ban:
        for user in ids:
            if user not in protected_ids:
                record_ban(parent.User, await other_ids(user), until, community=True)
        await save2db2(bot.group_dict, "groups")
    for user in ids:
        if user in protected_ids:
            notes.append("*Owner, sudoers, group admins and the bot can't be removed.*")
            continue
        where = (
            f"from {len(removed[user])} group(s)" if removed[user] else "from no groups"
        )
        what = f"banned from the community{span} and removed" if ban else "removed"
        notes.append(f"*{user}:* {what} {where}.")
    if skipped:
        notes.append(f"_Skipped (I'm not admin there): {', '.join(skipped)}_")
    await event.reply("\n".join(dict.fromkeys(notes)))


async def gban(event: Event, args, client):
    """
    [Owner | Sudo | Admin] Ban members from this group: they're removed,
    removed again whenever they rejoin, and their requests to join are
    declined, until gunban or a -d duration runs out. Group only; the bot
    must be a group admin. Someone who isn't in the group yet can be banned
    by number. With no arguments, lists the banned.

    Usage: gban user_id/@mention ... [-c] [-d duration] (or reply to a member's message)
        -c : ban them from this group's whole community: removed from every
            group of it the bot is admin in, and kept out of all of them
            (community admins only)
        -d duration : ban them only for that long, like 30m, 2h, 7d or
            1d12h, instead of forever

    user_id: phone number with country code (leading + optional) or lid
    """
    try:
        community, raw_duration, rest = parse_ban_args(args)
    except ArgumentParserError:
        return await event.reply(getdoc(gban))
    group_info, parent = await admin_check(event, client, community)
    if not group_info:
        return
    until = None
    if raw_duration is not None and not (seconds := parse_duration(raw_duration)):
        return await event.reply(
            f"*{raw_duration} isn't a duration*: use e.g. 30m, 2h, 7d or 1d12h "
            f"with -d, or leave it off to ban forever.*\n\n{getdoc(gban)}"
        )
    if raw_duration is not None:
        until = time.time() + seconds
    ids = targets(event, rest)
    if not ids:
        chat_id = parent.User if community else event.chat.id
        if prune_expired_bans(chat_id, community=community):
            await save2db2(bot.group_dict, "groups")
        banned = live_bans(chat_id, community=community)
        where = "this community" if community else "this group"
        if not banned:
            return await event.reply(
                f"*No one is banned from {where}.*\n\n{getdoc(gban)}"
            )
        expiries = ban_expiries(chat_id, community=community)
        lines = []
        for user in sorted(banned):
            line = f"• {user}"
            if (exp := as_expiry(expiries.get(user))) is not None:
                line += f" (expires in {format_duration(int(exp - time.time()))})"
            lines.append(line)
        return await event.reply(f"*Banned from {where} (ids):*\n" + "\n".join(lines))
    try:
        if community:
            await community_remove(event, client, parent, ids, ban=True, until=until)
        else:
            await kick_or_ban(event, client, group_info, ids, ban=True, until=until)
    except Exception as e:
        await logger(Exception)
        await event.reply(f"*Error:*\n{e}")


async def gunban(event: Event, args, client):
    """
    [Owner | Sudo | Admin] Lift a group ban, so the user can rejoin. Group
    only. It doesn't add them back; use add for that.

    Usage: gunban user_id ... [-c] (as listed by gban)
        -c : lift a community ban (community admins only)
    """
    community, rest = parse(args)
    if not event.chat.is_group:
        return await event.react("🚫")
    group_info = await client.get_group_info(event.chat.jid)
    parent = community_of(group_info)
    if community and not parent:
        return await event.reply("*This group isn't part of a community.*")
    user = event.from_user.id
    if not user_is_privileged(user):
        try:
            admins_of = await client.get_group_info(parent) if community else group_info
            allowed = user_is_admin(user, admins_of.Participants)
        except Exception:
            allowed = False
        if not allowed:
            return await event.react("🚫")
    ids = targets(event, rest)
    if not ids:
        return await event.reply(getdoc(gunban))
    chat_id = parent.User if community else event.chat.id
    prune_expired_bans(chat_id, community=community)
    banned = bans(chat_id, community=community)
    expiries = ban_expiries(chat_id, community=community)
    where = "this community" if community else "this group"
    notes = []
    for user in ids:
        if user not in banned:
            notes.append(f"*{user} isn't banned from {where}.*")
            continue
        # Their other id (number or LID) goes too, expiry and all
        others = await other_ids(user)
        banned.difference_update(others)
        for other in others:
            expiries.pop(other, None)
        notes.append(f"*{user} can join {where} again.*")
    await save2db2(bot.group_dict, "groups")
    await event.reply("\n".join(notes))


async def add(event: Event, args, client):
    """
    [Owner | Sudo | Admin] Add people to this group by phone number, or
    readd someone who was removed by replying to their message. Group only;
    the bot must be a group admin. If someone's privacy settings stop the bot
    from adding them, they're sent an invite to join that only they can use
    (WhatsApp's own, which doesn't show the group's link), or the invite link
    if WhatsApp gives no invite for them. Banned users (gban) must be
    unbanned first.

    Usage: add phone_number ... [-c] (or reply to a member's message)
        -c : add them to this group's community instead, which puts them in
            its announcement group (community admins only)

    phone_number: with country code (leading + optional); or the replied
    message's sender
    """
    community, rest = parse(args)
    group_info, parent = await admin_check(event, client, community)
    if not group_info:
        return

    jids = await add_targets(event, rest)
    if not jids:
        return await event.reply(getdoc(add))

    banned = await banned_for(event.chat.jid)
    if community:
        banned |= live_bans(parent.User, community=True)

    notes = []
    allowed = []

    for j in jids:
        if j.User in banned:
            notes.append(f"*{j.User} is banned; gunban them first.*")
        else:
            allowed.append(j)

    jids = allowed
    target = parent if community else event.chat.jid

    try:
        if jids:
            info = await client.get_group_info(parent) if community else group_info
            notes += await add_numbers(client, target, info.GroupName.Name, jids)

        await event.reply("\n".join(notes))
    except Exception as e:
        await logger(Exception)
        await event.reply(f"*Error:*\n{e}")


async def add_targets(event, rest: str) -> list:
    """The JIDs to add: phone numbers in args (a leading + is stripped),
    or the replied user's LID. get_lid_from_pn returns an empty user when
    the LID isn't found, so fall back to the phone number in that case."""
    jids = []
    for a in rest.split():
        n = a.lstrip("@").lstrip("+")
        if not n.isdigit():
            continue
        lid = (
            await bot.client.get_lid_from_pn(jid.build_jid(n, "s.whatsapp.net"))
        ).User
        jids.append(jid.build_jid(lid or n, "lid" if lid else "s.whatsapp.net"))

    if not jids and event.reply_to_message:
        user = event.reply_to_message.from_user
        if lid := user.id:
            jids.append(jid.build_jid(lid, "lid"))
    return jids


async def group_thumbnail(client, target) -> bytes | None:
    """The group's picture as a small JPEG, or None if it has none"""
    try:
        info = await client.get_profile_picture(
            target, GetProfilePictureParams(Preview=True)
        )
        if not getattr(info, "URL", None):
            return None
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(info.URL) as resp:
                return await resp.read() if resp.status == 200 else None
    except Exception:
        return None


async def send_invite(client, target, name: str, jid_, request, thumb):
    """
    WhatsApp's invite to join for someone who can't be added: it uses the
    code made for them, so the group's invite link isn't shared
    """
    invite = GroupInviteMessage(
        groupJID=f"{target.User}@{target.Server}",
        inviteCode=request.Code,
        inviteExpiration=int(request.Expiration),
        groupName=name,
        caption=f"You're invited to join {name}.",
    )
    if thumb:
        invite.JPEGThumbnail = thumb
    await client.send_message(jid_, Message(groupInviteMessage=invite))


async def add_numbers(client, target, name: str, jids: list) -> list:
    """Adds users to a group or community (named name); a note on each"""
    result = await client.update_group_participants(
        target,
        jids,
        ParticipantChange.ADD,
    )
    # Results aren't promised in the order sent; match them by user id
    by_user = {}
    for participant in result:
        for user in member_ids(participant):
            by_user[user] = participant
    notes, link, thumb = [], None, False
    for jid_ in jids:
        user = jid_.User
        if not (participant := by_user.get(user)):
            notes.append(f"*No answer from WhatsApp for {user}.*")
            continue
        if not participant.Error:
            notes.append(f"*Added {user}.*")
            continue
        why = ADD_ERRORS.get(
            participant.Error, f"couldn't be added (error {participant.Error})"
        )
        if participant.Error == 403 and participant.AddRequest.Code:
            if thumb is False:
                thumb = await group_thumbnail(client, target)
            await send_invite(client, target, name, user, participant.AddRequest, thumb)
            why += "; they were sent an invite to join"
        elif participant.Error == 403:
            link = link or await client.get_group_invite_link(target)
            await client.send_message(
                jid_,
                f"You're invited to join {name}:\n{link}",
            )
            why += "; they were sent the invite link"
        notes.append(f"*{user} {why}.*")
    return notes


async def keep_out_banned(gc_msg) -> set:
    """
    Removes users banned from the group or its community who just joined;
    the ids of those removed, so they aren't welcomed
    """
    banned = await banned_for(gc_msg.JID)
    if not banned:
        return set()
    joined = [j for j in gc_msg.Join if (await other_ids(j.User)) & banned]
    if not joined:
        return set()
    try:
        await bot.client.update_group_participants(
            gc_msg.JID, joined, ParticipantChange.REMOVE
        )
    except Exception:
        await logger(Exception)
        return set()
    return {j.User for j in joined}


async def decline_banned_request(gc_msg):
    """Rejects a banned user's request to join (the event's Sender)"""
    banned = await banned_for(gc_msg.JID)
    requester = gc_msg.Sender
    if not banned or not (await other_ids(requester.User)) & banned:
        return
    # Needs neonize with update_group_request_participants; until then a
    # banned user whose request is approved is removed on joining
    if not hasattr(bot.client, "update_group_request_participants"):
        return
    try:
        await bot.client.update_group_request_participants(
            gc_msg.JID, [requester], ParticipantRequestChange.REJECT
        )
    except Exception:
        await logger(Exception)
