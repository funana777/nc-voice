# NC Voice: server API contract (version 1)

This contract comes from the public code of the Nextcloud Assistant app,
https://github.com/nextcloud/assistant at commit `d41f5eb` (app version 4.4.0, needs
Nextcloud 35 or 36, `appinfo/info.xml:65,84`). File references without a repository name are
relative to that repository. A few points were checked in https://github.com/nextcloud/server
at commit `44203b7` ("server master"). Other points that depend on Nextcloud server code are
marked **UNVERIFIED**, or are cited from the Nextcloud developer documentation,
https://docs.nextcloud.com ("docs MCP" below).

## 0. General rules

### 0.1 All the routes NC Voice uses are OCS routes

Every chat route and every `api/v1/...` route is in the `'ocs'` section of
`appinfo/routes.php:24-84`. None of them is in the plain `'routes'` section (that
section only has config and page routes, `appinfo/routes.php:13-22`). The generated
`openapi.json` lists them all under `/ocs/v2.php/apps/assistant/...`, and the web UI
builds every chat URL with `generateOcsUrl('/apps/assistant/chat' + endpoint)`
(`src/components/ChattyLLM/ChattyLLMInputForm.vue:384`).

- Base: `https://<server>/ocs/v2.php/apps/assistant`
- Send these headers on every request: `OCS-APIRequest: true` and `Accept: application/json`.

### 0.2 Two response styles (important)

| Route group | Controller returns | Body on the wire |
| --- | --- | --- |
| `chat/*` (ChattyLLMController) | `JSONResponse` | **Raw JSON, NOT wrapped in `ocs`** |
| `api/v1/*` (AssistantApiController) | `DataResponse` | OCS envelope: `{"ocs":{"meta":{...},"data":<payload>}}` |
| `api/v1/.../download`, `api/v1/file/{id}/display` | `DataDownloadResponse` | Raw file bytes |

Proof: `ChattyLLMController extends OCSController` but every method returns
`new JSONResponse(...)` (for example `lib/Controller/ChattyLLMController.php:102-104, 489`),
and the web UI reads chat answers straight from `response.data` (`session`:
`ChattyLLMInputForm.vue:1631`; `taskId`: `:1671`; message: `:1946`). The upload answer is
read as `response.data.ocs.data.fileId` (`src/components/ChattyLLM/InputArea.vue:321`)
because `uploadInputFile` returns a `DataResponse` (`lib/Controller/AssistantApiController.php:229-249`).
The reason (OCS wrapping only happens for `DataResponse`, not for a returned `Response`)
is in server core: **UNVERIFIED**, but the web UI usage above shows the behaviour.

For chat routes, the HTTP status code is the real result (200, 400, 401, 404, 417, 500).
An error body is `{"error": "<string>"}`, sometimes with more keys (listed per route).
Some `error` values are fixed codes (`session_already_thinking`, `no_pending_actions`, ...),
others are translated sentences. Only compare against the fixed codes.

### 0.3 Authentication and CSRF

- HTTP Basic auth with the login name and an app password (from Login Flow v2). The core
  OpenAPI for OCS routes lists `basic_auth` and `bearer_auth` as security schemes (docs MCP:
  server `openapi.json`, `GET /ocs/v2.php/taskprocessing/tasktypes`).
- No chat or upload method has `#[NoCSRFRequired]` (for example
  `ChattyLLMController.php:97-99, 340-342, 473-475`; `AssistantApiController.php:228-229`).
  The CSRF check passes when the `OCS-APIRequest: true` header is present, for OCS
  controllers, from Nextcloud 30 on (docs MCP: `developer_manual/basics/controllers.rst`
  "Authentication", and `developer_manual/digging_deeper/rest_apis.rst`). This app needs
  Nextcloud 35+, so: **always send `OCS-APIRequest: true`; no `requesttoken` is needed.**
- All routes NC Voice uses have `#[NoAdminRequired]`, so a normal user is fine.
- The user id (needed for WebDAV) is not always the login name. Get it from
  `GET /ocs/v2.php/cloud/user` -> `ocs.data.id` (core route, **UNVERIFIED** here), or parse it
  from `filePath` (section 2).

### 0.4 Task status numbers

Used in `task_status` fields (`src/constants.js:9-16`, matching the OCP `Task` constants):
`0` unknown, `1` scheduled, `2` running, `3` successful, `4` failed, `5` cancelled.

---

## 1. Chat session

### 1.1 Create a session

`PUT /ocs/v2.php/apps/assistant/chat/new_session` (the web UI uses this one,
`ChattyLLMInputForm.vue:1625`), or the same handler as
`POST /ocs/v2.php/apps/assistant/chat/sessions` (`appinfo/routes.php:60,65`).

JSON body (both optional):

| Field | Type | Notes |
| --- | --- | --- |
| `timestamp` | int or null | Unix **seconds**. A value above 10,000,000,000 is treated as milliseconds and divided by 1000 (`lib/Service/ChatService.php:89-93`). Default: server time. |
| `title` | string or null | Session title. Leave it out: then the server sets the title from the first transcript (section 4.5). |

Response 200 (raw JSON): `{"session": Session}` (`ChattyLLMController.php:99-104`), where
Session is (`lib/Db/ChattyLLM/Session.php:204-225`):

```json
{
  "id": 42, "user_id": "alice", "title": null, "timestamp": 1735000000,
  "agency_conversation_token": null, "agency_pending_actions": null,
  "summary": null, "is_summary_up_to_date": false, "is_remembered": false,
  "assignment_id": null, "requester_user_id": null, "room_token": null,
  "thread_id": null, "...": "more team-agent fields, all null for NC Voice"
}
```

Errors: 401 `{"error":"Unauthorized"}` (user missing), 500 `{"error":"Failed to create a chat session"}`
(`ChattyLLMController.php:105-110`).

The server also stores a hidden system message with the admin and user instructions
(`ChatService.php:113-124`). `chat/messages` hides it (`ChatService.php:508-510`).

### 1.2 Agency (Context Agent) mode is NOT requested by the client

There is no flag on the session, on `new_message` or on `generate`. The server decides at
every `generate` call: if the task type `core:contextagent:interaction` is available on the
server, the turn runs through the Context Agent; if not, it is a plain chat
(`ChatService.php:762`, `ChatService.php:1086-1091`). See section 7.3 for which task type
is scheduled.

### 1.3 Other session calls (optional)

- `DELETE /ocs/v2.php/apps/assistant/chat/delete_session?sessionId=<int>` -> 200 `[]`
  (`ChattyLLMController.php:217-228`). It does **not** delete tasks or files
  (comment at `:219`).
- `GET /ocs/v2.php/apps/assistant/chat/sessions` -> 200 list of Session (`:273-287`).

---

## 2. Upload a recording

`POST /ocs/v2.php/apps/assistant/api/v1/input-file` (`appinfo/routes.php:31`), body
`multipart/form-data`:

| Part | Content |
| --- | --- |
| `data` | The file bytes (required). Read with `getUploadedFile('data')` (`AssistantApiController.php:230`). |
| `filename` | Optional plain text field, for example `nc-voice-<uuid>.wav`. |

The web UI sends `data` = WAV blob and `filename` = `chat-input.wav`
(`InputArea.vue:315-321`).

How the file is stored (`lib/Service/AssistantService.php:600-613`):

- Folder: the user's Assistant data folder, by default `Assistant` in the user's home
  (`lib/AppInfo/Application.php:62`). The admin can set another default, and each user can
  have their own (`AssistantService.php:651-680`). The folder is created if missing.
- Name: `Y-m-d_H.i.s` (server local time) if no `filename` was sent, otherwise
  `"<Y-m-d_H.i.s> <filename>"` with every `:` in `filename` replaced by `.`
  (`AssistantService.php:603-606`). Example: `2026-12-24_10.15.03 nc-voice-1f3a.wav`.
- Use a unique `filename` (for example with a UUID): two uploads in the same second with
  the same name would collide. What `Folder::newFile` does then (overwrite or error) is in
  core: **UNVERIFIED**.

Response 200 (OCS envelope), `ocs.data` (`AssistantApiController.php:241-245`):

```json
{"fileId": 1234, "filePath": "/alice/files/Assistant/2026-12-24_10.15.03 nc-voice-1f3a.wav"}
```

`filePath` is the Nextcloud node path: `/<userId>/files/<path in the user's home>`
(`AssistantService.php:611`, `File::getPath()`; the same form is documented for the folder
path at `AssistantApiController.php:503`).

Errors: 400 with a plain string in `ocs.data`: `"Error in input file upload: <code>"`,
`"Invalid input data received"`, or `"Failed to store the input file: <message>"`
(`AssistantApiController.php:232-249`).

---

## 3. Add the human message with the Audio attachment

`PUT /ocs/v2.php/apps/assistant/chat/new_message` (`appinfo/routes.php:71`), JSON body
(`ChattyLLMController.php:342-344`; openapi.json request body):

| Field | Type | Value for NC Voice |
| --- | --- | --- |
| `sessionId` | int | The session id. |
| `role` | string | `"human"` (`lib/Db/ChattyLLM/Message.php:34`). The server does not check the value. |
| `content` | string | `""` for a voice message (web UI: `ChattyLLMInputForm.vue:1043`). Trimmed; max 64,000 bytes (`ChatService.php:410`, `Application.php:70`). |
| `timestamp` | int or null | Unix **seconds** (ms are divided by 1000, `ChatService.php:418-420`). Best: leave it out, so the server clock is used. The server picks the "last human message" by `timestamp` (`lib/Db/ChattyLLM/MessageMapper.php:59-68`), so a wrong client clock can pick the wrong message. |
| `attachments` | list or null | `[{"type": "Audio", "file_id": <fileId from section 2>}]`. Exactly this shape: the server stores the list as JSON without checking it (`ChatService.php:444-455`), and later reads only `attachments[0]` with `type === "Audio"` and `file_id` (`ChatService.php:786-796`). The string is `"Audio"` (web UI: `ChattyLLMInputForm.vue:1045`, `src/constants.js:61`). |
| `firstHumanMessage` | bool | Send `false`. If `true`, the session title is set to the (empty) content right away (`ChatService.php:463-472`). With `false`, the server still sets the title from the transcript later, because it checks the message history, not this flag (`lib/Listener/ChattyLLMTaskListener.php:215-229`). |

An empty `content` is accepted when the Context Agent is available **or** `attachments` is
not null (`ChatService.php:421-430`).

Response 200 (raw JSON): the Message (`Message.php:85-99`):

```json
{"id": 501, "session_id": 42, "role": "human", "content": "", "timestamp": 1735000003,
 "ocp_task_id": null, "sources": "[]", "reasoning": null,
 "attachments": [{"type": "Audio", "file_id": 1234}]}
```

Note: `attachments` uses `file_id` on the wire. The psalm type in
`lib/ResponseDefinitions.php:72` says `fileId`; that is wrong, the stored JSON is returned as is.
`sources` is a JSON **string**, not a list.

Errors: 400 `{"error":"The new message is too long" | "Message content is empty" | "Failed to encode attachments"}`,
404 `{"error":"Session not found"}`, 401, 500 (`ChattyLLMController.php:348-357`).

---

## 4. Generate and poll

### 4.1 Start the generation

`GET /ocs/v2.php/apps/assistant/chat/generate?sessionId=<int>[&agencyConfirm=<0|1>]`
(`appinfo/routes.php:76`, `ChattyLLMController.php:475-490`). It is a GET even though it
schedules work. Leave `agencyConfirm` out (default `0`) for a normal turn; see section 5.

**Never retry this GET automatically** (no HTTP-level retry on timeouts, read errors or
5xx). It is not idempotent: if the first request scheduled the task but the answer was
lost, a retry gets 400 `session_already_thinking` (`ChatService.php:1736`, `:1448-1461`),
or, if the first task already finished, schedules a second generation for the same
message. For audio turns the lost `taskId` cannot be recovered via `check_session`
(section 4.6).

Response 200 (raw JSON): `{"taskId": 9876}`.

Errors (`ChattyLLMController.php:478-487`; codes from `ChatService.php`):

| Status | `error` | Meaning |
| --- | --- | --- |
| 400 | `session_already_thinking` | A generation task for this session is still scheduled or running (`ChatService.php:1436-1461`). |
| 400 | `no_pending_actions` | `agencyConfirm` is not 0 but nothing waits for confirmation (`ChatService.php:775-777`). |
| 400 | `pre_condition_not_met` | Core refused the task, typically no provider for the task type (for example `ChatService.php:1758-1759`). |
| 400 | `validation_failed` | Task input did not match the task type shape (for example `:1762-1763`). |
| 400 | `unauthorized` / `task_query_failed` | Core refused / could not query tasks. |
| 404 | `Session not found` / `No user message found in this session` | `ChatService.php:744-746, 767-768`. |
| 401 / 500 | `User not logged in` / `Failed to schedule message generation` | |

### 4.2 Poll the generation task

`GET /ocs/v2.php/apps/assistant/chat/check_generation?taskId=<int>&sessionId=<int>`
(`appinfo/routes.php:80`, `ChattyLLMController.php:581-636`). The web UI polls every 2
seconds (`ChattyLLMInputForm.vue:2000`).

| Status | Body | When |
| --- | --- | --- |
| **417** | `{"task_status": 1, "slow_pickup": bool}` | Scheduled. `slow_pickup` is true when the task waited more than 5 minutes to start (`:617-623`). |
| **417** | `{"task_status": 2, "slow_pickup": bool, "task_output": {...} or null}` | Running; `task_output` is the partial output, if the provider streams (`:624-626`). For audio tasks, ignore it. |
| **417** | `{"task_status": 3}` | Task finished but the listener has not stored the message yet. Keep polling (`:613-616`). If the text to speech after a confirmation fails, the listener can stop with an exception, and then this answer never ends, so a client needs its own limit. |
| **200** | Assistant Message + `sessionAgencyPendingActions` | Done (`:598-609`). |
| 400 | `{"error":"task_failed_or_canceled","task_status":4 or 5,"userFacingErrorMessage": string or null}` | Failed (4) or cancelled (5) (`:628-633`). |
| 400 | `{"error":"task_query_failed"}` / `{"error":"unknown_error","task_status":n}` | `:595-596, 635`. |
| 404 | `{"error":"Session not found"}` / `{"error":"task_not_found"}` | `:586-594`. |
| 401 | `{"error":"User not logged in"}` | `:582-584`. |

So: 417 means "keep waiting". It is not an error, except status 3 that does not end.

### 4.3 The final assistant message (audio turn)

200 body (`ChattyLLMController.php:600-609`, built in `ChattyLLMTaskListener.php:186-230`):

```json
{
  "id": 502, "session_id": 42, "role": "assistant",
  "content": "You have two meetings tomorrow ...",
  "timestamp": 1735000020, "ocp_task_id": 9876, "sources": "[]", "reasoning": null,
  "attachments": [{"type": "Audio", "file_id": 5555}],
  "sessionAgencyPendingActions": null
}
```

- `content` = the answer text (`output_transcript` of the task, `ChattyLLMTaskListener.php:195-196`). Show this in the window.
- `attachments[0].file_id` = the spoken answer (`output` of the task,
  `ChattyLLMTaskListener.php:198-207`). There is **no** `ocp_task_id` inside this
  attachment; use the message's `ocp_task_id` to download it (section 6).
- If `content` is `""`, there is **no** attachment: the agent only asks for confirmation
  (`ChattyLLMTaskListener.php:197-207`; `ContextAgentAudioInteractionProvider.php:164-188`).
  Check `sessionAgencyPendingActions` then (section 5).
- The attachment may also have `remote_audio_id` / `remote_audio_expires_at`
  (AudioToAudioChat providers only, `ChattyLLMTaskListener.php:200-205`). Ignore them.
- `sessionAgencyPendingActions`: `null`, or a decoded list of action objects (section 5).
  An empty list also means "nothing pending": the listener stores any non-empty `actions`
  string as is (`ChattyLLMTaskListener.php:265`), so a `"[]"` from the agent comes back as `[]`.
- **Race: `sessionAgencyPendingActions` in this 200 body can be stale.** The listener
  inserts the assistant message (`ChattyLLMTaskListener.php:252`) *before* it writes the new
  pending actions to the session (`:262-267`, saved at `:280`). `check_generation` returns
  200 as soon as the message exists and reads the session at that moment
  (`ChattyLLMController.php:600-604`). In that window the body carries the *previous*
  value: `null` for an actions-only turn (looks like an empty answer), or the old actions
  after a confirmation (looks like a new request to confirm the same actions). Client rule:
  after the 200, take the pending actions from a fresh `check_session` (section 4.6),
  requested after the transcript fetch (section 4.4), not from the 200 body.

### 4.4 Transcript of the user's audio

The listener writes the user's transcript (`input_transcript`) into the **human** message's
`content` before it stores the answer (`ChattyLLMTaskListener.php:208-214`). This only
happens for audio tasks, whose custom id is `chatty-llm:<sessionId>:<humanMessageId>`
(`ChatService.php:1683, 1735`).

To show it, after `check_generation` returns 200:

`GET /ocs/v2.php/apps/assistant/chat/sessions/{sessionId}/messages/{humanMessageId}`
(`appinfo/routes.php:74`, `ChattyLLMController.php:408-420`) -> 200 Message; `content` is the
transcript. The web UI does the same (`ChattyLLMInputForm.vue:2069-2075`). Or
`GET .../chat/messages?sessionId=<int>&limit=<int>` (oldest first, system message removed;
`ChattyLLMController.php:377-391`, `ChatService.php:486-512`).

### 4.5 Session title

If the session has no title, the listener sets it to the first transcript and may schedule
an automatic title task (`ChattyLLMTaskListener.php:215-229`). NC Voice does not need to do
anything.

### 4.6 check_session (recovery only, has a gap for audio)

`GET /ocs/v2.php/apps/assistant/chat/check_session?sessionId=<int>` -> 200 (raw):

```json
{"messageTaskId": null, "titleTaskId": null, "sessionTitle": "...",
 "is_remembered": false, "sessionAgencyPendingActions": null}
```

(`ChattyLLMController.php:657-703`). **Warning:** `messageTaskId` only looks at tasks with
custom id `chatty-llm:<sessionId>` (`ChattyLLMController.php:668`). Audio tasks use
`chatty-llm:<sessionId>:<messageId>` (`ChatService.php:1683, 1735`), so a running audio task
gives `messageTaskId: null` (core matches custom ids exactly: `eq('custom_id', ...)` in
`TaskMapper::findUserTasksByApp`, server master `lib/private/TaskProcessing/Db/TaskMapper.php:279-289`,
nextcloud/server at `44203b7`; Nextcloud 35/36 release branches
**UNVERIFIED**). Keep the `taskId` from `generate` in memory; do not rely on `check_session`
to find it. `sessionAgencyPendingActions` here is correct for audio turns too (`:679-692`),
and it is the value to use after a 200 from `check_generation` (race in section 4.3).

---

## 5. Agency confirmation (sensitive actions)

### 5.1 How the client sees pending actions

After an agency task, the listener stores the agent's `actions` output on the session
(`ChattyLLMTaskListener.php:260-267`). The client gets them, decoded, as
`sessionAgencyPendingActions` in the `check_generation` 200 body (`ChattyLLMController.php:603-607`)
and in `check_session` (`:680-692`). A non-empty list means "the agent waits for a yes or
no"; `null` or `[]` means nothing is pending. Read it from `check_session` after the turn,
because the `check_generation` 200 body can be stale (section 4.3).
(The raw `agency_pending_actions` in the Session object of section 1 is a JSON **string**.)

Each action is an object. Fields the web UI reads (`src/components/ChattyLLM/AgencyAction.vue:8-10, 257-303`):
`name` (replaced by a human readable title when the server knows one,
`ChattyLLMController.php:68-82`), `icon` (optional), `args` (object of tool arguments),
optional `labels`, `highlighted`. The exact shape comes from the Context Agent app:
**UNVERIFIED** beyond these fields.

In a voice turn that only asks for confirmation, the message has `content: ""` and no audio
(section 4.3). NC Voice must then tell the user itself what is pending (for example from the
action names) and get a yes or no.

### 5.2 Confirm or reject (what the web UI does)

The web UI (`ChattyLLMInputForm.vue:2212-2235`, `:1579-1612`, `:1665-1667`):

1. `PUT .../chat/new_message` with `{"sessionId": n, "role": "human", "content": "", "timestamp": <s>, "attachments": null, "firstHumanMessage": false}`.
2. `GET .../chat/generate?sessionId=n&agencyConfirm=1` (confirm) or `agencyConfirm=0` (reject).
3. Poll `check_generation` as in 4.2.

Server side: `agencyConfirm` is passed as `confirmation` to the Context Agent task together
with the stored `conversation_token` (`ChatService.php:772, 796-806`). Docs: `confirmation` is
"0 to reject or 1 to confirm" (docs MCP: `developer_manual/digging_deeper/task_processing.rst`,
`core:contextagent:interaction`). `agencyConfirm=1` with nothing pending -> 400
`no_pending_actions` (`ChatService.php:775-777`).

Consequences for a voice client:

- The confirmation message has no audio, so the server schedules a **text** agency task:
  `core:contextagent:multimodal-interaction` if that type is available, otherwise
  `core:contextagent:interaction` (`ChatService.php:797-806`).
- The answer is turned into speech **only** when the task type is
  `core:contextagent:interaction` and the last non-empty human message has an Audio
  attachment (`ChattyLLMTaskListener.php:236-238, 368-383`). Then the message gets
  `attachments: [{"type":"Audio","file_id":<id>,"ocp_task_id":<TTS task id>}]`
  (`:410-415`). Download it with **that** `ocp_task_id`, not the message's.
- If the server has `core:contextagent:multimodal-interaction`, the answer after a
  confirmation comes back as **text only, no audio** (no TTS step for that type,
  `ChattyLLMTaskListener.php:369-371`). NC Voice must handle "assistant message without
  audio". It shows the text and requests the speech itself (section 6.1). Seen on a real
  Nextcloud 35.0.4 server with Assistant 4.3.0.
- Sending a new **voice** message while actions are pending (with the default
  `agencyConfirm=0`) schedules an audio agency task with `confirmation: 0`, which rejects
  the pending actions and treats the new audio as the next input (`ChatService.php:787-796`;
  web UI comment "sending a message if there are pending actions means the user rejected the
  actions", `ChattyLLMInputForm.vue:1050-1055`).
- So a spoken "yes" cannot confirm by itself: the app needs a yes/no from the user in some
  other way (key press, button), or must transcribe the "yes" first. What the agent does
  with an audio message sent with `agencyConfirm=1` (confirm and also read the new input?)
  depends on the Context Agent app: **UNVERIFIED**; the web UI never does it.

---

## 6. Download the spoken answer

`GET /ocs/v2.php/apps/assistant/api/v1/task/{ocpTaskId}/output-file/{fileId}/download`
(`appinfo/routes.php:38`, `AssistantApiController.php:398-420`).

- `ocpTaskId` = `attachment.ocp_task_id` if present, else `message.ocp_task_id` (web UI:
  `ChatMessage.vue:111`; `AudioDisplay.vue:58-61`).
- `fileId` = `attachment.file_id`.
- The server checks that the task belongs to the user and that the file is an input or
  output of that task (`AssistantService.php:760-773`, `:964-995`).
- 200: raw bytes. `Content-Type` is sniffed from the first 4096 bytes with PHP `finfo`
  (`AssistantApiController.php:402-404`), so it reflects the real format, for example
  `audio/mpeg` or `audio/x-wav`. Cached for 24 hours (`:414`). Has a download filename
  (`AssistantService.php:933`).
- 404 with an empty body (OCS envelope with `data: ""`, for `Accept: application/json`) on
  any error (`AssistantApiController.php:416-419`).

Do **not** use `api/v1/file/{fileId}/display` for the answer: it only finds files in the
user's own storage that the user owns (`AssistantService.php:714-725`), and the spoken
answer is a task output file kept outside the user's storage (section 8.2). The `display`
route works for the user's uploaded recording.

### 6.1 Request the speech for an answer without audio

Core's public task API. Checked against a real Nextcloud 35.0.4 server and its
`core/Controller/TaskProcessingApiController.php`. All JSON answers have the OCS envelope.

1. `POST /ocs/v2.php/taskprocessing/schedule` (`schedule()`)

   ```json
   {"type": "core:text2speech", "appId": "nc-voice", "customId": "nc-voice",
    "input": {"input": "<text>"}, "includeWatermark": false}
   ```

   200 -> `ocs.data.task.id`. Errors have `ocs.data.message`: 412 no provider for this task
   type, 400 invalid input. At most 20 calls in 120 seconds per user (`UserRateLimit`), then 429.
   **Never repeat this call**: each one schedules a new task.
2. `GET /ocs/v2.php/taskprocessing/task/{id}` -> `ocs.data.task.status`: `STATUS_SCHEDULED`,
   `STATUS_RUNNING`, `STATUS_SUCCESSFUL`, `STATUS_FAILED` or `STATUS_CANCELLED` (names, not the
   numbers of section 0.4). `ocs.data.task.output` is `null`, and `{"speech": <file id>}` when
   successful. 404 for an unknown task.
3. `GET /ocs/v2.php/taskprocessing/tasks/{taskId}/file/{fileId}` -> raw bytes with the real
   `Content-Type`, for example `audio/mpeg`. 404 if the file does not belong to the task.

`includeWatermark` defaults to `true`. Then the speech provider adds the spoken sentence "This
was generated using Artificial Intelligence." and marks the file
(`integration_openai/lib/TaskProcessing/TextToSpeechProvider.php`). The Assistant is not
consistent here:

- Answers to a voice message: `false` (`ContextAgentAudioInteractionProvider.php:175-178`,
  `AudioToAudioChatProvider.php:162-165`).
- Its own speech after a confirmation: not set, so `true` (`ChattyLLMTaskListener.php`,
  `runTtsTask`). That code does not run for the multimodal agent.

NC Voice sends `false`, so that all answers of one conversation sound the same.

The speech is a task output like the one in section 8.2: the app cannot delete it over WebDAV.

---

## 7. Checking the four required server parts

### 7.1 Which endpoint

The Assistant's own `GET /ocs/v2.php/apps/assistant/api/v1/task-types`
(`AssistantApiController.php:150-156`) is **not enough**. It hides internal task types and
explicitly removes `core:contextagent:interaction`, `core:contextagent:audio-interaction`,
`core:audio2audio:chat` and `core:text2text:chatwithtools`; it also replaces
`core:text2text:chat` with the virtual id `chatty-llm` (`AssistantService.php:470-541`).

Use the core endpoint instead:

`GET /ocs/v2.php/taskprocessing/tasktypes` -> `ocs.data.types`, an object **keyed by task
type id** (docs MCP: server `openapi.json`, operation `core-task_processing_api-task-types`).
It also lists internal task types (`core:contextagent:interaction`,
`core:contextagent:audio-interaction` and `core:audio2audio:chat` are all `IInternalTaskType`,
docs MCP: `ocp/.../ContextAgentInteraction.php`, `ContextAgentAudioInteraction.php`,
`AudioToAudioChat.php`): on server master `taskTypes()` returns
`Manager::getAvailableTaskTypes()` unfiltered and only marks internal ones with `isInternal`
(`core/Controller/TaskProcessingApiController.php:66-148`, `lib/private/TaskProcessing/Manager.php:959-1023`,
nextcloud/server at `44203b7`; see architecture D3). Nextcloud
35/36 release branches: **UNVERIFIED**, test on the real server.

The Assistant capabilities (`/ocs/v2.php/cloud/capabilities` -> `assistant`) only give
`version` and `enabled` (`lib/Capabilities.php:54-76`); they do not list the chat parts.
Check `assistant.enabled !== false` there: the admin or user may have switched the
Assistant off (`Capabilities.php:66-76`).

### 7.2 IDs to look for

| Part (requirements wording) | Task type id | Source |
| --- | --- | --- |
| Speech to text | `core:audio2text` | `src/files/fileActions.js:138`, `Capabilities.php:81` |
| Chat model | `core:text2text:chat` | docs MCP `task_processing.rst` (the Assistant shows it as `chatty-llm`, `AssistantService.php:499-500`) |
| Text to speech | `core:text2speech` | `src/files/fileActions.js:101` |
| Context Agent | `core:contextagent:interaction` | docs MCP `ContextAgentInteraction::ID`; used by `ChatService.php:1086-1091` |
| Context Agent audio | `core:contextagent:audio-interaction` | docs MCP `ContextAgentAudioInteraction::ID` |
| Audio chat (non-agency) | `core:audio2audio:chat` | docs MCP `AudioToAudioChat::ID` |
| (optional) multimodal agent | `core:contextagent:multimodal-interaction` | docs MCP; changes confirmation behaviour, section 5.2 |

**Important:** the Assistant app itself registers providers for
`core:contextagent:audio-interaction` and `core:audio2audio:chat` whenever the server
version has these types (`lib/AppInfo/Application.php:131-136`). They are wrappers that run
speech to text, then the agent or chat model, then text to speech as sub-tasks
(`lib/TaskProcessing/ContextAgentAudioInteractionProvider.php:115-196`,
`lib/TaskProcessing/AudioToAudioChatProvider.php:113-173`). So these two types show as
available **even when speech to text, text to speech or the Context Agent are missing**;
the turn then fails at run time. NC Voice must check the parts directly:

- `core:audio2text` present -> else "Speech to text is not set up on your server"
- `core:text2text:chat` present -> else "The chat model is not set up on your server"
- `core:text2speech` present -> else "Text to speech is not set up on your server"
- `core:contextagent:interaction` present -> else "Context Agent is not set up on your server"
- `core:contextagent:audio-interaction` present -> else the server is too old for voice chat.

(The Context Agent app itself needs a chat model; that it uses `core:text2text:chat`
or `core:text2text:chatwithtools` is outside this repo: **UNVERIFIED**.)

### 7.3 Which task type the server schedules for an Audio message

`ChatService::scheduleMessageGeneration` (`ChatService.php:736-884`):

**Agency mode** (`core:contextagent:interaction` available, `:762`):
- Last human message has `attachments[0].type == "Audio"` **and**
  `core:contextagent:audio-interaction` available -> schedules
  `core:contextagent:audio-interaction` with input
  `{input: <audio file id>, confirmation: agencyConfirm, conversation_token: <stored or "{}">, memories?, user_instructions?}`,
  custom id `chatty-llm:<sessionId>:<humanMessageId>` (`:786-796`, `:1724-1767`).
  Output: `output` (speech file), `output_transcript`, `input_transcript`,
  `conversation_token`, `actions` (`ContextAgentAudioInteractionProvider.php:190-196`).
- Otherwise -> `core:contextagent:multimodal-interaction` if available, else
  `core:contextagent:interaction`, with the message **text** as input (`:797-806`). For an
  audio message with empty content, the agent would get an empty prompt. This is why
  `core:contextagent:audio-interaction` is required.

**Non-agency mode** (no Context Agent, `:808-883`):
- Audio attachment **and** `isContextAgentAudioAvailable()` -> schedules
  `core:audio2audio:chat` with `{input, system_prompt, history, memories?}`, custom id
  `chatty-llm:<sessionId>:<humanMessageId>` (`:832-842`, `:1674-1713`). Note: the gate checks
  the **Context Agent audio** type, not `core:audio2audio:chat` (`:833`). Both are registered
  together by the Assistant (`Application.php:131-136`), so in practice it is the same check.
- Otherwise a text chat (`core:text2text:multimodal-chatwithtools` or `core:text2text:chat`).

NC Voice requires the Context Agent, so in practice every voice turn is
`core:contextagent:audio-interaction`. The listener handles both audio types the same way
(`ChattyLLMTaskListener.php:168-230`).

---

## 8. Deleting files for the 48-hour cleanup

### 8.1 Recordings (the app's uploads)

There is **no** Assistant endpoint that deletes a file (no such route in
`appinfo/routes.php`). Deleting a chat session does not delete files either
(`ChattyLLMController.php:219`). Use WebDAV:

`DELETE https://<server>/remote.php/dav/files/{userId}/{path}` (Basic auth; core WebDAV,
**UNVERIFIED** here). 204 = deleted, 404 = already gone.

From `filePath` = `/<userId>/files/<path>` (section 2):
- `userId` = the first segment.
- `path` = everything after `/<userId>/files/`.
- URL-encode each path segment (names contain spaces, for example
  `Assistant/2026-12-24_10.15.03%20nc-voice-1f3a.wav`).

To find old files at start (if the app lost its own list), `PROPFIND` the Assistant
folder. Its path: `GET /ocs/v2.php/apps/assistant/api/v1/assistant-folder-path` ->
`ocs.data.path` = `/<userId>/files/<folder>` (`AssistantApiController.php:498-516`). Only
delete files whose name matches the app's own `filename` pattern (for example contains
`nc-voice-`), so user files are never touched. The date in the name is server local time;
use the WebDAV `getlastmodified` for the 48-hour rule.

### 8.2 Spoken answers: NOT in the user's Assistant folder

The spoken answer is returned by the provider as file **content**
(`ContextAgentAudioInteractionProvider.php:181,191`); core stores task output files in app
data, outside the user's files (`TaskProcessingService.php:65-76` and
`AssistantService.php:767-772` look them up under the app data directory). So:

- It does not appear in the user's Assistant folder and cannot be deleted via WebDAV or any
  Assistant endpoint.
- Its lifetime is managed by core task cleanup: **UNVERIFIED** (no core code here).
- This differs from `docs/requirements.md` ("Voice messages and spoken answers are audio
  files in the user's Assistant folder"). With no server change, version 1 can only delete
  the recordings. (There is `POST .../api/v1/task/{ocpTaskId}/file/{fileId}/save`, which
  **copies** an output file into the Assistant folder, `AssistantApiController.php:330-339`;
  NC Voice does not need it.)

---

## 9. Audio formats

- **What the web UI records:** WAV. `extendable-media-recorder` with the WAV encoder,
  `mimeType: 'audio/wav'` (`src/components/fields/AudioRecorderWrapper.vue:52-53, 151, 211`),
  uploaded as `chat-input.wav` (`InputArea.vue:319`). NC Voice should send WAV
  (for example 16-bit PCM mono; GStreamer `wavenc`). Sample rate is not set in the web UI
  (browser default); 16 kHz or 48 kHz should both be fine: **UNVERIFIED**.
- The Assistant does no format check on the upload (`AssistantApiController.php:229-249`). The
  speech to text provider decides what it accepts. The web UI's list of audio types it
  allows for `core:audio2text` is `VALID_AUDIO_AND_VIDEO_MIME_TYPES` (`src/constants.js:98`).
- **Spoken answer:** whatever the `core:text2speech` provider returns (often MP3 for
  OpenAI-compatible providers: **UNVERIFIED**). The download sends the real sniffed
  `Content-Type` (section 6). Play it with GStreamer `decodebin`/`playbin`, which handles
  both MP3 and WAV, and do not assume a format.

---

## 10. Happy path for one voice turn

Headers on every call: `Authorization: Basic <login:app-password>`, `OCS-APIRequest: true`,
`Accept: application/json`. `B = https://<server>/ocs/v2.php`.

Once per app start:

1. `GET B/cloud/capabilities` -> check `ocs.data.capabilities.assistant.enabled !== false`.
2. `GET B/taskprocessing/tasktypes` -> check the ids in section 7.2 are keys of
   `ocs.data.types`; name the missing part and stop if one is missing.
3. `GET B/cloud/user` -> `ocs.data.id` (user id, for WebDAV). Run the 48-hour cleanup (8.1).

Once per conversation:

4. `PUT B/apps/assistant/chat/new_session` body `{}` -> `session.id` (raw JSON).

For each turn:

5. `POST B/apps/assistant/api/v1/input-file` multipart `data=<wav>`,
   `filename=nc-voice-<uuid>.wav` -> `ocs.data.fileId`, `ocs.data.filePath`. Remember both,
   with the time, for cleanup.
6. `PUT B/apps/assistant/chat/new_message` body
   `{"sessionId":S,"role":"human","content":"","attachments":[{"type":"Audio","file_id":F}],"firstHumanMessage":false}`
   -> human message `id` = H (raw JSON).
7. `GET B/apps/assistant/chat/generate?sessionId=S` -> `taskId` = T.
   Never retry this call (section 4.1). On 400 `session_already_thinking`, report "busy": the
   earlier audio task's id cannot be found again (section 4.6), and scheduling twice is wrong.
8. Every second: `GET B/apps/assistant/chat/check_generation?taskId=T&sessionId=S`.
   417 -> keep waiting (stage "Thinking"). 400 -> show `userFacingErrorMessage` or a generic error.
9. On 200: message M. Show `M.content`.
   - If `M.attachments` has an `Audio` item A:
     `GET B/apps/assistant/api/v1/task/{A.ocp_task_id ?? M.ocp_task_id}/output-file/{A.file_id}/download`
     -> bytes; play them (stage "Speaking").
   - Pending actions: after step 10, `GET B/apps/assistant/chat/check_session?sessionId=S` and
     use its `sessionAgencyPendingActions` (the 200 body's copy can be stale, section 4.3).
     If it is a non-empty list: go to section 5.2 (ask yes/no; send
     empty human message; `generate?sessionId=S&agencyConfirm=1|0`; poll; play audio if any).
   - Text, but no audio and no pending actions: request the speech (section 6.1).
10. Optional: `GET B/apps/assistant/chat/sessions/S/messages/H` -> `content` = the user's transcript.
11. Listen again and go back to step 5.

---

## 11. UNVERIFIED points

1. That OCS does not wrap a returned `JSONResponse` (server core). The web UI code depends on it (section 0.2), so it is very likely true.
2. That the CSRF check is passed with `OCS-APIRequest: true` and Basic auth with an app password on Nextcloud 35/36 (from the developer docs, not from core code).
3. (Verified on server master, see section 7.1; still UNVERIFIED on the 35/36 release branches.) Whether `GET /ocs/v2.php/taskprocessing/tasktypes` lists internal task types (`core:contextagent:interaction`, `core:contextagent:audio-interaction`, `core:audio2audio:chat`). If it does not, there is no client-side way, without server changes, to detect the Context Agent other than trying a turn and reading the error (for example `pre_condition_not_met`). Must be tested on a real server first.
4. (Verified on server master, see section 4.6; still UNVERIFIED on the 35/36 release branches.) That core matches task custom ids exactly in `getUserTasksByApp`, which makes `check_session.messageTaskId` miss audio tasks (section 4.6).
5. What `Folder::newFile` does on a name clash (overwrite or error); use unique filenames.
6. Lifetime and cleanup of task output files (spoken answers) in app data; they cannot be deleted by the client.
7. Format of the spoken answer (provider dependent) and which input formats/sample rates the speech to text provider accepts beyond WAV.
8. Exact shape of Context Agent `actions` items beyond `name`, `icon`, `args`, `labels`, `highlighted`.
9. Behaviour of the Context Agent when an audio message is sent with `agencyConfirm=1`.
10. `GET /ocs/v2.php/cloud/user`, `GET /ocs/v2.php/cloud/capabilities` and WebDAV `DELETE`/`PROPFIND` behaviour are core APIs, not checked in this repo.
11. That the Context Agent app relies on `core:text2text:chat` (or `chatwithtools`) as its chat model, so that checking `core:text2text:chat` really covers "chat model".
