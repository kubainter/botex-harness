# SPDX-License-Identifier: Apache-2.0

# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)

"""Direct characterization tests for botex/server/i18n.py CLI localization."""

from __future__ import annotations


import string


import pytest


from botex.server import i18n


@pytest.fixture(autouse=True)
def restore_active_language():

    original = i18n.get_language()

    yield

    i18n.set_language(original)


def _placeholder_names(text: str) -> set[str]:

    return {
        field_name
        for _literal, field_name, _format_spec, _conversion in string.Formatter().parse(text)
        if field_name is not None
    }


def test_en_and_pl_message_keys_are_in_parity():

    en_keys = set(i18n.M["en"])

    pl_keys = set(i18n.M["pl"])

    assert en_keys == pl_keys, (
        f"en-only keys: {sorted(en_keys - pl_keys)}; pl-only keys: {sorted(pl_keys - en_keys)}"
    )


def test_en_and_pl_format_placeholders_are_in_parity():

    for key in i18n.M["en"]:
        en_placeholders = _placeholder_names(i18n.M["en"][key])

        pl_placeholders = _placeholder_names(i18n.M["pl"][key])

        assert en_placeholders == pl_placeholders, (
            f"{key}: en placeholders {sorted(en_placeholders)} != "
            f"pl placeholders {sorted(pl_placeholders)}"
        )


def test_detect_language_uses_locale_then_lang_fallback(monkeypatch):

    monkeypatch.delenv("LANG", raising=False)

    monkeypatch.setattr(i18n.locale, "getlocale", lambda: ("pl_PL", "UTF-8"))

    assert i18n.detect_language() == "pl"

    monkeypatch.setattr(i18n.locale, "getlocale", lambda: ("en_US", "UTF-8"))

    assert i18n.detect_language() == "en"

    def raise_value_error():

        raise ValueError("locale unavailable")

    monkeypatch.setattr(i18n.locale, "getlocale", raise_value_error)

    monkeypatch.setenv("LANG", "pl_UTF-8")

    assert i18n.detect_language() == "pl"

    monkeypatch.setattr(i18n.locale, "getlocale", lambda: (None, None))

    monkeypatch.delenv("LANG", raising=False)

    assert i18n.detect_language() == "en"


def test_init_language_env_override_unsupported_fallback_and_auto(monkeypatch):

    monkeypatch.setenv("BOTEX_LANG", "pl")

    assert i18n.init_language(setting="en") == "pl"

    assert i18n.get_language() == "pl"

    monkeypatch.setenv("BOTEX_LANG", "de")

    assert i18n.init_language(setting="pl") == "en"

    assert i18n.get_language() == "en"

    monkeypatch.delenv("BOTEX_LANG", raising=False)

    monkeypatch.setattr(i18n, "detect_language", lambda: "pl")

    assert i18n.init_language(setting="auto") == "pl"

    assert i18n.get_language() == "pl"


def test_set_and_get_language_accept_supported_and_reject_unsupported():

    assert i18n.set_language("pl") is True

    assert i18n.get_language() == "pl"

    assert i18n.set_language("en") is True

    assert i18n.get_language() == "en"

    assert i18n.set_language("fr") is False

    assert i18n.get_language() == "en"


def test_t_uses_active_language_formats_kwargs_and_falls_back(monkeypatch):

    assert i18n.set_language("pl") is True

    path = "C:/workspace/project"

    polish = i18n.t("ws.set", path=path)

    assert polish == i18n.M["pl"]["ws.set"].format(path=path)

    assert polish != i18n.M["en"]["ws.set"].format(path=path)

    fallback_key = "test.unit.en_fallback"

    monkeypatch.setitem(i18n.M["en"], fallback_key, "English fallback for {name}")

    monkeypatch.delitem(i18n.M["pl"], fallback_key, raising=False)

    assert i18n.t(fallback_key, name="Worker") == "English fallback for Worker"

    unknown_key = "test.unit.unknown"

    assert i18n.t(unknown_key) == unknown_key
