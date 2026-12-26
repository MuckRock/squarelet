# Standard Library
import runpy


def test_sesame_salt_is_read_from_the_environment(monkeypatch):
    """Outstanding autologin links can be cancelled without a deploy"""
    monkeypatch.setenv("SESAME_SALT", "rotated")
    settings = runpy.run_module("config.settings.base")
    assert settings["SESAME_SALT"] == "rotated"
