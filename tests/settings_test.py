"""Tests for user settings formatting."""

# pylint: disable=missing-function-docstring,redefined-outer-name
import pytest

from dronefly.discord.settings import (
    USER_SETTINGS_NAMES,
    build_settings,
    format_user_settings,
)


@pytest.fixture
def settings():
    return build_settings(known_all=True, server="1234", home="97394", lang="EN")


def test_build_settings_defaults():
    settings = build_settings()
    assert settings == {
        "known_all": False,
        "server": None,
        "home": None,
        "lang": None,
    }


def test_settings_names():
    assert set(USER_SETTINGS_NAMES) == {"known", "server", "home", "lang"}


@pytest.mark.parametrize(
    "setting,expected",
    [
        ("all", ["known: True", "server: My Server", "home: none", "lang: en"]),
        ("known", ["known: True"]),
        ("server", ["server: My Server"]),
        ("home", ["home: none"]),
        ("lang", ["lang: en"]),
    ],
)
def test_format_single_and_all(settings, setting, expected):
    settings = {**settings, "home": None}
    lines = format_user_settings(
        settings, setting=setting, home_server_name="My Server", home_place=None
    )
    assert lines == expected


def test_format_empty_settings():
    settings = build_settings()
    lines = format_user_settings(settings, home_server_name="none")
    assert lines == ["known: False", "server: none", "home: none", "lang: none"]


def test_format_home_server_states(settings):
    assert format_user_settings(settings, setting="server") == ["server: none"]
    lines = format_user_settings(
        settings, setting="server", home_server_name="My Server"
    )
    assert lines == ["server: My Server"]
    lines = format_user_settings(
        settings, setting="server", home_server_name="Unknown Discord server #1234"
    )
    assert lines == ["server: Unknown Discord server #1234"]


def test_format_home_place_states(settings):
    place = {
        "display_name": "North America",
        "url": "https://www.inaturalist.org/places/97394",
    }
    lines = format_user_settings(settings, setting="home", home_place=place)
    assert lines == ["home: North America (<https://www.inaturalist.org/places/97394>)"]
    lines = format_user_settings(settings, setting="home", home_place=None)
    assert lines == ["Non-existent place (97394)"]


def test_format_home_no_place(settings):
    settings = {**settings, "home": None}
    lines = format_user_settings(settings, setting="home")
    assert lines == ["home: none"]


def test_format_unknown_setting(settings):
    lines = format_user_settings(settings, setting="bogus")
    assert lines == ["Unknown setting: bogus"]
