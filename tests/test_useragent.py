import http.server
import threading

import pytest

from antigravity_login import useragent


def test_user_agent_shape_matches_official_client(monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_IDE_VERSION", "1.23.2")
    ua = useragent.antigravity_user_agent()
    assert ua.startswith("antigravity/1.23.2 ")
    os_label, arch = ua.split(" ", 1)[1].split("/")
    assert os_label in {"darwin", "windows", "linux"}
    assert arch in {"arm64", "amd64"}


def test_ide_version_defaults_and_env_override(monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_IDE_VERSION", raising=False)
    monkeypatch.delenv("GOOGLE_ANTIGRAVITY_IDE_VERSION", raising=False)
    assert useragent.get_ide_version() == useragent.DEFAULT_IDE_VERSION

    monkeypatch.setenv("ANTIGRAVITY_IDE_VERSION", "2.0.0")
    assert useragent.get_ide_version() == "2.0.0"
    assert useragent.antigravity_user_agent().startswith("antigravity/2.0.0 ")


def test_explicit_version_wins_over_env(monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_IDE_VERSION", "2.0.0")
    assert useragent.antigravity_user_agent(version="9.9.9").startswith("antigravity/9.9.9 ")