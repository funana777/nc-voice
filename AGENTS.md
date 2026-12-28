<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
# NC Voice agent guide

NC Voice is a desktop client for Nextcloud Assistant. It has no server part: a weak spot
in the server is reported there, not hidden here.

## How a change is judged

- A fix removes the cause, not only the reported case. Two problems of the same kind mean that the cause is still there.
- Each decision has one home. A fix belongs there, not where the problem was noticed.
- Code that only makes up for another part's weak spot is in the wrong place.
- Small text fixes need none of this.

## Where decisions live

- `conversation.py` decides what happens next. It has no I/O and no clock. `controller.py` carries it out.
- `config.py` holds times, limits and stage texts. `types.py` holds the shared types.
- `api.request()` carries all traffic to the Nextcloud server. It keeps credentials on the user's server.
- Mute belongs to the app and the controller. `Conversation` does not know about it.
- `docs/architecture.md` is long. Section 3 has the rules for threads and imports, section 5 the states.
  Section 13 overrides the rest. Section 11 (file owners) is history.

## How changes flow

- A new behaviour touches `docs/requirements.md`, `docs/architecture.md`, the README and the tests.
- The version number is in `__init__.py`, `pyproject.toml`, the metainfo file, `test_smoke_app.py`, the README
  and `docs/architecture.md`.
- `test_scripts.py` also checks the README: the apt line equals the one in `install.sh`,
  and each bash block holds one command.

## Pitfalls

- `generate` is a GET, but it starts work on the server. A retry would run it twice.
- A spoken "yes" does not confirm an action. The server treats it as a new message and drops the action.
- Deleting a task on the server leaves its sound file behind, with nothing pointing to it.
- The microphone opens only after every sound has ended. Otherwise the app hears itself.
- GNOME repeats a held shortcut. Without the existing guard, mute flips back and forth.
- PyGObject and GStreamer come from apt. There is no dependency list for pip, on purpose.

## Testing

- `scripts/run-tests.sh` runs everything on a hidden display, in about 5 minutes. It also takes single files.
- CI runs all tests on every pull request and every push to `main`, on Ubuntu 24.04 and 26.04.
- Tests without their tools are skipped, not failed. CI does not have the wake word engine, so a green check
  says nothing about how well "Hey Nextcloud" is recognised.
- The tests use a fake server. Real sound, focus and shortcuts need a person at a real desktop.

## Pull request description

- The cause, and why the change is in this place
- What was tried in the real app, and what was not
- What could go wrong, and where a reviewer should look first
- What AI was used for
