# SPDX-License-Identifier: AGPL-3.0-or-later
"""NCClient against the fake Nextcloud."""

from __future__ import annotations

import base64
import dataclasses
import json
import logging
import re
import shutil
import socket
import stat
import struct
import threading
import time
from email import message_from_bytes
from urllib.parse import urlsplit

import pytest
from urllib3.exceptions import ProtocolError as ConnectionBroken

from fake_server import API, CHAT, MP3, SPEECH, TASKS, FakeNextcloud

from nc_voice import api, config
from nc_voice.api import NCClient, make_http_session, normalise_server, request
from nc_voice.types import (
    AnswerLostError,
    AssistantNotInstalledError,
    AuthError,
    Credentials,
    DeleteOutcome,
    ErrorKind,
    GenerationTimeout,
    NetworkError,
    OperationCancelled,
    ProtocolError,
    ServerBusyError,
    ServerError,
    ServerPart,
    TaskFailedError,
    TLSError,
)

FAST = dataclasses.replace(
    config.NETWORK, connect_timeout_s=2.0, read_timeout_s=5.0, poll_interval_s=0.01, generation_timeout_s=5.0,
    retry_backoff_factor=0.0,
)
ACTION = {"name": "Create event", "icon": "calendar", "args": {"title": "Lunch"}}


@pytest.fixture
def nc():
    with FakeNextcloud() as server:
        yield server


def make_client(server: FakeNextcloud, **changes) -> NCClient:
    return NCClient(server.credentials(), design=dataclasses.replace(FAST, **changes))


@pytest.fixture
def client(nc):
    return make_client(nc)


@pytest.fixture
def recording(tmp_path):
    path = tmp_path / "recording.wav"
    path.write_bytes(b"RIFF\x00\x01binary\r\n--audio")
    return path


@pytest.fixture
def voice_turn(client, recording, tmp_path):
    """Run one voice turn in a new session: call it with (client=, cancel=, session=)."""
    answers = tmp_path / "answers"
    answers.mkdir()

    def run(client=client, cancel=None, session=None, on_uploaded=lambda _f: None):
        session = client.create_session(None) if session is None else session
        return client.run_voice_turn(session, recording, answers, cancel or threading.Event(), on_uploaded)

    run.answers = answers
    return run


# --- addresses ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("cloud.example.com", "https://cloud.example.com"),
        ("  https://cloud.example.com/  ", "https://cloud.example.com"),
        ("http://localhost:8080/", "http://localhost:8080"),
        ("https://host/nextcloud/", "https://host/nextcloud"),
        ("https://host/nextcloud/index.php", "https://host/nextcloud"),
        ("https://host/index.php/login/v2/flow/abc", "https://host"),
        ("https://host/nc/login/v2/flow/abc?x=1#y", "https://host/nc"),
        ("https://host/index.php/apps/files/", "https://host"),
        ("HTTPS://Cloud.Example.com", "https://cloud.example.com"),
        ("https://user:secret@host/nc", "https://host/nc"),
        ("https://[::1]:8443/", "https://[::1]:8443"),
    ],
)
def test_normalise_server(typed, expected):
    assert normalise_server(typed) == expected


@pytest.mark.parametrize("typed", ["", "   ", "ftp://host", "file:///etc/passwd", "https://", "a b", "https://h:port"])
def test_normalise_server_rejects(typed):
    with pytest.raises(NetworkError):
        normalise_server(typed)


# --- HTTP rules ----------------------------------------------------------------


def test_headers_on_every_request(nc, client, voice_turn):
    client.check_server()
    result = voice_turn()
    client.list_folder(client.assistant_folder_path())
    client.find_node(1)
    client.delete_node_path("/alice/files/none")
    assert result.answer_text
    assert len(nc.requests) > 12
    expected = "Basic " + base64.b64encode(f"{nc.login_name}:{nc.app_password}".encode()).decode()
    for sent in nc.requests:
        assert sent.headers.get("OCS-APIRequest") == "true", sent.path
        assert sent.headers.get("Accept") == "application/json", sent.path
        assert sent.headers.get("User-Agent") == "NC Voice (Linux)", sent.path
        assert sent.headers.get("Authorization") == expected, sent.path
        assert sent.headers.get("Cookie") is None, sent.path
        assert nc.app_password not in sent.path


def test_credentials_are_utf8():
    with FakeNextcloud(login_name="Łukasz.ü") as nc:
        assert make_client(nc).get_capabilities()["assistant"]


def test_get_is_retried_on_503(nc, client):
    nc.fail_next["/ocs/v2.php/cloud/capabilities"] = [503, 503]
    assert "assistant" in client.get_capabilities()
    assert len(nc.sent("GET", "/capabilities")) == 3


def test_long_retry_after_is_capped():
    class Response:
        headers = {"Retry-After": "120"}

    retry = make_http_session().get_adapter("https://x").max_retries
    assert retry.get_retry_after(Response()) == config.NETWORK.retry_after_max_s
    # urllib3 builds a new object after each failure; the cap must survive that.
    after_failure = retry.increment("GET", "/", None, ConnectionBroken())
    assert after_failure.total == retry.total - 1
    assert after_failure.get_retry_after(Response()) == config.NETWORK.retry_after_max_s


def test_401_is_an_auth_error_everywhere(nc, client, recording, tmp_path):
    nc.revoked = True
    calls = [
        client.get_capabilities, client.get_task_type_ids, client.check_server, client.assistant_folder_path,
        lambda: client.create_session("x"), lambda: client.add_voice_message(1, 2), lambda: client.generate(1),
        lambda: client.check_generation(1, 2), lambda: client.get_message(1, 2),
        lambda: client.get_pending_actions(1), lambda: client.upload_input_file(b"x", "x.wav", "audio/wav"),
        lambda: client.download_output_file(1, 2), lambda: client.delete_node_path("/alice/files/x"),
        lambda: client.find_node(1), lambda: client.list_folder("/alice/files/Assistant"),
        lambda: client.run_voice_turn(1, recording, tmp_path, threading.Event(), lambda _f: None),
        lambda: client.run_confirmation_turn(1, True, tmp_path, threading.Event()),
    ]
    for call in calls:
        with pytest.raises(AuthError):
            call()


def test_unreachable_server_is_a_network_error():
    with FakeNextcloud() as nc:
        client = make_client(nc)
    with pytest.raises(NetworkError):
        client.get_capabilities()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_to_another_host_is_never_followed(nc, client, recording, tmp_path, status):
    with FakeNextcloud() as evil:
        nc.redirects["/"] = (status, evil.url + "/collect")
        for call in (
            client.get_capabilities,
            lambda: client.create_session("x"),
            lambda: client.generate(1),
            lambda: client.upload_input_file(b"voice", "x.wav", "audio/wav"),
            lambda: client.delete_node_path("/alice/files/x"),
            lambda: client.list_folder("/alice/files/Assistant"),
        ):
            with pytest.raises(ServerError) as error:
                call()
            assert error.value.status == status
        assert evil.requests == []


def test_same_origin_redirect_only_for_plain_reads(nc, client):
    nc.redirects["/ocs/v2.php/cloud/capabilities"] = (302, "/ocs/v2.php/cloud/user?format=json")
    with make_http_session(FAST) as session:
        response = request(session, "GET", nc.url + "/ocs/v2.php/cloud/capabilities", verify=True,
                           auth=(nc.login_name, nc.app_password), params={"format": "json"})
    assert response.json()["ocs"]["data"]["id"] == "alice"

    nc.redirects = {"/remote.php": (308, "/remote.php/dav/files/alice/other"), CHAT: (307, f"{CHAT}/elsewhere")}
    nc.requests.clear()
    for call in (lambda: client.delete_node_path("/alice/files/x"), lambda: client.generate(1)):
        with pytest.raises(ServerError):
            call()
    assert len(nc.requests) == 2


def test_redirect_loop_ends(nc, client):
    nc.redirects["/ocs/v2.php/cloud/capabilities"] = (302, "/ocs/v2.php/cloud/capabilities")
    with pytest.raises(ServerError):
        client.get_capabilities()
    assert len(nc.requests) < 10


def test_anonymous_request_does_not_use_netrc(nc, tmp_path, monkeypatch):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login bob password hunter2\n")
    monkeypatch.setenv("NETRC", str(netrc))
    with make_http_session(FAST) as session:
        request(session, "POST", nc.url + "/index.php/login/v2", verify=True)
    assert nc.requests[0].headers.get("Authorization") is None


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_tls(monkeypatch, tmp_path):
    with FakeNextcloud(tls=True) as nc:
        with pytest.raises(TLSError):
            NCClient(nc.credentials(), design=FAST).get_capabilities()
        assert nc.requests == []
        # A CA bundle in the environment must not replace the user's CA file.
        import certifi

        monkeypatch.setenv("REQUESTS_CA_BUNDLE", certifi.where())
        monkeypatch.setenv("CURL_CA_BUNDLE", certifi.where())
        trusting = NCClient(nc.credentials(), ca_file=str(nc.cert_file), design=FAST)
        assert "assistant" in trusting.get_capabilities()
        with pytest.raises(TLSError):
            NCClient(nc.credentials(), ca_file=str(tmp_path / "missing.pem"), design=FAST).get_capabilities()


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
def test_damaged_certificate_file_is_a_tls_error(tmp_path):
    damaged = tmp_path / "ca.pem"
    damaged.write_text("-----BEGIN CERTIFICATE-----\ngarbage\n-----END CERTIFICATE-----\n")
    with FakeNextcloud(tls=True) as nc, pytest.raises(TLSError):
        NCClient(nc.credentials(), ca_file=str(damaged), design=FAST).get_capabilities()


@pytest.mark.parametrize("reset", [False, True])
def test_connection_lost_in_the_tls_handshake_is_a_network_error(reset):
    """For example a restarting web server. While polling, this must not end the turn."""
    with socket.create_server(("127.0.0.1", 0)) as server:
        def hang_up():
            while True:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                if reset:  # close with RST
                    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                else:
                    connection.recv(4096)
                connection.close()

        threading.Thread(target=hang_up, daemon=True).start()
        client = NCClient(Credentials(f"https://127.0.0.1:{server.getsockname()[1]}", "a", "b", "a"), design=FAST)
        with pytest.raises(NetworkError):
            client.check_generation(1, 1)
        server.shutdown(socket.SHUT_RDWR)


def test_writes_do_not_use_a_kept_connection(tmp_path, recording):
    """It may have died unnoticed, and a write cannot be repeated safely."""
    with FakeNextcloud(drop_writes_on_used_connections=True) as nc:
        client = make_client(nc)
        client.check_server()
        result = client.run_voice_turn(client.create_session(None), recording, tmp_path, threading.Event(),
                                       lambda _file: None)
        assert result.answer_text
        assert len(nc.files) == 1


def test_repr_and_logs_have_no_secrets(nc, client, voice_turn, caplog):
    caplog.set_level(logging.DEBUG)
    client.check_server()
    assert voice_turn().answer_audio_path
    nc.fail_next[f"{CHAT}/check_session"] = 500
    voice_turn()
    nc.revoked = True
    with pytest.raises(AuthError) as error:
        voice_turn()
    encoded = base64.b64encode(f"{nc.login_name}:{nc.app_password}".encode()).decode()
    assert "check_session" in caplog.text  # DEBUG lines of urllib3 were captured
    for text in (caplog.text, repr(client), str(client), repr(error.value), repr(client._http(retries=True))):
        assert nc.app_password not in text
        assert encoded not in text


# --- server check ------------------------------------------------------------------


def test_check_server_ok(nc, client):
    check = client.check_server()
    assert check.ok
    assert check.available_task_types == nc.task_types
    assert abs(check.checked_at - time.time()) < 5


@pytest.mark.parametrize("part", list(config.REQUIRED_PARTS))
def test_check_server_names_the_missing_part(nc, client, part):
    nc.task_types.discard(part.value)
    check = client.check_server()
    assert check.missing == (part,)
    assert not check.ok


def test_check_server_without_any_task_type(nc, client):
    nc.task_types.clear()  # PHP sends the empty object as []
    assert client.check_server().missing == tuple(ServerPart)


def test_check_server_assistant_disabled(nc, client):
    nc.assistant_enabled = False
    check = client.check_server()
    assert not check.assistant_enabled and check.missing == ()


def test_check_server_assistant_not_installed(nc, client):
    nc.assistant_installed = False
    with pytest.raises(AssistantNotInstalledError) as error:
        client.check_server()
    assert error.value.kind is ErrorKind.ASSISTANT_NOT_INSTALLED
    assert config.make_app_error(error.value).kind is ErrorKind.ASSISTANT_NOT_INSTALLED


# --- chat calls -----------------------------------------------------------------------


def test_create_session_title(nc, client):
    session = client.create_session("NC Voice 2026-12-24 10:15")
    assert nc.sessions[session]["title"] == "NC Voice 2026-12-24 10:15"
    client.create_session(None)
    assert [json.loads(r.body) for r in nc.sent("PUT", "/new_session")] == [{"title": "NC Voice 2026-12-24 10:15"}, {}]


def test_message_bodies(nc, client):
    session = client.create_session(None)
    voice = client.add_voice_message(session, 77)
    confirmation = client.add_confirmation_message(session)
    assert set(nc.messages) == {voice, confirmation}
    common = {"sessionId": session, "role": "human", "content": "", "firstHumanMessage": False}
    assert [json.loads(r.body) for r in nc.sent("PUT", "/new_message")] == [
        {**common, "attachments": [{"type": "Audio", "file_id": 77}]},
        {**common, "attachments": None},
    ]


def test_raw_and_ocs_answers_are_not_mixed_up(nc, client, monkeypatch):
    """Chat routes are raw JSON, api/v1 routes have the envelope; the other form is an error."""
    bodies = {"raw": {"path": "/alice/files/A", "session": {"id": 5}}}
    bodies["ocs"] = {"ocs": {"meta": {}, "data": bodies["raw"]}}

    class Response:
        status_code = 200

        def __init__(self, body):
            self.json = lambda: body

    def answer(kind):
        monkeypatch.setattr(api, "request", lambda *_a, **_k: Response(bodies[kind]))

    answer("raw")
    assert client.create_session(None) == 5
    with pytest.raises(ProtocolError):
        client.assistant_folder_path()
    answer("ocs")
    assert client.assistant_folder_path() == "/alice/files/A"
    with pytest.raises(ProtocolError):
        client.create_session(None)


def test_html_instead_of_json_is_a_protocol_error(nc, client):
    nc.fail_next["/ocs/v2.php/cloud/capabilities"] = 200
    with pytest.raises(ProtocolError):
        client.get_capabilities()


def test_upload(nc, client):
    data = b"RIFF\x00\xff\r\n\r\nwav"
    uploaded = client.upload_input_file(data, "nc-voice-1.wav", "audio/wav")
    file_id, stored, _ = nc.files[uploaded.file_path]
    assert (file_id, stored) == (uploaded.file_id, data)
    assert uploaded.file_path.startswith("/alice/files/Assistant/")
    assert uploaded.file_path.endswith(" nc-voice-1.wav")
    sent = nc.requests[0]
    form = message_from_bytes(f"Content-Type: {sent.headers['Content-Type']}\r\n\r\n".encode() + sent.body)
    fields = {p.get_param("name", header="content-disposition"): p for p in form.get_payload()}
    assert set(fields) == {"data", "filename"}
    assert fields["data"].get_content_type() == "audio/wav"


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_upload_is_not_retried(nc, client, status):
    nc.fail_next[f"{API}/input-file"] = status
    with pytest.raises(ServerError):
        client.upload_input_file(b"x", "x.wav", "audio/wav")
    assert len(nc.requests) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_generate_is_not_retried_on_errors(nc, client, status):
    nc.fail_next[f"{CHAT}/generate"] = status
    with pytest.raises(ServerError):
        client.generate(1)
    assert len(nc.requests) == 1


def test_generate_is_sent_once_when_the_answer_is_lost(nc, client):
    nc.drop_generate_response = True
    session = client.create_session(None)
    client.add_confirmation_message(session)
    with pytest.raises(NetworkError):
        client.generate(session)
    time.sleep(0.05)
    assert len(nc.sent("GET", "/generate")) == 1
    assert len(nc.tasks) == 1


def test_generate_errors(nc, client):
    session = client.create_session(None)
    client.add_confirmation_message(session)
    with pytest.raises(ServerError) as error:
        client.generate(session, agency_confirm=1)
    assert (error.value.status, error.value.code) == (400, "no_pending_actions")
    client.generate(session)
    with pytest.raises(ServerBusyError):
        client.generate(session)
    with pytest.raises(ServerError) as error:
        client.generate(999)
    assert (error.value.status, error.value.code) == (404, "Session not found")


# --- polling ------------------------------------------------------------------------------


def start_task(nc, client) -> tuple[int, int]:
    session = client.create_session(None)
    client.add_confirmation_message(session)
    return client.generate(session), session


def test_polling_waits_through_417(nc, client):
    nc.polls_before_done = 4  # task_status 1, 2, 3, 3
    task, session = start_task(nc, client)
    message = client.wait_for_generation(task, session, threading.Event())
    assert message.content == "You have two meetings."
    assert message.role == "assistant" and message.ocp_task_id == task
    assert len(nc.sent("GET", "/check_generation")) == 5


def test_polling_survives_gateway_errors(nc, client):
    task, session = start_task(nc, client)
    nc.fail_next[f"{CHAT}/check_generation"] = [502, 503, 504, 429]
    assert client.wait_for_generation(task, session, threading.Event()).content


def test_polling_survives_network_errors(nc, client, monkeypatch):
    task, session = start_task(nc, client)
    real, failures = client.check_generation, [NetworkError("offline"), NetworkError("offline")]

    def flaky(*args):
        if failures:
            raise failures.pop()
        return real(*args)

    monkeypatch.setattr(client, "check_generation", flaky)
    assert client.wait_for_generation(task, session, threading.Event()).content


def test_polling_stops_on_real_errors(nc, client):
    _task, session = start_task(nc, client)
    with pytest.raises(ServerError) as error:
        client.wait_for_generation(4711, session, threading.Event())
    assert error.value.code == "task_not_found"


@pytest.mark.parametrize("text", ["Quota reached", None])
def test_failed_task(nc, client, text):
    nc.turn_script = [{"fail": {"task_status": 5, "userFacingErrorMessage": text}}]
    task, session = start_task(nc, client)
    with pytest.raises(TaskFailedError) as error:
        client.wait_for_generation(task, session, threading.Event())
    assert error.value.user_message == text
    assert error.value.task_status == 5


def test_generation_timeout(nc):
    nc.polls_before_done = 10_000
    client = make_client(nc, generation_timeout_s=0.1)
    task, session = start_task(nc, client)
    with pytest.raises(GenerationTimeout):
        client.wait_for_generation(task, session, threading.Event())


def test_finished_task_without_an_answer_does_not_wait_ten_minutes(nc):
    """The server never stores the answer if its text to speech fails (after Confirm)."""
    nc.turn_script = [{"undelivered": True}]
    client = make_client(nc, undelivered_answer_wait_s=0.2, generation_timeout_s=3.0)
    task, session = start_task(nc, client)
    started = time.monotonic()
    with pytest.raises(AnswerLostError) as error:
        client.wait_for_generation(task, session, threading.Event())
    assert 0.2 <= time.monotonic() - started < 2
    assert "may already have done" in config.make_app_error(error.value).message


def test_slow_text_to_speech_is_waited_for(nc):
    nc.polls_before_done = 15  # status 3 from the third poll on, for about 0.25 s
    client = make_client(nc, undelivered_answer_wait_s=2.0, poll_interval_s=0.02)
    task, session = start_task(nc, client)
    assert client.wait_for_generation(task, session, threading.Event()).content


def test_slow_task_does_not_count_as_undelivered(nc, monkeypatch):
    client = make_client(nc, undelivered_answer_wait_s=0.05)
    task, session = start_task(nc, client)
    real, waiting = client.check_generation, [2] * 20
    monkeypatch.setattr(client, "check_generation", lambda *args: waiting.pop() if waiting else real(*args))
    nc.polls_before_done = 0
    assert client.wait_for_generation(task, session, threading.Event()).content


def test_network_loss_after_the_task_finished_is_waited_out(nc, monkeypatch):
    """A failed poll does not say that the answer is still missing."""
    client = make_client(nc, undelivered_answer_wait_s=0.1)
    task, session = start_task(nc, client)
    real, polls, nc.polls_before_done = client.check_generation, [], 0
    online_at = time.monotonic() + 0.4

    def check(*args):
        polls.append(args)
        if len(polls) == 1:
            return 3
        if time.monotonic() < online_at:
            raise NetworkError("offline")
        return real(*args)

    monkeypatch.setattr(client, "check_generation", check)
    assert client.wait_for_generation(task, session, threading.Event()).content
    assert len(polls) > 2


def test_cancel_interrupts_the_wait_between_polls(nc):
    nc.polls_before_done = 10_000
    client = make_client(nc, poll_interval_s=30.0, generation_timeout_s=60.0)
    task, session = start_task(nc, client)
    cancel = threading.Event()
    timer = threading.Timer(0.2, cancel.set)
    timer.start()
    started = time.monotonic()
    with pytest.raises(OperationCancelled):
        client.wait_for_generation(task, session, cancel)
    assert time.monotonic() - started < 2
    assert len(nc.sent("GET", "/check_generation")) == 1


# --- voice turns ------------------------------------------------------------------------------


def test_voice_turn(nc, client, voice_turn, recording):
    uploads = []
    result = voice_turn(on_uploaded=uploads.append)
    assert result.user_transcript == "What is on my calendar?"
    assert result.answer_text == "You have two meetings."
    assert result.pending_actions == ()
    assert result.answer_mime == "audio/mpeg"
    assert result.answer_audio_path.parent == voice_turn.answers
    assert result.answer_audio_path.suffix == ".mp3"
    assert result.answer_audio_path.read_bytes() == MP3
    assert stat.S_IMODE(result.answer_audio_path.stat().st_mode) == 0o600
    assert nc.messages[result.human_message_id]["role"] == "human"
    assert nc.messages[result.assistant_message_id]["role"] == "assistant"
    assert result.task_id in nc.tasks

    assert len(uploads) == 1
    assert nc.files[uploads[0].file_path][1] == recording.read_bytes()
    assert re.search(r" nc-voice-[0-9a-f]{32}\.wav$", uploads[0].file_path)
    assert recording.exists()  # the controller deletes it

    steps = [(r.method, urlsplit(r.path).path.rpartition("/")[2]) for r in nc.requests]
    assert steps == [
        ("PUT", "new_session"), ("POST", "input-file"), ("PUT", "new_message"), ("GET", "generate"),
        *[("GET", "check_generation")] * 3, ("GET", str(result.human_message_id)), ("GET", "download"),
        ("GET", "check_session"),
    ]


@pytest.mark.parametrize("answer", ["", "Shall I do it?"])
def test_pending_actions_come_from_check_session(nc, voice_turn, answer):
    nc.stale_pending_in_200 = True
    nc.turn_script = [{"answer": answer, "pending_actions": [ACTION]}]
    result = voice_turn()
    assert [a.name for a in result.pending_actions] == ["Create event"]
    assert result.pending_actions[0].args == {"title": "Lunch"}
    assert result.pending_actions[0].raw == ACTION
    assert (result.answer_audio_path is None) == (answer == "")


def test_confirmation_does_not_ask_for_the_old_actions_again(nc, client, voice_turn):
    nc.stale_pending_in_200 = True
    nc.turn_script = [{"answer": "", "pending_actions": [ACTION]}, {"answer": "Done.", "pending_actions": None}]
    session = client.create_session(None)
    assert voice_turn(session=session).pending_actions
    result = client.run_confirmation_turn(session, True, voice_turn.answers, threading.Event())
    assert result.pending_actions == ()
    assert result.answer_text == "Done."
    assert result.user_transcript is None
    assert nc.sent("GET", "/generate")[-1].path.endswith("agencyConfirm=1")
    # This audio belongs to the text-to-speech task named in the attachment.
    assert result.answer_audio_path.read_bytes() == MP3
    assert f"/task/{result.task_id}/" not in nc.sent("GET", "/download")[-1].path


def test_reject_sends_zero(nc, client, tmp_path):
    session = client.create_session(None)
    client.run_confirmation_turn(session, False, tmp_path, threading.Event())
    assert nc.sent("GET", "/generate")[0].path.endswith("agencyConfirm=0")


# --- speech for an answer without audio ----------------------------------------------------------


@pytest.fixture
def confirm(nc, client, tmp_path):
    """Run a confirmation turn whose answer has no audio, like the real server's."""

    def run(answer="**Done.** See [Files](https://cloud.example.com/f/1) 🎉", client=client, cancel=None, **turn):
        nc.turn_script = [{"answer": answer, "audio": None, **turn}]
        session = client.create_session(None)
        nc.sessions[session]["pending"] = [ACTION]
        return client.run_confirmation_turn(session, True, tmp_path / "answers", cancel or threading.Event())

    run.answers = tmp_path / "answers"
    return run


def test_confirmation_without_audio_is_spoken(nc, confirm):
    result = confirm()
    assert result.answer_audio_path.read_bytes() == SPEECH
    assert (result.answer_audio_path.suffix, result.answer_mime) == (".mp3", "audio/mpeg")
    assert stat.S_IMODE(result.answer_audio_path.stat().st_mode) == 0o600
    assert result.answer_text.startswith("**Done.**")  # the window cleans it
    [schedule] = nc.sent("POST", f"{TASKS}/schedule")
    assert json.loads(schedule.body) == {
        "type": "core:text2speech", "appId": "nc-voice", "customId": "nc-voice",
        "input": {"input": "Done. See Files (link)"}, "includeWatermark": False,
    }
    assert len(nc.sent("GET", f"{TASKS}/task/")) == 3  # scheduled, running, successful


def test_voice_answer_whose_audio_is_lost_is_spoken(nc, voice_turn):
    nc.fail_next[f"{API}/task/"] = 404
    assert voice_turn().answer_audio_path.read_bytes() == SPEECH


@pytest.mark.parametrize("audio", [None, MP3])
def test_the_text_is_delivered_before_the_audio(nc, client, recording, tmp_path, audio):
    nc.turn_script = [{"answer": " Yes. ", "audio": audio}, {"answer": "Done.", "audio": audio},
                      {"answer": "", "pending_actions": [ACTION]}]
    session, answers, stop = client.create_session(None), [], threading.Event()

    def on_answer(*texts):
        assert nc.sent("GET", "/download") == nc.sent("POST", TASKS) == []
        answers.append(texts)
        nc.requests.clear()

    def voice_turn():
        return client.run_voice_turn(session, recording, tmp_path, stop, lambda _f: None, on_answer)

    voice_turn()
    nc.requests.clear()
    nc.sessions[session]["pending"] = [ACTION]
    client.run_confirmation_turn(session, True, tmp_path, stop, on_answer)
    voice_turn()  # without text there is nothing to show yet
    assert answers == [("What is on my calendar?", "Yes."), (None, "Done.")]


@pytest.mark.parametrize("turn", [
    {"answer": "Shall I?", "pending_actions": [ACTION]}, {"answer": ""}, {"answer": "🎉"}, {"audio": MP3},
], ids=["pending", "empty", "nothing-to-say", "has-audio"])
def test_no_speech_is_requested_without_need(nc, confirm, turn):
    confirm(**turn)
    assert nc.sent("POST", TASKS) == []


def break_schedule(nc):
    nc.fail_next[f"{TASKS}/schedule"] = 503


def break_provider(nc):
    nc.task_types.discard("core:text2speech")


def break_task(nc):
    nc.speech_status = "STATUS_FAILED"


def break_cancelled(nc):
    nc.speech_status = "STATUS_CANCELLED"


def break_poll(nc):
    nc.fail_next[f"{TASKS}/task/"] = 500


def break_download(nc):
    nc.fail_next[f"{TASKS}/tasks/"] = 404


def break_empty(nc):
    nc.speech = (b"", "audio/mpeg")


@pytest.mark.parametrize("damage", [
    break_schedule, break_provider, break_task, break_cancelled, break_poll, break_download, break_empty])
def test_failed_speech_leaves_the_text(nc, confirm, damage):
    damage(nc)
    result = confirm("Done.")
    assert (result.answer_text, result.answer_audio_path, result.answer_mime) == ("Done.", None, None)
    assert len(nc.sent("POST", f"{TASKS}/schedule")) == 1  # never repeated
    assert not confirm.answers.exists() or list(confirm.answers.iterdir()) == []


def test_schedule_is_sent_once_when_its_answer_is_lost(nc, client, confirm, monkeypatch):
    """The server may have the task already."""
    sent = []
    real = client._call

    def lose_answer(method, path, **kw):
        response = real(method, path, **kw)
        if path.endswith("/schedule"):
            sent.append(kw["session"].adapters["http://"].max_retries.total)
            raise NetworkError("connection lost")
        return response

    monkeypatch.setattr(client, "_call", lose_answer)
    assert confirm("Done.").answer_audio_path is None
    assert sent == [0] and len(nc.sent("POST", f"{TASKS}/schedule")) == 1


def test_speech_survives_gateway_errors_while_waiting(nc, confirm):
    nc.fail_next.update({f"{TASKS}/task/": [502, 429], f"{TASKS}/tasks/": 503})
    assert confirm("Done.").answer_audio_path.read_bytes() == SPEECH


def test_refused_login_during_speech_is_an_auth_error(nc, confirm):
    for route in ("schedule", "task/", "tasks/"):
        nc.fail_next[f"{TASKS}/{route}"] = 401
        with pytest.raises(AuthError):
            confirm("Done.")


def test_speech_that_takes_too_long_leaves_the_text(nc, confirm):
    nc.speech_status = "STATUS_RUNNING"
    started = time.monotonic()
    result = confirm("Done.", client=make_client(nc, speech_timeout_s=0.3))
    assert (result.answer_text, result.answer_audio_path) == ("Done.", None)
    assert 0.3 <= time.monotonic() - started < 3


def test_unresponsive_server_does_not_extend_the_speech_limit(nc, client, monkeypatch):
    timeouts = []
    real = api.request

    def spy(*args, timeout, **kw):
        timeouts.append(timeout)
        return real(*args, timeout=timeout, **kw)

    monkeypatch.setattr(api, "request", spy)
    make_client(nc, speech_timeout_s=1.0).make_speech("Done.", threading.Event())
    assert len(timeouts) >= 3 and all(max(timeout) <= 1.0 for timeout in timeouts)


def test_speech_can_be_cancelled(nc, confirm):
    nc.speech_status = "STATUS_RUNNING"
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    started = time.monotonic()
    with pytest.raises(OperationCancelled):
        confirm("Done.", client=make_client(nc, poll_interval_s=60.0, speech_timeout_s=60.0), cancel=cancel)
    timer.join()
    assert time.monotonic() - started < 5
    assert not confirm.answers.exists() or list(confirm.answers.iterdir()) == []


# --- parts of a turn that may fail ------------------------------------------------------------


def test_check_session_failure_falls_back_to_the_answer(nc, voice_turn):
    nc.turn_script = [{"answer": "", "pending_actions": [ACTION]}]
    nc.fail_next[f"{CHAT}/check_session"] = 500
    assert [a.name for a in voice_turn().pending_actions] == ["Create event"]


def test_odd_pending_actions_are_kept(nc, voice_turn):
    nc.turn_script = [{"answer": "", "pending_actions": [{"name": None, "args": []}, "delete everything"]}]
    first, second = voice_turn().pending_actions
    assert (first.name, first.args) == ("", {})
    assert (second.name, second.raw) == ("", {"value": "delete everything"})


def test_missing_transcript_is_not_fatal(nc, voice_turn):
    nc.fail_next[f"{CHAT}/sessions/"] = 500
    result = voice_turn()
    assert result.user_transcript is None and result.answer_audio_path


@pytest.mark.parametrize("status", [404, 500])
def test_failed_download_is_not_fatal(nc, voice_turn, status):
    nc.fail_next[f"{API}/task/"] = status
    break_task(nc)  # and it cannot be spoken again
    result = voice_turn()
    assert result.answer_text and result.answer_audio_path is None and result.answer_mime is None


@pytest.mark.parametrize(
    ("data", "mime", "suffix"),
    [
        (b"x", "audio/x-wav", ".wav"), (b"x", "Audio/OGG; codecs=opus", ".ogg"),
        (b"x", "application/octet-stream", ".bin"), (b"", "audio/mpeg", None), (b"<html>", "text/html", None),
    ],
)
def test_answer_file_type(nc, voice_turn, data, mime, suffix):
    nc.turn_script = [{"audio": data, "audio_mime": mime}]
    break_task(nc)
    path = voice_turn().answer_audio_path
    assert (path.suffix if path else None) == suffix


def test_upload_is_reported_before_a_later_failure(nc, voice_turn):
    nc.fail_next[f"{CHAT}/new_message"] = 500
    uploads = []
    with pytest.raises(ServerError):
        voice_turn(on_uploaded=uploads.append)
    assert [u.file_path for u in uploads] == list(nc.files)


def test_cancel_before_and_after_the_upload(nc, voice_turn):
    cancel = threading.Event()
    uploads = []

    def cancel_now(uploaded):
        uploads.append(uploaded)
        cancel.set()

    with pytest.raises(OperationCancelled):
        voice_turn(cancel=cancel, on_uploaded=cancel_now)
    assert len(uploads) == 1 and not nc.sent("PUT", "/new_message")
    with pytest.raises(OperationCancelled):
        voice_turn(cancel=cancel, on_uploaded=uploads.append)
    assert len(uploads) == 1


def test_answer_folder_may_have_been_removed(nc, voice_turn):
    shutil.rmtree(voice_turn.answers)
    result = voice_turn()
    assert result.answer_audio_path.read_bytes() == MP3
    assert stat.S_IMODE(voice_turn.answers.stat().st_mode) == 0o700


def test_answer_that_cannot_be_saved_is_still_shown(nc, voice_turn):
    voice_turn.answers.rmdir()
    voice_turn.answers.write_text("not a folder")
    result = voice_turn()
    assert result.answer_text == "You have two meetings." and result.answer_audio_path is None
    assert nc.sent("POST", TASKS) == []  # new speech could not be saved either


def test_answer_file_is_removed_when_the_turn_was_stopped_meanwhile(nc, client, voice_turn, monkeypatch):
    """Nobody takes the result any more, for example because the app quits."""
    cancel = threading.Event()
    real = client.get_pending_actions

    def stop_now(session_id):
        cancel.set()
        return real(session_id)

    monkeypatch.setattr(client, "get_pending_actions", stop_now)
    with pytest.raises(OperationCancelled):
        voice_turn(cancel=cancel)
    assert list(voice_turn.answers.iterdir()) == []


def test_answer_file_is_removed_when_the_turn_ends_early(nc, client, voice_turn, monkeypatch):
    cancel = threading.Event()
    download = client.download_output_file

    def download_then_cancel(*args):
        cancel.set()
        return download(*args)

    monkeypatch.setattr(client, "download_output_file", download_then_cancel)
    with pytest.raises(OperationCancelled):
        voice_turn(cancel=cancel)
    assert list(voice_turn.answers.iterdir()) == []

    cancel.clear()
    monkeypatch.setattr(client, "download_output_file", download)
    nc.fail_next[f"{CHAT}/check_session"] = 401
    with pytest.raises(AuthError):
        voice_turn(cancel=cancel)
    assert list(voice_turn.answers.iterdir()) == []


# --- WebDAV -------------------------------------------------------------------------------------


def test_dav_url():
    client = NCClient(Credentials("https://h/nc", "a@b.c", "pw", "a b@c"))
    assert client.dav_url("/a b@c/files/Ordner ü/c&d#1?%2e.wav") == (
        "https://h/nc/remote.php/dav/files/a%20b%40c/Ordner%20%C3%BC/c%26d%231%3F%252e.wav"
    )


@pytest.mark.parametrize(
    "path",
    [
        "/bob/files/x.wav", "/alice/files_trashbin/x", "alice/files/x", "", "/", "/alice", "/alice/files",
        "/alice/files/../../bob/files/x", "/alice/files/a/../b", "/alice/files/./x", "/alice/files//x",
        "/alice/files/", "/alice/files/dir/", "/alice/files/x\0y", "/ALICE/files/x", "https://evil/alice/files/x",
    ],
)
def test_delete_refuses_paths_outside_the_users_files(nc, client, path):
    with pytest.raises(ProtocolError):
        client.delete_node_path(path)
    assert nc.requests == []


@pytest.mark.parametrize("user_id", ["", "..", "a/b"])
def test_unusable_user_id_is_refused(user_id):
    client = NCClient(Credentials("https://h", "a", "pw", user_id))
    with pytest.raises(ProtocolError):
        client.dav_url(f"/{user_id}/files/x")


@pytest.mark.parametrize("name", ["plain.wav", "2026-12-24_10.15.03 nc-voice-1.wav", "Ünï & #1 100%?.wav", "%2e%2e"])
@pytest.mark.parametrize("base_path", ["", "/nextcloud"])
def test_webdav_round_trip(name, base_path):
    with FakeNextcloud(user_id="alice@home", base_path=base_path) as nc:
        client = make_client(nc)
        path = f"/alice@home/files/Assistant/{name}"
        old = time.time() - 72 * 3600
        file_id = nc.add_file(path, mtime=old)
        nc.add_file("/alice@home/files/Assistant/sub/deep.wav")
        assert client.find_node(file_id).file_path == path
        assert client.find_node(9999) is None
        entries = {e.file_path: e for e in client.list_folder(client.assistant_folder_path())}
        assert set(entries) == {path, "/alice@home/files/Assistant/sub"}
        assert entries[path].file_id == file_id and not entries[path].is_dir
        assert abs(entries[path].last_modified - old) < 2
        assert entries["/alice@home/files/Assistant/sub"].is_dir

        assert client.delete_node_path(path) is DeleteOutcome.DELETED
        assert path not in nc.files
        assert nc.trashbin == []  # F2: not moved to the trash bin
        assert nc.sent("DELETE", "/dav/")[0].headers["X-NC-Skip-Trashbin"] == "true"
        assert client.delete_node_path(path) is DeleteOutcome.GONE


def test_delete_errors_are_reported(nc, client):
    nc.add_file("/alice/files/x")
    for status in (403, 423):
        nc.fail_next["/remote.php"] = status
        with pytest.raises(ServerError) as error:
            client.delete_node_path("/alice/files/x")
        assert error.value.status == status
    assert "/alice/files/x" in nc.files


def test_list_folder_missing_and_root(nc, client):
    assert client.list_folder("/alice/files/Assistant") == []
    nc.add_file("/alice/files/top.txt")
    assert [e.file_path for e in client.list_folder("/alice/files/")] == ["/alice/files/top.txt"]


def test_multistatus_ignores_foreign_and_undated_entries(client):
    def entry(href, date="Thu, 24 Dec 2026 10:00:00 GMT"):
        return (
            f"<d:response><d:href>{href}</d:href><d:propstat><d:prop><d:getlastmodified>{date}</d:getlastmodified>"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
        )

    hrefs = ["/remote.php/dav/files/bob/x", "/remote.php/dav/files/alice/%2e%2e/x", "/other/x",
             "/remote.php/dav/files/alice/a%2Fb", "https://h/remote.php/dav/files/alice/good%20one"]
    xml = '<d:multistatus xmlns:d="DAV:">' + "".join(map(entry, hrefs))
    xml += entry("/remote.php/dav/files/alice/undated", "") + "</d:multistatus>"
    assert [f.file_path for f in client._parse_multistatus(xml.encode())] == ["/alice/files/good one"]
    with pytest.raises(ProtocolError):
        client._parse_multistatus(b"<html>")
