"""Discord-only user helpers shared by Dronefly and other discord.py frontends.

Nothing in this module depends on Red-DiscordBot. Config/storage access is
injected by the caller (e.g. a Red `Config` adapter or a core `Workspace`).
"""

import re
from typing import Awaitable, Callable, Optional, Union

import discord
from discord.ext import commands as dpy_commands

from dronefly.core.formatters.generic import UserFormatter
from dronefly.core.models.stats import UserProfile
from dronefly.core.utils import dequote

from .embeds import make_embed

LOWEST_DISCORD_ID = 10**16

DiscordUser = Union[discord.Member, discord.User]
UserConfigLookup = Callable[[DiscordUser, bool], Awaitable[Optional[Union[int, str]]]]
FindMemberByInatId = Callable[[discord.Guild, int], Awaitable[Optional[discord.Member]]]


class MemberLookupError(LookupError):
    """Raised when a Discord member cannot be resolved from a user argument."""


def make_user_embed(
    profile: UserProfile, *, description_prefix: str = "", with_link: bool = False
) -> discord.Embed:
    """Make a user embed from a core UserProfile via UserFormatter.

    The master badge stays inline in the description (no separate embed title).
    """
    formatter = UserFormatter(profile, with_link=with_link)
    embed_dict = formatter.format_embed_dict(description_prefix=description_prefix)
    embed = make_embed()
    hydrated = discord.Embed.from_dict(embed_dict)
    embed.description = hydrated.description
    for field in hydrated.fields:
        embed.add_field(name=field.name, value=field.value, inline=field.inline)
    return embed


async def find_member(ctx, value: str) -> Optional[discord.Member]:
    """Resolve a string to a guild member, or None if not matched.

    Matches by mention, Discord ID, exact username/nickname, then by prefix
    against members seen in recent messages in this guild.
    """
    guild = getattr(ctx, "guild", None)
    if not guild:
        return None
    raw = dequote(str(value))
    try:
        return await dpy_commands.MemberConverter().convert(ctx, raw)
    except (dpy_commands.BadArgument, dpy_commands.CommandError):
        pass

    pat = re.escape(raw)
    cached_members = {
        str(msg.author.name): msg.author
        for msg in reversed(ctx.bot.cached_messages)
        if not msg.author.bot and guild == msg.guild and guild.get_member(msg.author.id)
    }
    matches = [
        cached_members[name]
        for name in cached_members
        if re.match(pat, name, re.I)
        or (
            cached_members[name].nick and re.match(pat, cached_members[name].nick, re.I)
        )
    ]
    # First match is considered the best match (i.e. more recently active).
    return guild.get_member(matches[0].id) if matches else None


async def convert_member(ctx, value: str) -> discord.Member:
    """Resolve a string to a guild member, raising MemberLookupError on failure."""
    if value.lower() == "me":
        return ctx.author
    if not getattr(ctx, "guild", None):
        raise MemberLookupError("iNat member lookup is only supported in servers.")
    member = await find_member(ctx, value)
    if member is None:
        raise MemberLookupError(
            "No recently active member found. Try exact username or nickname."
        )
    return member


async def find_guild_member_by_inat_id(
    guild: Optional[discord.Guild], all_users: dict, inat_user_id: int
) -> Optional[discord.Member]:
    """Return the guild Member linked to `inat_user_id` if visible in `guild`.

    `all_users` maps Discord user ids (as stored by the config backend) to
    records containing `inat_user_id`, `known_in`, and `known_all`.
    """
    if not guild:
        return None
    for discord_id, data in all_users.items():
        if data.get("inat_user_id") != inat_user_id:
            continue
        member = guild.get_member(int(discord_id))
        if not member:
            continue
        known_in = data.get("known_in") or []
        known_all = bool(data.get("known_all"))
        if guild.id in known_in or known_all:
            return member
    return None


async def resolve_user_context(
    ctx,
    value=None,
    *,
    default_user: Optional[DiscordUser] = None,
    user_config_lookup: UserConfigLookup,
    anywhere: bool = True,
    find_member_by_inat_id: Optional[FindMemberByInatId] = None,
) -> tuple[Union[int, str], Optional[discord.Member]]:
    """Resolve an iNat user id/login and optional guild Member.

    Match in this order:
    - Member / User object (or numeric Discord ID >= LOWEST_DISCORD_ID) ->
      linked iNat user id if known in scope
    - Numeric ID < LOWEST_DISCORD_ID -> integer iNat user id
    - String matching a guild member -> linked iNat user id if known in scope
    - String without spaces -> iNat login

    `user_config_lookup(discord_user, anywhere)` returns the linked iNat user
    id/login, or None when the user is not registered in the requested scope.
    `find_member_by_inat_id(guild, inat_user_id)` optionally supplies the final
    reverse lookup from an iNat id back to a guild member.
    """
    target = value if value is not None else default_user
    guild = getattr(ctx, "guild", None)
    discord_user: Optional[DiscordUser] = None
    inat_ref: Union[int, str, None] = None

    if isinstance(target, (discord.Member, discord.User)):
        discord_user = (
            guild.get_member(target.id) or target
            if guild and not isinstance(target, discord.Member)
            else target
        )
    else:
        raw = str(target).strip()
        if raw.startswith("<@") and raw.endswith(">"):
            raw = raw[2:-1].lstrip("!")
        if raw.isdigit():
            num_id = int(raw)
            if num_id >= LOWEST_DISCORD_ID:
                discord_user = (
                    guild.get_member(num_id) if guild else None
                ) or ctx.bot.get_user(num_id)
            else:
                inat_ref = num_id

    if discord_user is not None:
        inat_ref = await user_config_lookup(discord_user, anywhere)

    if inat_ref is None and discord_user is None and isinstance(target, str):
        matched_member = await find_member(ctx, target)
        if matched_member is not None:
            matched_ref = await user_config_lookup(matched_member, anywhere)
            if matched_ref:
                discord_user = matched_member
                inat_ref = matched_ref

    if inat_ref is None and isinstance(target, str) and " " not in target:
        inat_ref = target

    if not inat_ref:
        raise LookupError("iNat member is not known.")

    guild_member = discord_user if isinstance(discord_user, discord.Member) else None
    if (
        guild_member is None
        and guild
        and isinstance(inat_ref, int)
        and find_member_by_inat_id is not None
    ):
        guild_member = await find_member_by_inat_id(guild, inat_ref)

    return inat_ref, guild_member
