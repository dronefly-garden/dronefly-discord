"""Tests for Discord event membership reporting helpers."""

# pylint: disable=missing-function-docstring,redefined-outer-name
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest
from pyinaturalist.models import User as INatUser

from dronefly.core.models.project import UserProject
from dronefly.discord.members import (
    EventFilterError,
    EventFilters,
    MembershipReporter,
    abbrevs_for_user,
    collect_menu_reactions,
    event_info,
    event_projects_from_workspace_bundle,
    known_user_ids_by_inat_id,
    resolve_event_filters,
)


def make_member(member_id, guild, name="member", nick=None, roles=None):
    member = MagicMock(spec=discord.Member)
    member.id = member_id
    member.guild = guild
    member.name = name
    member.nick = nick
    member.roles = roles or []
    member.mention = f"<@{member_id}>"
    return member


def make_guild(guild_id=1234, roles=None):
    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.roles = roles or []
    guild.get_member.side_effect = lambda mid: next(
        (m for m in guild.roles if m.id == mid), None
    )
    guild.get_channel.return_value = None
    return guild


def make_project(observed_ids):
    project = MagicMock(spec=UserProject)
    project.observed_by_ids.return_value = list(observed_ids)
    return project


@pytest.fixture
def guild():
    return make_guild()


@pytest.fixture
def event_projects():
    return {
        "ever": {
            "project_id": 0,
            "main": True,
            "teams": "",
            "role": None,
            "emoji": None,
            "message": None,
        },
        "2026": {
            "project_id": 226845,
            "main": True,
            "teams": "team-a",
            "role": 777,
            "emoji": ":trophy:",
            "message": "100-200",
        },
        "team-a": {
            "project_id": 226846,
            "main": False,
            "teams": "",
            "role": 778,
            "emoji": None,
            "message": None,
        },
    }


def test_event_info_main_only(guild, event_projects):
    info = event_info(guild, None, event_projects)
    assert info.project_id == 0
    # Note: project_id 0 is falsy, so `ever` is excluded (matches bot behavior).
    assert info.main_event_project_ids == {226845: "2026"}
    assert info.event_project_ids == {226845: "2026"}


def test_event_info_with_event(guild, event_projects):
    role = MagicMock()
    role.id = 778  # team-a project's role id
    guild.roles = [role]
    info = event_info(guild, "2026", event_projects)
    assert info.project_id == 226845
    assert info.event_project_ids == {226845: "2026", 226846: "team-a"}
    assert info.team_abbrevs == ["team-a"]
    assert 778 in [r.id for r in info.team_roles]
    # team_emojis only collects team project emojis (team-a), not the event's own.
    assert info.team_emojis == []


def test_event_info_accepts_schema_v5_shape(guild):
    """Schema v5 entries use inat_project_id and teams as a list."""
    role = MagicMock()
    role.id = 778
    guild.roles = [role]
    v5_projects = {
        "ever": {
            "inat_project_id": 29487,
            "main": True,
            "teams": [],
            "role": None,
            "emoji": "🦆",
        },
        "2026": {
            "inat_project_id": 226845,
            "main": True,
            "teams": ["team-a"],
            "role": 777,
            "emoji": ":trophy:",
        },
        "team-a": {
            "inat_project_id": 226846,
            "main": False,
            "teams": [],
            "role": 778,
            "emoji": None,
        },
    }
    info = event_info(guild, "2026", v5_projects)
    assert info.project_id == 226845
    assert info.event_project_ids == {226845: "2026", 226846: "team-a"}
    assert info.main_event_project_ids == {29487: "ever", 226845: "2026"}
    assert info.team_abbrevs == ["team-a"]


def test_event_projects_from_workspace_bundle(guild, tmp_path):
    """Project a WorkspaceBundle (schema v5) into the legacy dict shape."""
    from dronefly.core.models.workspace import (
        ScopeLinkRecord,
        ScopeRecord,
        ScopedAliasRecord,
        ScopedSettingRecord,
        ScopeKey,
    )
    from dronefly.core.workspace.db import server_event_scope_key

    ws_key: ScopeKey = ("workspace", "1234")
    ev1_key = server_event_scope_key("1234", "1")  # ("event", "1234:1")
    ev2_key = server_event_scope_key("1234", "2")

    class FakeBundle:
        scopes = [
            ScopeRecord(namespace="workspace", key="1234"),
            ScopeRecord(namespace="event", key="1234:1"),
            ScopeRecord(namespace="event", key="1234:2"),
        ]
        links = [
            ScopeLinkRecord(
                source_scope_key=ws_key, target_scope_key=ev1_key, relation="owns_event"
            ),
            ScopeLinkRecord(
                source_scope_key=ws_key, target_scope_key=ev2_key, relation="owns_event"
            ),
        ]
        settings = [
            ScopedSettingRecord(scope_key=ev1_key, name="inat_project_id", value=29487),
            ScopedSettingRecord(scope_key=ev1_key, name="main", value=True),
            ScopedSettingRecord(scope_key=ev1_key, name="emoji", value="🦆"),
            ScopedSettingRecord(
                scope_key=ev2_key, name="inat_project_id", value=226845
            ),
            ScopedSettingRecord(scope_key=ev2_key, name="main", value=True),
            ScopedSettingRecord(scope_key=ev2_key, name="teams", value=["team-a"]),
            ScopedSettingRecord(scope_key=ev2_key, name="role", value=777),
        ]
        aliases = [
            ScopedAliasRecord(
                scope_key=ev1_key, kind="event", alias="ever", target_id=29487
            ),
            ScopedAliasRecord(
                scope_key=ev2_key, kind="event", alias="2026", target_id=226845
            ),
        ]

    bundle = FakeBundle()
    result = event_projects_from_workspace_bundle(bundle, workspace_scope_key=ws_key)
    assert result["ever"]["project_id"] == 29487
    assert result["ever"]["main"] is True
    assert result["ever"]["emoji"] == "🦆"
    assert result["2026"]["project_id"] == 226845
    assert result["2026"]["teams"] == "team-a"
    assert result["2026"]["role"] == 777

    info = event_info(guild, "2026", result)
    assert info.project_id == 226845
    assert info.main_event_project_ids == {29487: "ever", 226845: "2026"}


def test_known_user_ids_by_inat_id(guild):
    all_users = {
        "10": {"inat_user_id": 545640, "known_in": [1234]},
        "11": {"inat_user_id": 545640, "known_in": []},
        "12": {"inat_user_id": 555472, "known_in": [1234]},
        "13": {"inat_user_id": None, "known_in": [1234]},
    }
    assert known_user_ids_by_inat_id(all_users, 1234) == {
        545640: ["10"],
        555472: ["12"],
    }


def test_abbrevs_for_user():
    projects = {
        226845: make_project({545640, 555472}),
        226846: make_project({545640}),
    }
    assert abbrevs_for_user(545640, {226845: "2026", 226846: "team-a"}, projects) == [
        "2026",
        "team-a",
    ]
    assert abbrevs_for_user(99999, {226845: "2026"}, projects) == []


@pytest.mark.asyncio(loop_scope="session")
async def test_collect_menu_reactions(guild):
    user_a = SimpleNamespace(id=10, bot=False)
    user_b = SimpleNamespace(id=11, bot=True)

    async def users_a():
        yield user_a
        yield user_b

    async def users_b():
        if False:
            yield

    reaction_a = MagicMock()
    reaction_a.emoji = ":trophy:"
    reaction_a.users = lambda: users_a()
    reaction_b = MagicMock()
    reaction_b.emoji = ":other:"
    reaction_b.users = lambda: users_b()
    message = MagicMock()
    message.reactions = [reaction_a, reaction_b]
    result = await collect_menu_reactions(message, [":trophy:"])
    assert result == {10: [":trophy:"]}


@pytest.mark.asyncio(loop_scope="session")
async def test_resolve_event_filters_active_role(guild):
    ctx = SimpleNamespace(guild=guild, clean_prefix=",")
    guild.roles = [make_member(500, guild, name="active", roles=[])]
    filters = await resolve_event_filters(
        ctx,
        "active",
        active_role_id=500,
        inactive_role_id=None,
        event_projects={},
    )
    assert len(filters.roles) == 1
    assert filters.roles[0].id == 500


@pytest.mark.asyncio(loop_scope="session")
async def test_resolve_event_filters_invalid_abbrev(guild):
    ctx = SimpleNamespace(guild=guild, clean_prefix=",")
    with pytest.raises(EventFilterError):
        await resolve_event_filters(
            ctx, "nope", active_role_id=None, inactive_role_id=None, event_projects={}
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_resolve_event_filters_menu_no_emoji(guild, event_projects):
    # Event project has a menu message but no emoji -> EventFilterError
    event_projects = dict(event_projects)
    event_projects["2026"] = {**event_projects["2026"], "emoji": None}
    ctx = SimpleNamespace(guild=guild, clean_prefix=",")
    with pytest.raises(EventFilterError):
        await resolve_event_filters(
            ctx,
            "2026",
            active_role_id=None,
            inactive_role_id=None,
            event_projects=event_projects,
        )


def make_reporter(guild, event_projects, filters=None, info=None, projects=None):
    filters = filters or EventFilters(roles=[], emoji=None, message=None)
    info = info or event_info(guild, None, event_projects)
    projects = projects or {}
    all_users = {}
    return MembershipReporter(
        guild=guild,
        abbrev=None,
        event_projects=event_projects,
        filters=filters,
        info=info,
        projects=projects,
        all_users=all_users,
        get_discord_user=lambda uid: None,
        fetch_inat_user=None,
        cached_inat_user_ids=set(),
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_match_members_all_match(guild, event_projects):
    member = make_member(10, guild)
    iuser = INatUser(id=545640, login="tester", name="Test User")

    async def pairs():
        yield (member, iuser)

    reporter = make_reporter(guild, event_projects)
    matching, non_matching = await reporter.match_members(pairs())
    assert matching == [
        "`10` <@10> is [Test User (tester)]"
        "(https://www.inaturalist.org/people/tester)\n"
    ]
    assert non_matching == []


@pytest.mark.asyncio(loop_scope="session")
async def test_match_members_event_project_discrepancy(guild, event_projects):
    # Member is a candidate (in the event project) but lacks the filter role,
    # so the report flags them as non-matching.
    member = make_member(10, guild)
    iuser = INatUser(id=545640, login="tester", name="Test User")
    projects = {226845: make_project({545640})}
    role = MagicMock()
    role.id = 777
    role.mention = "<@&777>"
    guild.roles = [role]

    async def pairs():
        yield (member, iuser)

    info = event_info(guild, "2026", event_projects)
    filters = EventFilters(roles=[role], emoji=None, message=None)
    reporter = MembershipReporter(
        guild=guild,
        abbrev="2026",
        event_projects=event_projects,
        filters=filters,
        info=info,
        projects=projects,
        all_users={},
        get_discord_user=lambda uid: None,
    )
    matching, non_matching = await reporter.match_members(pairs())
    assert matching == []
    assert "`10` <@10> is [Test User (tester)]" in non_matching[0]
    assert "2026" in non_matching[0]


def _non_cached_line(reporter_kwargs, guild, event_projects):
    iuser = INatUser(id=545640, login="tester", name="Test User")

    async def pairs():
        # What the cog yields for a known user the bot's member cache lacks.
        yield (10, iuser)

    reporter = make_reporter(guild, event_projects)
    for name, value in reporter_kwargs.items():
        setattr(reporter, name, value)
    return reporter, pairs


@pytest.mark.asyncio(loop_scope="session")
async def test_uncached_user_is_flagged_as_left_when_cache_is_authoritative(
    guild, event_projects
):
    reporter, pairs = _non_cached_line({}, guild, event_projects)
    matching, non_matching = await reporter.match_members(pairs())
    assert matching == []
    assert non_matching == [
        ":wave: `10` is [Test User (tester)](https://www.inaturalist.org/people/tester)\n"
    ]


@pytest.mark.asyncio(loop_scope="session")
async def test_uncached_user_is_not_flagged_as_left_without_members_intent(
    guild, event_projects
):
    """Without the intent we cannot tell "left" from "not cached": say nothing.

    The id and the iNat user are still reported, so the review loses only the
    membership claim.
    """
    reporter, pairs = _non_cached_line({"members_intent": False}, guild, event_projects)
    matching, non_matching = await reporter.match_members(pairs())
    assert matching == []
    assert non_matching == [
        "`10` is [Test User (tester)](https://www.inaturalist.org/people/tester)\n"
    ]
    assert ":wave:" not in non_matching[0]


def test_members_intent_defaults_to_authoritative_cache(guild, event_projects):
    assert make_reporter(guild, event_projects).members_intent is True
