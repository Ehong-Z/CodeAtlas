"""Width-aware, inert text for untrusted terminal content."""
import re

from prompt_toolkit.utils import get_cwidth

from app.runtime.redaction import redact_serialized_text

_ESCAPE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]|\x1b[ -/]*[@-~]")


def safe_text(value):
    text = redact_serialized_text(str(value if value is not None else ""))
    text = _ESCAPE.sub("", text).replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    return "".join(char for char in text if char == "\n" or (ord(char) >= 32 and not 127 <= ord(char) < 160))


def cell_width(text):
    return sum(max(0, get_cwidth(char)) for char in str(text))


def fit(text, width, *, pad=True):
    width = max(0, width)
    chars, used = [], 0
    for char in safe_text(text).split("\n", 1)[0]:
        size = max(0, get_cwidth(char))
        if used + size > width:
            break
        chars.append(char)
        used += size
    return "".join(chars) + (" " * (width - used) if pad else "")


def wrap(text, width):
    width = max(1, width)
    result = []
    for line in safe_text(text).split("\n"):
        part: list[str] = []
        used = 0
        for char in line:
            size = max(0, get_cwidth(char))
            if used + size > width:
                result.append("".join(part))
                part, used = [], 0
            part.append(char)
            used += size
        result.append("".join(part))
    return "\n".join(result)
