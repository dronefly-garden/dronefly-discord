"""Tests for Discord user helpers."""

# pylint: disable=missing-function-docstring
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from discord.ext import commands as dpy_commands
from pyinaturalist.models import User as INatUser

from dronefly.core.formatters.generic import DEFAULT_MASTER_PROJECT_EMOJI
from dronefly.core.models.stats import ProjectUserStats, StatCount, UserProfile
from dronefly.discord.users import (
    LOWEST_DISCORD_ID,
    MemberLookupError,
    convert_member,
    find_guild_member_by_inat_id,
    find_member,
    make_user_embed,
    resolve_user_context,
)


def make_guild(guild_id=1234):
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    return guild


def make_member(member_id, guild):
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.guild = guild
    return member


def make_ctx(guild=None, member=None):
    ctx = MagicMock()
    ctx.guild = guild
    ctx.bot.get_user.return_value = member
    ctx.bot.cached_messages = []
    return ctx


def make_profile(is_member=True):
    inat_user = INatUser(id=545640, login="tester", name="Test User")
    stats = ProjectUserStats(
        project_id=0,
        project=None,
        main=True,
        abbrev="ever",
        emoji=None,
        obs=StatCount(count=5),
        spp=StatCount(count=3),
        taxa=StatCount(count=3),
    )
    return UserProfile(user=inat_user, project_stats=[stats], is_member=is_member)


def test_make_user_embed_inlines_badge():
    embed = make_user_embed(make_profile(), description_prefix="<@999> is ")
    assert embed.description.startswith("<@999> is ")
    assert embed.description.endswith(DEFAULT_MASTER_PROJECT_EMOJI)
    assert not embed.title
    assert len(embed.fields) == 3


def test_make_user_embed_no_badge_for_non_member():
    embed = make_user_embed(make_profile(is_member=False))
    assert DEFAULT_MASTER_PROJECT_EMOJI not in embed.description


@pytest.mark.asyncio(loop_scope="session")
async def test_find_guild_member_by_inat_id():
    guild = make_guild()
    member = make_member(LOWEST_DISCORD_ID + 1, guild)
    guild.get_member.return_value = member
    all_users = {
        str(member.id): {"inat_user_id": 42, "known_in": [guild.id]},
        "999": {"inat_user_id": 43, "known_in": []},
    }
    assert await find_guild_member_by_inat_id(guild, all_users, 42) is member
    assert await find_guild_member_by_inat_id(guild, all_users, 43) is None
    assert await find_guild_member_by_inat_id(None, all_users, 42) is None


@pytest.mark.asyncio(loop_scope="session")
async def test_resolve_user_context_numeric_discord_id():
    guild = make_guild()
    member = make_member(LOWEST_DISCORD_ID + 42, guild)
    guild.get_member.return_value = member
    ctx = make_ctx(guild, member)
    lookup = AsyncMock(return_value=545640)
    inat_ref, guild_member = await resolve_user_context(
        ctx, member.id, user_config_lookup=lookup
    )
    assert inat_ref == 545640
    assert guild_member is member


@pytest.mark.asyncio(loop_scope="session")
async def test_resolve_user_context_inat_id():
    ctx = make_ctx()
    lookup = AsyncMock(return_value=None)
    inat_ref, guild_member = await resolve_user_context(
        ctx, 12345, user_config_lookup=lookup
    )
    assert inat_ref == 12345
    assert guild_member is None
    lookup.assert_not_awaited()


@pytest.mark.asyncio(loop_scope="session")
async def test_resolve_user_context_login():
    ctx = make_ctx()
    lookup = AsyncMock(return_value=None)
    inat_ref, guild_member = await resolve_user_context(
        ctx, "tester", user_config_lookup=lookup
    )
    assert inat_ref == "tester"
    assert guild_member is None


@pytest.mark.asyncio(loop_scope="session")
async def test_resolve_user_context_unknown_raises():
    guild = make_guild()
    member = make_member(LOWEST_DISCORD_ID + 42, guild)
    guild.get_member.return_value = member
    ctx = make_ctx(guild, member)
    lookup = AsyncMock(return_value=None)
    with pytest.raises(LookupError):
        await resolve_user_context(ctx, member.id, user_config_lookup=lookup)


@pytest.mark.asyncio(loop_scope="session")
async def test_resolve_user_context_uses_default_user():
    guild = make_guild()
    member = make_member(LOWEST_DISCORD_ID + 42, guild)
    guild.get_member.return_value = member
    ctx = make_ctx(guild, member)
    lookup = AsyncMock(return_value=545640)
    inat_ref, guild_member = await resolve_user_context(
        ctx, None, default_user=member, user_config_lookup=lookup
    )
    assert inat_ref == 545640
    assert guild_member is member


@pytest.mark.asyncio(loop_scope="session")
async def test_resolve_user_context_reverse_member_lookup():
    guild = make_guild()
    member = make_member(LOWEST_DISCORD_ID + 42, guild)
    ctx = make_ctx(guild)
    finder = AsyncMock(return_value=member)
    inat_ref, guild_member = await resolve_user_context(
        ctx,
        12345,
        user_config_lookup=AsyncMock(return_value=None),
        find_member_by_inat_id=finder,
    )
    assert inat_ref == 12345
    assert guild_member is member
    finder.assert_awaited_once_with(guild, 12345)


@pytest.mark.asyncio(loop_scope="session")
async def test_convert_member_me():
    ctx = make_ctx()
    author = MagicMock(spec=discord.Member)
    ctx.author = author
    assert await convert_member(ctx, "me") is author


@pytest.mark.asyncio(loop_scope="session")
async def test_convert_member_requires_guild():
    ctx = make_ctx(guild=None)
    with pytest.raises(MemberLookupError):
        await convert_member(ctx, "someone")


@pytest.mark.asyncio(loop_scope="session")
async def test_convert_member_not_found():
    guild = make_guild()
    ctx = make_ctx(guild)
    with patch("dronefly.discord.users.find_member", AsyncMock(return_value=None)):
        with pytest.raises(MemberLookupError):
            await convert_member(ctx, "someone")


@pytest.mark.asyncio(loop_scope="session")
async def test_find_member_without_guild():
    assert await find_member(make_ctx(guild=None), "someone") is None


@pytest.mark.asyncio(loop_scope="session")
async def test_find_member_prefix_match_from_cached_messages():
    guild = make_guild()
    member = make_member(LOWEST_DISCORD_ID + 42, guild)
    member.name = "syntheticbee"
    member.nick = "benarmstrong"
    member.bot = False
    guild.get_member.return_value = member
    message = SimpleNamespace(author=member, guild=guild)
    ctx = make_ctx(guild)
    ctx.bot.cached_messages = [message]

    converter = MagicMock()
    converter.return_value.convert = AsyncMock(
        side_effect=dpy_commands.BadArgument("no match")
    )
    with patch("dronefly.discord.users.dpy_commands.MemberConverter", converter):
        assert await find_member(ctx, "syn") is member
        assert await find_member(ctx, "ben") is member


@pytest.mark.asyncio(loop_scope="session")
async def test_find_member_no_match_returns_none():
    guild = make_guild()
    ctx = make_ctx(guild)
    converter = MagicMock()
    converter.return_value.convert = AsyncMock(
        side_effect=dpy_commands.BadArgument("no match")
    )
    with patch("dronefly.discord.users.dpy_commands.MemberConverter", converter):
        assert await find_member(ctx, "nobody") is None
