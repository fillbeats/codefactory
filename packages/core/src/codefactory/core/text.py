"""Making untrusted text safe to print on a terminal."""

import unicodedata


def printable(text: str) -> str:
    """``text`` without control and format characters, except newline and tab.

    Agent output (summaries, diffs, commands, file names) is untrusted: a prompt-injected repository can make it
    contain terminal escape sequences (OSC 52 writes the clipboard, others set titles or links) or bidi overrides
    that disguise text. Apply this to anything the agent produced before it reaches a terminal.
    """
    return "".join(ch for ch in text if ch in "\n\t" or not unicodedata.category(ch).startswith("C"))
