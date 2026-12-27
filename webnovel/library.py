from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import NamedTuple
from pathlib import Path

from curl_cffi import requests as cffi_requests

from recsys.store import NovelRecord, load_all
from scraper import fetch, parse_chapter_page, parse_landing, split_into_chapters
from scripts.repo_paths import LIBRARY_DIR


@dataclass
class Chapter:
    title: str
    body: str

    def text(self) -> str:
        return f"{self.title}\n\n{self.body}".strip()


def count_words(text: str, language: str = "zh") -> int:
    """Length of a passage in the unit its language is normally counted in.

    Chinese has no spaces, so the convention (and what a 52shuku page prints) is
    字数: every non-whitespace character, punctuation included. English is
    counted in whitespace-delimited words instead.
    """
    if language == "en":
        return len(text.split())
    return len("".join(text.split()))


FALLBACK_BLOCK_CHARS = 2_000
MAX_HEADING_LENGTH = 100
# Block size used when cutting up a chapter the *numbering* proved is really
# several fused chapters. Length alone never triggers a split: a real chapter is
# sometimes very long, and splitting it would be wrong.
MAX_CHAPTER_CHARS = 3_000
# A jump bigger than this is treated as noise (a year in a title, a volume
# restart) rather than that many missing chapters.
MAX_NUMBER_GAP = 500
# How much longer than the book's typical chapter a body must be before a
# numbering gap is believed. These sources skip a chapter number often enough
# that the gap alone would chop up plenty of perfectly normal chapters.
FUSED_LENGTH_FACTOR = 1.5
DEFAULT_HEADING_PATTERNS_PATH = Path(__file__).with_name("chapter_heading_patterns.json")


def default_heading_patterns() -> list[str]:
    """Load the built-in detector rules from editable JSON, never Python code."""
    try:
        data = json.loads(DEFAULT_HEADING_PATTERNS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [
        str(item["pattern"])
        for item in data
        if isinstance(item, dict) and isinstance(item.get("pattern"), str)
    ]


def _text_blocks(text: str, limit: int = FALLBACK_BLOCK_CHARS) -> list[str]:
    """Split text into blocks of about ``limit`` chars, always on a line break.

    Rounds up: a block keeps taking whole lines until it reaches the limit, so it
    ends at the line that crosses it rather than before. Lines are never cut in
    half, which matters because a cut mid-sentence reads as a bug. A single line
    longer than the limit is therefore left as its own oversized block — there is
    no line boundary inside it to break on.
    """
    blocks: list[str] = []
    current: list[str] = []
    size = 0

    def flush() -> None:
        nonlocal current, size
        block = "\n".join(current).strip()
        if block:
            blocks.append(block)
        current = []
        size = 0

    for line in text.strip().split("\n"):
        if len(line) > limit:
            # Nothing to round up to: this one line is already over the limit, so
            # it has to be cut. Only happens in sources written without paragraph
            # breaks, where leaving it whole would defeat the split entirely.
            flush()
            blocks.extend(line[at : at + limit] for at in range(0, len(line), limit))
            continue
        current.append(line)
        size += len(line) + 1
        if size >= limit:
            flush()
    flush()
    return blocks


_CN_DIGITS = {
    "〇": 0, "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_NUMERAL = "".join(_CN_DIGITS) + "".join(_CN_UNITS)
# 第N章 / 第N节 / 第N回 …, with either Arabic or Chinese numerals.
_ORDINAL_RE = re.compile(rf"^第\s*([0-9]+|[{_CN_NUMERAL}]+)\s*[章节節回卷篇集]")
_ENGLISH_ORDINAL_RE = re.compile(r"^(?:chapter|ch\.?|part)\s*([0-9]+)\b", re.IGNORECASE)
_BARE_ORDINAL_RE = re.compile(r"^([0-9]+)")


def _cn_number(text: str) -> int | None:
    """Parse a Chinese numeral: 一, 十五, 二十三, 一百零三."""
    total = 0
    current = 0
    seen = False
    for char in text:
        if char in _CN_DIGITS:
            current = _CN_DIGITS[char]
            seen = True
        elif char in _CN_UNITS:
            # A leading unit is implicitly one: 十五 is 15, not 5.
            total += (current or 1) * _CN_UNITS[char]
            current = 0
            seen = True
        else:
            return None
    return total + current if seen else None


def chapter_number(title: str) -> int | None:
    """Return the ordinal a chapter heading claims, or None if it has none."""
    text = title.strip()
    match = _ORDINAL_RE.match(text)
    if match:
        raw = match.group(1)
        return int(raw) if raw.isdigit() else _cn_number(raw)
    for pattern in (_ENGLISH_ORDINAL_RE, _BARE_ORDINAL_RE):
        match = pattern.match(text)
        if match:
            return int(match.group(1))
    return None


def _fused_indices(chapters: list[Chapter]) -> set[int]:
    """Find chapters whose body actually holds several chapters' worth of text.

    The heading detector sometimes misses a run of headings, and every chapter in
    that run then ends up inside the body of whatever came before it. The give-
    away is the numbering: if 第一章 is followed by 第五章, the three chapters in
    between are sitting inside 第一章. Likewise, if the first heading found is
    第16章, chapters 1-15 are in the front matter above it.

    Numbering is the signal rather than length, because a real chapter is
    sometimes genuinely very long and must not be chopped up.

    A gap on its own isn't proof, though: these sources skip a chapter number
    fairly often without any text actually being missing. So a flagged chapter
    also has to be far longer than this book's typical chapter before we believe
    it holds several. Length can only ever veto a split here, never cause one.
    """
    numbers = [chapter_number(chapter.title) for chapter in chapters]
    typical = _typical_body(chapters)
    fused: set[int] = set()
    previous: int | None = None
    for index, number in enumerate(numbers):
        if number is None:
            continue
        if previous is None:
            # Nothing numbered before this one. If it doesn't start the book,
            # the missing chapters are in the unnumbered text above it.
            if 1 < number <= MAX_NUMBER_GAP:
                fused.update(
                    early for early in range(index)
                    if _holds_multiple(chapters[early], typical)
                )
        else:
            gap = number - numbers[previous]
            if 1 < gap <= MAX_NUMBER_GAP and _holds_multiple(chapters[previous], typical):
                fused.add(previous)
        previous = index
    return fused


def _typical_body(chapters: list[Chapter]) -> int:
    """Median body length, the yardstick for "normal chapter" in this book."""
    lengths = sorted(len(chapter.body) for chapter in chapters)
    return lengths[len(lengths) // 2] if lengths else 0


def _holds_multiple(chapter: Chapter, typical: int) -> bool:
    """Is this body long enough to plausibly hold more than one chapter?

    Not scaled by how many chapters are missing: the skipped ones are often
    short, so demanding the full combined length would miss real fusions. All
    this has to rule out is a normal-sized chapter whose number skipped a beat.
    """
    if len(chapter.body) <= MAX_CHAPTER_CHARS:
        return False
    return len(chapter.body) >= max(typical, MAX_CHAPTER_CHARS) * FUSED_LENGTH_FACTOR


_SECTION_TITLE = re.compile(r"^(第\d+节|Part \d+)$")


def section_title(order: int, sample: str, width: int = 0) -> str:
    """Title for a generated (not detected) chapter: 第n节, or "Part n" when
    the book is English, where a Chinese label would look out of place."""
    if detect_language(sample[:2000]) == "en":
        return f"Part {order:0{width}d}"
    return f"第{order}节"


def is_section_title(title: str) -> bool:
    """True for titles section_title() made, i.e. not a heading from the text."""
    return _SECTION_TITLE.match(title) is not None


def _split_fused(chapters: list[Chapter], limit: int = MAX_CHAPTER_CHARS) -> list[Chapter]:
    """Cut fused chapters into bounded parts, leaving every real chapter alone.

    A fused block is unreadable as one page: the reader has to render the whole
    run at once, which blows past its rich-text budget, so pinyin and the
    clickable dictionary silently drop out. Bounded parts keep both working.
    """
    fused = _fused_indices(chapters)
    if not fused:
        return chapters
    split: list[Chapter] = []
    for index, chapter in enumerate(chapters):
        if index not in fused or len(chapter.body) <= limit:
            split.append(chapter)
            continue
        blocks = _text_blocks(chapter.body, limit)
        if chapter.title == "Front matter":
            # A front matter big enough to split is really the start of a book
            # whose headings weren't found, not front matter: number its parts.
            split.extend(
                Chapter(section_title(order, chapter.body), block)
                for order, block in enumerate(blocks, 1)
            )
            continue
        split.extend(
            Chapter(chapter.title if order == 1 else f"{chapter.title} ({order})", block)
            for order, block in enumerate(blocks, 1)
        )
    return split


def fallback_chapters(
    text: str,
    limit: int = FALLBACK_BLOCK_CHARS,
) -> list[Chapter]:
    """Make virtual chapters when a file has no reliable chapter headings."""
    blocks = _text_blocks(text, limit)
    width = max(2, len(str(len(blocks))))
    return [
        Chapter(section_title(index, text, width), block)
        for index, block in enumerate(blocks, 1)
    ]


def chapters_from_patterns(
    text: str,
    patterns: list[str],
    *,
    include_preamble: bool = True,
) -> list[Chapter]:
    """Split normalized text on complete lines matched by a book-specific regex."""
    heading_res = [re.compile(pattern, re.IGNORECASE) for pattern in patterns]
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    heads = [
        index
        for index, line in enumerate(lines)
        if 0 < len(line.strip()) <= MAX_HEADING_LENGTH
        and any(heading_re.search(line.strip()) is not None for heading_re in heading_res)
    ]
    if len(heads) < 2:
        return []
    chapters: list[Chapter] = []
    preamble = "\n".join(lines[: heads[0]]).strip()
    if preamble and include_preamble:
        chapters.append(Chapter("Front matter", preamble))
    for order, start in enumerate(heads):
        end = heads[order + 1] if order + 1 < len(heads) else len(lines)
        title = lines[start].strip()
        content = "\n".join(lines[start + 1 : end]).strip()
        chapters.append(Chapter(title, content))
    # Detected chapters keep their own boundaries — splitting on length alone
    # would create fake duplicate TOC entries and arbitrary mid-chapter breaks
    # in any book with a long chapter. Only chapters the numbering proves are
    # several fused chapters get cut up; see _split_fused().
    return _split_fused(chapters)


def chapters_from_pattern(
    text: str,
    pattern: str,
    *,
    include_preamble: bool = True,
) -> list[Chapter]:
    return chapters_from_patterns(
        text,
        [pattern],
        include_preamble=include_preamble,
    )


def local_chapters(
    path: Path,
    heading_pattern: str | None = None,
    heading_patterns: list[str] | None = None,
) -> list[Chapter]:
    text = path.read_text(encoding="utf-8", errors="replace")
    source_index = text.find("\n来源：")
    body = text[source_index + 1:] if source_index >= 0 else text
    divider = "═" * 10
    # Generated downloads place visual divider rows around chapters. They are
    # storage framing, not reader content.
    custom_body = "\n".join(
        line for line in body.splitlines() if divider not in line
    )
    patterns = [heading_pattern] if heading_pattern else (
        heading_patterns if heading_patterns is not None else default_heading_patterns()
    )
    detected_chapters = chapters_from_patterns(
        custom_body,
        patterns,
        include_preamble=False,
    )
    if detected_chapters:
        return detected_chapters
    parts = body.split("\n")
    pages: list[str] = []
    collecting = False
    current: list[str] = []
    for line in parts:
        if divider in line:
            collecting = True
            if current:
                pages.append("\n".join(current))
                current = []
            continue
        if collecting:
            current.append(line)
    if current:
        pages.append("\n".join(current))

    if pages:
        return fallback_chapters("\n\n".join(page for page in pages if page.strip()))

    # Chapterless files have no divider markers; exclude the generated preamble.
    source_line = next(
        (index for index, line in enumerate(parts) if line.startswith("来源：")),
        -1,
    )
    raw = "\n".join(parts[source_line + 1:]).strip()
    return fallback_chapters(raw)


def local_synopsis(path: Path) -> Chapter | None:
    """Return the text between the generated preamble and first chapter page."""
    text = path.read_text(encoding="utf-8", errors="replace")
    divider = "═" * 10
    source_index = text.find("\n来源：")
    if source_index < 0:
        source_index = text.find("来源：")
    if source_index >= 0:
        start = text.find("\n", source_index + 1)
        if start < 0:
            return None
        end = text.find(divider, start)
        if end < 0:
            return None
        raw = text[start:end].strip()
    else:
        # Yurifier-style exports strip scraper metadata lines (including 来源：)
        # and keep 标题：/作者：/状态： followed by the synopsis before the divider.
        end = text.find(divider)
        if end < 0 or not text.lstrip().startswith(("标题：", "标题:")):
            return None
        kept = []
        in_header = True
        for line in text[:end].splitlines():
            stripped = line.strip()
            if in_header and stripped.startswith(("标题：", "标题:", "作者：", "作者:", "状态：", "状态:", "分类：", "分类:")):
                continue
            if stripped:
                in_header = False
            kept.append(line.rstrip())
        raw = "\n".join(kept).strip()
    if not raw:
        return None
    lines = [line.rstrip() for line in raw.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    body = "\n".join(lines).strip()
    return Chapter("Synopsis", body) if body else None


# ── Raw file reading (the Library file explorer) ─────────────────────────────
# These handle arbitrary .txt files that aren't in the metadata store: the
# Windows dump the user browses (mixed encodings, English + Chinese, no 52shuku
# preamble). local_chapters/local_synopsis above stay for downloaded 52shuku
# files, which are always UTF-8 with the generated preamble + "═" dividers.

def decode_text(raw: bytes) -> str:
    """Decode bytes, trying the encodings these files actually use.

    Downloaded 52shuku files are UTF-8, but the browsed/uploaded Windows library
    has GBK/GB2312 Chinese files too. Try UTF-8 (with/without BOM) first, then
    GB18030 (a superset of GBK/GB2312), then give up and replace bad bytes.
    Windows Notepad's "Unicode" saves are UTF-16 with a BOM, so check that first.
    """
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def read_text_smart(path: Path) -> str:
    return decode_text(path.read_bytes())


# Lines that must keep a line of their own when re-wrapping: chapter headings,
# the generated preamble fields, the storage divider rows, and the markers
# below.
_PREAMBLE_PREFIXES = ("标题：", "作者：", "来源：", "简介", "分类", "状态", "标签")


# Author's-note markers. These sit on their own line and end on a character,
# so without this each would swallow the first line of the note below it.
_NOTE_PREFIXES = ("作者有话要说",)


def _is_structural_line(stripped: str, heading_res: list[re.Pattern]) -> bool:
    if not stripped:
        return False
    if (
        "═" in stripped
        or stripped.startswith(_PREAMBLE_PREFIXES)
        or stripped.startswith(_NOTE_PREFIXES)
    ):
        return True
    return (
        len(stripped) <= MAX_HEADING_LENGTH
        and any(regex.search(stripped) for regex in heading_res)
    )


def _ends_mid_sentence(stripped: str) -> bool:
    """True when a line stops on a Han character, i.e. with no closing mark.

    Sources sometimes hard-wrap a sentence, leaving a line break in the middle
    of it. A finished line ends in punctuation (。！？ a closing quote, …); one
    that ends on a plain character was cut short.
    """
    return bool(stripped) and "一" <= stripped[-1] <= "鿿"


# Quote marks that open and close a span of speech. A line that opens one and
# never closes it was wrapped mid-quote, even when it ends on punctuation.
_QUOTE_PAIRS = (("\u201c", "\u201d"), ("\u2018", "\u2019"), ("\u300c", "\u300d"), ("\u300e", "\u300f"))
# How many following lines to consider when chasing an unclosed quote. Genuine
# wraps close on the very next line; a source that simply forgot a closing mark
# never closes, and without a cap that one line would swallow the rest of the
# book. The run is only joined if it actually closes inside this window.
MAX_QUOTE_LOOKAHEAD = 4


def _quote_debt(text: str) -> dict[str, int]:
    """How many of each quote mark are still open at the end of ``text``."""
    return {
        opener: text.count(opener) - text.count(closer)
        for opener, closer in _QUOTE_PAIRS
    }


def _has_open_quote(debt: dict[str, int]) -> bool:
    return any(count > 0 for count in debt.values())


def _quote_closing_run(
    debt: dict[str, int],
    lines: list[str],
    index: int,
    heading_res: list[re.Pattern],
) -> tuple[list[str], int] | None:
    """The next lines that close an open quote, or None if it never closes.

    All-or-nothing on purpose: joining a partial run would reflow the text
    without fixing anything, and a stray unmatched quote in the source would
    otherwise drag arbitrary paragraphs together.
    """
    pending = dict(debt)
    taken: list[str] = []
    look = index
    while look < len(lines) and len(taken) < MAX_QUOTE_LOOKAHEAD:
        stripped = lines[look].strip()
        look += 1
        if not stripped:
            continue
        if _is_structural_line(stripped, heading_res):
            return None
        taken.append(stripped)
        for opener, closer in _QUOTE_PAIRS:
            pending[opener] += stripped.count(opener) - stripped.count(closer)
        if not _has_open_quote(pending):
            return taken, look
    return None


class JoinResult(NamedTuple):
    text: str
    joins: int   # lines pulled up onto an unfinished line
    splits: int  # bad merges undone (see _split_note_markers)


def _split_note_markers(lines: list[str]) -> tuple[list[str], int]:
    """Undo an earlier run that merged a note onto its own marker.

    Before markers were exempt, each one absorbed the note beneath it. Putting
    the marker back on its own line restores exactly what the current rules
    would have produced: the marker holds no quotes and doesn't change how the
    line ends, so the note text after it was joined the same way either way.
    """
    restored: list[str] = []
    splits = 0
    for line in lines:
        stripped = line.strip()
        marker = next(
            (m for m in _NOTE_PREFIXES if stripped.startswith(m) and stripped != m),
            None,
        )
        if marker is None:
            restored.append(line)
            continue
        restored.extend([marker, "", stripped[len(marker):].lstrip()])
        splits += 1
    return restored, splits


def join_wrapped_lines(
    text: str,
    heading_pattern: str | None = None,
    heading_patterns: list[str] | None = None,
) -> JoinResult:
    """Repair sentences that a source split across lines. Returns (text, joins).

    Two things mark a line as unfinished:

    * it ends on a Han character, so there is no closing punctuation at all; or
    * it opens a quote it never closes, which happens even on lines that do end
      in punctuation (an ellipsis mid-speech, say).

    Either way the following non-empty line is pulled up, repeatedly, until the
    line is complete. Chapter headings, preamble fields, divider rows and author's-note
    markers are left
    strictly alone, in both directions: they neither absorb the line below nor
    get absorbed by the line above. Without that, every heading that ends on a
    character — most of them — would swallow its first paragraph and stop being
    detectable as a heading.
    """
    patterns = [heading_pattern] if heading_pattern else (
        heading_patterns if heading_patterns is not None else default_heading_patterns()
    )
    heading_res = [re.compile(pattern, re.IGNORECASE) for pattern in patterns]
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # Undo bad merges from an earlier run first, so this pass sees the text
    # as it should have been and the button repairs itself when clicked again.
    lines, splits = _split_note_markers(lines)

    joined: list[str] = []
    joins = 0
    index = 0
    while index < len(lines):
        joined.append(lines[index])
        index += 1
        current = joined[-1].strip()
        if not current or _is_structural_line(current, heading_res):
            continue
        while True:
            current = joined[-1].strip()
            if _ends_mid_sentence(current):
                look = index
                while look < len(lines) and not lines[look].strip():
                    look += 1
                if look >= len(lines):
                    break
                following = lines[look].strip()
                if _is_structural_line(following, heading_res):
                    break
                joined[-1] = joined[-1].rstrip() + following
                joins += 1
                index = look + 1
                continue
            debt = _quote_debt(current)
            if not _has_open_quote(debt):
                break
            run = _quote_closing_run(debt, lines, index, heading_res)
            if run is None:
                break
            following_lines, index = run
            for following in following_lines:
                joined[-1] = joined[-1].rstrip() + following
                joins += 1
    return JoinResult("\n".join(joined), joins, splits)


def chapters_from_text(
    text: str,
    heading_pattern: str | None = None,
    heading_patterns: list[str] | None = None,
) -> list[Chapter]:
    """Split raw novel text into chapters by heading lines (Chinese 第N章 or
    English Chapter N), falling back to bounded virtual ``Part`` chapters."""
    patterns = [heading_pattern] if heading_pattern else (
        heading_patterns if heading_patterns is not None else default_heading_patterns()
    )
    chapters = chapters_from_patterns(text, patterns)
    return chapters if chapters else fallback_chapters(text)


def raw_chapters(
    path: Path,
    heading_pattern: str | None = None,
    heading_patterns: list[str] | None = None,
) -> list[Chapter]:
    """Split a raw .txt file into chapters. See chapters_from_text."""
    return chapters_from_text(read_text_smart(path), heading_pattern, heading_patterns)


def detect_language(sample: str) -> str:
    """Return "zh" or "en" from a text sample by Han vs Latin letter counts."""
    han = sum(1 for ch in sample if "一" <= ch <= "鿿")
    latin = sum(1 for ch in sample if ch.isascii() and ch.isalpha())
    return "en" if latin > han else "zh"


def live_first_chapter(url: str, page_limit: int = 10) -> tuple[str, bool]:
    session = cffi_requests.Session()
    try:
        landing = fetch(session, url)
        meta = parse_landing(landing.text, url)
        pages: list[str] = []
        truncated = False
        for page_url in meta.chapter_urls[:page_limit]:
            pages.append(parse_chapter_page(fetch(session, page_url).text).text)
            chapters = split_into_chapters(pages)
            numbered = [(header, body) for header, body in chapters if header]
            if len(numbered) >= 2:
                header, body = numbered[0]
                return f"{header}\n\n{body}".strip(), False
        truncated = len(meta.chapter_urls) > page_limit
        chapters = split_into_chapters(pages)
        numbered = [(header, body) for header, body in chapters if header]
        if numbered:
            header, body = numbered[0]
            return f"{header}\n\n{body}".strip(), truncated
        return "\n\n".join(page for page in pages if page.strip()), truncated
    finally:
        session.close()


def clipboard_copy(text: str) -> str:
    commands = [
        (["clip.exe"], text.encode("utf-16le")),
        (["wl-copy"], text.encode("utf-8")),
        (["xclip", "-selection", "clipboard"], text.encode("utf-8")),
        (["xsel", "--clipboard", "--input"], text.encode("utf-8")),
        (["pbcopy"], text.encode("utf-8")),
    ]
    for command, payload in commands:
        if shutil.which(command[0]):
            subprocess.run(command, input=payload, check=True)
            return command[0]
    raise RuntimeError("No clipboard command found (clip.exe, wl-copy, xclip, xsel, pbcopy)")


def print_record(record: NovelRecord) -> None:
    print(f"《{record.title}》 - {record.author or '?'}")
    print(f"Category: {record.category}  Status: {record.status or '?'}")
    print(f"Uploaded: {record.upload_date or '?'}")
    if record.chapter_count is not None:
        print(f"Chapters: {record.chapter_count}")
    elif record.page_count is not None:
        print(f"Reading pages: {record.page_count}")
    if record.tags:
        print(f"Tags: {' / '.join(record.tags)}")
    print(f"Source: {record.url}")
    print(f"Local file: {record.file or '(metadata only)'}")
    if record.synopsis:
        print(f"\n{record.synopsis}")


def list_library(
    *,
    query: str = "",
    categories: set[str] | None = None,
    downloaded_only: bool = False,
    limit: int = 50,
) -> list[NovelRecord]:
    records = list(load_all().values())
    if downloaded_only:
        records = [record for record in records if record.downloaded]
    if categories:
        records = [record for record in records if record.category in categories]
    if query:
        needle = query.casefold()
        records = [
            record
            for record in records
            if needle in record.title.casefold()
            or needle in record.author.casefold()
            or any(needle in tag.casefold() for tag in record.tags)
        ]
    records.sort(key=lambda record: (record.upload_date, record.title), reverse=True)
    return records[:limit]


def local_path(record: NovelRecord) -> Path | None:
    if not record.file:
        return None
    path = Path(record.file)
    return path if path.is_absolute() else LIBRARY_DIR / path


def interactive_reader(record: NovelRecord, chapters: list[Chapter]) -> int:
    if not chapters:
        print("No readable chapters found.")
        return 1
    position = 0
    while True:
        chapter = chapters[position]
        print(f"\n[{position + 1}/{len(chapters)}] {chapter.text()}\n")
        try:
            command = input("reader [n/p/g N/c N/a/q]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if command in {"q", "quit", "exit"}:
            return 0
        if command in {"", "n", "next"}:
            position = min(position + 1, len(chapters) - 1)
        elif command in {"p", "prev", "previous"}:
            position = max(position - 1, 0)
        elif command.startswith(("g ", "goto ")):
            try:
                number = int(command.split()[-1])
                position = max(0, min(number - 1, len(chapters) - 1))
            except ValueError:
                print("Use: g <chapter-number>")
        elif command.startswith(("c ", "copy ")):
            try:
                count = max(1, int(command.split()[-1]))
                payload = "\n\n".join(
                    item.text() for item in chapters[position:position + count]
                )
                backend = clipboard_copy(payload)
                print(f"Copied {min(count, len(chapters) - position)} chapter(s) via {backend}.")
            except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
                print(f"Copy failed: {exc}")
        elif command in {"a", "all"}:
            print("\n\n".join(item.text() for item in chapters))
        else:
            print("Commands: next, previous, goto N, copy N, all, quit")
    return 0
