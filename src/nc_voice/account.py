# SPDX-License-Identifier: AGPL-3.0-or-later
"""Login Flow v2, the GNOME keyring, and logout.

The module functions block (worker threads only). ``Keyring`` and
``AccountManager`` belong to the main thread; their network work goes through
the injected TaskRunner. The app password is stored in the keyring only.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import gi

gi.require_version("Secret", "1")
from gi.repository import GLib, Secret  # noqa: E402

from . import config  # noqa: E402
from .api import json_object, make_http_session, normalise_server, ocs_object, plain_http_session, request  # noqa: E402
from .settings import SettingsStore  # noqa: E402
from .types import (  # noqa: E402
    AppError,
    AuthError,
    CancelToken,
    Credentials,
    ErrorKind,
    LoginCancelledError,
    LoginExpiredError,
    LoginResult,
    LoginStart,
    NCError,
    NetworkDesign,
    NetworkError,
    ProtocolError,
    ServerError,
    TaskRunner,
    WrongAddressError,
)

log = logging.getLogger(__name__)

_MAX_LOGIN_REDIRECTS = 3
_LOGIN_PATH = "/index.php/login/v2"


def _text(obj: Any, key: str) -> str:
    value = obj.get(key) if isinstance(obj, dict) else None
    if not isinstance(value, str) or not value:
        raise ProtocolError(f"login: '{key}' is missing")
    return value


def _check_url(url: str, *, https_needed: bool, what: str) -> str:
    """Only web addresses, and never a step down from https to http: the poll token
    and the app password would travel unencrypted."""
    try:
        parts = urlsplit(url)
        usable = parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        usable = False
    if not usable:
        raise ProtocolError(f"login: {what} is not a web address")
    if https_needed and parts.scheme != "https":
        raise ProtocolError(f"login: {what} is not https (check overwriteprotocol on the server)")
    return url


# ---------------------------------------------------------------------------
# Blocking network functions
# ---------------------------------------------------------------------------


def login_start(server: str, *, verify: bool | str = True) -> LoginStart:
    """Start Login Flow v2 (anonymous).

    People copy the address of any page, for example ``https://cloud/apps/dashboard/``.
    So if there is no Nextcloud at the address, its parent folders are tried up to the
    root. WrongAddressError if none of them is one."""
    base = normalise_server(server)
    first_error: WrongAddressError | None = None
    while True:
        try:
            return _login_start_at(base, verify)
        except WrongAddressError as exc:
            log.info("%s", exc.detail)
            first_error = first_error or exc
        parts = urlsplit(base)
        if not parts.path:
            raise first_error
        base = parts._replace(path=parts.path.rpartition("/")[0]).geturl()


def _login_start_at(base: str, verify: bool | str) -> LoginStart:
    """Follows redirects by hand, for example from http to https. That is safe here,
    because this request carries no secret; it never goes from https to http."""
    url = base + _LOGIN_PATH
    with make_http_session() as session:
        for _ in range(_MAX_LOGIN_REDIRECTS + 1):
            location: list[str] = []

            def remember(response: Any, *_args: Any, **_kw: Any) -> None:
                if response.is_redirect:
                    location.append(response.headers["Location"])

            try:
                response = request(session, "POST", url, verify=verify, hooks={"response": remember})
                break
            except AuthError:  # another page, which needs a login
                raise WrongAddressError("login: HTTP 401, no Nextcloud here", status=401) from None
            except ServerError:
                if not location:
                    raise
            url = _check_url(
                urljoin(url, location[0]), https_needed=url.startswith("https:"), what="the redirect"
            )
            if not urlsplit(url).path.rstrip("/").endswith("/login/v2"):
                # Not the same service at another place, but for example the login page.
                raise WrongAddressError("login: redirected to another page")
        else:
            raise ServerError("login: too many redirects")
    if 400 <= response.status_code < 429:
        raise WrongAddressError(f"login: HTTP {response.status_code}, no Nextcloud here", status=response.status_code)
    if response.status_code != 200:
        raise ServerError(f"login: HTTP {response.status_code}", status=response.status_code)
    try:
        body = json_object(response)
    except ProtocolError:
        raise WrongAddressError("login: the answer is not JSON, no Nextcloud here", status=200) from None
    secure = url.startswith("https:")
    return LoginStart(
        login_url=_check_url(_text(body, "login"), https_needed=secure, what="the login page"),
        poll_endpoint=_check_url(_text(body.get("poll"), "endpoint"), https_needed=secure, what="the poll address"),
        poll_token=_text(body.get("poll"), "token"),
    )


def login_poll(
    start: LoginStart,
    cancel: CancelToken,
    *,
    verify: bool | str = True,
    design: NetworkDesign = config.NETWORK,
) -> LoginResult:
    """Wait until the user has finished the login in the browser.

    The server gives the app password only once, so an answer that has arrived is
    returned even if ``cancel`` was set meanwhile; the caller then revokes it."""
    deadline = time.monotonic() + design.login_timeout_s
    with make_http_session(design) as session:
        while not cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LoginExpiredError("login: not finished in time")
            wait = design.login_poll_interval_s
            try:
                response = request(
                    session, "POST", start.poll_endpoint, verify=verify, data={"token": start.poll_token},
                    timeout=(design.connect_timeout_s, design.read_timeout_s),
                )
            except NetworkError as exc:
                log.info("login poll: %s; trying again", exc.detail)
                wait = design.login_network_error_wait_s
            else:
                if response.status_code == 200:
                    body = json_object(response)
                    server = _check_url(
                        _text(body, "server"), https_needed=start.poll_endpoint.startswith("https:"),
                        what="the server address",
                    )
                    return LoginResult(normalise_server(server), _text(body, "loginName"), _text(body, "appPassword"))
                if response.status_code != 404:  # 404 = not finished yet
                    log.info("login poll: HTTP %s; trying again", response.status_code)
            cancel.wait(min(wait, max(0.0, deadline - time.monotonic())))
    raise LoginCancelledError("login: cancelled")


def fetch_user_id(server: str, login_name: str, app_password: str, *, verify: bool | str = True) -> str:
    """The user id, which can differ from the login name; WebDAV needs it."""
    with make_http_session() as session:
        response = request(
            session, "GET", f"{server}/ocs/v2.php/cloud/user", verify=verify, auth=(login_name, app_password),
            params={"format": "json"},
        )
    if response.status_code != 200:
        raise ServerError(f"cloud/user: HTTP {response.status_code}", status=response.status_code)
    return _text(ocs_object(response), "id")


def revoke_app_password(creds: Credentials, *, verify: bool | str = True) -> bool:
    """Delete our app password on the server. True if the server did it. Never raises.

    Tried once and with a short timeout, so that quitting the app right after a logout
    does not have to wait long."""
    limit = config.NETWORK.revoke_timeout_s
    try:
        with plain_http_session() as session:
            response = request(
                session, "DELETE", f"{creds.server}/ocs/v2.php/core/apppassword", verify=verify,
                auth=(creds.login_name, creds.app_password), timeout=(limit, limit),
            )
    except NCError as exc:
        log.warning("could not revoke the app password: %s", exc.detail)
        return False
    except Exception as exc:  # logging out must always work
        log.warning("could not revoke the app password: %s", type(exc).__name__)
        return False
    if response.status_code != 200:
        log.warning("could not revoke the app password: HTTP %s", response.status_code)
        return False
    return True


# ---------------------------------------------------------------------------
# Keyring
# ---------------------------------------------------------------------------


def _keyring_error(detail: str) -> AppError:
    return AppError(ErrorKind.KEYRING, config.ERROR_MESSAGES[ErrorKind.KEYRING], detail)


class Keyring:
    """The app password in the GNOME keyring (libsecret).

    MAIN THREAD, async only: an unlock prompt may be shown. There is no plain-text
    fallback; without a keyring every call reports an error."""

    def __init__(self) -> None:
        self._schema = Secret.Schema.new(
            config.KEYRING_SCHEMA,
            Secret.SchemaFlags.NONE,
            {"server": Secret.SchemaAttributeType.STRING, "loginName": Secret.SchemaAttributeType.STRING},
        )

    @staticmethod
    def _attributes(server: str, login_name: str) -> dict[str, str]:
        return {"server": server.rstrip("/"), "loginName": login_name}

    def store(
        self, server: str, login_name: str, app_password: str, on_done: Callable[[AppError | None], None]
    ) -> None:
        """Save or replace the password of this account."""

        def finished(_source: Any, result: Any) -> None:
            try:
                error = None if Secret.password_store_finish(result) else _keyring_error("not stored")
            except GLib.Error as exc:
                error = _keyring_error(f"store: {exc.message}")
            on_done(error)

        Secret.password_store(
            self._schema, self._attributes(server, login_name), Secret.COLLECTION_DEFAULT,
            f"Nextcloud app password for {login_name} on {server} (NC Voice)", app_password, None, finished,
        )

    def lookup(
        self, server: str, login_name: str, on_done: Callable[[str | None, AppError | None], None]
    ) -> None:
        """Read the password; ``(None, None)`` if there is no entry.

        libsecret also answers "no password" when the user closes the unlock prompt. That
        is reported as an error, because the account still exists."""
        attributes = self._attributes(server, login_name)

        def looked_up(_source: Any, result: Any) -> None:
            try:
                password = Secret.password_lookup_finish(result)
            except GLib.Error as exc:
                on_done(None, _keyring_error(f"lookup: {exc.message}"))
                return
            if password is not None:
                on_done(password, None)
                return
            # Without the UNLOCK flag this never asks the user anything.
            Secret.password_search(self._schema, attributes, Secret.SearchFlags.ALL, None, searched)

        def searched(_source: Any, result: Any) -> None:
            error = None
            try:
                if any(item.get_locked() for item in Secret.password_search_finish(result)):
                    error = AppError(ErrorKind.KEYRING, config.TEXT_KEYRING_LOCKED, "lookup: the entry is locked")
            except GLib.Error as exc:
                error = _keyring_error(f"search: {exc.message}")
            on_done(None, error)

        Secret.password_lookup(self._schema, attributes, None, looked_up)

    def clear(self, server: str, login_name: str, on_done: Callable[[AppError | None], None]) -> None:
        """Remove the password. No entry is not an error."""

        def finished(_source: Any, result: Any) -> None:
            error = None
            try:
                Secret.password_clear_finish(result)
            except GLib.Error as exc:
                error = _keyring_error(f"clear: {exc.message}")
            on_done(error)

        Secret.password_clear(self._schema, self._attributes(server, login_name), None, finished)


# ---------------------------------------------------------------------------
# Account manager
# ---------------------------------------------------------------------------


class LoginHandle:
    """A running login. ``cancel()`` reports ``on_done(None, None)`` at once, even
    if a network call is still waiting for the server."""

    def __init__(self, on_done: Callable[[Credentials | None, AppError | None], None]) -> None:
        self._on_done = on_done
        self._finished = False
        self.cancelled = threading.Event()

    def cancel(self) -> None:
        """Stop the login. Does nothing once it has finished."""
        if not self._finished:
            self.cancelled.set()
            self._finish(None, None)

    def _finish(self, creds: Credentials | None, error: AppError | None) -> None:
        if not self._finished:
            self._finished = True
            self._on_done(creds, error)


class AccountManager:
    """Login, stored account and logout. MAIN THREAD API."""

    def __init__(self, settings: SettingsStore, keyring: Keyring, runner: TaskRunner) -> None:
        self._settings = settings
        self._keyring = keyring
        self._runner = runner
        self._clearing = 0  # passwords that are being removed from the keyring
        self._idle_callbacks: list[Callable[[], None]] = []

    def when_idle(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` once no password is being removed from the keyring: now, or later."""
        if self._clearing:
            self._idle_callbacks.append(fn)
        else:
            fn()

    def verify(self) -> bool | str:
        """The ``verify`` value for requests: the user's CA file, or True."""
        return self._settings.load().ca_file or True

    def load(self, on_done: Callable[[Credentials | None, AppError | None], None]) -> None:
        """Load the stored account; ``(None, None)`` if the user has to log in."""
        stored = self._settings.load()
        if not stored.has_account:
            on_done(None, None)
            return

        def looked_up(password: str | None, error: AppError | None) -> None:
            if error is not None:
                log.warning("keyring: %s", error.detail)
                on_done(None, error)
            elif not password:
                on_done(None, None)
            else:
                on_done(Credentials(stored.server, stored.login_name, password, stored.user_id), None)

        self._keyring.lookup(stored.server, stored.login_name, looked_up)

    def begin_login(
        self,
        server_url: str,
        on_open_url: Callable[[str], None],
        on_done: Callable[[Credentials | None, AppError | None], None],
    ) -> LoginHandle:
        """Run Login Flow v2 and save the account. ``on_done`` fires exactly once.

        A login that is cancelled or fails after the server has issued the app
        password revokes that password again."""
        handle = LoginHandle(on_done)
        verify = self.verify()

        def failed(exc: BaseException) -> None:
            if handle.cancelled.is_set():
                return
            error = config.make_app_error(exc)
            log.warning("login failed: %s", error.detail)
            handle._finish(None, error)

        def wait_for_user(start: LoginStart) -> Credentials:
            result = login_poll(start, handle.cancelled, verify=verify)
            issued = Credentials(result.server, result.login_name, result.app_password, "")
            try:
                if handle.cancelled.is_set():
                    raise LoginCancelledError("login: cancelled")
                user_id = fetch_user_id(issued.server, issued.login_name, issued.app_password, verify=verify)
            except BaseException:
                revoke_app_password(issued, verify=verify)
                raise
            return Credentials(issued.server, issued.login_name, issued.app_password, user_id)

        def started(start: LoginStart) -> None:
            if handle.cancelled.is_set():
                return
            on_open_url(start.login_url)
            self._runner.submit(lambda: wait_for_user(start), logged_in, failed)

        def revoke(creds: Credentials) -> None:
            self._runner.submit(
                lambda: revoke_app_password(creds, verify=verify), lambda _ok: None, lambda _exc: None
            )

        def logged_in(creds: Credentials) -> None:
            if handle.cancelled.is_set():
                revoke(creds)
                return
            self._keyring.store(
                creds.server, creds.login_name, creds.app_password, lambda error: stored(creds, error)
            )

        def stored(creds: Credentials, error: AppError | None) -> None:
            old = self._settings.load()
            in_keyring = error is None
            if in_keyring and not handle.cancelled.is_set():
                try:
                    self._settings.update(server=creds.server, login_name=creds.login_name, user_id=creds.user_id)
                except OSError as exc:
                    error = config.make_app_error(exc)
            if error is not None or handle.cancelled.is_set():
                if in_keyring:
                    self._forget(creds.server, creds.login_name)
                revoke(creds)
                if error is not None:
                    log.warning("login not saved: %s", error.detail)
                    handle._finish(None, error)
                return
            if old.has_account and (old.server, old.login_name) != (creds.server, creds.login_name):
                self._forget(old.server, old.login_name)
            handle._finish(creds, None)

        self._runner.submit(lambda: login_start(server_url, verify=verify), started, failed)
        return handle

    def _forget(self, server: str, login_name: str, then: Callable[[], None] = lambda: None) -> None:
        def cleared(error: AppError | None) -> None:
            if error is not None:
                log.warning("keyring: %s", error.detail)
            self._clearing -= 1
            then()
            if not self._clearing:
                callbacks, self._idle_callbacks = self._idle_callbacks, []
                for callback in callbacks:
                    callback()

        self._clearing += 1
        self._keyring.clear(server, login_name, cleared)

    def logout(self, creds: Credentials, on_done: Callable[[], None]) -> None:
        """Forget the account and revoke the app password (best effort).

        This computer comes first and does not wait for the server, so that the user is
        logged out even if the app quits at once. ``on_done`` follows when the password
        has left the keyring."""
        verify = self.verify()
        try:
            self._settings.clear_account()
        except OSError as exc:
            log.warning("could not update the settings: %s", type(exc).__name__)
        self._runner.submit(
            lambda: revoke_app_password(creds, verify=verify), lambda _ok: None, lambda _exc: None
        )
        self._forget(creds.server, creds.login_name, on_done)
