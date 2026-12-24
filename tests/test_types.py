# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared types: secrets stay hidden, derived properties, error kinds."""

import pytest

from fakes import make_server_check
from nc_voice import types as t

SECRET = "s3cr3t-value"


@pytest.mark.parametrize("obj", [
    t.Credentials("https://nc", "alice", SECRET, "alice"),
    t.LoginStart("https://nc/login", "https://nc/poll", SECRET),
    t.LoginResult("https://nc", "alice", SECRET),
])
def test_repr_and_str_hide_secrets(obj):
    for text in (repr(obj), str(obj), f"{obj}", f"{[obj]}"):
        assert SECRET not in text
        assert "***" in text


def test_server_check_ok():
    assert make_server_check().ok
    assert not make_server_check(assistant_enabled=False).ok
    assert not make_server_check(missing=[t.ServerPart.TEXT_TO_SPEECH]).ok


@pytest.mark.parametrize("cls, kind", [
    (t.AuthError, t.ErrorKind.AUTH),
    (t.TLSError, t.ErrorKind.TLS),
    (t.NetworkError, t.ErrorKind.NETWORK),
    (t.ServerError, t.ErrorKind.SERVER),
    (t.ServerBusyError, t.ErrorKind.SERVER_BUSY),
    (t.GenerationTimeout, t.ErrorKind.TIMEOUT),
    (t.ProtocolError, t.ErrorKind.PROTOCOL),
    (t.TaskFailedError, t.ErrorKind.TASK_FAILED),
    (t.AssistantDisabledError, t.ErrorKind.ASSISTANT_DISABLED),
    (t.KeyringError, t.ErrorKind.KEYRING),
    (t.NotLoggedInError, t.ErrorKind.NOT_LOGGED_IN),
    (t.LoginExpiredError, t.ErrorKind.LOGIN_EXPIRED),
])
def test_exception_kinds(cls, kind):
    exc = cls("what happened", status=418, code="some_code")
    assert isinstance(exc, t.NCError)
    assert (exc.kind, exc.detail, exc.status, exc.code) == (kind, "what happened", 418, "some_code")


def test_missing_parts_error_names_the_parts():
    exc = t.MissingPartsError((t.ServerPart.TEXT_TO_SPEECH,))
    assert exc.kind is t.ErrorKind.MISSING_PARTS
    assert exc.missing == (t.ServerPart.TEXT_TO_SPEECH,)
    assert exc.detail == "core:text2speech"


def test_settings_has_account_needs_all_three_fields():
    assert t.Settings(server="https://nc", login_name="a", user_id="a").has_account
    assert not t.Settings().has_account
    assert not t.Settings(server="https://nc", login_name="a").has_account
    assert not t.Settings(server="", login_name="a", user_id="a").has_account
