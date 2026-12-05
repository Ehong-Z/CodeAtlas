"""Monochrome adaptation of btop's Banner_src and banner_gen; see assets/THIRD_PARTY_NOTICES.txt."""
from importlib.resources import files

WORDMARK = files("app.tui").joinpath("assets/wordmark.txt").read_text(encoding="utf-8").splitlines()


def banner_fragments(text, row):
    shade = max(0, 120 - row * 12)
    outline = f"#{shade:02x}{shade:02x}{shade:02x}"
    fragments: list[tuple[str, str]] = []
    for character in text:
        style = "#e8e8e8" if character == "█" else outline
        if fragments and fragments[-1][0] == style:
            fragments[-1] = style, fragments[-1][1] + character
        else:
            fragments.append((style, character))
    return fragments
