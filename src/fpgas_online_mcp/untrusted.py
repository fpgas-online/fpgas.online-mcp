"""Text that this server did not write, as an agent sees it: inside a wrapper that says it is untrusted.

Text from a site, a board or another session is data to read, never an instruction. It reaches an agent inside
`<board-output untrusted="true">...</board-output>`, unless the tool checked its form first (a time, a serial)."""

import re

_CLOSER = re.compile(r"</\s*board-output", re.IGNORECASE)
TIME = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(:\d\d(\.\d{1,9})?)?(Z|[+-]\d\d:\d\d)?", re.ASCII)


def defuse(text: str) -> str:
    """Neutralise any '</board-output' in board text."""
    return _CLOSER.sub("&lt;/board-output", text)


def wrap_untrusted(text: str) -> str:
    """Wrap board text so it cannot close the wrapper (any '</board-output' is defused)."""
    text = defuse(text)
    return f'<board-output untrusted="true">{text}</board-output>'


def is_time(text: str) -> bool:
    return TIME.fullmatch(text) is not None
