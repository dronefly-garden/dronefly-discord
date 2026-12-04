"""Format user settings for display (no Red dependency).

Pure data-in / string-out helpers; all config/storage access is done by the
caller, so this works for a Red `Config` adapter or any other backend.
"""

from typing import Optional

USER_SETTINGS_NAMES = ("known", "server", "home", "lang")


def build_settings(
    *,
    known_all: bool = False,
    server: Optional[str] = None,
    home: Optional[str] = None,
    lang: Optional[str] = None,
) -> dict:
    """Build a settings dict consumed by `format_user_settings`."""
    return {
        "known_all": bool(known_all),
        "server": server,
        "home": home,
        "lang": lang,
    }


def format_user_settings(
    settings: dict,
    *,
    setting: str = "all",
    home_server_name: str = "none",
    home_place: Optional[dict] = None,
) -> list[str]:
    """Return the formatted settings lines for one setting or all.

    Settings keys (see `build_settings`):
    - `known_all`: bool
    - `server`: Discord server id as a string, or None
    - `home`: iNat place id as a string, or None
    - `lang`: language code as a string, or None

    `home_server_name`: resolved display name for the home server.
    `home_place`: {"display_name", "url"} for the home place, or None if unset.
    """
    if setting != "all" and setting not in USER_SETTINGS_NAMES:
        return [f"Unknown setting: {setting}"]

    lines: list[str] = []
    if setting in ["all", "known"]:
        lines.append(f"known: {settings.get('known_all', False)}")
    if setting in ["all", "server"]:
        lines.append(f"server: {home_server_name}")
    if setting in ["all", "home"]:
        home_id = settings.get("home")
        if home_id:
            if home_place:
                lines.append(
                    f"home: {home_place['display_name']} (<{home_place['url']}>)"
                )
            else:
                lines.append(f"Non-existent place ({home_id})")
        else:
            lines.append("home: none")
    if setting in ["all", "lang"]:
        lang = settings.get("lang")
        lines.append(f"lang: {lang.lower() if lang else 'none'}")
    return lines
