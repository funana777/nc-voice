# SPDX-License-Identifier: AGPL-3.0-or-later
"""Turns text from the Assistant into plain text: to read, to speak, and for action names.

Answers can contain Markdown. This is not a Markdown parser. It removes the common markers,
and when it is not sure, it leaves the text as it is: a visible marker is better than a
damaged file name or formula. The result is plain text, never markup.
"""

from __future__ import annotations

import re

from . import config

_FENCE = re.compile(r"\s*(`{3,}|~{3,})[^`]*$")
_HEADING = re.compile(r" {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_LIST_ITEM = re.compile(r"\s*(?:[-*+]|\d{1,9}[.)])\s")
_INDENTED_CODE = re.compile(r"(?: {4}|\t)\s*\S")

# Parts of a line that the search for bold and italic must not touch.
_PROTECTED = re.compile(
    r"""\\(?P<escaped>[*_`~\[\]\#\\])
      | (?<!`)(?P<ticks>`+)(?!`)(?P<code>.+?)(?<!`)(?P=ticks)(?!`)
      | !?\[(?P<text>(?:[^\[\]]|\[[^\[\]]*\])*)\]
        \(\s*(?P<target><[^<>]*>|(?:[^\s()]|\([^\s()]*\))+)(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)
      | <(?P<auto>(?:https?|ftp|mailto):[^\s<>]+)>
      | (?P<url>\b(?:(?:https?|ftp)://|www\.)[^\s<>"`]+)
    """,
    re.VERBOSE | re.IGNORECASE,
)
_WEB_ADDRESS = re.compile(r"\b(?:(?:https?|ftp)://|www\.)[^\s<>\"'`]+", re.IGNORECASE)
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*:", re.IGNORECASE)

# A letter or digit, but not of a script that is written without spaces between words.
_WORD = r"[^\W\u2e80-\u9fff\uac00-\ud7af]"
# Not in the middle of a word, a calculation (2*3*4, x**2) or a file pattern (**/*.py).
_OPEN = rf"(?<!{_WORD})(?<![*)\]}}/\\])"
_CLOSE = rf"(?<![\s/])%s(?!{_WORD}|\*|\.\w)"
_STARS = (
    re.compile(_OPEN + r"\*\*\*(?![\s*/.])([^*]+)" + _CLOSE % r"\*\*\*"),
    re.compile(_OPEN + r"\*\*(?![\s/.])((?:(?!\*\*).)+?\*?)" + _CLOSE % r"\*\*"),
    re.compile(_OPEN + r"\*(?![\s*/.])([^*]+)" + _CLOSE % r"\*"),
)
_UNDERSCORES = (
    re.compile(r"(?<![\w/\\])__(?![\s_])((?:(?!__).)+?)(?<!\s)__(?![\w/])"),
    re.compile(r"(?<![\w/\\])_(?![\s_])((?:[^_]|(?<=\w)_(?=\w))+?)(?<!\s)_(?![\w/])"),
)

_UNDERSCORE_OPENS = re.compile(r"(?<![^\s(*\"'])_{1,2}(?![\s_])")

# One character (or one with its emoji selector) per match, so that no text can make this slow.
_EMOJI = (
    r"(?:[\u2010-\u22ff\u2400-\u25ff\u2900-\u2aff\u3000-\u3300]\ufe0f"
    r"|[\U0001f000-\U0001faff\U000e0020-\U000e007f\u2300-\u23ff\u2600-\u27bf\u2b00-\u2bff\ufe0f\u20e3]"
    r"|(?<=[\U0001f000-\U0001faff\u2600-\u27bf\ufe0f])\u200d)"
)
_EMOJI_RUN = re.compile(rf"(?<![ \t])[ \t]*(?:{_EMOJI}[ \t]*)+")
_RULE = re.compile(r"\s*([-*_=])(?:\s*\1){2,}\s*$")
_TABLE_LINE = re.compile(r"[\s|:-]*-[\s|:-]*$")
_LINE_START = re.compile(r"\s*(?:>\s?)*\s*(?:[-*+]\s+)?(?:\[[ xX]\]\s+)?")
_STRAY_STARS = re.compile(r"(?<![\w)])\*{2,}|\*{2,}(?![\w(])")
_SENTENCE_END = re.compile(r"""[.!?…]+["'”’»)\]]*(?=\s|$)|[。！？]|(?=\n)""")


def readable(text: str) -> str:
    """Markdown as plain text for the window: ``**Files**`` -> ``Files``,
    ``[Files](https://…)`` -> ``Files (https://…)``."""
    return "\n".join(line for line, _is_code in _lines(text, spoken=False)).strip("\n")


def speakable(text: str, max_chars: int = config.SPEECH_MAX_CHARS) -> str:
    """Text for text to speech: no markers and no emoji, a web address is the word "link",
    and at most ``max_chars`` characters. Can be empty."""
    lines = []
    for line, is_code in _lines(text, spoken=True):
        if not is_code:
            if _RULE.match(line):
                continue
            line = _LINE_START.sub("", line, count=1)
            if line.startswith("|"):
                if _TABLE_LINE.match(line):
                    continue
                line = ", ".join(cell.strip() for cell in line.strip().strip("|").split("|") if cell.strip())
            line = _STRAY_STARS.sub("", line).replace("~~", "").replace("`", "")
        lines.append(line)
    spoken = _EMOJI_RUN.sub(_emoji_gap, "\n".join(lines))
    spoken = "\n".join(" ".join(line.split()) for line in spoken.split("\n"))
    return _cut(re.sub(r"\n{3,}", "\n\n", spoken).strip(), max_chars)


def action_title(name: str) -> str:
    """The name of an action for people: ``create_event`` -> ``Create event``. Only a raw
    tool name is changed; other names are already written for people."""
    title = name.strip()
    if re.fullmatch(r"[a-z0-9_]+", title):
        title = " ".join(title.replace("_", " ").split())
        title = title[:1].upper() + title[1:]
    return title or config.CONFIRM_ACTION_FALLBACK


def _lines(text: str, *, spoken: bool) -> list[tuple[str, bool]]:
    """The lines without their markers, each with "is this code?". Code stays as it is."""
    result: list[tuple[str, bool]] = []
    fence = ""
    in_list = False
    may_be_code = True  # indented code follows an empty line or other indented code
    for line in text.replace("\0", "").replace("\r\n", "\n").split("\n"):
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and line.strip() == marker[1]:
                fence = ""
            else:
                result.append((_speak_addresses(line) if spoken else line, True))
            continue
        if marker:
            fence = marker[1]
            may_be_code = True
            continue
        if not line.strip():
            may_be_code = True
            result.append(("", False))
            continue
        if may_be_code and not in_list and _INDENTED_CODE.match(line):
            result.append((_speak_addresses(line) if spoken else line, True))
            continue
        may_be_code = False
        in_list = bool(_LIST_ITEM.match(line)) or (in_list and line[0] in " \t")
        heading = _HEADING.match(line)
        result.append((_inline(heading[1] if heading else line, spoken), False))
    return result


def _inline(line: str, spoken: bool) -> str:
    """One line without the markers for bold, italic, code and links."""
    kept: list[str] = []

    def keep(value: str) -> str:
        kept.append(value)
        return f"\0{len(kept) - 1}\0"

    def protect(match: re.Match[str]) -> str:
        if match["escaped"]:
            return keep(match["escaped"])
        if match["code"]:
            code = match["code"].strip() or match["code"]
            return keep(_speak_addresses(code) if spoken else code)
        if match["target"]:
            target = match["target"].strip("<>")
            if not _is_link(match, target):
                return match[0]
            label = _inline(match["text"], spoken).strip()
            address = "link" if spoken else target
            if not label or label == address or target in (label, f"mailto:{label}"):
                return keep(label or address)
            return keep(f"{label} ({address})")
        if match["auto"]:
            return keep("link" if spoken and not match["auto"].startswith("mailto:")
                        else match["auto"].removeprefix("mailto:"))
        opened = _UNDERSCORE_OPENS.search(line, 0, match.start())
        url = _without_closing_marks(match["url"], opened[0] if opened else "")
        return keep("link" if spoken else url) + match["url"][len(url):]

    line = _PROTECTED.sub(protect, line)
    for pattern in _STARS:
        line = pattern.sub(r"\1", line)
    for pattern in _UNDERSCORES:
        line = pattern.sub(_without_underscores, line)
    return re.sub("\0([0-9]+)\0", lambda match: kept[int(match[1])], line)


def _is_link(match: re.Match[str], target: str) -> bool:
    """False for code that only looks like a link, such as ``handlers[i](event)``."""
    if _SCHEME.match(target):
        return True
    before = match.string[match.start() - 1] if match.start() else ""
    return not re.match(r"[\w)\]]", before) and (target[0] in "/#" or "/" in target or "." in target)


def _without_closing_marks(url: str, underscores: str = "") -> str:
    """The web address without what follows it in the sentence: ``https://a.b/c).``

    An address may end with ``_``. It is cut off only if it closes ``underscores``."""
    while url:
        if url[-1] in ".,;:!?'*]" or (url[-1] == ")" and url.count(")") > url.count("(")):
            url = url[:-1]
        elif underscores and url.endswith(underscores):
            url, underscores = url[:-len(underscores)], ""
        else:
            break
    return url


def _without_underscores(match: re.Match[str]) -> str:
    """``_really_`` -> ``really``, but ``__init__`` and ``_my_name_`` are names."""
    content, is_double = match[1], match[0].startswith("__")
    is_name = re.fullmatch(r"[a-z0-9_]+" if is_double else r"\w*_\w*", content)
    return match[0] if is_name else content


def _speak_addresses(text: str) -> str:
    """Code for listening: only its web addresses are replaced."""
    return _WEB_ADDRESS.sub(
        lambda match: "link" + match[0][len(_without_closing_marks(match[0])):], text)


def _emoji_gap(match: re.Match[str]) -> str:
    """What stays between the words around removed emoji: no space before a full stop."""
    following = match.string[match.end():match.end() + 1]
    return " " if " " in match[0] and following not in ("", *"\n.,;:!?)") else ""


def _cut(text: str, max_chars: int) -> str:
    """At most ``max_chars`` characters, cut at the end of a sentence if there is one."""
    if len(text) <= max_chars:
        return text
    # One character more, to see whether a full stop at the limit really ends the sentence.
    ends = [m.end() for m in _SENTENCE_END.finditer(text, 0, max_chars + 1) if 0 < m.end() <= max_chars]
    end = ends[-1] if ends else text.rfind(" ", 0, max_chars + 1)
    return text[:end if end > 0 else max_chars].rstrip()
