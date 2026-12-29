"""The `guide` tool's text: the skill files shipped in the package, each topic whole.

The wheel carries `skills/fpgas-online/**` as `fpgas_online_mcp/skill/` (pyproject force-include);
a source checkout reads the repo's `skills/fpgas-online/` directly. One source of truth.

The front end answers `guide` itself with `text`, the whole page: nothing is left out. `fitted` is the
broker's `guide` op as it was, cut to LIMIT at a paragraph with a note saying where the rest is, for a
front end older than this one (it asks the broker and shows at most 4 KB).
"""

import re
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

TOPICS = ("boards", "ssh", "power", "in-use", "in-use-script", "tinytapeout")
LIMIT = 4096  # the broker op's answer, for an older front end that shows at most this much
# The most a whole topic may be: a page that grows past it fails the tests and must be split into topics before
# it ships; the tool never cuts one. In-use reached 32,606 bytes (issue 55); its script became the topic in-use-script.
MAX_BYTES = 32768
# Every topic must leave this much of MAX_BYTES free (tests/test_mcp.py): the warning comes while a page can still
# take one more change: the in-use script's largest growth in one commit since it was added was 3,041 bytes
# (a862be1), and this is about twice that. So a split is its own change, not a fix to a red publish.
MIN_ROOM = 6144
SOURCE_URL = "https://github.com/fpgas-online/fpgas.online-mcp/blob/main/skills/fpgas-online"
DOCS_URL = "https://docs.fpgas.online/en/latest/user/index.html"

TOOLS_NOTE = (
    "With the fpgas-online MCP tools: list_boards and board_status to look (fleet_details and switch_ports "
    "for why a welland board is not offered or is down), claim_board before anything "
    "that disturbs a board, then connect / run / power_cycle with that claim, and release_board when done. "
    "The shell commands below are for reference; the tools do the same with shared connections and claims."
)

_DOCS = re.compile(r"https://docs\.fpgas\.online/\S*[\w/]")


def skill_dir() -> Traversable:
    packaged = resources.files("fpgas_online_mcp") / "skill"
    if packaged.is_dir():
        return packaged
    return Path(__file__).resolve().parents[2] / "skills" / "fpgas-online"


def _strip_front_matter(text: str) -> str:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[end + len("\n---\n") :].lstrip("\n")
    return text


def _blocks(text: str) -> list[str]:
    """Paragraphs split on blank lines, keeping each fenced code block whole."""
    blocks, current, fenced = [], [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if not line.strip() and not fenced:
            if current:
                blocks.append("\n".join(current))
                current = []
            continue
        current.append(line)
    if current:
        blocks.append("\n".join(current))
    return blocks


def _size(text: str) -> int:
    return len(text.encode())


def _fit(head: str, body: str, footer: str, trimmed_note: str) -> str:
    """head + as many whole blocks of body as fit + footer, at most LIMIT bytes."""
    parts = [head]
    blocks = _blocks(body)
    for i, block in enumerate(blocks):
        rest = footer if i == len(blocks) - 1 else trimmed_note + footer
        if _size("\n\n".join([*parts, block]) + rest) > LIMIT:
            text = "\n\n".join(parts) + trimmed_note + footer
            return text if _size(text) <= LIMIT else text.encode()[:LIMIT].decode(errors="ignore")
        parts.append(block)
    return "\n\n".join(parts) + footer


def _page(topic: str | None) -> str:
    """The page as it is shipped: SKILL.md without its front matter for no topic, else the topic's reference."""
    root = skill_dir()
    if topic is None:
        return _strip_front_matter((root / "SKILL.md").read_text())
    if topic not in TOPICS:
        raise ValueError(f"unknown topic {topic!r}; topics are {', '.join(TOPICS)}")
    return (root / "references" / f"{topic}.md").read_text()


def text(topic: str | None = None) -> str:
    """The guide for no topic (the skill summary) or one of TOPICS: the tools note, the whole page, its links."""
    page = _page(topic)
    if topic is None:
        footer = f"For one topic call guide(topic) with one of: {', '.join(TOPICS)}. Full skill: {SOURCE_URL}/SKILL.md"
    else:
        docs = _DOCS.search(page)
        footer = f"Full reference: {SOURCE_URL}/references/{topic}.md\nDocs: {docs[0] if docs else DOCS_URL}"
    return f"{TOOLS_NOTE}\n\n{page.rstrip(chr(10))}\n\n{footer}"


def fitted(topic: str | None = None) -> str:
    """The broker op's text for an older front end: as much of the page as fits in LIMIT, cut at a paragraph,
    with a note saying where the rest is."""
    root = skill_dir()
    if topic is None:
        body = _strip_front_matter((root / "SKILL.md").read_text())
        footer = (
            f"\n\nFor one topic call guide(topic) with one of: {', '.join(TOPICS)}. Full skill: {SOURCE_URL}/SKILL.md"
        )
        return _fit(TOOLS_NOTE, body, footer, "\n\n[… trimmed]")
    if topic not in TOPICS:
        raise ValueError(f"unknown topic {topic!r}; topics are {', '.join(TOPICS)}")
    body = (root / "references" / f"{topic}.md").read_text()
    url = f"{SOURCE_URL}/references/{topic}.md"
    docs = _DOCS.search(body)
    footer = f"\n\nFull reference: {url}\nDocs: {docs[0] if docs else DOCS_URL}"
    return _fit(TOOLS_NOTE, body, footer, f"\n\n[… trimmed to fit; read the rest at {url}]")
