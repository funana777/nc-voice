# SPDX-License-Identifier: AGPL-3.0-or-later
"""Text from the Assistant: to read, to speak, and for action names."""

import time

import pytest

from nc_voice import config
from nc_voice.plaintext import action_title, readable, speakable

URL = "https://cloud.example.com/s/a_b_c?x=__y__"


@pytest.mark.parametrize("name, title", [
    ("create_public_sharing_link", "Create public sharing link"),
    ("search", "Search"),
    ("  get_v2_items ", "Get v2 items"),
    ("_list__files_", "List files"),
    ("Create event", "Create event"),
    ("sendMail", "sendMail"),
    ("Send_mail", "Send_mail"),
    ("send-mail", "send-mail"),
    ("send mail", "send mail"),
    ("ändere_datei", "ändere_datei"),
    ("", config.CONFIRM_ACTION_FALLBACK),
    ("___", config.CONFIRM_ACTION_FALLBACK),
])
def test_action_title(name, title):
    assert action_title(name) == title


@pytest.mark.parametrize("markdown, plain", [
    ("**Documents**", "Documents"),
    ("__Two words__ and _one_", "Two words and one"),
    ("*really* ***very*** **bold *and* italic** **a *b***", "really very bold and italic a b"),
    ("**Step 1:** go, (**now**), **a**, **b**.", "Step 1: go, (now), a, b."),
    ("文件**重要**的", "文件重要的"),
    ("# Title\n### Sub title ##\ntext", "Title\nSub title\ntext"),
    ("Use `ls -l` or ``a ` b``", "Use ls -l or a ` b"),
    ("Before\n```python\nx = a**b\n# note\n```\nafter", "Before\nx = a**b\n# note\nafter"),
    ("* **One**: `x`\n* *two*\n  - __Three__ is", "* One: x\n* two\n  - Three is"),
    ("[Files](https://x.org/f)", "Files (https://x.org/f)"),
    ("**[My **file**](/f/1 \"title\")**", "My file (/f/1)"),
    ("[**Bold** `c`](https://x.org/a_(b)_c)!", "Bold c (https://x.org/a_(b)_c)!"),
    ("![Cat](https://x.org/c.png)", "Cat (https://x.org/c.png)"),
    ("[https://x.org](https://x.org) <https://y.org>", "https://x.org https://y.org"),
    ("[a@b.org](mailto:a@b.org)", "a@b.org"),
    (f"**{URL}**: _see {URL}_", f"{URL}: see {URL}"),
    (r"my\_file \*not bold\*", "my_file *not bold*"),
])
def test_markers_are_removed(markdown, plain):
    assert readable(markdown) == plain


@pytest.mark.parametrize("text", [
    "snake_case and _my_private_name_ and __init__",
    "a_b_c, x_1 _ y",
    "2*3*4 = 24, 2 * 3 * 4, x**2 + y**2, 2**3**4",
    "f(x)*g(y)*h, (a)**(b)**(c)",
    "* item\n* 2*3\n- other\n+ more\n1. one",
    f"See {URL} and http://x.org/_a_/*b*/c.",
    "**/*.py and src/**/x/** and *.py,*.js",
    "def f(*args, **kwargs): g(*args, **kwargs)",
    "handlers[i](event), a[0](b.c)",
    "#hashtag, C# and issue #5",
    "5* hotel, 4* hotel",
    "Text:\n\n    if a_b_ and **c**:\n    \tx",
    "<b>Yes</b> & &amp;",
    "[ ] open, [x] done, [1]",
    "**unfinished", "`unfinished", "", "~~old~~ new", "C:\\new\\_x",
])
def test_other_text_is_not_damaged(text):
    assert readable(text) == (text.replace("\\_", "_"))


def test_code_is_not_damaged():
    code = "a_b = _x_ * 2 * **k**  # `no`\n[a](https://x.org)\n    __init__"
    assert readable(f"```\n{code}\n```") == code
    assert readable(f"~~~\n{code}") == code  # never closed
    assert readable("`**a** [b](https://x.org) _c_`") == "**a** [b](https://x.org) _c_"


@pytest.mark.parametrize("text, spoken", [
    ("**Done.** 🎉", "Done."),
    ("Done ✅. Great 👨‍👩‍👧 work ❤️!", "Done. Great work!"),
    ("1️⃣ First 👍🏽 🇩🇪", "1 First"),
    (f"Open {URL}. Bye", "Open link. Bye"),
    (f"[Files]({URL}) or <{URL}> or www.x.org/a", "Files (link) or link or link"),
    (f"[{URL}]({URL})", "link"),
    (f"`curl {URL}`\n```\nget {URL}\n```", "curl link\nget link"),
    ("## Files\n* one\n- [x] two\n> quote\n---\n1. three", "Files\none\ntwo\nquote\n1. three"),
    ("| Name | Size |\n|---|:-:|\n| a_b.txt | 2*3*4 |", "Name, Size\na_b.txt, 2*3*4"),
    ("**unfinished and `open", "unfinished and open"),
    ("Grüße, 你好。 5 € → 6 €", "Grüße, 你好。 5 € → 6 €"),
    ("🎉", ""), ("", ""),
])
def test_speakable(text, spoken):
    assert speakable(text) == spoken


def test_long_speech_ends_with_a_sentence():
    text = "This is version 3.5 of it. " * 400
    spoken = speakable(text)
    assert 3900 < len(spoken) <= 4000 and spoken.endswith("of it.")
    assert speakable("One. Version 3.5 is", 14) == "One."  # not "One. Version 3."
    assert speakable("One. Two.", 8) == "One."
    assert speakable("One. Two. Three", 9) == "One. Two."
    assert speakable("你好。再见。明天", 6) == "你好。再见。"
    assert speakable("no sentence here", 13) == "no sentence"
    assert speakable("x" * 20, 10) == "x" * 10


@pytest.mark.parametrize("piece", ["*", "_", "`", "[", "](", "**a", "_a", "❤️", "👍\u200d", "\ufe0f", " \t", "(", "`a``",
                                   "https://", "[a](b", "> ", "- ", "#", "|-", "[a](x(", "."])
def test_strange_text_is_not_slow(piece):
    started = time.monotonic()
    text = piece * (20_000 // len(piece)) + "x"
    readable(text)
    speakable(text)
    assert time.monotonic() - started < 3
