from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import subprocess
from collections import Counter
from functools import cache
from html.parser import HTMLParser
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal, NamedTuple
from urllib.parse import unquote, urlsplit

import pytest


# The shared validate-rulespec workflow sets RULESPEC_VALIDATION_MODE and doesn't
# install this repository's dev dependencies. It gets markdown-it-py only because
# another package there needs it, so the module runs there while that holds and
# skips if it stops. Everywhere else, including the pixi quality job, a missing
# markdown-it-py fails the import, so the guard can't go quiet.
if os.environ.get("RULESPEC_VALIDATION_MODE"):
    pytest.importorskip(
        "markdown_it",
        reason="the shared validate workflow didn't install markdown-it-py",
    )

from markdown_it import MarkdownIt
from markdown_it.parser_inline import ParserInline
from markdown_it.rules_inline import StateInline


if TYPE_CHECKING:
    from markdown_it.token import Token
    from markdown_it.utils import EnvType


ROOT = Path(__file__).resolve().parents[1]
TRACKS_PATH = ROOT / "conductor" / "tracks.md"
# GitHub resolves relative Markdown links against the file that holds them, so
# every link in tracks.md must resolve from conductor/, not the repository root.
TRACKS_LINK_BASE = TRACKS_PATH.parent
TRACKS_LINK_BASE_NAME = TRACKS_LINK_BASE.relative_to(ROOT).as_posix()
TRACKS_DIR = ROOT / "conductor" / "tracks"
ARCHIVE_DIR = TRACKS_DIR / "archive"

# A heading may close with #s, which GitHub doesn't show. Nothing may follow the link.
TRACK_ENTRY_RE = re.compile(
    r"^## (?P<title>Track .+?|Legacy Track:.+?)(?:[ \t]+#+)?[ \t]*\n"
    r"\*Status: (?P<status>.+?)\*\n"
    r"\*Link: \[(?P<label>.+?)\]\((?P<href>.+?)\)\*[ \t]*$",
    re.MULTILINE,
)
# Any heading whose rendered text starts like a track heading, at any level.
TRACK_HEADING_RE = re.compile(r"(?:legacy\s+)?track\b", re.IGNORECASE)
TRACK_ENTRY_FORM = (
    "## Track <n>: <title> or ## Legacy Track: <id>, then *Status: <status>*, then "
    "*Link: [./tracks/archive/<id>/](./tracks/archive/<id>/)*, with no <...>, "
    "no title, no other link and nothing further in the entry's paragraph"
)
# The number that starts a heading's source text and the one that starts a folder
# name. Each takes one to four ASCII digits, so no huge or non-ASCII number reaches
# int(). Nothing in the heading up to the colon can be markup, so the number GitHub
# shows is the number this pattern reads.
HEADING_NUMBER_RE = re.compile(r"Track (?P<number>[0-9]{1,4}): ")
FOLDER_NUMBER_RE = re.compile(r"(?P<number>[0-9]{1,4})_")
LEGACY_TITLE_PREFIX = "Legacy Track:"
# A registry entry links one track directory directly inside the archive.
REGISTRY_HREF_RE = re.compile(r"\./tracks/archive/(?P<track_id>[^/?#\\]+)/")
REGISTRY_HREF_FORM = "./tracks/archive/<id>/, relative to conductor/"
# The form a registry status line must match in full, ignoring case, for each
# status an archived track's metadata.json can hold. Each form is a fixed phrase,
# so no added word can deny or clear what the record says. A bare "archived" has no
# form, because it doesn't say how review ended.
REGISTRY_STATUS_FORMS = {
    "archived_after_clean_review": "archived after clean review",
    "archived_after_review_remediation": "archived after review remediation",
    "archived_blocked": "archived with (?:open )?blockers?",
    "archived_superseded": "archived superseded by Track (?P<track>[0-9]{1,4})",
    "archived_with_follow_on_blockers": "archived with follow-on blockers",
}
# The statuses whose metadata.json must list a blocker. Every other status lists none.
BLOCKER_STATUSES = frozenset({"archived_blocked", "archived_with_follow_on_blockers"})
# A superseded track's metadata.json names the archive folder of the track that
# replaced it, and the status line must give that folder's number. Both numbers
# take one to four ASCII digits, so no huge or non-ASCII number reaches int().
SUPERSEDED_BY_RE = re.compile(r"(?P<number>[0-9]{1,4})_[a-z0-9_]+")

EXTERNAL_SCHEMES = frozenset({"http", "https"})
HTML_LINK_ATTRIBUTES = frozenset({"href", "src"})
# URL-bearing HTML attributes that the link test cannot resolve.
HTML_UNCHECKED_URL_ATTRIBUTES = frozenset(
    {
        "action",
        "background",
        "cite",
        "data",
        "formaction",
        "longdesc",
        "poster",
        "srcset",
        "xlink:href",
    },
)
# Browsers trim C0 controls and spaces from both ends of an attribute URL.
URL_TRIM = "".join(map(chr, range(0x21)))
# Once the parser has consumed every link it can read, a square bracket or a
# tag-like "<" left in Markdown text marks link syntax that it could not read.
UNPARSED_LINK_RE = re.compile(r"[\[\]]|<[^\s>]*>|<[A-Za-z/!?]")
# GitHub shows Markdown inside raw HTML as text, so only link shapes count there.
HTML_TEXT_LINK_RE = re.compile(r"\]\(|\]\[|^\s*\[[^\]]+\]:", re.MULTILINE)
# GitHub's GFM 0.29, markdown-it-py's CommonMark 0.31 and browsers disagree on
# declarations, CDATA and processing instructions, so the test refuses them.
HTML_UNPARSABLE_RE = re.compile(r"<!(?!--)|<\?")
# GFM 0.29 opens a raw HTML block at <source>; CommonMark 0.31 does not.
GFM_ONLY_HTML_BLOCK_RE = re.compile(
    r"^ {0,3}</?source(?:[\s/>]|$)",
    re.IGNORECASE | re.MULTILINE,
)
# GitHub turns a bare email address into a mailto: link.
BARE_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# GitHub links a bare web address that starts like this, and even "www." alone.
# Checked on 1 January 2027 against the "markdown" mode of its API, which renders
# files. GitHub skips some hosts that hold an underscore; this doesn't.
BARE_URL_RE = re.compile(
    r"(?<![a-z])https?://(?=[^\W_])|(?<![^\W_])www\.",
    re.IGNORECASE,
)
# A browser keeps an encoded / or \ inside one path segment.
ENCODED_SEPARATOR_RE = re.compile(r"%(?:2f|5c)", re.IGNORECASE)
CONTROL_CHARACTER_RE = re.compile(r"[\x00-\x1f\x7f]")
# Paths that exist in a checkout but never in the Git tree GitHub serves.
UNTRACKED_PATH_PARTS = frozenset({".git", "__pycache__"})
# The ID that Git gives a tree with no files, in every SHA-1 repository.
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
# A Git hook sets these, and they would point git at another repository or index.
GIT_LOCATION_VARIABLES = frozenset(
    {"GIT_COMMON_DIR", "GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"},
)


class Link(NamedTuple):
    """A link target in tracks.md and the 1-based line that holds it."""

    line: int
    form: str
    target: str


class Unparsed(NamedTuple):
    """A line in tracks.md that holds link syntax the parser could not read."""

    line: int
    reason: str


class Registry(NamedTuple):
    """The registry entries GitHub renders, and track headings outside one."""

    entries: list[re.Match[str]]
    stray_headings: list[str]


class _OffsetInlineState(StateInline):
    """Record where each inline token starts in its block's source text."""

    def pushPending(self) -> Token:  # noqa: N802 - markdown-it's method name
        token = super().pushPending()
        token.meta["offset"] = self.pos
        return token

    def push(self, ttype: str, tag: str, nesting: Literal[-1, 0, 1]) -> Token:
        token = super().push(ttype, tag, nesting)
        token.meta["offset"] = self.pos
        return token


class _OffsetParserInline(ParserInline):
    """Parse inline content with _OffsetInlineState."""

    def parse(
        self,
        src: str,
        md: MarkdownIt,
        env: EnvType,
        tokens: list[Token],
    ) -> list[Token]:
        state = _OffsetInlineState(src, md, env, tokens)
        self.tokenize(state)
        for rule in self.ruler2.getRules(""):
            rule(state)
        return state.tokens


class _HtmlLinkCollector(HTMLParser):
    """Collect href and src values, and leftover link syntax, from raw HTML."""

    def __init__(self, first_line: int) -> None:
        super().__init__(convert_charrefs=True)
        self.first_line = first_line
        self.links: list[Link] = []
        self.unparsed: list[Unparsed] = []

    def _line(self) -> int:
        return self.first_line + self.getpos()[0] - 1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # html.unescape silently drops references to control characters, which a
        # browser keeps, so the test refuses numeric references in a URL tag.
        raw_tag = self.get_starttag_text() or ""
        for name, value in attrs:
            if name in HTML_LINK_ATTRIBUTES and "&#" in raw_tag:
                self.unparsed.append(
                    Unparsed(
                        self._line(),
                        "a numeric character reference in a URL tag",
                    ),
                )
            elif name in HTML_LINK_ATTRIBUTES and value is not None:
                form = f"HTML <{tag} {name}>"
                self.links.append(Link(self._line(), form, value.strip(URL_TRIM)))
            elif name in HTML_LINK_ATTRIBUTES | HTML_UNCHECKED_URL_ATTRIBUTES:
                self.unparsed.append(
                    Unparsed(
                        self._line(),
                        f"HTML <{tag} {name}> the test cannot resolve",
                    ),
                )

    def handle_data(self, data: str) -> None:
        match = HTML_TEXT_LINK_RE.search(data)
        if match is not None:
            line = self._line() + data.count("\n", 0, match.start())
            self.unparsed.append(
                Unparsed(
                    line,
                    "Markdown link syntax inside raw HTML, which GitHub shows as text",
                ),
            )


def _markdown_parser() -> MarkdownIt:
    # The commonmark preset's maxNesting of 20 silently drops deeper content.
    parser = MarkdownIt(
        "commonmark",
        {"inline_definitions": True, "maxNesting": 10_000},
    ).enable("table")
    # Keep escapes and entities as text_special tokens, which are literal text.
    parser.disable("text_join")
    offset_inline = _OffsetParserInline()
    offset_inline.ruler = parser.inline.ruler
    offset_inline.ruler2 = parser.inline.ruler2
    parser.inline = offset_inline
    return parser


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _first_line(token: Token) -> int:
    assert token.map is not None, f"markdown-it gave no line map for {token.type}"
    return token.map[0] + 1


def _html_links(html: str, first_line: int) -> tuple[list[Link], list[Unparsed]]:
    collector = _HtmlLinkCollector(first_line)
    unparsable = HTML_UNPARSABLE_RE.search(html)
    if unparsable is not None:
        collector.unparsed.append(
            Unparsed(
                first_line + html.count("\n", 0, unparsable.start()),
                "an HTML declaration, CDATA section or processing instruction",
            ),
        )
    collector.feed(html)
    leftover = collector.rawdata.lstrip()
    if leftover.startswith("<"):
        collector.unparsed.append(
            Unparsed(
                first_line + html.count("\n", 0, len(html) - len(leftover)),
                "an HTML tag or comment left open at the end of the block",
            ),
        )
    collector.close()
    return collector.links, collector.unparsed


def _text_problems(text: str, line: int) -> list[Unparsed]:
    problems: list[Unparsed] = []
    if UNPARSED_LINK_RE.search(text):
        problems.append(Unparsed(line, "link syntax the parser could not read"))
    if BARE_EMAIL_RE.search(text):
        problems.append(Unparsed(line, "a bare email address, which GitHub links"))
    return problems


def _inline_links(token: Token) -> tuple[list[Link], list[Unparsed]]:
    links: list[Link] = []
    unparsed: list[Unparsed] = []
    # Link text can't hold another link, so brackets inside it are only text.
    link_depth = 0
    for child in token.children or []:
        offset = child.meta.get("offset", 0)
        line = _first_line(token) + token.content.count("\n", 0, offset)
        if child.type == "link_open":
            link_depth += 1
            form = "autolink" if child.markup == "autolink" else "Markdown link"
            links.append(Link(line, form, str(child.attrs["href"])))
        elif child.type == "link_close":
            link_depth -= 1
        elif child.type == "image":
            links.append(Link(line, "image", str(child.attrs["src"])))
        elif child.type == "html_inline":
            html_links, html_unparsed = _html_links(child.content, line)
            links += html_links
            unparsed += html_unparsed
        elif child.type == "text" and link_depth == 0:
            unparsed += _text_problems(child.content, line)
    return links, unparsed


def _definition_links(token: Token) -> tuple[list[Link], list[Unparsed]]:
    line = _first_line(token)
    if str(token.meta["label"]).startswith("^"):
        return [], [Unparsed(line, "a GFM footnote, which the test cannot parse")]
    return [Link(line, "link reference definition", str(token.meta["url"]))], []


def extract_links(markdown: str) -> tuple[list[Link], list[Unparsed]]:
    """Return every link in ``markdown`` and each line with syntax it can't read.

    markdown-it-py reads every CommonMark link form: inline links with or
    without a title or ``<...>`` destination, reference-style links and their
    definitions, autolinks, images, and the href or src of raw HTML. The result
    leaves out a bare web address: GitHub links it, but it never names a path.
    """
    links: list[Link] = []
    unparsed = [
        Unparsed(_line_of(markdown, match.start()), "a <source> line")
        for match in GFM_ONLY_HTML_BLOCK_RE.finditer(markdown)
    ]
    for token in _markdown_parser().parse(markdown):
        if token.type == "inline":
            found, unreadable = _inline_links(token)
        elif token.type == "html_block":
            found, unreadable = _html_links(token.content, _first_line(token))
        elif token.type == "definition":
            found, unreadable = _definition_links(token)
        else:
            continue
        links += found
        unparsed += unreadable
    return links, unparsed


def git_output(*args: str, repo: Path = ROOT) -> bytes:
    """Return what a git command prints in ``repo``, or raise if it fails."""
    git = shutil.which("git")
    assert git is not None, "git is required to check links against the Git index"
    return subprocess.run(  # noqa: S603 - fixed git argv over a local checkout
        [git, "-C", str(repo), *args],
        env={k: v for k, v in os.environ.items() if k not in GIT_LOCATION_VARIABLES},
        check=True,
        capture_output=True,
    ).stdout


@cache
def tracked_paths(repo: Path = ROOT) -> frozenset[str]:
    """Return each tracked file in this checkout and each folder that holds one.

    A file counts if the index holds it, in its exact case, and it is a regular file
    on disk that no symlink leads to. So a symlink never counts, nor does a file that
    is gone from disk or only marked with "git add --intent-to-add".

    That is all this promises. It reads the repository's own index and the files on
    disk, tracks.md included. In CI those match the commit. Locally they can differ
    from what a commit will hold: a version can be staged apart from the file on
    disk, and "git commit -a" or "git commit <path>" gives a hook another index.

    Paths are relative to ``repo``, which is itself ".".
    """
    # Against the empty tree, this lists every file that a commit would hold.
    listed = git_output(
        "diff-index",
        "--cached",
        "--ita-invisible-in-index",
        "--name-only",
        "-z",
        EMPTY_TREE,
        repo=repo,
    )
    root = repo.resolve()
    files = [
        PurePosixPath(name)
        for name in listed.decode("utf-8").split("\0")
        if name and (root / name).is_file() and (root / name).resolve() == root / name
    ]
    return frozenset(str(path) for file in files for path in (file, *file.parents))


def link_report(text: str, repo: Path = ROOT) -> list[str]:
    """Return a line for each link in ``text`` that link_problem refuses."""
    return [
        f"  line {link.line}: {link.form} {link.target!r} {problem}"
        for link in extract_links(text)[0]
        if (problem := link_problem(link.target, repo)) is not None
    ]


def link_problem(target: str, repo: Path = ROOT) -> str | None:
    """Say why ``target``, read from conductor/, names nothing tracked in ``repo``."""
    try:
        parts = urlsplit(target)
    except ValueError as error:
        return f"is not a URL the test can parse ({error})"
    if parts.scheme or parts.netloc:
        if parts.scheme in EXTERNAL_SCHEMES and parts.netloc:
            return None
        return "has a scheme or host the test cannot check; use http(s) or a path"
    if not parts.path:
        # A bare #fragment or ?query points back at tracks.md itself.
        return None
    return _path_problem(parts.path, repo)


def _path_syntax_problem(raw_path: str, path: str) -> str | None:
    if ENCODED_SEPARATOR_RE.search(raw_path):
        return "encodes / or \\ as %2F or %5C, which a browser keeps in one segment"
    if CONTROL_CHARACTER_RE.search(path):
        return "holds a control character"
    if path.startswith("/") or "\\" in path:
        return "must be a /-separated path relative to conductor/, with no leading /"
    return None


def _path_problem(raw_path: str, repo: Path) -> str | None:
    path = unquote(raw_path)
    syntax_problem = _path_syntax_problem(raw_path, path)
    if syntax_problem is not None:
        return syntax_problem
    # GitHub turns a path that climbs above the repository root into a broken
    # URL, even if it climbs back in.
    lexical = posixpath.normpath(posixpath.join(TRACKS_LINK_BASE_NAME, path))
    if lexical.split("/", 1)[0] == "..":
        return "leaves the repository"
    if UNTRACKED_PATH_PARTS.intersection(lexical.split("/")):
        return "names a path that Git never tracks"
    if lexical == ARCHIVE_DIR.relative_to(ROOT).as_posix():
        return "names the archive root; link one track directory inside it"
    if lexical not in tracked_paths(repo):
        return (
            f"names {lexical!r}, which isn't a tracked file or folder in this checkout "
            "(the case must match, and a symlink doesn't count)"
        )
    return None


def tracks_sections() -> tuple[str, str]:
    text = TRACKS_PATH.read_text(encoding="utf-8")
    _, after_active = text.split("## Active Tracks", 1)
    active, archived = after_active.split("## Archived Tracks", 1)
    return active, archived


def track_registry(text: str | None = None) -> Registry:
    """Return the entries GitHub renders, skipping copies in raw HTML or code.

    An entry counts only if GitHub renders its heading as a heading and its
    link as a link, and its three lines hold no other link. A bare web address in
    the heading is one. Any rendered track heading outside an entry is stray.
    `text` defaults to conductor/tracks.md.
    """
    if text is None:
        text = TRACKS_PATH.read_text(encoding="utf-8")
    links = extract_links(text)[0]
    rendered_links = {
        (link.line, link.target) for link in links if link.form == "Markdown link"
    }
    links_on_line = Counter(link.line for link in links)
    tokens = _markdown_parser().parse(text)
    # Map each track heading's line to its rendered text, at any heading level.
    headings: dict[int, str] = {}
    # The lines of the track headings that hold a bare web address.
    headings_with_url: set[int] = set()
    # Lines in the paragraph that follows each track heading.
    paragraph_lines: dict[int, int] = {}
    for index, (opening, inline) in enumerate(pairwise(tokens)):
        title = _rendered_text(inline)
        if opening.type != "heading_open" or not TRACK_HEADING_RE.match(title):
            continue
        line = _first_line(opening)
        headings[line] = title
        if BARE_URL_RE.search(_text_outside_code(inline)):
            headings_with_url.add(line)
        following = tokens[index + 3] if index + 3 < len(tokens) else None
        if following is not None and following.type == "paragraph_open":
            assert following.map is not None
            paragraph_lines[line] = following.map[1] - following.map[0]
    entries = [
        entry
        for entry in TRACK_ENTRY_RE.finditer(text)
        if (heading_line := _line_of(text, entry.start())) in headings
        and heading_line not in headings_with_url
        and paragraph_lines.get(heading_line) == 2
        and (_line_of(text, entry.start("href")), entry.group("href")) in rendered_links
        and sum(links_on_line[heading_line + offset] for offset in range(3)) == 1
    ]
    counted = {_line_of(text, entry.start()) for entry in entries}
    stray = [
        f"line {line} ({title})"
        for line, title in sorted(headings.items())
        if line not in counted
    ]
    return Registry(entries, stray)


def _rendered_text(inline: Token) -> str:
    return "".join(
        child.content
        for child in inline.children or []
        if child.type in {"text", "text_special", "code_inline"}
    )


def _text_outside_code(inline: Token) -> str:
    """Return an inline token's text, with a space for anything else in it."""
    return "".join(
        child.content if child.type in {"text", "text_special"} else " "
        for child in inline.children or []
    )


def entry_name(entry: re.Match[str]) -> str:
    line = _line_of(entry.string, entry.start("href"))
    return f"conductor/tracks.md:{line} ({entry.group('title')})"


def registry_track_id(href: str) -> str | None:
    """Return the archive directory a registry link names, or None if malformed."""
    match = REGISTRY_HREF_RE.fullmatch(href)
    if match is None or match.group("track_id") in {".", ".."}:
        return None
    return match.group("track_id")


def heading_folder_problem(title: str, track_id: str) -> str | None:
    """Say why a registry heading doesn't name the archive folder it links.

    "Track <n>: <title>" must link the folder numbered <n>; the folder may pad the
    number with zeros. "Legacy Track: <id>" must repeat the name of the folder it
    links, and that folder must have no number, so a numbered track can't pass as
    a legacy one.
    """
    folder = FOLDER_NUMBER_RE.match(track_id)
    if title.startswith(LEGACY_TITLE_PREFIX):
        if folder is not None:
            return f"links the numbered folder {track_id!r}, so it isn't a legacy track"
        if title != f"{LEGACY_TITLE_PREFIX} {track_id}":
            return f"links {track_id!r}, so it must read 'Legacy Track: {track_id}'"
        return None
    heading = HEADING_NUMBER_RE.match(title)
    if heading is None:
        return "must read 'Track <n>: <title>', with <n> in one to four digits"
    if folder is None or int(folder["number"]) != int(heading["number"]):
        return f"links {track_id!r}, which isn't numbered {heading['number']}"
    return None


def heading_folder_report(registry: Registry) -> list[str]:
    """Return a line for each entry whose heading doesn't name its linked folder."""
    return [
        f"  conductor/tracks.md:{_line_of(entry.string, entry.start('title'))} "
        f"({entry.group('title')}): {problem}"
        for entry in registry.entries
        # test_track_registry_links_resolve_to_existing_directories names a bad link
        if (track_id := registry_track_id(entry.group("href"))) is not None
        and (problem := heading_folder_problem(entry.group("title"), track_id))
        is not None
    ]


def registry_status_problems(status_line: str, metadata: object) -> list[str]:
    """Return the way a registry status line misstates its track's metadata.json.

    The list holds one problem at most. A metadata.json that contradicts itself
    comes back alone, because no status line can agree with it.
    """
    problem = metadata_problem(metadata)
    if problem is None and isinstance(metadata, dict):
        status = metadata["status"]
        form = REGISTRY_STATUS_FORMS[status]
        match = re.fullmatch(form, status_line, re.IGNORECASE)
        if match is None:
            problem = (
                f"metadata.json says {status!r}, so the status must match {form!r}"
            )
        elif status == "archived_superseded":
            successor = metadata["superseded_by_track_id"]
            number = int(successor.split("_", 1)[0])
            if int(match["track"]) != number:
                problem = (
                    f"metadata.json says superseded by {successor!r}, so the "
                    f"status must name Track {number}"
                )
    return [] if problem is None else [problem]


def metadata_problem(metadata: object) -> str | None:
    """Return the way a track's metadata.json contradicts itself or falls short."""
    if not isinstance(metadata, dict):
        return f"metadata.json holds a {type(metadata).__name__}, not an object"
    status, blockers = metadata.get("status"), metadata.get("blockers")
    successor = metadata.get("superseded_by_track_id")
    problem = None
    if "status" not in metadata:
        problem = "metadata.json has no status"
    elif not isinstance(status, str) or status not in REGISTRY_STATUS_FORMS:
        problem = (
            f"metadata.json status {status!r} has no form in REGISTRY_STATUS_FORMS; "
            f"use one of {', '.join(REGISTRY_STATUS_FORMS)}"
        )
    elif blockers is not None and not isinstance(blockers, list):
        problem = f"metadata.json blockers must be a list, not {blockers!r}"
    elif status in BLOCKER_STATUSES and not blockers:
        problem = f"metadata.json says {status!r} but lists no blockers"
    elif blockers and status not in BLOCKER_STATUSES:
        problem = f"metadata.json lists blockers but says {status!r}, which has none"
    elif status == "archived_superseded" and not (
        isinstance(successor, str) and SUPERSEDED_BY_RE.fullmatch(successor)
    ):
        problem = (
            f"metadata.json says {status!r}, but its superseded_by_track_id "
            f"{successor!r} names no archive folder of the form <n>_<name>"
        )
    return problem


def track_metadata(
    track_id: str,
    archive: Path = ARCHIVE_DIR,
) -> tuple[object, str | None]:
    """Return a track's parsed metadata.json, or None and why it can't be read."""
    path = archive / track_id / "metadata.json"
    if not path.is_file():
        return None, f"{track_id} has no metadata.json"
    # Four archived metadata.json files start with a byte-order mark. ValueError
    # covers both invalid JSON and bytes that aren't UTF-8.
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")), None
    except ValueError as error:
        return None, f"{track_id}/metadata.json: {error}"


@pytest.mark.unit
def test_archived_tracks_are_not_listed_as_active() -> None:
    active, _ = tracks_sections()

    assert "archived" not in active.lower()
    assert "No active tracks." in active


@pytest.mark.unit
def test_track_registry_links_resolve_to_existing_directories() -> None:
    registry = track_registry()
    assert registry.entries, "No track registry entries parsed from conductor/tracks.md"
    assert not registry.stray_headings, (
        "Each track heading in conductor/tracks.md must start a registry entry of "
        f"the form {TRACK_ENTRY_FORM}. These headings don't: "
        f"{'; '.join(registry.stray_headings)}"
    )
    archive = ARCHIVE_DIR.resolve()
    for entry in registry.entries:
        name, href = entry_name(entry), entry.group("href")
        assert href == entry.group("label"), (
            f"{name}: the link text must repeat the link target {href!r}"
        )
        assert registry_track_id(href) is not None, (
            f"{name}: link {href!r} must have the form {REGISTRY_HREF_FORM}, "
            "where <id> names one track directory, never the archive root"
        )
        target = (TRACKS_LINK_BASE / href).resolve()
        assert target.is_dir(), (
            f"{name}: link {href!r} names no directory in conductor/tracks/archive/"
        )
        assert target.parent == archive, (
            f"{name}: link {href!r} resolves to {target}, but a registry entry "
            "must name a directory directly inside conductor/tracks/archive/, "
            "never the archive root"
        )


@pytest.mark.unit
def test_registry_headings_name_the_folder_they_link() -> None:
    problems = heading_folder_report(track_registry())
    assert not problems, "\n".join(
        [
            "Each heading in conductor/tracks.md must give the number of the folder "
            "it links, or a legacy folder's whole name:",
            *problems,
        ],
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("title", "track_id", "expected"),
    [
        ("Track 24: ACC levies", "24_acc_levies", None),
        ("Track 1: Rust Core (`rulespec-nz`)", "01_rust_core_arrow", None),
        ("Legacy Track: nz_ingest_20260619", "nz_ingest_20260619", None),
        ("Track 24: ACC levies", "23_income_interfaces", "isn't numbered 24"),
        ("Track 1: Rust Core", "10_state_ledger_temporal", "isn't numbered 1"),
        ("Track 10: State Ledger", "01_rust_core_arrow", "isn't numbered 10"),
        ("Track 3: Income tax", "nz_ingest_20260619", "isn't numbered 3"),
        ("Track 20: Ingest", "20260619_ingest", "isn't numbered 20"),
        ("Track 619: Ingest", "20260619_ingest", "isn't numbered 619"),
        ("Track 41: New", "41_New-Track", None),
        ("Legacy Track: 41_New-Track", "41_New-Track", "links the numbered folder"),
        ("Track 2&#51;: Income", "23_income_interfaces", "must read 'Track <n>"),
        ("Track \uff12\uff13: Income", "23_income_interfaces", "must read 'Track <n>"),
        ("Track 23 Income", "23_income_interfaces", "must read 'Track <n>"),
        ("Track " + "0" * 4300 + "23: Income", "23_income", "must read 'Track <n>"),
        (
            "Legacy Track: 23_income_interfaces",
            "23_income_interfaces",
            "links the numbered",
        ),
        ("Legacy Track: nz_ingest", "nz_ingest_20260619", "it must read 'Legacy"),
        ("Legacy Track: Track 3", "nz_ingest_20260619", "it must read 'Legacy"),
    ],
)
def test_heading_folder_problem_names_each_mismatch(
    title: str,
    track_id: str,
    expected: str | None,
) -> None:
    problem = heading_folder_problem(title, track_id)
    if expected is None:
        assert problem is None, problem
    else:
        assert problem is not None, (title, track_id)
        assert expected in problem, (expected, problem)


@pytest.mark.unit
def test_heading_folder_report_catches_two_swapped_links() -> None:
    def entry(title: str, track_id: str) -> str:
        link = f"./tracks/archive/{track_id}/"
        return (
            f"## {title}\n"
            "*Status: archived after clean review*\n"
            f"*Link: [{link}]({link})*\n\n"
        )

    income, acc = "23_income_interfaces", "24_acc_levies_income_supports"
    honest = entry("Track 24: ACC", acc) + entry("Track 23: Income", income)
    swapped = entry("Track 24: ACC", income) + entry("Track 23: Income", acc)
    assert heading_folder_report(track_registry(honest)) == []
    assert heading_folder_report(track_registry(swapped)) == [
        f"  conductor/tracks.md:1 (Track 24: ACC): links {income!r}, which isn't "
        "numbered 24",
        f"  conductor/tracks.md:5 (Track 23: Income): links {acc!r}, which isn't "
        "numbered 23",
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("heading", "link_suffix", "title"),
    [
        ("Legacy Track: nz_ingest", "", "Legacy Track: nz_ingest"),
        ("Legacy Track: nz_ingest ##", " \t", "Legacy Track: nz_ingest"),
        ("Track 5: C# \t####  ", "", "Track 5: C#"),
        ("Track 5: C#", "", "Track 5: C#"),
        ("Track 5: C ## ##", "", "Track 5: C ##"),
        ("Track 5: C", " *[./b/](./b/)*", None),
        ("Track 5: C", " ![b](./b.png)", None),
        ("Track 5: C", ' <a href="./b/">b</a>', None),
        ("Track 5: C", " and more", None),
        ("Track 5: [C](./b/)", "", None),
        ("Track 5: <https://example.com>", "", None),
        ("Track 5: C https://example.com/c", "", None),
        ("Track 5: C (www.example.com)", "", None),
        ("Track 5: C", " https://example.com", None),
        (r"Track 5: C https\://example.com", "", None),
        ("Track 5: C www&#46;example.com", "", None),
        ('Track 5: C "www."', "", None),
        ('Track 5: C "https://"', "", 'Track 5: C "https://"'),
        ("Track 5: C https://\u2026", "", "Track 5: C https://\u2026"),
        ("Track 5: C ftp://example.com", "", "Track 5: C ftp://example.com"),
        ("Track 5: `https://example.com`", "", "Track 5: `https://example.com`"),
    ],
)
def test_registry_entry_holds_one_link_and_its_heading_text(
    heading: str,
    link_suffix: str,
    title: str | None,
) -> None:
    link = "*Link: [./tracks/archive/05_a/](./tracks/archive/05_a/)*"
    text = f"## {heading}\n*Status: archived*\n{link}{link_suffix}\n"
    registry = track_registry(text)
    assert [entry.group("title") for entry in registry.entries] == (
        [] if title is None else [title]
    )
    assert len(registry.stray_headings) == (title is None)


@pytest.mark.unit
def test_every_archived_track_has_exactly_one_registry_entry() -> None:
    archived = sorted(child.name for child in ARCHIVE_DIR.iterdir() if child.is_dir())
    assert archived, "No track directories found in conductor/tracks/archive/"
    entry_counts = Counter(
        registry_track_id(entry.group("href")) for entry in track_registry().entries
    )
    missing = [track_id for track_id in archived if entry_counts[track_id] == 0]
    repeated = [track_id for track_id in archived if entry_counts[track_id] > 1]
    assert not missing, (
        "conductor/tracks.md needs one registry entry for each directory in "
        f"conductor/tracks/archive/; these have none: {', '.join(missing)}"
    )
    assert not repeated, (
        "conductor/tracks.md needs exactly one registry entry for each archived "
        f"track; these have more than one: {', '.join(repeated)}"
    )


@pytest.mark.unit
def test_every_link_in_tracks_resolves_inside_repo_from_conductor() -> None:
    text = TRACKS_PATH.read_text(encoding="utf-8")
    lines = text.splitlines()
    links, unparsed = extract_links(text)
    unreadable = [
        f"  line {spot.line}: {spot.reason}: "
        + (lines[spot.line - 1].strip() if 0 < spot.line <= len(lines) else "")
        for spot in unparsed
    ]
    assert not unreadable, "\n".join(
        [
            "conductor/tracks.md holds link syntax the test cannot parse; fix the "
            "link, or escape literal brackets with a backslash:",
            *unreadable,
        ],
    )
    assert links, "No links parsed from conductor/tracks.md"
    problems = link_report(text)
    assert not problems, "\n".join(
        [
            "Every link in conductor/tracks.md except http(s) links must resolve "
            "from conductor/ to a file or folder that Git tracks:",
            *problems,
        ],
    )


@pytest.fixture(scope="module")
def link_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Return a small repository, so link tests don't depend on this checkout."""
    repo = tmp_path_factory.mktemp("link_repo")
    tracked = (
        "README.md",
        "conductor/roadmap.md",
        "conductor/tracks/archive/03_income_tax_rates/plan.md",
        "conductor/tracks/caf\u00e9.md",
    )
    deleted = (
        "conductor/deleted.md",
        "conductor/gone/page.md",
        "conductor/moved/page.md",
        "conductor/replaced",
    )
    intended = ("conductor/draft", "conductor/draft.md", "conductor/drafts/page.md")
    symlinks = {
        "conductor/broken.md": "missing/../roadmap.md",
        "conductor/linked.md": "roadmap.md",
    }
    untracked = (
        ".venv/pyvenv.cfg",
        "conductor/untracked.md",
        "tests/__pycache__/x.pyc",
    )
    for name in (*tracked, *deleted, *intended, *untracked):
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("same text\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (repo / "empty").mkdir()
    for name, target in symlinks.items():
        (repo / name).symlink_to(target)
    # An empty template keeps a configured init template's files out.
    git_output("init", "--quiet", "--template=", repo=repo)
    # --force adds a name that a personal ignore file holds.
    files = (".gitignore", *symlinks, *tracked, *deleted)
    git_output("add", "--force", *files, repo=repo)
    git_output("add", "--force", "--intent-to-add", *intended, repo=repo)
    # Git reports nothing of a file that it's told to skip.
    skipped = ("conductor/gone/page.md", "conductor/drafts/page.md")
    git_output("update-index", "--skip-worktree", *skipped, repo=repo)
    for name in (*deleted, "conductor/draft", "conductor/drafts/page.md"):
        (repo / name).unlink()
    (repo / "conductor/draft").mkdir()
    (repo / "conductor/replaced").mkdir()
    # A symlink takes the place of a tracked folder and leads to the same file name.
    (repo / "conductor/moved").rmdir()
    (repo / "conductor/elsewhere").mkdir()
    (repo / "conductor/elsewhere/page.md").touch()
    (repo / "conductor/moved").symlink_to("elsewhere")
    # An edit that isn't staged leaves a file tracked.
    (repo / "README.md").write_text("edited\n", encoding="utf-8")
    return repo


@pytest.mark.unit
@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("./roadmap.md", None),
        ("./tracks/archive/03_income_tax_rates/", None),
        ("./tracks/caf%C3%A9.md", None),
        ("../README.md#nz", None),
        ("../", None),
        ("./ROADMAP.md", "names 'conductor/ROADMAP.md', which isn't a tracked file"),
        ("../Conductor/roadmap.md", "names 'Conductor/roadmap.md', which isn't"),
        (
            "./tracks/archive/03_Income_Tax_Rates/",
            "names 'conductor/tracks/archive/03_Income_Tax_Rates', which isn't",
        ),
        # These are on disk everywhere, so only the index can refuse them.
        (
            "./untracked.md",
            "names 'conductor/untracked.md', which isn't a tracked file",
        ),
        ("./draft.md", "names 'conductor/draft.md', which isn't a tracked file"),
        ("../.venv/", "names '.venv', which isn't a tracked file"),
        ("../.venv/pyvenv.cfg", "names '.venv/pyvenv.cfg', which isn't a tracked file"),
        ("../empty/", "names 'empty', which isn't a tracked file"),
        # The index holds these files, or is meant to, but this checkout lacks them.
        ("./deleted.md", "names 'conductor/deleted.md', which isn't a tracked file"),
        ("./replaced/", "names 'conductor/replaced', which isn't a tracked file"),
        ("./gone/", "names 'conductor/gone', which isn't a tracked file"),
        ("./draft/", "names 'conductor/draft', which isn't a tracked file"),
        ("./drafts/", "names 'conductor/drafts', which isn't a tracked file"),
        ("./broken.md", "names 'conductor/broken.md', which isn't a tracked file"),
        ("./linked.md", "names 'conductor/linked.md', which isn't a tracked file"),
        ("./moved/", "names 'conductor/moved', which isn't a tracked file"),
        ("./moved/page.md", "names 'conductor/moved/page.md', which isn't a tracked"),
        ("../.git/", "names a path that Git never tracks"),
        ("../.GIT/", "names '.GIT', which isn't a tracked file"),
        ("../tests/__pycache__/", "names a path that Git never tracks"),
        ("./tracks/archive/", "names the archive root"),
        ("../../README.md", "leaves the repository"),
    ],
)
def test_link_problem_needs_a_tracked_path(
    target: str,
    expected: str | None,
    link_repo: Path,
) -> None:
    problem = link_problem(target, link_repo)
    if expected is None:
        assert problem is None, problem
    else:
        assert problem is not None, target
        assert problem.startswith(expected), problem


@pytest.mark.unit
def test_link_report_gives_the_line_of_each_untracked_link(link_repo: Path) -> None:
    text = (
        "# Tracks\n"
        "\n"
        "[tracked in link_repo alone](./tracks/caf%C3%A9.md)\n"
        "[wrong case](./ROADMAP.md)\n"
        "\n"
        "![ignored](../.venv/pyvenv.cfg)\n"
        "See https://example.com/a, www.example.com/b or \\[https://example.com\\].\n"
    )
    assert link_report(text, link_repo) == [
        "  line 4: Markdown link './ROADMAP.md' names 'conductor/ROADMAP.md', which "
        "isn't a tracked file or folder in this checkout (the case must match, and a "
        "symlink doesn't count)",
        "  line 6: image '../.venv/pyvenv.cfg' names '.venv/pyvenv.cfg', which isn't "
        "a tracked file or folder in this checkout (the case must match, and a "
        "symlink doesn't count)",
    ]


@pytest.mark.unit
def test_tracked_paths_read_only_the_named_repository(
    link_repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # A hook's variables must not send git to another repository or index.
    for name in sorted(GIT_LOCATION_VARIABLES):
        monkeypatch.setenv(name, str(tmp_path / "elsewhere"))
    tracked_paths.cache_clear()
    assert tracked_paths(link_repo) == {
        ".",
        ".gitignore",
        "README.md",
        "conductor",
        "conductor/roadmap.md",
        "conductor/tracks",
        "conductor/tracks/archive",
        "conductor/tracks/archive/03_income_tax_rates",
        "conductor/tracks/archive/03_income_tax_rates/plan.md",
        "conductor/tracks/caf\u00e9.md",
    }


@pytest.mark.unit
def test_tracked_paths_raise_when_git_cannot_read_the_index(tmp_path: Path) -> None:
    (tmp_path / ".git").write_text("not a repository", encoding="utf-8")
    with pytest.raises(subprocess.CalledProcessError):
        tracked_paths(tmp_path)


@pytest.mark.unit
def test_archived_track_registry_entries_point_to_archive() -> None:
    _, archived = tracks_sections()

    for entry in TRACK_ENTRY_RE.finditer(archived):
        status = entry.group("status").lower()
        href = entry.group("href")
        if "archived" in status:
            assert "/archive/" in href, (
                f"Archived track link is outside archive: {href}"
            )


@pytest.mark.unit
def test_no_completed_track_folders_remain_outside_archive() -> None:
    active_track_dirs = [
        child
        for child in TRACKS_DIR.iterdir()
        if child.is_dir() and child.name != "archive"
    ]

    assert active_track_dirs == []


@pytest.mark.unit
def test_archived_track_metadata_matches_folder_ids() -> None:
    for metadata_path in sorted(ARCHIVE_DIR.glob("*/metadata.json")):
        metadata = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
        folder_id = metadata_path.parent.name
        if folder_id.startswith("nz_ingest_"):
            continue
        assert metadata["track_id"] == folder_id
        assert "archived" in metadata["status"].lower()


def registry_status_report(
    registry: Registry,
    archive: Path = ARCHIVE_DIR,
) -> list[str]:
    """Return a line for each entry whose status disagrees with its metadata.json."""
    problems: list[str] = []
    for entry in registry.entries:
        track_id = registry_track_id(entry.group("href"))
        if track_id is None:
            continue  # test_track_registry_links_resolve_to_existing_directories names it
        metadata, unreadable = track_metadata(track_id, archive)
        if unreadable is not None:
            problems.append(f"  {entry_name(entry)}: {unreadable}")
            continue
        line = _line_of(entry.string, entry.start("status"))
        problems.extend(
            f"  conductor/tracks.md:{line} ({entry.group('title')}): "
            f"{track_id}/{problem}"
            for problem in registry_status_problems(entry.group("status"), metadata)
        )
    return problems


@pytest.mark.unit
def test_registry_status_agrees_with_track_metadata() -> None:
    problems = registry_status_report(track_registry())
    assert not problems, "\n".join(
        [
            "Each registry status in conductor/tracks.md must agree with the status "
            "and blockers in its track's metadata.json:",
            *problems,
        ],
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status_line", "metadata", "expected"),
    [
        (
            "archived after clean review",
            {"status": "archived_after_clean_review", "blockers": []},
            None,
        ),
        (
            "Archived After Clean Review",
            {"status": "archived_after_clean_review"},
            None,
        ),
        (
            "archived with open blockers",
            {"status": "archived_blocked", "blockers": ["toolchain"]},
            None,
        ),
        (
            "Archived With Blocker",
            {"status": "archived_blocked", "blockers": ["toolchain"]},
            None,
        ),
        (
            "archived superseded by Track 3",
            {
                "status": "archived_superseded",
                "superseded_by_track_id": "03_income_tax_rates",
            },
            None,
        ),
        (
            "archived superseded by Track 39",
            {
                "status": "archived_superseded",
                "superseded_by_track_id": "03_income_tax_rates",
            },
            "so the status must name Track 3",
        ),
        (
            "archived superseded by Track 3",
            {"status": "archived_superseded"},
            "names no archive folder",
        ),
        (
            "archived superseded by Track 3",
            {
                "status": "archived_superseded",
                "superseded_by_track_id": "income_tax_rates",
            },
            "names no archive folder",
        ),
        pytest.param(
            "archived superseded by Track " + "9" * 4301,
            {"status": "archived_superseded", "superseded_by_track_id": "39_successor"},
            "so the status must match",
            id="line-track-number-of-4301-digits",
        ),
        pytest.param(
            "archived superseded by Track \uff13\uff19",
            {"status": "archived_superseded", "superseded_by_track_id": "39_successor"},
            "so the status must match",
            id="line-track-number-in-fullwidth-digits",
        ),
        pytest.param(
            "archived superseded by Track 39",
            {
                "status": "archived_superseded",
                "superseded_by_track_id": "9" * 4301 + "_successor",
            },
            "names no archive folder",
            id="successor-number-of-4301-digits",
        ),
        pytest.param(
            "archived superseded by Track 39",
            {
                "status": "archived_superseded",
                "superseded_by_track_id": "\u0663\u0669_successor",
            },
            "names no archive folder",
            id="successor-number-in-arabic-indic-digits",
        ),
        pytest.param(
            "archived superseded by Track 39",
            {
                "status": "archived_superseded",
                "superseded_by_track_id": "39_Successor-Track",
            },
            "names no archive folder",
            id="successor-name-outside-lowercase-words",
        ),
        (
            "archived after review remediation",
            {"status": "archived_after_review_remediation"},
            None,
        ),
        *(
            (line, {"status": "archived"}, "status 'archived' has no form")
            for line in (
                "archived",
                "archived after clean review",
                "archived after review remediation",
            )
        ),
        (
            "archived",
            {"status": "archived_after_clean_review"},
            "so the status must match",
        ),
        (
            "archived",
            {"status": "archived_after_review_remediation"},
            "so the status must match",
        ),
        (
            "archived after review remediation",
            {"status": "archived_after_clean_review"},
            "so the status must match",
        ),
        (
            "archived after clean review",
            {"status": "archived_with_follow_on_blockers", "blockers": ["open"]},
            "so the status must match",
        ),
        (
            "archived with no blockers",
            {"status": "archived_blocked", "blockers": ["open"]},
            "so the status must match",
        ),
        (
            "archived after clean review; blockers cleared",
            {"status": "archived_blocked", "blockers": ["open"]},
            "so the status must match",
        ),
        (
            "archived after clean review<!-- archived with follow-on blockers -->",
            {"status": "archived_with_follow_on_blockers", "blockers": ["open"]},
            "so the status must match",
        ),
        (
            "archived with a blocker",
            {"status": "archived_after_clean_review"},
            "so the status must match",
        ),
        (
            "archived after clean review",
            {"status": "archived_after_review_remediation"},
            "so the status must match",
        ),
        (
            "archived after clean review",
            {"status": "archived_after_clean_review", "blockers": ["open"]},
            "lists blockers but says 'archived_after_clean_review'",
        ),
        (
            "archived with follow-on blockers",
            {"status": "archived_with_follow_on_blockers", "blockers": []},
            "but lists no blockers",
        ),
        (
            "archived blocked",
            {"status": "archived_blocked"},
            "but lists no blockers",
        ),
        (
            "archived after clean review",
            {"status": "archived_after_clean_review", "blockers": "none"},
            "blockers must be a list",
        ),
        ("archived", {"status": "archived_pending"}, "has no form"),
        ("archived", {"status": ["archived"]}, "has no form"),
        ("archived", {"blockers": []}, "has no status"),
        ("archived", ["archived"], "holds a list, not an object"),
    ],
)
def test_registry_status_problems_name_each_disagreement(
    status_line: str,
    metadata: object,
    expected: str | None,
) -> None:
    problems = registry_status_problems(status_line, metadata)
    if expected is None:
        assert problems == []
    else:
        (problem,) = problems
        assert expected in problem, (expected, problem)


@pytest.mark.unit
@pytest.mark.parametrize(
    "status_line",
    [
        "archived with no blockers",
        "archived without blockers",
        "archived with zero blockers",
        "archived with 0 blockers",
        "archived with cleared blockers",
        "archived with resolved blockers",
        "archived with now-resolved blockers",
        "archived with fixed blockers",
        "archived with closed blockers",
        "archived with nonexistent blockers",
        "archived with not blockers",
        "archived with none blockers",
        "archived with notable blockers",
        "archived with host toolchain coverage blocker",
        "archived with open blockers, all cleared",
        "archived with open blockers<!-- none remain -->",
    ],
)
def test_blocked_status_refuses_any_word_outside_its_phrase(status_line: str) -> None:
    """A blocked record's line says its blockers remain, in the fixed phrase only."""
    metadata = {"status": "archived_blocked", "blockers": ["open"]}
    (problem,) = registry_status_problems(status_line, metadata)
    assert "so the status must match" in problem, problem


@pytest.mark.unit
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (None, "01_track has no metadata.json"),
        (b"{", "01_track/metadata.json: Expecting property name"),
        (b"\xff{}", "01_track/metadata.json: 'utf-8' codec can't decode"),
    ],
)
def test_track_metadata_names_a_file_it_cannot_read(
    tmp_path: Path,
    content: bytes | None,
    expected: str,
) -> None:
    folder = tmp_path / "01_track"
    folder.mkdir()
    if content is not None:
        (folder / "metadata.json").write_bytes(content)
    metadata, unreadable = track_metadata("01_track", tmp_path)
    assert metadata is None
    assert unreadable is not None, unreadable
    assert unreadable.startswith(expected), unreadable


@pytest.mark.unit
def test_registry_status_report_names_each_records_folder(tmp_path: Path) -> None:
    text = (
        "## Track 1: Blocked\n"
        "*Status: archived after clean review*\n"
        "*Link: [./tracks/archive/01_blocked/](./tracks/archive/01_blocked/)*\n"
        "\n"
        "## Track 2: Missing\n"
        "*Status: archived*\n"
        "*Link: [./tracks/archive/02_missing/](./tracks/archive/02_missing/)*\n"
    )
    (tmp_path / "01_blocked").mkdir()
    (tmp_path / "01_blocked" / "metadata.json").write_text(
        '{"status": "archived_blocked", "blockers": ["open"]}',
        encoding="utf-8",
    )
    assert registry_status_report(track_registry(text), tmp_path) == [
        "  conductor/tracks.md:2 (Track 1: Blocked): 01_blocked/metadata.json says "
        "'archived_blocked', so the status must match 'archived with (?:open )?blockers?'",
        "  conductor/tracks.md:7 (Track 2: Missing): 02_missing has no metadata.json",
    ]


@pytest.mark.unit
def test_track_metadata_reads_past_a_byte_order_mark(tmp_path: Path) -> None:
    folder = tmp_path / "01_track"
    folder.mkdir()
    (folder / "metadata.json").write_bytes(b'\xef\xbb\xbf{"status": "archived"}')
    assert track_metadata("01_track", tmp_path) == ({"status": "archived"}, None)
