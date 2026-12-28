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


# A board's name on its site, which an agent also passes back as an argument: a welland or ps1 Pi's host name (which
# the Pi registers itself), a Tiny Tapeout board's page (a slug our infra config gives, or "tt-" and the board's USB
# serial). A name of another form is shown wrapped and refused as an argument. None of these can carry words.
NAMES = {
    "welland": re.compile(r"pi-sw\d{1,2}-p\d{1,2}", re.ASCII),
    "ps1": re.compile(r"pi\d{1,3}", re.ASCII),
    "tinytapeout": re.compile(  # tt-ab2a48a7ee008dd9, fpga-1, tt04, tt03p5, ttgf0p2, ttsky25b, kianv-tt05, ttgf
        r"tt-[0-9a-f]{16}|fpga-\d{1,3}|(kianv-)?tt[a-z]{0,4}\d{1,2}(p\d{1,2}|[a-z])?|tt[a-z]{2,4}", re.ASCII
    ),
}


def is_name(site: str, name: str) -> bool:
    """Whether `name` has the form of a board name of `site`."""
    form = NAMES.get(site)
    return form is not None and form.fullmatch(name) is not None


def shown_id(board_id: object) -> str:
    """A board's id ("welland:pi-sw1-p2") for the tools' words: as it is when its name has its site's form, else
    wrapped. Also for an id an agent passed: it may have copied it from a site."""
    text = str(board_id)
    site, colon, name = text.partition(":")
    if colon:
        return text if is_name(site, name) else wrap_untrusted(text)
    return text if any(form.fullmatch(text) for form in NAMES.values()) else wrap_untrusted(text)
