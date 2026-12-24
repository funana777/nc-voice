# SPDX-License-Identifier: AGPL-3.0-or-later
"""A small fake Nextcloud for tests: login, OCS, Assistant chat and WebDAV.

Behaviour follows docs/api-contract.md. It checks request shapes like the real
server does (Basic auth, OCS-APIRequest, the Audio attachment), so a wrong
client fails here too.

    with FakeNextcloud(polls_before_done=0) as nc:
        client = NCClient(nc.credentials())
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from email import message_from_bytes
from email.message import Message
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qs, quote, unquote, urlsplit
from xml.sax.saxutils import escape

from nc_voice import config
from nc_voice.types import Credentials

MP3 = b"ID3\x04fake mp3 answer"
SPEECH = b"ID3\x04fake mp3 speech of a core task"
CHAT = "/ocs/v2.php/apps/assistant/chat"
TASKS = "/ocs/v2.php/taskprocessing"
API = "/ocs/v2.php/apps/assistant/api/v1"
DAV = "/remote.php/dav"


class Request(NamedTuple):
    method: str
    path: str  # with the query, as sent
    headers: Message  # case-insensitive get()
    body: bytes


def make_certificate(directory: Path) -> tuple[Path, Path]:
    """Self-signed certificate for 127.0.0.1: (cert, key). Needs openssl."""
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-keyout", str(key),
         "-out", str(cert), "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, capture_output=True,
    )
    return cert, key


class FakeNextcloud:
    def __init__(
        self,
        *,
        task_types: set[str] | None = None,
        assistant_enabled: bool = True,
        assistant_installed: bool = True,
        polls_before_done: int = 2,
        turn_script: list[dict[str, Any]] | None = None,
        require_ocs_header: bool = True,
        login_polls_before_ready: int = 3,
        fail_next: dict[str, int | list[int]] | None = None,
        tls: bool = False,
        stale_pending_in_200: bool = False,
        drop_generate_response: bool = False,
        user_id: str = "alice",
        login_name: str = "alice@example.com",
        base_path: str = "",
        drop_writes_on_used_connections: bool = False,
    ) -> None:
        self.task_types = {p.value for p in config.REQUIRED_PARTS} if task_types is None else set(task_types)
        self.assistant_enabled = assistant_enabled
        self.assistant_installed = assistant_installed
        self.polls_before_done = polls_before_done
        self.turn_script = list(turn_script or [])
        self.require_ocs_header = require_ocs_header
        self.login_polls_before_ready = login_polls_before_ready
        self.fail_next = dict(fail_next or {})  # path prefix -> status(es) for the next request(s)
        self.redirects: dict[str, tuple[int, str]] = {}  # path prefix -> (status, Location)
        self.tls = tls
        self.stale_pending_in_200 = stale_pending_in_200
        self.drop_generate_response = drop_generate_response
        self.user_id = user_id
        self.login_name = login_name
        self.app_password = "APPPW-" + secrets.token_hex(12)
        self.base_path = base_path
        # like a kept connection that died when the computer changed networks
        self.drop_writes_on_used_connections = drop_writes_on_used_connections

        self.requests: list[Request] = []
        self.files: dict[str, tuple[int, bytes, float]] = {}
        self.trashbin: list[str] = []  # files deleted without X-NC-Skip-Trashbin
        self.sessions: dict[int, dict[str, Any]] = {}
        self.messages: dict[int, dict[str, Any]] = {}
        self.tasks: dict[int, dict[str, Any]] = {}
        self.outputs: dict[tuple[int, int], tuple[bytes, str]] = {}
        # Core text to speech, asked for with POST taskprocessing/schedule.
        self.speech_tasks: dict[int, dict[str, Any]] = {}
        self.speech_status = "STATUS_SUCCESSFUL"  # how it ends; STATUS_RUNNING = never
        self.speech: tuple[bytes, str] = (SPEECH, "audio/mpeg")
        self.poll_token: str | None = None
        self.login_done = False  # the app password was handed out
        self.revoked = False
        self.login_body: dict[str, Any] | None = None  # replaces the /login/v2 answer
        self.cert_file: Path | None = None
        self.lock = threading.RLock()
        self._last_id = 100
        self._tmp: str | None = None

    # --- lifecycle ----------------------------------------------------------

    def __enter__(self) -> "FakeNextcloud":
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), type("Handler", (_Handler,), {"nc": self}))
        self._server.daemon_threads = True
        self._server.handle_error = lambda *_args: None  # clients may hang up
        scheme = "http"
        if self.tls:
            self._tmp = tempfile.mkdtemp(prefix="nc-voice-tls-")
            self.cert_file, key = make_certificate(Path(self._tmp))
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.cert_file, key)
            self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
            scheme = "https"
        self.origin = f"{scheme}://127.0.0.1:{self._server.server_address[1]}"
        self.url = self.origin + self.base_path
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        if self._tmp:
            shutil.rmtree(self._tmp)

    # --- helpers for tests ----------------------------------------------------

    def credentials(self) -> Credentials:
        return Credentials(self.url, self.login_name, self.app_password, self.user_id)

    def sent(self, method: str, path_part: str) -> list[Request]:
        """Requests with this method whose path contains ``path_part``."""
        return [r for r in list(self.requests) if r.method == method and path_part in r.path]

    def add_file(self, node_path: str, data: bytes = b"x", mtime: float | None = None) -> int:
        with self.lock:
            file_id = self.next_id()
            self.files[node_path] = (file_id, data, time.time() if mtime is None else mtime)
            return file_id

    def set_mtime(self, node_path: str, ts: float) -> None:
        with self.lock:
            file_id, data, _ = self.files[node_path]
            self.files[node_path] = (file_id, data, ts)

    def next_id(self) -> int:
        with self.lock:
            self._last_id += 1
            return self._last_id


class _Handler(BaseHTTPRequestHandler):
    nc: FakeNextcloud
    protocol_version = "HTTP/1.1"
    timeout = 20
    used = False  # this connection has served a request

    def log_message(self, *_args: object) -> None:
        pass

    # --- plumbing -------------------------------------------------------------

    def _reply(self, status: int, body: bytes = b"", ctype: str = "application/json", **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # The real server sends session cookies with every answer.
        self.send_header("Set-Cookie", "nc_session=abc; path=/")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _raw(self, status: int, body: Any) -> None:
        self._reply(status, json.dumps(body).encode())

    def _ocs(self, status: int, data: Any) -> None:
        meta = {"status": "ok" if status == 200 else "failure", "statuscode": status, "message": None}
        self._raw(status, {"ocs": {"meta": meta, "data": data}})

    def _authorized(self) -> bool:
        kind, _, value = self.headers.get("Authorization", "").partition(" ")
        expected = f"{self.nc.login_name}:{self.nc.app_password}".encode()
        try:
            return kind == "Basic" and base64.b64decode(value) == expected and not self.nc.revoked
        except ValueError:
            return False

    def _json(self) -> dict[str, Any]:
        if "application/json" not in self.headers.get("Content-Type", ""):
            return {}
        return json.loads(self.body)

    def _handle(self) -> None:
        nc = self.nc
        self.body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        used, self.used = self.used, True
        if used and nc.drop_writes_on_used_connections and self.command in ("PUT", "POST"):
            self.close_connection = True
            return
        with nc.lock:
            nc.requests.append(Request(self.command, self.path, self.headers, self.body))
            url = urlsplit(self.path)
            if not url.path.startswith(nc.base_path + "/"):
                return self._reply(404)
            self.route = url.path[len(nc.base_path):]
            self.query = {k: v[0] for k, v in parse_qs(url.query).items()}
            for prefix, (status, location) in nc.redirects.items():
                if self.route.startswith(prefix):
                    return self._reply(status, Location=location)
            for prefix, planned in list(nc.fail_next.items()):
                if self.route.startswith(prefix):
                    statuses = [planned] if isinstance(planned, int) else list(planned)
                    status = statuses.pop(0)
                    if statuses:
                        nc.fail_next[prefix] = statuses
                    else:
                        del nc.fail_next[prefix]
                    return self._reply(status, b"<html>error</html>", "text/html")
            if self.command == "POST" and self.route == "/index.php/login/v2":
                return self._login_start()
            if self.command == "POST" and self.route == "/index.php/login/v2/poll":
                return self._login_poll()
            if not self._authorized():
                return self._raw(401, {"message": "Current user is not logged in"})
            if self.route.startswith("/ocs/"):
                if nc.require_ocs_header and self.headers.get("OCS-APIRequest") != "true":
                    return self._raw(412, {"message": "CSRF check failed"})
                return self._ocs_route()
            if self.route.startswith(DAV + "/"):
                return self._dav_route()
            return self._reply(404)

    do_GET = do_POST = do_PUT = do_DELETE = do_PROPFIND = do_SEARCH = _handle

    # --- login ------------------------------------------------------------------

    def _login_start(self) -> None:
        nc = self.nc
        nc.poll_token = "POLLTOKEN-" + secrets.token_hex(16)
        nc.login_done = False
        body = nc.login_body or {
            "poll": {"token": nc.poll_token, "endpoint": f"{nc.url}/index.php/login/v2/poll"},
            "login": f"{nc.url}/index.php/login/v2/flow/{secrets.token_hex(8)}",
        }
        self._raw(200, body)

    def _login_poll(self) -> None:
        nc = self.nc
        token = parse_qs(self.body.decode()).get("token", [""])[0]
        if token != nc.poll_token or nc.login_done:
            return self._raw(404, [])
        if nc.login_polls_before_ready > 0:
            nc.login_polls_before_ready -= 1
            return self._raw(404, [])
        nc.login_done = True
        self._raw(200, {"server": nc.url, "loginName": nc.login_name, "appPassword": nc.app_password})

    # --- OCS ----------------------------------------------------------------------

    def _ocs_route(self) -> None:
        nc, key = self.nc, (self.command, self.route)
        if key == ("GET", "/ocs/v2.php/cloud/capabilities"):
            capabilities: dict[str, Any] = {"files": {"undelete": True}}
            if nc.assistant_installed:
                capabilities["assistant"] = {"version": "4.4.0", "enabled": nc.assistant_enabled}
            return self._ocs(200, {"version": {"major": 35}, "capabilities": capabilities})
        if key == ("GET", "/ocs/v2.php/cloud/user"):
            return self._ocs(200, {"id": nc.user_id, "display-name": "Alice"})
        if key == ("GET", "/ocs/v2.php/taskprocessing/tasktypes"):
            return self._ocs(200, {"types": {t: {"name": t} for t in sorted(nc.task_types)} or []})
        if self.route.startswith(TASKS + "/"):
            return self._task_route()
        if key == ("DELETE", "/ocs/v2.php/core/apppassword"):
            nc.revoked = True
            return self._ocs(200, [])
        if key == ("GET", f"{API}/assistant-folder-path"):
            return self._ocs(200, {"path": f"/{nc.user_id}/files/Assistant"})
        if key == ("POST", f"{API}/input-file"):
            return self._upload()
        if key == ("PUT", f"{CHAT}/new_session"):
            return self._new_session()
        if key == ("PUT", f"{CHAT}/new_message"):
            return self._new_message()
        if key == ("GET", f"{CHAT}/generate"):
            return self._generate()
        if key == ("GET", f"{CHAT}/check_generation"):
            return self._check_generation()
        if key == ("GET", f"{CHAT}/check_session"):
            session = nc.sessions.get(int(self.query["sessionId"]))
            if session is None:
                return self._raw(404, {"error": "Session not found"})
            return self._raw(200, {
                "messageTaskId": None, "titleTaskId": None, "sessionTitle": session["title"],
                "is_remembered": False, "sessionAgencyPendingActions": session["pending"],
            })
        match = re.fullmatch(CHAT + r"/sessions/(\d+)/messages/(\d+)", self.route)
        if match and self.command == "GET":
            message = nc.messages.get(int(match[2]))
            if message is None or message["session_id"] != int(match[1]):
                return self._raw(404, {"error": "Message not found"})
            return self._raw(200, message)
        match = re.fullmatch(API + r"/task/(\d+)/output-file/(\d+)/download", self.route)
        if match and self.command == "GET":
            output = nc.outputs.get((int(match[1]), int(match[2])))
            if output is None:
                return self._ocs(404, "")
            return self._reply(200, output[0], output[1])
        self._ocs(404, [])

    def _task_route(self) -> None:
        """Core text to speech. The answers were compared with a Nextcloud 35.0.4 server."""
        nc = self.nc
        if (self.command, self.route) == ("POST", f"{TASKS}/schedule"):
            body = self._json()
            if body.get("type") not in nc.task_types:
                return self._ocs(412, {"message": "No task processing provider is installed that can handle this "
                                                  f"task type: {body.get('type')}"})
            if not isinstance(body.get("input"), dict) or "input" not in body["input"]:
                return self._ocs(400, {"message": 'Missing key: "input"'})
            now = int(time.time())
            task = {
                "id": nc.next_id(), "type": body["type"], "lastUpdated": now, "status": "STATUS_SCHEDULED",
                "userId": nc.user_id, "appId": body["appId"], "input": {"voice": "en", "speed": 1, **body["input"]},
                "output": None, "customId": body.get("customId", ""), "completionExpectedAt": now + 28,
                "progress": None, "scheduledAt": now, "startedAt": None, "endedAt": None, "allowCleanup": True,
                "includeWatermark": body.get("includeWatermark", True), "userFacingErrorMessage": None,
                "preferStreaming": False,
            }
            nc.speech_tasks[task["id"]] = {"task": task, "polls": 0}
            return self._ocs(200, {"task": task})
        match = re.fullmatch(TASKS + r"/task/(\d+)", self.route)
        if match and self.command == "GET":
            entry = nc.speech_tasks.get(int(match[1]))
            if entry is None:
                return self._ocs(404, {"message": "Task not found"})
            task = entry["task"]
            if entry["polls"] < nc.polls_before_done:
                entry["polls"] += 1
                task["status"] = "STATUS_SCHEDULED" if entry["polls"] == 1 else "STATUS_RUNNING"
            elif task["status"] != nc.speech_status:
                task["status"] = nc.speech_status
                if nc.speech_status == "STATUS_SUCCESSFUL":
                    task["output"] = {"speech": nc.next_id()}
            return self._ocs(200, {"task": task})
        match = re.fullmatch(TASKS + r"/tasks/(\d+)/file/(\d+)", self.route)
        if match and self.command == "GET":
            entry = nc.speech_tasks.get(int(match[1]))
            if entry is None or (entry["task"]["output"] or {}).get("speech") != int(match[2]):
                return self._ocs(404, {"message": "Not found"})
            return self._reply(200, *nc.speech, Content_Disposition='attachment; filename="1798149632-26904.mp3"')
        self._ocs(404, [])

    def _upload(self) -> None:
        nc = self.nc
        head = f"Content-Type: {self.headers.get('Content-Type')}\r\n\r\n".encode()
        parts = {}
        form = message_from_bytes(head + self.body)
        for part in form.get_payload() if form.is_multipart() else []:
            parts[part.get_param("name", header="content-disposition")] = part.get_payload(decode=True)
        if "data" not in parts:
            return self._ocs(400, "Invalid input data received")
        name = time.strftime("%Y-%m-%d_%H.%M.%S")
        if parts.get("filename"):
            name += " " + parts["filename"].decode().replace(":", ".")
        path = f"/{nc.user_id}/files/Assistant/{name}"
        self._ocs(200, {"fileId": nc.add_file(path, parts["data"]), "filePath": path})

    def _new_session(self) -> None:
        nc = self.nc
        session = {"id": nc.next_id(), "title": self._json().get("title"), "pending": None, "task": None}
        nc.sessions[session["id"]] = session
        self._raw(200, {"session": {
            "id": session["id"], "user_id": nc.user_id, "title": session["title"], "agency_pending_actions": None,
        }})

    def _add_message(self, session_id: int, role: str, content: str, attachments: list | None,
                     task_id: int | None = None) -> dict[str, Any]:
        message = {
            "id": self.nc.next_id(), "session_id": session_id, "role": role, "content": content,
            "timestamp": int(time.time()), "ocp_task_id": task_id, "sources": "[]", "reasoning": None,
            "attachments": attachments or [],
        }
        self.nc.messages[message["id"]] = message
        return message

    def _new_message(self) -> None:
        body = self._json()
        if body.get("sessionId") not in self.nc.sessions:
            return self._raw(404, {"error": "Session not found"})
        self._raw(200, self._add_message(body["sessionId"], body["role"], body["content"], body.get("attachments")))

    def _generate(self) -> None:
        nc = self.nc
        session = nc.sessions.get(int(self.query["sessionId"]))
        if session is None:
            return self._raw(404, {"error": "Session not found"})
        if session["task"] is not None:
            return self._raw(400, {"error": "session_already_thinking"})
        confirm = int(self.query.get("agencyConfirm", 0))
        if confirm and not session["pending"]:
            return self._raw(400, {"error": "no_pending_actions"})
        human = [m for m in nc.messages.values() if m["session_id"] == session["id"] and m["role"] == "human"][-1]
        audio = human["attachments"][0] if human["attachments"] else None
        if audio is not None:
            known = {file_id for file_id, _, _ in nc.files.values()}
            if audio.get("type") != "Audio" or audio.get("file_id") not in known:
                return self._raw(400, {"error": "validation_failed"})
        turn = {
            "transcript": "What is on my calendar?", "answer": "You have two meetings.", "audio": MP3,
            "audio_mime": "audio/mpeg", "pending_actions": None, "fail": None,
            "undelivered": False,  # the task is done, but text to speech failed: no answer, ever
            **(nc.turn_script.pop(0) if nc.turn_script else {}),
        }
        task_id = nc.next_id()
        nc.tasks[task_id] = {"session": session, "human": human, "voice": audio is not None, "turn": turn,
                             "polls": 0, "answer": None}
        session["task"] = task_id
        if nc.drop_generate_response:
            self.close_connection = True
            return
        self._raw(200, {"taskId": task_id})

    def _check_generation(self) -> None:
        nc = self.nc
        task = nc.tasks.get(int(self.query["taskId"]))
        if task is None or task["session"]["id"] != int(self.query["sessionId"]):
            return self._raw(404, {"error": "task_not_found"})
        session, turn = task["session"], task["turn"]
        if task["polls"] < nc.polls_before_done:
            task["polls"] += 1
            return self._raw(417, {"task_status": min(task["polls"], 3), "slow_pickup": False})
        session["task"] = None
        if turn["undelivered"]:
            return self._raw(417, {"task_status": 3, "slow_pickup": False})
        if turn["fail"]:
            return self._raw(400, {"error": "task_failed_or_canceled", "task_status": 4,
                                   "userFacingErrorMessage": None, **turn["fail"]})
        previous = session["pending"]
        if task["answer"] is None:
            task["answer"] = self._finish_task(int(self.query["taskId"]), task)
        shown = previous if nc.stale_pending_in_200 else session["pending"]
        self._raw(200, {**task["answer"], "sessionAgencyPendingActions": shown})

    def _finish_task(self, task_id: int, task: dict[str, Any]) -> dict[str, Any]:
        nc, turn, session = self.nc, task["turn"], task["session"]
        if task["voice"]:
            task["human"]["content"] = turn["transcript"]
        attachments = []
        if turn["answer"] and turn["audio"] is not None:
            file_id, audio_task = nc.next_id(), task_id
            attachment = {"type": "Audio", "file_id": file_id}
            if not task["voice"]:  # spoken by a separate text-to-speech task
                audio_task = attachment["ocp_task_id"] = nc.next_id()
            nc.outputs[(audio_task, file_id)] = (turn["audio"], turn["audio_mime"])
            attachments.append(attachment)
        session["pending"] = turn["pending_actions"]
        return self._add_message(session["id"], "assistant", turn["answer"], attachments, task_id)

    # --- WebDAV -----------------------------------------------------------------

    def _dav_route(self) -> None:
        nc = self.nc
        if self.command == "SEARCH" and self.route == DAV + "/":
            root = ET.fromstring(self.body)
            scope = unquote(root.findtext(".//{DAV:}scope/{DAV:}href", ""))
            wanted = int(root.findtext(".//{DAV:}where//{DAV:}literal", "0"))
            if scope != f"/files/{nc.user_id}":
                return self._reply(400)
            return self._multistatus([(p, f) for p, f in nc.files.items() if f[0] == wanted])
        head = f"{DAV}/files/{quote(nc.user_id, safe='')}/"
        if not (self.route + "/").startswith(head):
            return self._reply(403)
        path = f"/{nc.user_id}/files/{unquote(self.route[len(head):])}".rstrip("/")
        if self.command == "DELETE":
            if path not in nc.files:
                return self._reply(404, b"<d:error xmlns:d='DAV:'/>", "application/xml")
            del nc.files[path]
            if self.headers.get("X-NC-Skip-Trashbin") != "true":
                nc.trashbin.append(path)
            return self._reply(204)
        if self.command == "PROPFIND" and self.headers.get("Depth") == "1":
            below = [(p, f) for p, f in nc.files.items() if p.startswith(path + "/")]
            if not below:
                return self._reply(404, b"<d:error xmlns:d='DAV:'/>", "application/xml")
            children: dict[str, tuple | None] = {path: None}
            for p, f in below:
                name, _, deeper = p[len(path) + 1:].partition("/")
                children[f"{path}/{name}"] = None if deeper else f
            return self._multistatus(list(children.items()))
        self._reply(405)

    def _multistatus(self, items: list[tuple[str, tuple | None]]) -> None:
        nc = self.nc
        out = ['<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">']
        prefix = f"/{nc.user_id}/files"
        for path, file in items:
            href = f"{nc.base_path}{DAV}/files/{quote(nc.user_id, safe='')}{quote(path[len(prefix):])}"
            href += "" if file else "/"
            file_id, _, mtime = file or (1, b"", 0.0)
            kind = "" if file else "<d:collection/>"
            out.append(
                f"<d:response><d:href>{escape(href)}</d:href><d:propstat><d:prop><oc:fileid>{file_id}</oc:fileid>"
                f"<d:getlastmodified>{formatdate(mtime, usegmt=True)}</d:getlastmodified>"
                f"<d:resourcetype>{kind}</d:resourcetype></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
                "<d:propstat><d:prop><oc:size/></d:prop><d:status>HTTP/1.1 404 Not Found</d:status></d:propstat>"
                "</d:response>"
            )
        out.append("</d:multistatus>")
        self._reply(207, "".join(out).encode(), "application/xml; charset=utf-8")
