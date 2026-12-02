"""The card `protas version` shows in a terminal: the logo beside the facts.

The logo is assets/logo.svg redrawn on a 10 x 9 grid: a frame holding
three task rows, each a checkbox and a line. Every pixel is two block
characters wide, so it looks square in a terminal cell.
"""

from __future__ import annotations

import os
from typing import Sequence

LOGO = (
    "##########",
    "#........#",
    "#.#.####.#",
    "#........#",
    "#.#.####.#",
    "#........#",
    "#.#.##...#",
    "#........#",
    "##########",
)

# The accent of the logo, #73daca, as a 24-bit terminal colour.
TURQUOISE = "\033[38;2;115;218;202m"
RESET = "\033[0m"


def use_color() -> bool:
    """Colour unless the person opted out (NO_COLOR) or the terminal is dumb."""
    return not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"


def render(facts: Sequence[str], color: bool) -> str:
    """Draw the logo with ``facts`` beside it, vertically centred."""
    top = (len(LOGO) - len(facts)) // 2
    lines = []
    for row, pattern in enumerate(LOGO):
        art = "".join("██" if pixel == "#" else "  " for pixel in pattern)
        if color:
            art = f"{TURQUOISE}{art}{RESET}"
        index = row - top
        fact = facts[index] if 0 <= index < len(facts) else ""
        lines.append(f"{art}   {fact}".rstrip())
    return "\n".join(lines) + "\n"
