"""The Matrix-style welcome banner shown when `wednesday` starts an
interactive session. Generated once with pyfiglet's "doom" font and baked
in as a plain string here, rather than depending on pyfiglet at runtime for
one static piece of text. Picked over wider fonts (e.g. "ansi_shadow", over
80 columns) specifically because 54 columns ("wednesday") actually fits an ordinary 80-column
terminal -- a wider banner just silently falls back to plain text on most
people's default terminal size, which defeats the point of having one.
"""

from __future__ import annotations

from rich.console import Console

_LOGO = (
    "                  _                     _             \n"
    "                 | |                   | |            \n"
    "__      _____  __| |_ __   ___  ___  __| | __ _ _   _ \n"
    "\\ \\ /\\ / / _ \\/ _` | '_ \\ / _ \\/ __|/ _` |/ _` | | | |\n"
    " \\ V  V /  __/ (_| | | | |  __/\\__ \\ (_| | (_| | |_| |\n"
    "  \\_/\\_/ \\___|\\__,_|_| |_|\\___||___/\\__,_|\\__,_|\\__, |\n"
    "                                                 __/ |\n"
    "                                                |___/ "
)

_LOGO_WIDTH = max(len(line) for line in _LOGO.splitlines())


def render(console: Console) -> None:
    """Print the banner, in the big block-letter form if the terminal is
    wide enough, otherwise a plain bold fallback that never wraps ugly.
    """
    if console.size.width >= _LOGO_WIDTH:
        # highlight=False: otherwise Rich's automatic highlighter fragments
        # the ASCII art's slashes/parens into extra same-color spans -- same
        # visual result, just bloated ANSI output.
        console.print(f"[success]{_LOGO}[/success]", highlight=False)
    else:
        console.print("[bold success]▓▓▓ WEDNESDAY ▓▓▓[/bold success]", highlight=False)
