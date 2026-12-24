# SPDX-License-Identifier: AGPL-3.0-or-later
"""Login Flow v2, logout and AccountManager against the fake Nextcloud."""

from __future__ import annotations

import dataclasses
import logging
import shutil
import socket
import threading
import time
from types import SimpleNamespace

import pytest
from fake_server import FakeNextcloud
from fakes import DeferredRunner, ImmediateRunner

pytest.importorskip("gi")
from nc_voice import account, config  # noqa: E402
from nc_voice.account import AccountManager, fetch_user_id, login_poll, login_start, revoke_app_password  # noqa: E402
from nc_voice.settings import SettingsStore  # noqa: E402
from nc_voice.types import (  # noqa: E402
    AppError,
    AuthError,
    Credentials,
    ErrorKind,
    LoginCancelledError,
    LoginExpiredError,
    LoginStart,
    NetworkError,
    ProtocolError,
    ServerError,
    TLSError,
)

FAST = dataclasses.replace(
    config.NETWORK, connect_timeout_s=2.0, read_timeout_s=5.0, login_poll_interval_s=0.01, login_timeout_s=5.0,
    login_network_error_wait_s=0.01, retry_backoff_factor=0.0,
)


@pytest.fixture
def nc():
    with FakeNextcloud() as server:
        yield server


@pytest.fixture
def fast(monkeypatch):
    """AccountManager uses config.NETWORK; make its polling fast."""
    monkeypatch.setattr(account.login_poll, "__kwdefaults__", {**login_poll.__kwdefaults__, "design": FAST})


class FakeKeyring:
    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}
        self.error: AppError | None = None
        self.on_store = lambda: None

    def store(self, server, login_name, app_password, on_done):
        if self.error is None:
            self.entries[(server, login_name)] = app_password
        self.on_store()
        on_done(self.error)

    def lookup(self, server, login_name, on_done):
        on_done(None if self.error else self.entries.get((server, login_name)), self.error)

    def clear(self, server, login_name, on_done):
        if self.error is None:
            self.entries.pop((server, login_name), None)
        on_done(self.error)


class Env:
    def __init__(self, runner=None) -> None:
        self.settings = SettingsStore()
        self.keyring = FakeKeyring()
        self.runner = runner or ImmediateRunner()
        self.manager = AccountManager(self.settings, self.keyring, self.runner)
        self.opened: list[str] = []
        self.done: list[tuple] = []

    def login(self, server):
        return self.manager.begin_login(server, self.opened.append, lambda *result: self.done.append(result))


KEYRING_ERROR = AppError(ErrorKind.KEYRING, config.ERROR_MESSAGES[ErrorKind.KEYRING], "locked")


# --- blocking functions ------------------------------------------------------


def test_login_start(nc):
    start = login_start(nc.url + "/")
    assert start.poll_token == nc.poll_token
    assert start.poll_endpoint == nc.url + "/index.php/login/v2/poll"
    assert start.login_url.startswith(nc.url + "/index.php/login/v2/flow/")
    sent = nc.requests[0]
    assert (sent.method, sent.path) == ("POST", "/index.php/login/v2")
    assert sent.headers["User-Agent"] == "NC Voice (Linux)"  # becomes the app password's name
    assert sent.headers.get("Authorization") is None
    assert nc.poll_token not in repr(start)


def test_login_start_follows_a_redirect_with_post(nc):
    with FakeNextcloud() as old:
        old.redirects["/index.php/login/v2"] = (301, nc.url + "/index.php/login/v2")
        assert login_start(old.url).poll_token == nc.poll_token
    assert [r.method for r in nc.requests] == ["POST"]


def test_login_start_redirect_loop_ends(nc):
    nc.redirects["/index.php/login/v2"] = (301, "/index.php/login/v2")
    with pytest.raises(ServerError):
        login_start(nc.url)
    assert len(nc.requests) < 10


@pytest.mark.parametrize("status", [404, 500])
def test_login_start_on_something_else(nc, status):
    nc.fail_next["/index.php/login/v2"] = status
    with pytest.raises(ServerError):
        login_start(nc.url)
    assert len(nc.requests) == 1


@pytest.mark.parametrize("base_path", ["", "/nextcloud"])
@pytest.mark.parametrize("page", [
    "/apps/dashboard/", "/login", "/settings/user/security?x=1", "/apps/files/files/12?dir=/",
])
def test_login_start_with_the_address_of_any_page(base_path, page):
    with FakeNextcloud(base_path=base_path) as nc:
        assert login_start(nc.url + page).poll_token == nc.poll_token


def test_login_start_with_a_page_that_redirects_to_another_page(nc):
    nc.redirects["/apps/dashboard"] = (302, "/login")
    assert login_start(nc.url + "/apps/dashboard/").poll_token == nc.poll_token


def test_login_start_names_the_address_if_there_is_no_nextcloud(nc):
    with pytest.raises(ServerError) as error:
        nc.fail_next["/"] = [404] * 5
        login_start(nc.url + "/a/b")
    assert len(nc.requests) == 3  # /a/b, /a and the root
    assert "check the server address" in config.make_app_error(error.value).message


def test_login_start_does_not_search_when_the_server_has_a_problem(nc):
    nc.fail_next["/"] = [503] * 5
    with pytest.raises(ServerError) as error:
        login_start(nc.url + "/nextcloud")
    assert len(nc.requests) == 1 and error.value.kind is ErrorKind.SERVER


@pytest.mark.parametrize(
    "body",
    [
        {"login": "https://h/x"},
        {"poll": {"token": "t", "endpoint": "https://h/p"}},
        {"poll": {"token": "t", "endpoint": "https://h/p"}, "login": "file:///etc/passwd"},
        {"poll": {"token": "t", "endpoint": "javascript:x"}, "login": "https://h/x"},
        {"poll": {"token": "", "endpoint": "https://h/p"}, "login": "https://h/x"},
    ],
)
def test_login_start_rejects_bad_answers(nc, body):
    nc.login_body = body
    with pytest.raises(ProtocolError):
        login_start(nc.url)


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_login_over_tls_never_steps_down_to_http():
    with FakeNextcloud(tls=True, login_polls_before_ready=0) as nc:
        verify = str(nc.cert_file)
        with pytest.raises(TLSError):
            login_start(nc.url)
        start = login_start(nc.url, verify=verify)
        assert login_poll(start, threading.Event(), verify=verify, design=FAST).app_password == nc.app_password

        plain = nc.url.replace("https:", "http:")
        nc.login_body = {"poll": {"token": "t", "endpoint": plain + "/poll"}, "login": nc.url + "/x"}
        with pytest.raises(ProtocolError):
            login_start(nc.url, verify=verify)
        nc.redirects["/index.php/login/v2"] = (301, plain + "/index.php/login/v2")
        with pytest.raises(ProtocolError):
            login_start(nc.url, verify=verify)


def test_login_poll(nc):
    start = login_start(nc.url)
    result = login_poll(start, threading.Event(), design=FAST)
    assert (result.server, result.login_name, result.app_password) == (nc.url, nc.login_name, nc.app_password)
    polls = nc.sent("POST", "/poll")
    assert len(polls) == 4  # 404 three times, then 200
    assert all(p.body == f"token={nc.poll_token}".encode() and nc.poll_token not in p.path for p in polls)
    # The server gives the password only once.
    with pytest.raises(LoginExpiredError):
        login_poll(start, threading.Event(), design=dataclasses.replace(FAST, login_timeout_s=0.05))


def test_login_poll_survives_server_errors(nc):
    start = login_start(nc.url)
    nc.fail_next["/index.php/login/v2/poll"] = [500, 503, 429]
    assert login_poll(start, threading.Event(), design=FAST).app_password


def test_login_poll_survives_network_errors(nc, monkeypatch):
    start = login_start(nc.url)
    real, failures = account.request, [NetworkError("offline"), NetworkError("offline")]

    def flaky(*args, **kwargs):
        if failures:
            raise failures.pop()
        return real(*args, **kwargs)

    monkeypatch.setattr(account, "request", flaky)
    assert login_poll(start, threading.Event(), design=FAST).app_password
    assert failures == []


def test_login_poll_token_does_not_follow_redirects(nc):
    start = login_start(nc.url)
    with FakeNextcloud() as evil:
        nc.redirects["/index.php/login/v2/poll"] = (307, evil.url + "/collect")
        with pytest.raises(ServerError):
            login_poll(start, threading.Event(), design=FAST)
        assert evil.requests == []


def test_login_poll_cancel(nc):
    nc.login_polls_before_ready = 10_000
    start = login_start(nc.url)
    cancel = threading.Event()
    timer = threading.Timer(0.1, cancel.set)
    timer.start()
    began = time.monotonic()
    with pytest.raises(LoginCancelledError):
        login_poll(start, cancel, design=dataclasses.replace(FAST, login_poll_interval_s=30.0, login_timeout_s=60.0))
    assert time.monotonic() - began < 1


def test_user_id_differs_from_login_name(nc):
    assert fetch_user_id(nc.url, nc.login_name, nc.app_password) == "alice"
    with pytest.raises(AuthError):
        fetch_user_id(nc.url, nc.login_name, "wrong")


def test_revoke_never_raises(nc):
    creds = nc.credentials()
    assert revoke_app_password(creds) is True
    assert nc.revoked
    assert revoke_app_password(creds) is False  # 401
    nc.revoked = False
    nc.fail_next["/ocs/v2.php/core/apppassword"] = 403
    assert revoke_app_password(creds) is False


def test_revoke_with_the_server_down():
    with FakeNextcloud() as nc:
        creds = nc.credentials()
    assert revoke_app_password(creds) is False


# --- AccountManager ------------------------------------------------------------------


def test_load_without_account():
    env = Env()
    env.manager.load(lambda *result: env.done.append(result))
    assert env.done == [(None, None)]


def test_login_load_logout(nc, fast, caplog):
    caplog.set_level(logging.DEBUG)
    env = Env()
    env.login(nc.url)
    creds, error = env.done[0]
    assert error is None and creds == nc.credentials()
    assert len(env.opened) == 1 and env.opened[0].startswith(nc.url)
    assert env.keyring.entries == {(nc.url, nc.login_name): nc.app_password}
    stored = env.settings.load()
    assert (stored.server, stored.login_name, stored.user_id) == (nc.url, nc.login_name, "alice")
    assert nc.app_password not in config.settings_path().read_text()

    fresh = AccountManager(SettingsStore(), env.keyring, env.runner)
    fresh.load(lambda *result: env.done.append(result))
    assert env.done[1] == (creds, None)

    env.settings.update(wake_word_enabled=True)
    env.manager.logout(creds, lambda: env.done.append("out"))
    assert env.done[2] == "out"
    assert nc.revoked and env.keyring.entries == {}
    assert not env.settings.load().has_account and env.settings.load().wake_word_enabled
    assert "/login/v2/poll" in caplog.text
    assert nc.app_password not in caplog.text and nc.poll_token not in caplog.text


def test_load_reports_missing_entry_and_keyring_error():
    env = Env()
    env.settings.update(server="https://h", login_name="a", user_id="a")
    env.manager.load(lambda *result: env.done.append(result))
    env.keyring.error = KEYRING_ERROR
    env.manager.load(lambda *result: env.done.append(result))
    assert env.done == [(None, None), (None, KEYRING_ERROR)]


def test_logout_works_with_server_and_keyring_down():
    with FakeNextcloud() as nc:
        creds = nc.credentials()
    env = Env()
    env.settings.update(server=creds.server, login_name=creds.login_name, user_id=creds.user_id)
    env.keyring.entries[(creds.server, creds.login_name)] = creds.app_password
    env.manager.logout(creds, lambda: env.done.append("out"))
    assert env.done == ["out"] and env.keyring.entries == {} and not env.settings.load().has_account

    env.settings.update(server=creds.server, login_name=creds.login_name, user_id=creds.user_id)
    env.keyring.error = KEYRING_ERROR
    env.manager.logout(creds, lambda: env.done.append("out"))
    assert env.done == ["out", "out"] and not env.settings.load().has_account


def test_logout_forgets_this_computer_first(nc):
    """The app may quit right after the click, and the server may be slow."""
    creds, env = nc.credentials(), Env(DeferredRunner())
    env.settings.update(server=creds.server, login_name=creds.login_name, user_id=creds.user_id)
    env.keyring.entries[(creds.server, creds.login_name)] = creds.app_password
    env.manager.logout(creds, lambda: env.done.append("out"))
    assert not env.settings.load().has_account and env.keyring.entries == {} and env.done == ["out"]
    assert not nc.revoked
    env.runner.run_all()
    assert nc.revoked


def test_when_idle_waits_until_the_password_has_left_the_keyring(nc, monkeypatch):
    env, waiting, order = Env(), [], []
    env.manager.when_idle(lambda: order.append("nothing to wait for"))
    monkeypatch.setattr(env.keyring, "clear", lambda _server, _name, on_done: waiting.append(on_done))
    env.manager.logout(nc.credentials(), lambda: order.append("out"))
    env.manager.when_idle(lambda: order.append("idle"))
    assert order == ["nothing to wait for"]
    waiting.pop()(None)
    assert order == ["nothing to wait for", "out", "idle"]


def test_revoke_is_tried_once_and_does_not_wait_long(monkeypatch):
    silent = socket.create_server(("127.0.0.1", 0))  # accepts, but never answers
    monkeypatch.setattr(config, "NETWORK", dataclasses.replace(config.NETWORK, revoke_timeout_s=0.3))
    creds = Credentials(f"http://127.0.0.1:{silent.getsockname()[1]}", "a", "pw", "a")
    began = time.monotonic()
    with silent:
        assert revoke_app_password(creds) is False
    assert time.monotonic() - began < 1.0


class LockedItem:
    def __init__(self, locked):
        self.get_locked = lambda: locked


@pytest.mark.parametrize("items, kind", [([], None), ([LockedItem(False)], None),
                                         ([LockedItem(True)], ErrorKind.KEYRING)])
def test_a_dismissed_unlock_prompt_is_not_a_logout(monkeypatch, items, kind):
    """libsecret reports "no password" when the user closes the prompt."""
    secret, done = account.Secret, []
    monkeypatch.setattr(account, "Secret", SimpleNamespace(
        password_lookup=lambda _schema, _attributes, _cancel, callback: callback(None, None),
        password_lookup_finish=lambda _result: None,
        password_search=lambda _schema, _attributes, flags, _cancel, callback: callback(None, flags),
        password_search_finish=lambda flags: items if not flags & secret.SearchFlags.UNLOCK else pytest.fail("asks"),
        SearchFlags=secret.SearchFlags, Schema=secret.Schema, SchemaFlags=secret.SchemaFlags,
        SchemaAttributeType=secret.SchemaAttributeType,
    ))
    account.Keyring().lookup("https://h", "alice", lambda *result: done.append(result))
    (password, error), = done
    assert password is None and (error.kind if error else None) is kind
    if error:
        assert error.message == "Your keyring is locked. Unlock it to use NC Voice."


def test_login_with_another_account_forgets_the_old_password(nc, fast):
    env = Env()
    env.settings.update(server="https://old", login_name="bob", user_id="bob")
    env.keyring.entries[("https://old", "bob")] = "old"
    env.login(nc.url)
    assert list(env.keyring.entries) == [(nc.url, nc.login_name)]


@pytest.mark.parametrize("url", ["", "ftp://x"])
def test_login_with_a_bad_address(url):
    env = Env()
    env.login(url)
    (creds, error), = env.done
    assert creds is None and error.kind is ErrorKind.NETWORK
    assert env.opened == []


def test_keyring_failure_revokes_the_new_password(nc, fast):
    env = Env()
    env.keyring.error = KEYRING_ERROR
    env.login(nc.url)
    assert env.done == [(None, KEYRING_ERROR)]
    assert nc.revoked and not env.settings.load().has_account


def test_settings_failure_revokes_the_new_password(nc, fast, monkeypatch):
    env = Env()

    def full(**_changes):
        raise OSError("disk full")

    monkeypatch.setattr(env.settings, "update", full)
    env.login(nc.url)
    (creds, error), = env.done
    assert creds is None and error.kind is ErrorKind.INTERNAL
    assert nc.revoked and env.keyring.entries == {}


def test_user_id_failure_revokes_the_new_password(nc, fast):
    nc.fail_next["/ocs/v2.php/cloud/user"] = 500
    env = Env()
    env.login(nc.url)
    (creds, error), = env.done
    assert creds is None and error.kind is ErrorKind.SERVER
    assert nc.revoked and env.keyring.entries == {}


def test_cancel_reports_at_once_and_only_once(nc, fast):
    env = Env(DeferredRunner())
    handle = env.login(nc.url)
    env.runner.run_next()  # login_start; the login page is open
    assert len(env.opened) == 1
    handle.cancel()
    assert env.done == [(None, None)]
    handle.cancel()
    env.runner.run_all()
    assert env.done == [(None, None)]
    assert env.keyring.entries == {} and not env.settings.load().has_account


def test_cancel_before_the_page_opens(nc, fast):
    env = Env(DeferredRunner())
    env.login(nc.url).cancel()
    env.runner.run_all()
    assert env.opened == [] and env.done == [(None, None)]


def test_cancel_after_the_password_was_issued_revokes_it(nc, fast):
    env = Env(DeferredRunner())
    handle = env.login(nc.url)
    env.runner.run_next()
    deliver = env.runner.begin_next()  # the worker has the password, the main thread does not know yet
    assert nc.login_done
    handle.cancel()
    deliver()
    env.runner.run_all()
    assert nc.revoked and env.keyring.entries == {} and env.done == [(None, None)]


def test_cancel_while_the_keyring_prompt_is_open(nc, fast):
    env = Env(DeferredRunner())
    handle = env.login(nc.url)
    env.keyring.on_store = handle.cancel
    env.runner.run_all()
    assert nc.revoked and env.keyring.entries == {} and env.done == [(None, None)]
    assert not env.settings.load().has_account


def test_cancel_after_success_changes_nothing(nc, fast):
    env = Env()
    env.login(nc.url).cancel()
    assert len(env.done) == 1 and env.done[0][0] == nc.credentials()
    assert not nc.revoked


def test_verify_uses_the_ca_file():
    env = Env()
    assert env.manager.verify() is True
    env.settings.update(ca_file="/tmp/ca.pem")
    assert env.manager.verify() == "/tmp/ca.pem"


def test_login_start_repr_is_safe():
    assert "tok-123" not in repr(LoginStart("https://h/l", "https://h/p", "tok-123"))
