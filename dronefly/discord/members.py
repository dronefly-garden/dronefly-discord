"""Discord-only event membership reporting helpers (no Red dependency).

Config/storage access is supplied by the caller: role ids and user records are
passed in, so this works for a Red `Config` adapter or any other backend.
"""

from dataclasses import dataclass, field
from typing import Any, Optional

import discord

from dronefly.core.formatters.generic import format_user_link
from pyinaturalist.models import User


class EventFilterError(LookupError):
    """Raised when an event filter (role/menu message) is invalid or unavailable."""


@dataclass
class EventFilters:
    """Role/menu-message filters for an event user list."""

    roles: list = field(default_factory=list)
    emoji: Optional[str] = None
    message: Optional[discord.Message] = None


@dataclass
class EventInfo:
    """Team and project-id mappings derived from configured event projects."""

    team_roles: list = field(default_factory=list)
    team_abbrevs: list = field(default_factory=list)
    team_emojis: list = field(default_factory=list)
    event_project_ids: dict = field(default_factory=dict)
    main_event_project_ids: dict = field(default_factory=dict)
    project_id: int = 0


def event_projects_from_workspace_bundle(
    bundle,
    *,
    workspace_scope_key: tuple[str, str] | None = ("workspace", "global"),
) -> dict[str, dict]:
    """Project schema v5 event scopes into the legacy event_projects shape.

    In schema v5 an event is a scope owned by a workspace (relation
    ``owns_event``), with:

    - ``kind="event"`` alias rows on the event scope (e.g. ``ever``)
    - ``inat_project_id``, ``main``, ``emoji`` as scoped settings
    - ``role`` / ``teams`` as scoped settings (Discord role bindings and
      team lists, kept lossless from Red)

    This helper projects those records into the `{abbrev: cfg}` dict that
    the Discord helpers (event_info, resolve_event_filters,
    MembershipReporter) and the query layer consume, with
    `cfg["project_id"] == cfg["inat_project_id"]` and `cfg["teams"]` as the
    comma-joined string those callers historically expect.

    `workspace_scope_key` selects which workspace's events to return; when
    None, events from every workspace are included (first writer wins per
    abbreviation).
    """
    from dronefly.core.models.workspace import ScopeKey

    owns_event_links = [
        link
        for link in bundle.links
        if link.relation == "owns_event" and link.target_scope_key
    ]
    event_scope_keys: list[ScopeKey] = []
    for link in owns_event_links:
        if (
            workspace_scope_key is not None
            and link.source_scope_key != workspace_scope_key
        ):
            continue
        if link.target_scope_key not in event_scope_keys:
            event_scope_keys.append(link.target_scope_key)

    # Fallback: any scope in the "event" namespace if no owns_event links
    if not event_scope_keys:
        for scope in bundle.scopes:
            if scope.namespace != "event":
                continue
            key: ScopeKey = (scope.namespace, scope.key)
            if workspace_scope_key is not None and not key[1].startswith(
                f"{workspace_scope_key[1]}:"
            ):
                # Still include if the workspace id matches the event's
                # server prefix, otherwise skip
                if ":" in key[1] and key[1].split(":", 1)[0] != workspace_scope_key[1]:
                    continue
            event_scope_keys.append(key)

    settings_by_scope: dict[ScopeKey, dict[str, Any]] = {}
    for setting in bundle.settings:
        if setting.scope_key is None:
            continue
        settings_by_scope.setdefault(setting.scope_key, {})[
            setting.name
        ] = setting.value

    aliases_by_scope: dict[ScopeKey, list] = {}
    for alias in bundle.aliases:
        if alias.scope_key is None or alias.kind != "event":
            continue
        aliases_by_scope.setdefault(alias.scope_key, []).append(alias)

    result: dict[str, dict] = {}
    for event_key in event_scope_keys:
        settings = settings_by_scope.get(event_key, {})
        project_id = settings.get("inat_project_id")
        if project_id is None:
            # Fall back to the alias target_id (set from inat_project_id on import)
            alias_records = aliases_by_scope.get(event_key, [])
            if alias_records and alias_records[0].target_id is not None:
                project_id = alias_records[0].target_id
        teams_value = settings.get("teams")
        if isinstance(teams_value, (list, tuple)):
            teams = ",".join(str(t) for t in teams_value)
        elif teams_value is None:
            teams = ""
        else:
            teams = str(teams_value)
        cfg: dict[str, Any] = {
            "project_id": int(project_id) if project_id is not None else 0,
            "main": bool(settings.get("main", False)),
            "teams": teams,
            "role": settings.get("role"),
            "emoji": settings.get("emoji"),
            "message": settings.get("message"),
        }
        for alias_record in aliases_by_scope.get(event_key, []):
            result.setdefault(alias_record.alias, cfg)
    return result


def _normalize_event_projects_for_legacy(event_projects: dict) -> dict[str, dict]:
    """Coerce a possibly schema-v5-shaped event_projects dict to legacy cfg.

    Accepts entries with either `project_id` (legacy) or `inat_project_id`
    (schema v5), and `teams` as list or comma string.
    """
    normalized: dict[str, dict] = {}
    for abbrev, cfg in (event_projects or {}).items():
        if not isinstance(cfg, dict):
            continue
        project_id = cfg.get("project_id")
        if project_id is None:
            project_id = cfg.get("inat_project_id", 0)
        try:
            project_id_int = int(project_id) if project_id is not None else 0
        except (TypeError, ValueError):
            project_id_int = 0
        teams_value = cfg.get("teams")
        if isinstance(teams_value, (list, tuple)):
            teams = ",".join(str(t) for t in teams_value)
        elif teams_value is None:
            teams = ""
        else:
            teams = str(teams_value)
        normalized[abbrev] = {
            "project_id": project_id_int,
            "main": bool(cfg.get("main", False)),
            "teams": teams,
            "role": cfg.get("role"),
            "emoji": cfg.get("emoji"),
            "message": cfg.get("message"),
        }
    return normalized


def event_info(guild, abbrev, event_projects: dict) -> EventInfo:
    """Resolve team roles/emojis and project id mappings for an event.

    `event_projects` may be in either the legacy `{abbrev: {project_id,
    main, teams( str), role, emoji, message}}` shape or the schema v5
    `{abbrev: {inat_project_id, main, teams(list|str), role, emoji, message}}`
    shape; both are normalized internally.
    """
    event_projects = _normalize_event_projects_for_legacy(event_projects)
    info = EventInfo()
    info.main_event_project_ids = {
        int(event_projects[prj_abbrev]["project_id"]): prj_abbrev
        for prj_abbrev in event_projects
        if event_projects[prj_abbrev]["main"]
        and int(event_projects[prj_abbrev]["project_id"])
    }

    if abbrev in event_projects:
        prj = event_projects[abbrev]
        prj_id = int(prj["project_id"])
        info.project_id = prj_id
        team_abbrevs = []
        if prj_id:
            info.event_project_ids[prj_id] = abbrev
            teams = prj["teams"]
            team_abbrevs = teams.split(",") if teams else []
        info.team_abbrevs = team_abbrevs
        for team_abbrev in team_abbrevs:
            if team_abbrev in event_projects:
                prj = event_projects[team_abbrev]
                team_id = int(prj["project_id"])
                info.event_project_ids[team_id] = team_abbrev
                team_role_id = prj["role"]
                team_role = next(
                    (role for role in guild.roles if role.id == team_role_id), None
                )
                if team_role:
                    info.team_roles.append(team_role)
                emoji = prj.get("emoji")
                if emoji:
                    info.team_emojis.append(emoji)
    else:
        info.event_project_ids = dict(info.main_event_project_ids)

    return info


def known_user_ids_by_inat_id(all_users: dict, guild_id: int) -> dict:
    """Map iNat user id -> Discord user ids registered in this guild."""
    known = {}
    for discord_user_id, user_config in all_users.items():
        inat_user_id = user_config.get("inat_user_id")
        if inat_user_id and guild_id in (user_config.get("known_in") or []):
            known.setdefault(inat_user_id, []).append(discord_user_id)
    return known


def abbrevs_for_user(user_id: int, event_project_ids: dict, projects: dict) -> list:
    """Return event abbrevs whose project includes the iNat user."""
    return [
        event_project_ids[int(project_id)]
        for project_id in projects
        if user_id in projects[int(project_id)].observed_by_ids()
    ]


async def collect_menu_reactions(message, event_emojis: list) -> dict:
    """Map Discord user id -> event emojis they reacted with on the menu message."""
    reactions_by_user = {}
    if not message:
        return reactions_by_user
    for reaction in message.reactions:
        emoji = str(reaction.emoji)
        if emoji in event_emojis:
            async for user in reaction.users():
                if not user.bot:
                    reactions_by_user.setdefault(user.id, []).append(emoji)
    return reactions_by_user


async def resolve_event_filters(
    ctx,
    abbrev,
    *,
    active_role_id=None,
    inactive_role_id=None,
    event_projects: dict,
) -> EventFilters:
    """Resolve roles/emoji/menu message used to filter an event user list.

    Role ids are supplied by the caller (e.g. from a Red guild config).
    `event_projects` may be in the legacy or schema v5 shape; it is
    normalized internally.
    """
    event_projects = _normalize_event_projects_for_legacy(event_projects)
    filter_roles = []
    filter_role_ids = None
    filter_message = None
    clean_prefix = getattr(ctx, "clean_prefix", "")
    if abbrev:
        if abbrev in ["active", "inactive"]:
            filter_role_ids = (
                [active_role_id] if abbrev == "active" else [inactive_role_id]
            )
            if not filter_role_ids:
                raise EventFilterError(
                    f"The {abbrev} role is undefined. "
                    f"To set it, use: `{clean_prefix}inat set {abbrev}`"
                )
        elif abbrev in event_projects:
            filter_role_ids = event_projects[abbrev]["role"]
            if filter_role_ids and not isinstance(filter_role_ids, list):
                filter_role_ids = [filter_role_ids]
        else:
            raise EventFilterError(
                "That event doesn't exist."
                f" To create it, use: `{clean_prefix}inat set event`"
            )

    if filter_role_ids:
        filter_roles = [role for role in ctx.guild.roles if role.id in filter_role_ids]
        if len(filter_roles) < len(filter_role_ids):
            role_mentions = [f"<@&{role_id}" for role_id in filter_role_ids]
            raise EventFilterError(
                f"One or more defined roles for `{abbrev}` "
                f"don't exist: {' ,'.join(role_mentions)}. "
                "To clear all roles for the event, use: "
                f"`{clean_prefix}inat set event role None`"
            )

    filter_emoji = None
    project = event_projects.get(abbrev) if abbrev else None
    if project:
        message = project.get("message")
        if message:
            filter_emoji = project.get("emoji")
            if not filter_emoji:
                raise EventFilterError(
                    f"Project {abbrev} has a menu message but no emoji."  # nosec B608
                    f" To update it, use: `{clean_prefix}inat set event`"
                )
            try:
                channel_id, message_id = message.split("-")
                channel = ctx.guild.get_channel(int(channel_id))
                filter_message = await channel.fetch_message(int(message_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                raise EventFilterError(
                    f"Project {abbrev} menu message can't be fetched."  # nosec B608
                    f" To update it, use: `{clean_prefix}inat set event`"
                ) from None

    return EventFilters(roles=filter_roles, emoji=filter_emoji, message=filter_message)


class MembershipReporter:
    """Reconcile Discord roles/reactions with event project membership.

    Produces the matching/non-matching user lines for an event user list.
    All storage access is injected by the caller.
    """

    def __init__(
        self,
        *,
        guild: discord.Guild,
        abbrev: Optional[str],
        event_projects: dict,
        filters: EventFilters,
        info: EventInfo,
        projects: dict,
        all_users: dict,
        get_discord_user,
        fetch_inat_user=None,
        cached_inat_user_ids: Optional[set] = None,
        members_intent: bool = True,
    ):
        # Without the Guild Members intent the member cache is empty, so a user
        # who is absent from it may be in the server or may have left: we cannot
        # tell. Then the report must not claim they left (:wave:), only show the
        # id and iNat user it does know.
        self.members_intent = members_intent
        self.guild = guild
        self.abbrev = abbrev
        self.event_projects = _normalize_event_projects_for_legacy(event_projects)
        self.filters = filters
        self.info = info
        self.projects = projects
        self.all_users = all_users
        self.get_discord_user = get_discord_user
        self.fetch_inat_user = fetch_inat_user
        self.cached_inat_user_ids = cached_inat_user_ids or set()
        self.known_user_ids_by_inat_id = known_user_ids_by_inat_id(all_users, guild.id)
        self.menu_reactions_by_user: dict = {}

    def _get_member_roles(self, discord_id: int) -> list:
        member = self.guild.get_member(discord_id)
        return member.roles if member else []

    def _check_roles_and_reactions(self, discord_user_id: int, discord_member=None):
        response = ""
        has_opposite_team_role = False
        reaction_mismatch = False
        filter_roles = self.filters.roles
        team_roles = self.info.team_roles
        # i.e. only members can have roles
        if filter_roles and discord_member:
            for role in [*filter_roles, *team_roles]:
                if role in discord_member.roles:
                    response += f" {role.mention}"
                    if role in team_roles:
                        has_opposite_team_role = True
        # i.e. only users can react
        if self.filters.message:
            reaction_emojis = self.menu_reactions_by_user.get(discord_user_id)
            if reaction_emojis:
                response += " " + " ".join(reaction_emojis)
                reaction_mismatch = reaction_emojis != [self.filters.emoji]
            else:
                reaction_mismatch = True
        return (response, has_opposite_team_role, reaction_mismatch)

    def _formatted_user(self, dmember, iuser=None, project_abbrevs: list = []) -> str:
        is_member = False
        if dmember:
            is_member = isinstance(dmember, discord.Member)
            if is_member or isinstance(dmember, discord.User):
                discord_user_id = dmember.id
                user_is = f"`{dmember.id}` {dmember.mention} is "
            else:
                discord_user_id = dmember
                # :wave: says the user has left the server; only say it when the
                # member cache is authoritative (see __init__).
                wave = ":wave: " if self.members_intent else ""
                user_is = f"{wave}`{dmember}` is "
        else:
            user_is = ":ghost: *unknown user* is "
        if isinstance(iuser, User):
            inat_user_id = iuser.id
            profile_link = format_user_link(iuser)
        elif iuser:
            inat_user_id = iuser
            profile_link = f"[{iuser}](https://www.inaturalist.org/people/{iuser})"
        else:
            inat_user_id = None
            if is_member:
                profile_link = "not added in this server"
            else:
                profile_link = "not a member of this server"
            user_is = ":grey_question: " + user_is
        response = f"{user_is}{profile_link}"
        discord_user_ids = [*self.known_user_ids_by_inat_id.get(inat_user_id, [])]
        if len(discord_user_ids) > 1:
            if discord_user_id in discord_user_ids:
                discord_user_ids.remove(discord_user_id)
            response += " alt:"
            for alt_id in discord_user_ids:
                response += f" <@{alt_id}>"
                alt = self.guild.get_member(alt_id)
                if alt and self.filters.roles:
                    all_roles = [*self.filters.roles, *self.info.team_roles]
                    for role in alt.roles:
                        if role in all_roles:
                            response += " " + role.mention
        response += "\n"
        if project_abbrevs:
            response += f"{' '.join(project_abbrevs)}"
        return response

    async def match_members(self, member_pairs) -> tuple[list, list]:
        """Return (matching_names, non_matching_names) for the event user list.

        `member_pairs` is an async iterator of (discord member/user/id, iNat user)
        for every Discord user known to the config backend.
        """
        self.menu_reactions_by_user = await collect_menu_reactions(
            self.filters.message, [self.filters.emoji, *self.info.team_emojis]
        )

        event_user_ids = []
        if self.abbrev in self.event_projects:
            prj = self.event_projects[self.abbrev]
            prj_id = int(prj["project_id"])
            if prj_id:
                event_user_ids = self.projects[prj_id].observed_by_ids()

        checked_user_ids = []
        known_inat_user_ids_in_event = []
        matching_names = []
        non_matching_names = []

        # First pass: Discord members known to the config backend in this server.
        async for dmember, iuser in member_pairs:
            project_abbrevs = abbrevs_for_user(
                iuser.id, self.info.event_project_ids, self.projects
            )
            # Candidacy for event project membership is based on one of:
            # 1. no project abbreviation (list all users)
            # 2. user is in the event project
            # 3. the member holds an event role
            # 4. the member has reacted to the menu to join the event
            is_member = isinstance(dmember, discord.Member)
            is_user = is_member or isinstance(dmember, discord.User)
            _discord_user_id = dmember.id if is_user else dmember
            candidate = (
                not self.abbrev
                or self.abbrev in project_abbrevs
                or (
                    is_member
                    and (
                        set(self.filters.roles).intersection(dmember.roles)
                        or (
                            self.filters.message
                            and dmember.id in self.menu_reactions_by_user
                            and self.filters.emoji
                            in self.menu_reactions_by_user[dmember.id]
                        )
                    )
                )
            )
            checked_user_ids.append(_discord_user_id)
            if not candidate:
                continue

            inat_user_id = iuser.id if isinstance(iuser, User) else iuser
            known_inat_user_ids_in_event.append(inat_user_id)

            line = self._formatted_user(
                dmember or _discord_user_id, iuser, project_abbrevs
            )
            if is_member:
                (
                    roles_and_reactions,
                    has_opposite_team_role,
                    reaction_mismatch,
                ) = self._check_roles_and_reactions(dmember.id, dmember)
                line += roles_and_reactions
            # Partition into those whose role and reactions match the event they
            # signed up for vs. those needing attention from a project admin.
            if self.filters.roles or self.filters.message:
                if is_member:
                    known_discord_user_ids = self.known_user_ids_by_inat_id.get(
                        inat_user_id
                    )
                    if known_discord_user_ids and len(known_discord_user_ids) > 1:
                        has_filter_roles = any(
                            set(self.filters.roles).intersection(
                                self._get_member_roles(alt)
                            )
                            for alt in known_discord_user_ids
                        )
                    else:
                        has_filter_roles = set(self.filters.roles).intersection(
                            dmember.roles
                        )
                else:
                    has_filter_roles = False
                event_membership_is_consistent = (
                    has_filter_roles
                    and self.abbrev in project_abbrevs
                    and self.abbrev not in self.info.team_abbrevs
                    and not has_opposite_team_role
                    and not reaction_mismatch
                )
            else:
                event_membership_is_consistent = is_member
            if event_membership_is_consistent:
                matching_names.append(line)
            else:
                non_matching_names.append(line)

        # Second pass: event project members that were not candidates above.
        unchecked_inat_user_ids = [
            inat_id
            for inat_id in event_user_ids
            if inat_id not in known_inat_user_ids_in_event
        ]
        for inat_user_id in unchecked_inat_user_ids:
            inat_user = None
            # Only look up users already cached by the caller; others are linked
            # by iNat user id so the report stays fast.
            if (
                self.fetch_inat_user is not None
                and inat_user_id in self.cached_inat_user_ids
            ):
                inat_user = await self.fetch_inat_user(inat_user_id)
            project_abbrevs = abbrevs_for_user(
                inat_user_id, self.info.event_project_ids, self.projects
            )

            known_discord_user_ids = self.known_user_ids_by_inat_id.get(inat_user_id)
            if not known_discord_user_ids:
                # 1. Not known in this server (can show only iNat info)
                line = self._formatted_user(
                    None, inat_user or inat_user_id, project_abbrevs
                )
                non_matching_names.append(line)
                continue

            # 2. Known in this server, but not a server member
            for known_discord_user_id in known_discord_user_ids:
                if known_discord_user_id not in checked_user_ids:
                    checked_user_ids.append(known_discord_user_id)
                    discord_user = self.get_discord_user(known_discord_user_id)
                    line = ":ghost: " + self._formatted_user(
                        discord_user or known_discord_user_id,
                        inat_user or inat_user_id,
                        project_abbrevs,
                    )
            (
                roles_and_reactions,
                _has_opposite_team_role,
                _reaction_mismatch,
            ) = self._check_roles_and_reactions(known_discord_user_id, discord_user)
            line += roles_and_reactions
            non_matching_names.append(line)

        # Third pass: users who reacted to the menu or hold its role but whose
        # candidacy was not determined in either of the first two passes.
        reaction_user_ids = [
            user_id
            for user_id in self.menu_reactions_by_user
            if user_id not in checked_user_ids
        ]
        if self.filters.roles:
            role_user_ids = []
            for filter_role in self.filters.roles:
                for member in filter_role.members:
                    if (
                        member.id not in checked_user_ids
                        and member.id not in role_user_ids
                    ):
                        role_user_ids.append(member.id)
            candidate_user_ids = set(reaction_user_ids).union(role_user_ids)
        else:
            candidate_user_ids = reaction_user_ids
        for discord_user_id in candidate_user_ids:
            discord_user = self.get_discord_user(discord_user_id)
            discord_member = self.guild.get_member(discord_user_id)
            user = discord_member or discord_user or discord_user_id
            line = self._formatted_user(user)
            if discord_member:
                (
                    roles_and_reactions,
                    _has_opposite_team_role,
                    _reaction_mismatch,
                ) = self._check_roles_and_reactions(discord_user_id, discord_member)
                line += roles_and_reactions
                non_matching_names.insert(0, line)
            else:
                non_matching_names.append(line)

        return (matching_names, non_matching_names)
