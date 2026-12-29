<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/hero-dark.png">
  <img src="docs/images/hero-light.png" alt="NC Voice. Talk with your Nextcloud Assistant. Hands-free, on Ubuntu. A sound wave of the words Hey Nextcloud.">
</picture>

# NC Voice

Did you ever dream of talking to your Nextcloud instead of typing and clicking?

You can now do it with NC Voice and Nextcloud Assistant. 

You speak. It answers out loud. Then it listens again.

<p>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/listening-dark.png">
  <img src="docs/images/listening-light.png" width="260" alt="NC Voice is listening: a red microphone and the words Speak now.">
</picture>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/answer-dark.png">
  <img src="docs/images/answer-light.png" width="260" alt="NC Voice is speaking. The question: What is on my calendar tomorrow? The answer: You have two meetings tomorrow.">
</picture>
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/confirm-dark.png">
  <img src="docs/images/confirm-light.png" width="260" alt="The Assistant wants to add the event Lunch with Bob. Below are the buttons Cancel and Confirm.">
</picture>
</p>

> **This is a personal experimental project. It is not an official Nextcloud product.**
> 
> _NC Voice is not affiliated with or endorsed by Nextcloud GmbH._

**Status: version 0.3.0, early.** 

It works on a real Ubuntu desktop, with a real microphone and a real production server.
So far (at initial release), one person has tried it, on one computer. See [What has been tested](#what-has-been-tested).

**Made with AI.** 

An AI assistant wrote almost all of the code and the texts. See [How AI was used](#how-ai-was-used).

## What you need

- Ubuntu 24.04 or 26.04 with the normal GNOME desktop
- A microphone and speakers
- An account on a Nextcloud 35 or 36 server with the **Assistant** app
- These four parts set up on that server (ask your admin):
  1. Speech to text
  2. A chat model
  3. Text to speech
  4. Context Agent

If a part is missing, NC Voice tells you which one.

## Install

Do the steps in order. Copy one command at a time into the Terminal.

**1. Refresh the list of packages.**

```bash
sudo apt update
```

It asks for your Ubuntu password. You see nothing while you type it. That is normal. Press **Enter**.

You should see: your normal prompt again, without a line that starts with `E:`.

**2. Install the system packages.**

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gstreamer-1.0 gstreamer1.0-plugins-base gstreamer1.0-plugins-good gir1.2-secret-1 python3-requests gnome-keyring git
```

If it asks `[Y/n]`, press **Enter**.

You should see: your normal prompt again, without `Abort.` or a line that starts with `E:`.

**3. Download NC Voice.**

```bash
git clone https://github.com/funana777/nc-voice ~/nc-voice
```

You should see: your normal prompt again, without a line that starts with `fatal:`. You now have a folder `nc-voice` in your home folder.
Keep it. The app runs from there.

**4. Install it for your user.**

```bash
~/nc-voice/scripts/install.sh
```

You should see: `NC Voice is installed.`

**5. Start it.** Press the **Super** key (the Windows key), type `NC Voice` and press **Enter**.

You should see: a small window that asks for your server address.

**6. Log in.** Type your server address and click **Log in with browser**.
Then allow the access in your browser.

You should see: the window changes from the login page to the conversation page.

Browser did not open? Click **Copy link** and paste the address into your browser.

## Your first conversation

1. Click **Start**.
   You should see: **Listening** and a red microphone.
2. Say something. Then stop talking.
   You should hear: a short phrase, for example "Let me check." You should see: **Thinking**.
   (Right after the first login you may hear a soft sound instead. The phrases are not ready yet.)
3. Wait. A slow server can take a while. That is normal.
   If it takes long, you hear a phrase again after 15, 30 and 60 seconds, for example "Still working on it."
   You should hear: the answer. Its text is in the window too.
4. The red microphone comes back. Just keep talking.
5. Finished? Say nothing for 8 seconds, or press **Esc**.

Closing the window does not quit the app. To quit: top bar icon > **Quit**.

**If the Assistant wants to do something** (for example add a calendar event), it asks first:

- **Enter** or **Confirm** = do it.
- **Esc** or **Cancel** = do not do it. This also ends the conversation.
- Esc *after* Confirm is too late. The action may still be carried out.
- Is another window in front? Then a notification tells you. Click it.
- Saying "yes" does not work in this version.
- After Confirm you hear the result. This can take a moment longer than a normal answer.
- No choice for 60 seconds = the conversation ends.
- After Cancel or a timeout, the open request stays in that chat on your server.
  You can still accept it there, in the web version of the Assistant.

**While the Assistant speaks,** the microphone is off. Esc or the shortcut ends the whole conversation.

## The short phrases while you wait

NC Voice says "Okay, one moment.", "Let me check." or "I'm on it." when you stop talking.
If the answer takes long, it says "Still working on it.", "This takes a bit longer." or "I'm still on it."
after 15, 30 and 60 seconds.

Your own server speaks them, once, in its own voice. NC Voice keeps the sound files on your computer.

The phrases are **English** in this version, also if you speak another language.

**To switch them off:**

1. Click the NC Voice icon in the top bar, then **Settings**.
2. Switch off **Say a short phrase while you wait**.

You should hear, from now on: a soft sound instead.

Did you choose another voice on your server? NC Voice notices that within about 30 days, when it starts.
To get it at once: switch the phrases off and on again.

## Set up the keyboard shortcut (recommended)

1. Click the NC Voice icon in the top bar, then **Settings**. (The menu button in the window has it too.)
2. Find **Alt+Super+Space** and click **Set Up**. Super is the Windows key.
   You should see: the shortcut next to **Current shortcut**.
3. Press **Alt+Super+Space**.
   You should see: the window opens and listens. Press it again to stop.

Is the shortcut already in use? The settings say by what. Set up **Ctrl+Super+Space** instead.

Tip: switch on **Start at login** in the settings. Then the shortcut works right away.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/settings-dark.png">
  <img src="docs/images/settings-light.png" width="260" alt="The settings with example data: the account, the shortcut Alt+Super+Space for a conversation and Alt+Super+M for mute.">
</picture>

Example data. Here, both shortcuts are already set up.

## Mute the microphone

Mute is for NC Voice only. Your calls and other apps still hear you.

- **In the top bar:** NC Voice icon > **Mute microphone**. The same place unmutes.
- **In the window:** the microphone button at the top, or **Ctrl+M**.
  It is crossed out only while muted.
- **From anywhere:** set up the shortcut once: Settings > **Mute Shortcut** > **Alt+Super+M** > **Set Up**.

You should see: a crossed-out microphone in the top bar, as long as NC Voice is muted.

<img src="docs/images/menu-muted.png" width="420" alt="The top bar with a crossed-out microphone. The open menu shows Unmute microphone.">

Good to know:

- "Hey Nextcloud" does not listen while muted.
- A conversation waits for you. An answer that is already on its way is still spoken.
- What you were just saying is thrown away. After unmuting, say it again from the start.
- If the screen turns off or locks while muted, the conversation ends.
- After you quit NC Voice and start it again, it is no longer muted.
  To stop listening for good, switch "Hey Nextcloud" off in the settings.

## Wake word "Hey Nextcloud" (optional)

It is off by default. When it is on, the **microphone is on all the time**, and the top bar icon shows that.
The phrase is detected on your computer. Nothing is sent to your server before you say it.
While your screen is locked or has turned off by itself, the microphone is off.
To listen longer: Ubuntu Settings > Power > **Screen Blank**.

**1. Switch it on.** Settings > **Listen for “Hey Nextcloud”**.

You should see: a question. The first time, it needs a download of about 49 MB.

**2. Click Download.** Wait until it has finished.

You should see: a different icon in the top bar.

**3. Say "Hey Nextcloud".**

You should see: the window opens.

You should hear: a soft "plop". **Now you can speak.** Before the plop, the microphone does not record you yet.

## What happens to your recordings

| What | On your computer | On your server |
| --- | --- | --- |
| Your voice messages | Deleted right after the upload | In your Assistant folder. The app deletes them after **48 hours**. |
| Spoken answers | Deleted right after playback | **The app cannot delete them.** The server removes them itself, after about 6 months. |
| The short phrases | Kept until you log out or switch them off | **The app cannot delete them.** Like spoken answers. |
| The text of the chat | Only shown in the window | Stays in the Assistant, as a chat named "NC Voice" with date and time |

Good to know:

- The 48-hour clean-up only works while NC Voice runs, you are logged in, and the server is reachable.
  If it was off, it cleans up at the next start.
- Recordings are deleted for good, not moved to the trash bin.
  Older servers that do not support this move them to the trash bin.
- Without the wake word, the microphone is on only while the window says **Listening**.
- Locking your screen ends the conversation and closes the microphone.
- During a conversation, the screen does not turn off by itself.
  Exception: it can turn off while NC Voice is muted.
- The app deletes a recording only if its name still contains the long `nc-voice-...` code.
  You may move it or add words to the name. If you remove the code, the file stays.
- Your app password is in the GNOME keyring, never in a plain file.

## Server with its own (self-signed) certificate

NC Voice never skips the certificate check. Choose **one** way:

- **Best:** install your server's certificate authority on this computer (see
  [Ubuntu's guide](https://documentation.ubuntu.com/server/how-to/security/install-a-root-ca-certificate-in-the-trust-store/)).
- **Or:** in NC Voice, Settings > **Advanced** > **Certificate file** > **Choose…**, and pick the certificate (PEM format).

## Log out

Settings > **Log Out**.

- Your server is asked to cancel the app password. It is also removed from your keyring.
- **Recordings from the last 48 hours stay on the server.** They are deleted if you log in again with the same
  account on this computer. Or delete them yourself in your Assistant folder: their names contain `nc-voice-`.
- If your server was not reachable, also remove **NC Voice (Linux)** on your server:
  Personal settings > Security.

## Update

**1. Get the new version.**

```bash
git -C ~/nc-voice pull
```

**2. Install it again.** Your settings stay.

```bash
~/nc-voice/scripts/install.sh
```

You should see: `NC Voice is installed.`

**3. Quit NC Voice:** top bar icon > **Quit**. Then start it again.
Closing the window is not enough. The old version would keep running.

## Uninstall

**1. In NC Voice:** Settings > **Remove** the shortcuts, switch off **Start at login**, and **Log Out**.
Then top bar icon > **Quit**.

**2. Did you ever run the script `install-wakeword.sh`?** Remove what it installed. If not, skip this step.

```bash
~/nc-voice/scripts/install-wakeword.sh --uninstall
```

You should see: a line that starts with `Removed`.

**3. Remove the app.**

```bash
~/nc-voice/scripts/install.sh --uninstall
```

You should see: `NC Voice is uninstalled.` It removes only what the installer created.
It lists what it kept, for example your settings and the download for "Hey Nextcloud".

**4. Delete the folder** `nc-voice` in your home folder.

## Something does not work

| You see | Do this |
| --- | --- |
| `Abort.` or a line with `E:` while installing packages | Check your internet. Close other update windows. Then run `sudo apt update` and the command again. At `[Y/n]`, press **Enter**. |
| `already exists and is not an empty directory` while downloading | You already have it. Go on with step 4 of [Install](#install). |
| `unable to access` or `Could not resolve host` while downloading | Check your internet. Then run the command again. |
| `Username for 'https://github.com':`, `Authentication failed` or `not found` while downloading | The address is wrong. Press **Ctrl+C**. Then copy the command from step 3 of [Install](#install) again. |
| `ONE STEP LEFT` after installing | Run the command it shows. |
| `nc-voice: command not found` | Use `~/.local/bin/nc-voice`, or log out of Ubuntu and in again. |
| "... is not set up on your server" | Ask your admin to set up that part. |
| "Cannot reach your Nextcloud server." | Open your server in the browser. Works? Check the address in NC Voice. |
| "No Nextcloud found at this address." | Open your Nextcloud in the browser and copy the address from there. |
| "Your keyring is locked." | Open NC Voice again and type your keyring password. It is usually your Ubuntu password. |
| "The answer could not be delivered." | Your request may have been carried out. Check in Nextcloud before you ask again. |
| "The certificate of your server is not trusted." | See [Server with its own certificate](#server-with-its-own-self-signed-certificate). |
| "Your login is no longer valid." | Log in again. |
| "Microphone not available." | Ubuntu Settings > Sound > Input: choose your microphone. Speak: the bar must move. |
| "I did not hear anything." | You were quiet for 8 seconds, or NC Voice could not hear you. Same place: turn the input volume up. Quiet voices can be missed. If it happens again, start NC Voice in the Terminal as described below: the lines with "Recording" say how loud you were. |
| It never notices that you stopped | Move away from the noise, or use a headset. |
| You hear a soft sound, never a phrase | Is **Say a short phrase while you wait** on in the settings? Then quit NC Voice, start it again and wait a minute. |
| Text appears, but no voice | Check your volume. If it stays silent, ask your admin about text to speech. |
| The voice reads your language like English | The voice comes from your server. Ask your admin for a text to speech that speaks your language. |
| No icon in the top bar | Use the shortcut or the window. The icon needs Ubuntu's "AppIndicators" extension. |
| "This computer is not supported" when you switch on "Hey Nextcloud" | See [Another processor or Python version](#another-processor-or-python-version). |
| It starts when nobody called it | Words that sound like "Hey Nextcloud" can start it. Press Esc, or switch the wake word off. |
| "Hey Nextcloud" does nothing | Is the microphone crossed out in the top bar? Then unmute. Is the switch on? Is the top bar icon the wake-word one? Speak clearly, then pause. If the screen has turned off by itself, wake it up first. To keep it on longer: Ubuntu Settings > Power > **Screen Blank**. |
| The microphone was unplugged | Plug it in again. The wake word comes back by itself within a minute. |
| You use a screen reader | Use a headset. Otherwise the microphone can record what the screen reader says. |

Still stuck? Quit NC Voice. Then start it like this and read the messages in the Terminal:

```bash
~/.local/bin/nc-voice --debug
```

Found a problem? [Report it on GitHub](https://github.com/funana777/nc-voice/issues). Everybody can read it.
So remove your server address and your name from the messages first.

### Another processor or Python version

The download for "Hey Nextcloud" is made for Ubuntu 24.04 to 26.04 (Python 3.12 to 3.14) with an Intel, AMD or 64-bit ARM processor.
On another computer you can try this script. If you do not need the wake word, skip it.

1. Install one more system package.

   ```bash
   sudo apt install python3-venv
   ```

2. Run the script.

   ```bash
   ~/nc-voice/scripts/install-wakeword.sh
   ```

   You should see: `The wake-word support is installed.`

3. Quit NC Voice (top bar icon > **Quit**) and start it again. Then switch on "Hey Nextcloud".

Did you use this script before? Then everything keeps working. You do not need to do anything.

## What has been tested

**Tested by a person, on a real Ubuntu 26.04 desktop and a real production server:**

- Whole conversations with a real microphone and a human voice
- The wake word "Hey Nextcloud", and the "plop" after it
- The short phrases while you wait
- The keyboard shortcut that starts and stops a conversation
- Mute and unmute during a conversation
- The top bar icon. It changes while the microphone is on.
- Locking the screen ends the conversation
- One question in German: the answer came in German, but the voice of that server read it like English.
  See [Something does not work](#something-does-not-work).
- Real actions, for example writing a message into a Talk channel.
  You confirm an action with a click or **Enter**, not by voice.

**Tested on a Nextcloud 35.0.4 test server, with computer-made voices:**

- Whole conversations with speech, chat and Context Agent, also with a confirmed action
- The short phrases while you wait
- The wake word
- Recordings are deleted from the server after 48 hours (with a clock that we moved forward)

**Tested automatically, against a fake Nextcloud server that we wrote ourselves:**

- Whole conversations, also with errors and interruptions
- The microphone is on only while it should be
- Recording and pause detection, with computer-made sound
- The wake word, with a computer-made voice, also right after a real download
- The install scripts, in a temporary home folder
- All of this on Ubuntu 24.04 and 26.04

**Not tested yet:**

- Noisy rooms, and many different voices, accents and microphones
- A server voice that speaks German, and other languages than English and German
- Nextcloud 36
- Ubuntu 24.04 on a real desktop
- A real screen reader
- The mute shortcut **Alt+Super+M** on a real desktop
- The message "I did not hear anything." on a real desktop
- Speaking at once, while your server still gets ready, on a real desktop
- Mute during a call in another app
- "Hey Nextcloud" on a computer with an ARM processor

So on another computer or server, you can still find problems that we did not see.

## Not in this version

- Interrupting the Assistant by speaking
- Confirming an action by voice (use a click or **Enter**)
- Other wake words, or other languages for the wake word
- The short phrases in other languages than English
- Turning your speech into text on your computer (your server does that)
- A Snap or Flatpak package
- Other desktops than Ubuntu with GNOME

## How AI was used

- **Writing:** almost all of the code, the tests, the texts and the hero image were made with Claude Code.
  A person decides what the app does, and tries it on a real computer.
- **Checking:** automatic tests, and the tests by a person listed in [What has been tested](#what-has-been-tested).
  No independent expert has reviewed the code or its security.
- **Using the app:** the answers come from the AI model on your server. They can be wrong.
  Read what an action will do before you confirm it.

## Join in

You are welcome here, also if you do not write code.

- **Try it and tell us.** This helps most. Does it work on your computer, with your voice and your microphone?
  [Not tested yet](#what-has-been-tested) shows what is still open.
- **Report a problem or share an idea:** [open an issue](https://github.com/funana777/nc-voice/issues).
  Everybody can read it, so leave out your server address and your name.
- **Change the code or the texts:** for a small fix, open a pull request. For something bigger, open an issue first,
  so that nobody does the work for nothing. Run the tests before you send it: see [For developers](#for-developers).
- **Did you use AI for your change?** That is fine. Say so in the pull request, and check the result yourself first.
- **Found a security problem?** Do not open an issue. [Report it privately](SECURITY.md).

This is a personal project. An answer can take a while.
Your contribution gets the same license as NC Voice: [AGPL-3.0-or-later](LICENSE).

## For developers

Design: [requirements](docs/requirements.md), [architecture](docs/architecture.md), [server API](docs/api-contract.md).

Install the test tools:

```bash
sudo apt install python3-pytest python3-venv xvfb dbus-daemon espeak-ng
```

Run all tests:

```bash
~/nc-voice/scripts/run-tests.sh
```

You should see: a last line with `passed`. Some tests are skipped if their tools are missing, for example without the wake word.
The tests use throw-away folders. They do not touch your settings or your keyring.

## License

[AGPL-3.0-or-later](LICENSE). "Nextcloud" is a trademark of Nextcloud GmbH. It is used here only to say what the app works with.
