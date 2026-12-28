# SPDX-License-Identifier: AGPL-3.0-or-later
"""Nextcloud HTTP client: Assistant chat, uploads, server check and WebDAV.

Everything in this module BLOCKS. Call it from worker threads only.

Rules that keep credentials and the user's files safe:

* ``request()`` is the only function that performs HTTP. It never follows a
  redirect to another origin, and never re-sends a request body or a
  state-changing request because of a redirect.
* ``generate`` (although it is a GET) and ``schedule_speech`` schedule work. They use
  their own connection without any retry.
* PUT and POST use a new connection each time. They cannot be repeated safely, so
  they must not start on a kept connection that died unnoticed, for example when
  the computer changed to another Wi-Fi.
* WebDAV URLs are built only from node paths inside the logged-in user's files.
* Log messages and exception details never contain passwords, tokens or bodies.
"""

from __future__ import annotations

import logging
import os
import re
import ssl
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from http.cookiejar import DefaultCookiePolicy
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit
from xml.sax.saxutils import escape

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import MaxRetryError
from urllib3.util.retry import Retry

from . import config
from .plaintext import speakable
from .types import (
    AnswerCallback,
    AnswerLostError,
    Attachment,
    AssistantNotInstalledError,
    AuthError,
    CancelToken,
    ChatMessage,
    Credentials,
    DeleteOutcome,
    GenerationTimeout,
    NCError,
    NetworkDesign,
    NetworkError,
    OperationCancelled,
    PendingAction,
    ProtocolError,
    RemoteFile,
    ServerBusyError,
    ServerCheck,
    ServerError,
    ServerPart,
    TaskFailedError,
    TLSError,
    TurnResult,
    UploadedFile,
)

log = logging.getLogger(__name__)

_CHAT = "/ocs/v2.php/apps/assistant/chat"
_API = "/ocs/v2.php/apps/assistant/api/v1"
_TASKS = "/ocs/v2.php/taskprocessing"
_DAV_FILES = "/remote.php/dav/files/"
_NS = {"d": "DAV:", "oc": "http://owncloud.org/ns"}
_MAX_REDIRECTS = 5
_TASK_SUCCESSFUL = 3  # OCP\TaskProcessing\Task::STATUS_SUCCESSFUL
_REDIRECT_CODES = (301, 302, 303, 307, 308)


# ---------------------------------------------------------------------------
# HTTP basics
# ---------------------------------------------------------------------------


def normalise_server(url: str) -> str:
    """Return ``scheme://host[:port][/path]`` for what a user typed or pasted.

    Strips spaces, adds ``https://`` if there is no scheme, and drops a trailing
    ``/``, ``/index.php...`` and ``/login/v2...``, the query, the fragment and any
    ``user:password@``. A sub-path is kept. Raises NetworkError for an address
    that cannot be used."""
    text = url.strip()
    if "://" not in text:
        text = "https://" + text.lstrip("/")
    try:
        parts = urlsplit(text)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise NetworkError("invalid server address") from None
    if parts.scheme.lower() not in ("http", "https") or not host or re.search(r"\s", text):
        raise NetworkError("invalid server address")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc += f":{port}"
    path = re.sub(r"/(index\.php|login/v2)(/.*)?$", "", parts.path.rstrip("/"))
    return urlunsplit((parts.scheme.lower(), netloc, path.rstrip("/"), "", ""))


def _capped_retry(cap_s: float) -> type[Retry]:
    """Retry that honours Retry-After, but never sleeps longer than ``cap_s``: the wait
    happens inside urllib3 and cannot be cancelled."""

    class CappedRetry(Retry):
        def get_retry_after(self, response: Any) -> float | None:
            value = super().get_retry_after(response)
            return None if value is None else min(value, cap_s)

    return CappedRetry


def _session(design: NetworkDesign, retries: Retry | int) -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = design.user_agent
    # Every request carries Basic auth, so no cookies are needed or kept.
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    session.mount("https://", HTTPAdapter(max_retries=retries))
    session.mount("http://", HTTPAdapter(max_retries=retries))
    return session


def plain_http_session(design: NetworkDesign = config.NETWORK) -> requests.Session:
    """Session with our User-Agent and without any retry."""
    return _session(design, 0)


def make_http_session(design: NetworkDesign = config.NETWORK) -> requests.Session:
    """Session with our User-Agent and urllib3 retries for idempotent methods only."""
    return _session(
        design,
        _capped_retry(design.retry_after_max_s)(
            total=design.retry_total,
            connect=design.retry_connect,
            read=design.retry_read,
            status=design.retry_status,
            other=0,
            backoff_factor=design.retry_backoff_factor,
            status_forcelist=design.retry_status_forcelist,
            allowed_methods=frozenset(design.retry_methods),
            respect_retry_after_header=True,
            raise_on_status=False,
        ),
    )


def _no_auth(prepared: requests.PreparedRequest) -> requests.PreparedRequest:
    """Explicit "anonymous": keeps requests from using a matching ~/.netrc entry."""
    return prepared


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or "").lower(), parts.port or {"http": 80, "https": 443}.get(scheme)


def _connection_lost(exc: requests.exceptions.SSLError) -> bool:
    """True if the connection ended during the TLS handshake, for example because the
    server restarts. Everything else (untrusted certificate, damaged certificate
    file...) is a real TLS problem that does not go away by waiting."""
    lost = (ssl.SSLEOFError, ssl.SSLZeroReturnError, ssl.SSLSyscallError, ConnectionError, TimeoutError)
    cause: Any = exc
    while isinstance(cause, BaseException):  # requests > MaxRetryError.reason > urllib3 SSLError > ssl error
        if isinstance(cause, lost):
            return True
        cause = getattr(cause, "reason", None) if isinstance(cause, MaxRetryError) else next(iter(cause.args), None)
    return False


def request(
    session: requests.Session,
    method: str,
    url: str,
    *,
    verify: bool | str,
    auth: tuple[str, str] | None = None,
    timeout: tuple[float, float] | None = None,
    ocs: bool = True,
    follow_redirects: bool = True,
    **kw: Any,
) -> requests.Response:
    """Perform one HTTP request; the one place that does.

    ``verify`` is always passed on explicitly, because REQUESTS_CA_BUNDLE would
    otherwise override a CA file set on the session. ``ocs`` adds the OCS headers.

    Redirects are followed only for GET/HEAD and only within the same origin.
    Any other redirect raises ServerError, so neither the app password nor a body
    (recording, poll token) can reach another host.

    Raises TLSError, NetworkError, and AuthError for 401. Every other status is
    returned to the caller."""
    headers = dict(kw.pop("headers", None) or {})
    if ocs:
        headers.setdefault("OCS-APIRequest", "true")
        headers.setdefault("Accept", "application/json")
    # requests would encode str credentials as latin-1; Nextcloud expects UTF-8.
    basic: Any = (auth[0].encode("utf-8"), auth[1].encode("utf-8")) if auth else _no_auth
    if timeout is None:
        timeout = (config.NETWORK.connect_timeout_s, config.NETWORK.read_timeout_s)
    can_follow = follow_redirects and method.upper() in ("GET", "HEAD")

    for _ in range(_MAX_REDIRECTS + 1):
        host = urlsplit(url).hostname
        try:
            response = session.request(
                method, url, verify=verify, auth=basic, timeout=timeout, headers=headers,
                allow_redirects=False, **kw,
            )
        except requests.exceptions.SSLError as exc:
            if _connection_lost(exc):
                raise NetworkError(f"cannot reach {host}: connection lost during the TLS handshake") from exc
            raise TLSError(f"TLS error for {host}") from exc
        except requests.exceptions.RequestException as exc:
            raise NetworkError(f"cannot reach {host}: {type(exc).__name__}") from exc
        except OSError as exc:  # requests: the CA file does not exist
            if isinstance(verify, str):
                raise TLSError(f"cannot use the certificate file: {type(exc).__name__}") from exc
            raise NetworkError(f"cannot reach {host}: {type(exc).__name__}") from exc
        status = response.status_code
        if status == 401:
            raise AuthError(f"{host} rejected the login", status=401)
        location = response.headers.get("Location")
        if status not in _REDIRECT_CODES or not location:
            return response
        target = urljoin(url, location)
        try:
            same_origin = _origin(target) == _origin(url)
        except ValueError:
            same_origin = False
        if not (can_follow and same_origin):
            raise ServerError(f"{host} answered {method} with a redirect that is not followed", status=status)
        url = target
        kw.pop("params", None)  # the redirect target already has its query
    raise ServerError("too many redirects")


# ---------------------------------------------------------------------------
# Parsing helpers (shared with account.py)
# ---------------------------------------------------------------------------


def json_object(response: requests.Response) -> dict[str, Any]:
    """The raw JSON object of a response; ProtocolError if it is anything else."""
    try:
        body = response.json()
    except ValueError:
        raise ProtocolError("the answer is not JSON", status=response.status_code) from None
    if not isinstance(body, dict):
        raise ProtocolError("the answer is not a JSON object", status=response.status_code)
    return body


def ocs_data(response: requests.Response) -> Any:
    """``ocs.data`` of an OCS envelope."""
    ocs = json_object(response).get("ocs")
    if not isinstance(ocs, dict) or "data" not in ocs:
        raise ProtocolError("the answer has no OCS envelope", status=response.status_code)
    return ocs["data"]


def ocs_object(response: requests.Response) -> dict[str, Any]:
    """``ocs.data`` as an object. PHP sends an empty object as ``[]``."""
    data = ocs_data(response)
    if data == []:
        return {}
    if not isinstance(data, dict):
        raise ProtocolError("ocs.data is not an object", status=response.status_code)
    return data


def _to_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        return int(value)
    return None


def _need_int(obj: Any, key: str) -> int:
    value = _to_int(obj.get(key)) if isinstance(obj, dict) else None
    if value is None:
        raise ProtocolError(f"'{key}' is missing or not a number")
    return value


def _need_str(obj: dict[str, Any], key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value:
        raise ProtocolError(f"'{key}' is missing or not a text")
    return value


def _parse_actions(value: Any) -> tuple[PendingAction, ...] | None:
    """null -> None, list -> tuple. Every item is kept, even an odd one: the user
    must never confirm something that the app silently left out."""
    if value is None:
        return None
    if not isinstance(value, list):
        raise ProtocolError("sessionAgencyPendingActions is not a list")
    actions = []
    for item in value:
        raw = item if isinstance(item, dict) else {"value": item}
        name, icon, args = raw.get("name"), raw.get("icon"), raw.get("args")
        actions.append(
            PendingAction(
                name=name if isinstance(name, str) else "",
                icon=icon if isinstance(icon, str) else None,
                args=args if isinstance(args, dict) else {},  # PHP: {} arrives as []
                raw=raw,
            )
        )
    return tuple(actions)


def _parse_message(obj: dict[str, Any]) -> ChatMessage:
    content = obj.get("content")
    if not isinstance(content, str):
        raise ProtocolError("'content' is missing or not a text")
    attachments = []
    for item in obj.get("attachments") or []:
        file_id = _to_int(item.get("file_id")) if isinstance(item, dict) else None
        if file_id is None:
            log.warning("ignoring an attachment without a file id")
            continue
        attachments.append(Attachment(str(item.get("type")), file_id, _to_int(item.get("ocp_task_id"))))
    return ChatMessage(
        id=_need_int(obj, "id"),
        session_id=_need_int(obj, "session_id"),
        role=str(obj.get("role", "")),
        content=content,
        timestamp=_to_int(obj.get("timestamp")) or 0,
        ocp_task_id=_to_int(obj.get("ocp_task_id")),
        attachments=tuple(attachments),
        pending_actions=_parse_actions(obj.get("sessionAgencyPendingActions")),
    )


def _error_code(response: requests.Response) -> str | None:
    """The ``error`` value of a chat error body, if there is one."""
    try:
        error = json_object(response).get("error")
    except ProtocolError:
        return None
    return error[:200] if isinstance(error, str) else None


def _expect(response: requests.Response, what: str, *ok: int) -> requests.Response:
    """Raise ServerError unless the status is one of ``ok`` (default 200)."""
    if response.status_code in (ok or (200,)):
        return response
    code = _error_code(response)
    detail = f"{what}: HTTP {response.status_code}" + (f" ({code})" if code else "")
    raise ServerError(detail, status=response.status_code, code=code)


def _audio_content(response: requests.Response) -> tuple[bytes, str]:
    """``(bytes, content type)`` of a downloaded file."""
    content_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    return response.content, content_type


def _raise_if_cancelled(cancel: CancelToken) -> None:
    if cancel.is_set():
        raise OperationCancelled("cancelled")


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


class NCClient:
    """Implements types.AssistantBackend and types.FileStore for one account."""

    def __init__(
        self, creds: Credentials, *, ca_file: str | None = None, design: NetworkDesign = config.NETWORK
    ) -> None:
        self._server = creds.server.rstrip("/")
        self._auth = (creds.login_name, creds.app_password)
        self._login_name = creds.login_name
        self.user_id = creds.user_id
        self._verify: bool | str = ca_file or True
        self._design = design
        self._local = threading.local()  # requests.Session is not thread-safe

    def __repr__(self) -> str:
        return f"NCClient(server={self._server!r}, login_name={self._login_name!r}, user_id={self.user_id!r})"

    # --- HTTP -------------------------------------------------------------

    def _http(self, *, retries: bool) -> requests.Session:
        name = "retrying" if retries else "plain"
        session = getattr(self._local, name, None)
        if session is None:
            session = (make_http_session if retries else plain_http_session)(self._design)
            setattr(self._local, name, session)
        return session

    def _call(
        self,
        method: str,
        path: str,
        *,
        session: requests.Session | None = None,
        read_timeout: float | None = None,
        time_left: float | None = None,
        **kw: Any,
    ) -> requests.Response:
        """``time_left`` shortens the timeouts of a call that must not take longer."""
        if session is None and method in ("PUT", "POST"):
            with make_http_session(self._design) as fresh:
                return self._call(method, path, session=fresh, read_timeout=read_timeout, **kw)
        timeout = (self._design.connect_timeout_s, read_timeout or self._design.read_timeout_s)
        if time_left is not None:
            timeout = (min(timeout[0], time_left), min(timeout[1], time_left))
        return request(
            session or self._http(retries=True), method, self._server + path, verify=self._verify,
            auth=self._auth, timeout=timeout, **kw,
        )

    def _is_transient(self, exc: NCError) -> bool:
        """True for errors that can go away by asking again."""
        if isinstance(exc, ServerError):
            return exc.status == 429 or exc.status in self._design.retry_status_forcelist
        return isinstance(exc, NetworkError)

    # --- core -------------------------------------------------------------

    def get_capabilities(self) -> dict[str, Any]:
        """The server's capabilities for this user."""
        response = self._call("GET", "/ocs/v2.php/cloud/capabilities", params={"format": "json"})
        capabilities = ocs_object(_expect(response, "capabilities")).get("capabilities")
        if capabilities == []:
            return {}
        if not isinstance(capabilities, dict):
            raise ProtocolError("'capabilities' is missing")
        return capabilities

    def get_task_type_ids(self) -> frozenset[str]:
        """Ids of all task types that have a provider on the server."""
        response = self._call("GET", "/ocs/v2.php/taskprocessing/tasktypes")
        types = ocs_object(_expect(response, "tasktypes")).get("types")
        if types == []:
            return frozenset()
        if not isinstance(types, dict):
            raise ProtocolError("'types' is missing")
        return frozenset(types)

    def check_server(self) -> ServerCheck:
        """Check the Assistant switch and the required server parts.

        Missing parts and a switched-off Assistant are reported in the result.
        Raises AssistantNotInstalledError if the Assistant app is not there (F6)."""
        capabilities = self.get_capabilities()
        if "assistant" not in capabilities:
            raise AssistantNotInstalledError("no 'assistant' capability")
        assistant = capabilities["assistant"]
        enabled = not (isinstance(assistant, dict) and assistant.get("enabled") is False)
        ids = self.get_task_type_ids()
        return ServerCheck(
            checked_at=time.time(),
            assistant_enabled=enabled,
            available_task_types=ids,
            missing=tuple(part for part in config.REQUIRED_PARTS if part.value not in ids),
        )

    # --- chat: raw JSON answers ---------------------------------------------

    def create_session(self, title: str | None) -> int:
        """Create a chat session and return its id."""
        body = {} if title is None else {"title": title}
        response = _expect(self._call("PUT", f"{_CHAT}/new_session", json=body), "new_session")
        return _need_int(json_object(response).get("session"), "id")

    def _new_message(self, session_id: int, attachments: list[dict[str, Any]] | None) -> int:
        body = {
            "sessionId": session_id,
            "role": "human",
            "content": "",
            "attachments": attachments,
            "firstHumanMessage": False,
        }
        response = _expect(self._call("PUT", f"{_CHAT}/new_message", json=body), "new_message")
        return _need_int(json_object(response), "id")

    def add_voice_message(self, session_id: int, file_id: int) -> int:
        """Add the uploaded recording as a human message; return the message id."""
        return self._new_message(session_id, [{"type": "Audio", "file_id": file_id}])

    def add_confirmation_message(self, session_id: int) -> int:
        """Add the empty human message that goes with a confirmation; return its id."""
        return self._new_message(session_id, None)

    def generate(self, session_id: int, agency_confirm: int | None = None) -> int:
        """Schedule the answer and return the task id.

        Sent exactly once, on a fresh connection and without retries or redirects:
        this GET schedules a task, so repeating it could run the request twice."""
        params = {"sessionId": session_id}
        if agency_confirm is not None:
            params["agencyConfirm"] = agency_confirm
        with plain_http_session(self._design) as once:
            response = self._call("GET", f"{_CHAT}/generate", session=once, params=params, follow_redirects=False)
        if response.status_code == 400 and _error_code(response) == "session_already_thinking":
            raise ServerBusyError("generate: session_already_thinking", status=400, code="session_already_thinking")
        return _need_int(json_object(_expect(response, "generate")), "taskId")

    def check_generation(self, task_id: int, session_id: int) -> ChatMessage | int:
        """Ask once for the answer. A number means keep waiting: it is the server's
        ``task_status`` (0 if unknown). No built-in retries, so that
        ``wait_for_generation`` stays cancellable."""
        response = self._call(
            "GET", f"{_CHAT}/check_generation", session=self._http(retries=False),
            params={"taskId": task_id, "sessionId": session_id},
        )
        if response.status_code == 417:
            try:
                return _to_int(json_object(response).get("task_status")) or 0
            except ProtocolError:
                return 0
        if response.status_code == 400 and _error_code(response) == "task_failed_or_canceled":
            body = json_object(response)
            message = body.get("userFacingErrorMessage")
            raise TaskFailedError(
                "check_generation: task_failed_or_canceled",
                user_message=message.strip() or None if isinstance(message, str) else None,
                task_status=_to_int(body.get("task_status")),
                status=400,
                code="task_failed_or_canceled",
            )
        return _parse_message(json_object(_expect(response, "check_generation")))

    def wait_for_generation(self, task_id: int, session_id: int, cancel: CancelToken) -> ChatMessage:
        """Poll until the answer is there. Network errors and gateway errors are
        waited out until ``generation_timeout_s``.

        A finished task without an answer is normal while the server creates the speech.
        If that fails, the server never stores the answer and says "finished" for ever.
        So after ``undelivered_answer_wait_s`` this raises AnswerLostError."""
        deadline = time.monotonic() + self._design.generation_timeout_s
        lost_at: float | None = None
        while True:
            _raise_if_cancelled(cancel)
            answer: ChatMessage | int = 0
            try:
                answer = self.check_generation(task_id, session_id)
            except (NetworkError, ServerError) as exc:
                if not self._is_transient(exc):
                    raise
                log.info("polling task %s: %s; trying again", task_id, exc.detail)
            _raise_if_cancelled(cancel)
            if isinstance(answer, ChatMessage):
                return answer
            now = time.monotonic()
            if answer == _TASK_SUCCESSFUL:  # not after a failed poll: the answer may be there by now
                if lost_at is None:
                    lost_at = now + self._design.undelivered_answer_wait_s
                if now >= lost_at:
                    raise AnswerLostError(f"task {task_id} is finished, but the server has no answer")
            remaining = deadline - now
            if remaining <= 0:
                raise GenerationTimeout(f"task {task_id} did not finish in time")
            cancel.wait(min(self._design.poll_interval_s, remaining))

    def get_message(self, session_id: int, message_id: int) -> ChatMessage:
        """Fetch one chat message."""
        response = self._call("GET", f"{_CHAT}/sessions/{int(session_id)}/messages/{int(message_id)}")
        return _parse_message(json_object(_expect(response, "message")))

    def get_pending_actions(self, session_id: int) -> tuple[PendingAction, ...]:
        """The actions that wait for a confirmation now (authoritative)."""
        response = self._call("GET", f"{_CHAT}/check_session", params={"sessionId": session_id})
        body = json_object(_expect(response, "check_session"))
        if "sessionAgencyPendingActions" not in body:
            raise ProtocolError("'sessionAgencyPendingActions' is missing")
        return _parse_actions(body["sessionAgencyPendingActions"]) or ()

    # --- api/v1: OCS envelope -------------------------------------------------

    def upload_input_file(self, data: bytes, filename: str, mime: str) -> UploadedFile:
        """Upload a recording into the user's Assistant folder. Never retried."""
        response = self._call(
            "POST", f"{_API}/input-file", read_timeout=self._design.upload_read_timeout_s,
            files={"data": (filename, data, mime)}, data={"filename": filename},
        )
        if response.status_code != 200:
            try:
                reason = ocs_data(response)
            except ProtocolError:
                reason = None
            detail = f"input-file: HTTP {response.status_code}"
            if isinstance(reason, str) and reason:
                detail += f" ({reason[:200]})"
            raise ServerError(detail, status=response.status_code)
        body = ocs_object(response)
        return UploadedFile(_need_int(body, "fileId"), _need_str(body, "filePath"), time.time())

    def download_output_file(self, task_id: int, file_id: int) -> tuple[bytes, str]:
        """Download a task's output file: ``(bytes, content type)``."""
        response = self._call("GET", f"{_API}/task/{int(task_id)}/output-file/{int(file_id)}/download")
        return _audio_content(_expect(response, "output-file"))

    def assistant_folder_path(self) -> str:
        """Node path of the user's Assistant folder."""
        response = _expect(self._call("GET", f"{_API}/assistant-folder-path"), "assistant-folder-path")
        return _need_str(ocs_object(response), "path")

    # --- core text to speech: OCS envelope ------------------------------------

    def schedule_speech(self, text: str, time_left: float | None = None) -> int:
        """Schedule the speech for ``text`` and return the task id. Sent exactly once.

        Without the watermark, the spoken sentence "This was generated using Artificial
        Intelligence", as in the Assistant's own answers to a voice message."""
        body = {
            "type": ServerPart.TEXT_TO_SPEECH.value,
            "appId": config.DIR_NAME,
            "customId": config.DIR_NAME,
            "input": {"input": text},
            "includeWatermark": False,
        }
        with plain_http_session(self._design) as once:
            response = self._call("POST", f"{_TASKS}/schedule", session=once, time_left=time_left, json=body)
        return _need_int(ocs_object(_expect(response, "schedule")).get("task"), "id")

    def check_speech(self, task_id: int, time_left: float | None = None) -> int | None:
        """Ask once for the speech: its file id, or None while the task is not finished."""
        response = self._call("GET", f"{_TASKS}/task/{int(task_id)}", session=self._http(retries=False),
                              time_left=time_left)
        task = ocs_object(_expect(response, "task")).get("task")
        status = task.get("status") if isinstance(task, dict) else None
        if status in ("STATUS_SCHEDULED", "STATUS_RUNNING"):
            return None
        if status == "STATUS_SUCCESSFUL":
            return _need_int(task.get("output"), "speech")
        if status in ("STATUS_FAILED", "STATUS_CANCELLED"):
            raise TaskFailedError(f"text to speech task {task_id}: {status}")
        raise ProtocolError("the task has no known status")

    def download_task_file(self, task_id: int, file_id: int, time_left: float | None = None) -> tuple[bytes, str]:
        """Download a file of a core task: ``(bytes, content type)``."""
        response = self._call("GET", f"{_TASKS}/tasks/{int(task_id)}/file/{int(file_id)}",
                              session=self._http(retries=False), time_left=time_left)
        return _audio_content(_expect(response, "task file"))

    def make_speech(self, text: str, cancel: CancelToken) -> tuple[bytes, str]:
        """Let the server speak ``text``: ``(audio, content type)``.

        Raises GenerationTimeout after ``speech_timeout_s``, OperationCancelled when
        ``cancel`` is set, and other NCErrors."""
        deadline = time.monotonic() + self._design.speech_timeout_s

        def ask(what: str, call: Callable[[float], Any]) -> Any:
            """Repeat ``call(time left)`` until it returns something."""
            while True:
                _raise_if_cancelled(cancel)
                left = deadline - time.monotonic()
                if left <= 0:
                    raise GenerationTimeout(f"{what} did not finish in time")
                try:
                    result = call(left)
                except (NetworkError, ServerError) as exc:
                    if not self._is_transient(exc):
                        raise
                    log.info("%s: %s; trying again", what, exc.detail)
                    result = None
                _raise_if_cancelled(cancel)
                if result is not None:
                    return result
                cancel.wait(min(self._design.poll_interval_s, max(0.0, deadline - time.monotonic())))

        _raise_if_cancelled(cancel)
        task_id = self.schedule_speech(text, self._design.speech_timeout_s)
        what = f"text to speech task {task_id}"
        file_id = ask(what, lambda left: self.check_speech(task_id, left))
        return self._checked_audio(ask(what, lambda left: self.download_task_file(task_id, file_id, left)))

    # --- turns --------------------------------------------------------------

    def run_voice_turn(
        self,
        session_id: int,
        audio_path: Path,
        answer_dir: Path,
        cancel: CancelToken,
        on_uploaded: Callable[[UploadedFile], None],
        on_answer: AnswerCallback | None = None,
    ) -> TurnResult:
        """One voice turn: upload, message, generate, poll, transcript, audio, actions.

        ``on_answer`` gets the texts before the audio is there."""
        _raise_if_cancelled(cancel)
        suffix = audio_path.suffix.lower().lstrip(".")
        known = {ext: mime for ext, mime in config.AUDIO_FORMAT_FILES.values()}
        if suffix not in known:
            raise ValueError(f"unknown recording format {audio_path.suffix!r}")
        filename = f"{config.RETENTION.upload_name_prefix}{uuid.uuid4().hex}.{suffix}"
        uploaded = self.upload_input_file(audio_path.read_bytes(), filename, known[suffix])
        on_uploaded(uploaded)  # before anything can fail or be cancelled
        _raise_if_cancelled(cancel)
        human_id = self.add_voice_message(session_id, uploaded.file_id)
        _raise_if_cancelled(cancel)
        task_id = self.generate(session_id)
        message = self.wait_for_generation(task_id, session_id, cancel)
        transcript = None
        try:
            transcript = self.get_message(session_id, human_id).content.strip() or None
        except AuthError:
            raise
        except NCError as exc:
            log.warning("no transcript: %s", exc.detail)
        return self._finish_turn(session_id, task_id, human_id, message, transcript, answer_dir, cancel, on_answer)

    def run_confirmation_turn(
        self, session_id: int, confirm: bool, answer_dir: Path, cancel: CancelToken,
        on_answer: AnswerCallback | None = None,
    ) -> TurnResult:
        """Confirm (or reject) the pending actions and wait for the answer."""
        _raise_if_cancelled(cancel)
        human_id = self.add_confirmation_message(session_id)
        _raise_if_cancelled(cancel)
        task_id = self.generate(session_id, agency_confirm=1 if confirm else 0)
        message = self.wait_for_generation(task_id, session_id, cancel)
        return self._finish_turn(session_id, task_id, human_id, message, None, answer_dir, cancel, on_answer)

    def _finish_turn(
        self,
        session_id: int,
        task_id: int,
        human_id: int,
        message: ChatMessage,
        transcript: str | None,
        answer_dir: Path,
        cancel: CancelToken,
        on_answer: AnswerCallback | None,
    ) -> TurnResult:
        _raise_if_cancelled(cancel)
        text = message.content.strip()
        if text and on_answer is not None:
            on_answer(transcript, text)
        audio = self._fetch_answer_audio(message)
        _raise_if_cancelled(cancel)
        try:
            actions = self.get_pending_actions(session_id)
        except AuthError:
            raise
        except NCError as exc:
            log.warning("check_session failed, using the actions of the answer: %s", exc.detail)
            actions = message.pending_actions or ()
        if audio is None and not actions:
            audio = self._speak_answer(message.content, cancel)
        _raise_if_cancelled(cancel)  # after a stop nobody would delete the file
        path = self._save_answer_audio(audio, answer_dir) if audio is not None else None
        return TurnResult(
            task_id=task_id,
            human_message_id=human_id,
            assistant_message_id=message.id,
            user_transcript=transcript,
            answer_text=text,
            answer_audio_path=path,
            answer_mime=audio[1] if audio is not None and path is not None else None,
            pending_actions=actions,
        )

    @staticmethod
    def _checked_audio(audio: tuple[bytes, str]) -> tuple[bytes, str]:
        data, mime = audio
        if not data or mime in ("application/json", "text/html"):
            raise ProtocolError(f"the spoken answer is not audio ({mime or 'no type'}, {len(data)} bytes)")
        return audio

    def _fetch_answer_audio(self, message: ChatMessage) -> tuple[bytes, str] | None:
        """The spoken answer that came with the message. Without it the turn still counts."""
        audio = next((a for a in message.attachments if a.type == "Audio"), None)
        if audio is None:
            return None
        # After a confirmation the audio belongs to a separate text-to-speech task.
        task_id = audio.ocp_task_id if audio.ocp_task_id is not None else message.ocp_task_id
        try:
            if task_id is None:
                raise ProtocolError("the spoken answer has no task id")
            return self._checked_audio(self.download_output_file(task_id, audio.file_id))
        except AuthError:
            raise
        except NCError as exc:
            log.warning("no spoken answer: %s", exc.detail)
            return None

    def _speak_answer(self, text: str, cancel: CancelToken) -> tuple[bytes, str] | None:
        """Request the speech for an answer without audio: the server sends none after a
        confirmation (api-contract.md 5.2). If that fails, the text still counts."""
        text = speakable(text)
        if not text:
            return None
        try:
            return self.make_speech(text, cancel)
        except (AuthError, OperationCancelled):
            raise
        except NCError as exc:
            log.warning("cannot speak the answer: %s", exc.detail)
            return None

    def _save_answer_audio(self, audio: tuple[bytes, str], answer_dir: Path) -> Path | None:
        """Save the spoken answer (mode 0600), or None if that is impossible."""
        data, mime = audio
        path = answer_dir / f"{uuid.uuid4().hex}.{config.ANSWER_MIME_EXT.get(mime, 'bin')}"
        try:
            config.ensure_private_dirs(answer_dir)  # a cleaning tool may have removed the cache
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(data)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        except OSError as exc:  # for example a full disk: the text still counts
            log.warning("cannot save the spoken answer: %s", exc.strerror)
            return None
        return path

    # --- WebDAV ---------------------------------------------------------------

    def _segments(self, file_path: str) -> list[str]:
        """Path segments below the user's files; ProtocolError for anything outside."""
        prefix = f"/{self.user_id}/files/"
        if not self.user_id or "/" in self.user_id or self.user_id in (".", ".."):
            raise ProtocolError("unusable user id")
        if not file_path.startswith(prefix):
            raise ProtocolError("the path is not in the user's files")
        rest = file_path[len(prefix):]
        segments = rest.split("/") if rest else []
        # HTTP libraries and servers resolve "..", which could leave the user's files.
        if any(s in ("", ".", "..") or "\0" in s for s in segments):
            raise ProtocolError("the path has an empty or relative part")
        return segments

    def dav_url(self, file_path: str) -> str:
        """WebDAV URL of the node path ``/<user id>/files/<path>``."""
        quoted = [quote(s, safe="") for s in (self.user_id, *self._segments(file_path))]
        return self._server + _DAV_FILES + "/".join(quoted)

    def _dav(self, method: str, file_path: str, **kw: Any) -> requests.Response:
        return self._call(method, self.dav_url(file_path)[len(self._server):], **kw)

    def delete_node_path(self, file_path: str) -> DeleteOutcome:
        """Delete a file for good, bypassing the trash bin (F2)."""
        if not self._segments(file_path):
            raise ProtocolError("refusing to delete the user's whole files folder")
        response = self._dav("DELETE", file_path, headers={"X-NC-Skip-Trashbin": "true"})
        if response.status_code == 404:
            return DeleteOutcome.GONE
        _expect(response, "DELETE", 200, 204)
        return DeleteOutcome.DELETED

    def find_node(self, file_id: int) -> RemoteFile | None:
        """The file or folder that has this id now, or None."""
        scope = escape(f"/files/{quote(self.user_id, safe='')}")
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<d:searchrequest xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:basicsearch>'
            "<d:select><d:prop><oc:fileid/><d:getlastmodified/><d:resourcetype/></d:prop></d:select>"
            f"<d:from><d:scope><d:href>{scope}</d:href><d:depth>infinity</d:depth></d:scope></d:from>"
            f"<d:where><d:eq><d:prop><oc:fileid/></d:prop><d:literal>{int(file_id)}</d:literal></d:eq></d:where>"
            "<d:orderby/></d:basicsearch></d:searchrequest>"
        )
        response = self._call(
            "SEARCH", "/remote.php/dav/", data=body.encode(), headers={"Content-Type": "text/xml; charset=utf-8"}
        )
        for entry in self._parse_multistatus(_expect(response, "SEARCH", 207).content):
            if entry.file_id == file_id:
                return entry
        return None

    def list_folder(self, folder_path: str) -> list[RemoteFile]:
        """Direct children of a folder; empty if the folder does not exist (yet)."""
        prefix = f"/{self.user_id}/files/"
        folder = folder_path.rstrip("/")
        if folder + "/" == prefix:
            folder = prefix
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">'
            "<d:prop><oc:fileid/><d:getlastmodified/><d:resourcetype/></d:prop></d:propfind>"
        )
        response = self._dav(
            "PROPFIND", folder, data=body.encode(),
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
        )
        if response.status_code == 404:
            return []
        parent = folder.rstrip("/")
        entries = self._parse_multistatus(_expect(response, "PROPFIND", 207).content)
        return [e for e in entries if e.file_path.rpartition("/")[0] == parent]

    def _parse_multistatus(self, xml: bytes) -> list[RemoteFile]:
        try:
            root = ET.fromstring(xml)
        except ET.ParseError:
            raise ProtocolError("the WebDAV answer is not XML") from None
        files = []
        for response in root.findall("d:response", _NS):
            path = self._node_path(response.findtext("d:href", "", _NS))
            if path is None:
                continue
            for propstat in response.findall("d:propstat", _NS):
                prop = propstat.find("d:prop", _NS)
                if prop is None or " 200" not in propstat.findtext("d:status", "", _NS):
                    continue
                try:
                    modified = parsedate_to_datetime(prop.findtext("d:getlastmodified", "", _NS)).timestamp()
                except (TypeError, ValueError):
                    # Without a date the file could look old enough to delete.
                    log.warning("ignoring a WebDAV entry without a valid date")
                    continue
                files.append(
                    RemoteFile(
                        file_id=_to_int(prop.findtext("oc:fileid", None, _NS)),
                        file_path=path,
                        last_modified=modified,
                        is_dir=prop.find("d:resourcetype/d:collection", _NS) is not None,
                    )
                )
        return files

    def _node_path(self, href: str) -> str | None:
        """``.../remote.php/dav/files/alice/a%20b`` -> ``/alice/files/a b``; None if
        it is not a path in this user's files. The files folder itself is None too."""
        _, found, rest = urlsplit(href.strip()).path.partition(_DAV_FILES)
        user, _, encoded = rest.rstrip("/").partition("/")
        if not found or unquote(user) != self.user_id or not encoded:
            return None
        segments = [unquote(s) for s in encoded.split("/")]
        if any("/" in s for s in segments):
            return None
        path = f"/{self.user_id}/files/" + "/".join(segments)
        try:
            self._segments(path)
        except ProtocolError:
            return None
        return path
