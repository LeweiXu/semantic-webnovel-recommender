"""Novel + chapter access, reusing the existing webnovel/recsys library.

The backend never reparses files itself: it leans on the same functions the
`read.py` CLI uses, so the web app and the CLI always agree on chapters and
progress.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from recsys.store import NovelRecord, load_all
from webnovel.library import (
    Chapter, detect_language, fallback_chapters, is_section_title, local_chapters, local_path, local_synopsis,
    raw_chapters, read_text_smart,
)
from scripts.repo_paths import category_dir, store_dirs

import browse
import chapter_patterns

# Small LRU of parsed chapter lists keyed by novel url, stored alongside the
# source file's mtime_ns so live overwrites (e.g. Yurifier chapter syncs)
# refresh automatically without restarting the backend.
_CACHE_SIZE = 6
_chapter_cache: "OrderedDict[str, tuple[int, list[Chapter]]]" = OrderedDict()
_cache_lock = threading.Lock()

# load_all() scans every category's metadata.jsonl (~10k records), which is too
# slow to repeat per request. Cache it; it only changes when a novel is
# downloaded, which calls invalidate().
_records_cache: dict[str, NovelRecord] | None = None
_records_mtimes: tuple[tuple[str, int], ...] | None = None
_records_lock = threading.Lock()

# slug -> url, built alongside _records so downloaded novels can be addressed by
# a readable "<category>/<file stem>" path in the frontend URL instead of a hash.
_slug_cache: dict[str, str] | None = None


@dataclass
class ResolvedNovel:
    # ``id`` is the frontend/URL id (metadata slug or a raw browse path); ``url``
    # is the progress/cache key (the real 52shuku url, or the raw path for a
    # file-explorer novel). ``record`` is None for raw files not in the store.
    id: str
    url: str
    title: str
    author: str
    category: str
    tags: list[str]
    synopsis: str
    chapters: list[Chapter]
    kind: str = "novel"  # "novel" = metadata-backed, "text" = raw .txt
    language: str = "zh"
    chapter_mode: str = "detected"  # "detected" | "fallback" | "custom"
    chapter_pattern: str | None = None
    chapter_examples: list[str] | None = None
    record: NovelRecord | None = None


def _records() -> dict[str, NovelRecord]:
    global _records_cache, _records_mtimes, _slug_cache
    with _records_lock:
        stores = store_dirs()
        mtimes = tuple(
            (category, (directory / "metadata.jsonl").stat().st_mtime_ns)
            for category, directory in stores
        )
        if _records_cache is None or mtimes != _records_mtimes:
            # Load every store that actually has a metadata.jsonl, not just the
            # fixed crawl CATEGORIES. This is how "uploads" (and any future
            # non-crawl store) gets picked up by the reader.
            _records_cache = load_all([category for category, _ in stores])
            _records_mtimes = mtimes
            _slug_cache = None  # rebuilt lazily from the fresh records
        return _records_cache


def find_original_for_yurified(
    filename: str,
    records: dict[str, NovelRecord] | None = None,
) -> NovelRecord | None:
    """Find the non-yurified original NovelRecord matching `filename` exactly.

    Prefers crawled catalogue stores (e.g. 52shuku/yanqing) over other uploads
    subfolders, and never matches files inside uploads/yurified/.
    """
    pool = _records() if records is None else records
    fallback: NovelRecord | None = None
    for rec in pool.values():
        if not rec.file:
            continue
        if rec.file.lower().startswith("uploads/yurified/"):
            continue
        if Path(rec.file).name != filename:
            continue
        if rec.category != "uploads":
            return rec
        if fallback is None:
            fallback = rec
    return fallback


def body_chapter_count(chapters: list[Chapter]) -> int:
    """Count numbered/story chapters, excluding synthetic Front matter."""
    return sum(1 for ch in chapters if ch.title != "Front matter")


def all_records() -> dict[str, NovelRecord]:
    """Cached {url: NovelRecord} across every store (incl. uploads)."""
    return _records()


def slug_for(record: NovelRecord | None) -> str | None:
    """A readable id for a downloaded novel: "<category>/<file stem>" (no .txt)."""
    if record is None or not record.file:
        return None
    return f"{record.category}/{Path(record.file).stem}"


def _slug_index() -> dict[str, str]:
    global _slug_cache
    records = _records()  # refreshes _slug_cache to None if the library changed
    with _records_lock:
        if _slug_cache is None:
            index: dict[str, str] = {}
            for url, record in records.items():
                slug = slug_for(record)
                if slug and slug not in index:  # first writer wins on a rare clash
                    index[slug] = url
            _slug_cache = index
        return _slug_cache


def url_for_slug(slug: str) -> str | None:
    return _slug_index().get(slug)


def record_for_url(url: str) -> NovelRecord | None:
    return _records().get(url)


def chapters_for(url: str, record: NovelRecord) -> list[Chapter]:
    path = local_path(record)
    mtime_ns = path.stat().st_mtime_ns if (path and path.exists()) else -1
    with _cache_lock:
        cached = _chapter_cache.get(url)
        if cached is not None and cached[0] == mtime_ns:
            _chapter_cache.move_to_end(url)
            return cached[1]
    pattern = chapter_patterns.get(url)
    if not (path and path.exists()):
        chapters = []
    elif chapter_patterns.sections_only(url):
        chapters = fallback_chapters(read_text_smart(path))
    else:
        chapters = local_chapters(path, pattern, chapter_patterns.effective_patterns())
    with _cache_lock:
        _chapter_cache[url] = (mtime_ns, chapters)
        _chapter_cache.move_to_end(url)
        while len(_chapter_cache) > _CACHE_SIZE:
            _chapter_cache.popitem(last=False)
    return chapters


def invalidate_chapters(*keys: str) -> None:
    """Drop cached chapters for a novel after its file changed on disk."""
    with _cache_lock:
        for key in keys:
            _chapter_cache.pop(key, None)


def trim_synopsis_at_first_chapter(
    synopsis: str,
    chapters: list[Chapter],
) -> str:
    """Remove a misclassified chapter-one tail from malformed synopsis framing."""
    if not synopsis or not chapters:
        return synopsis
    first_title = chapters[0].title
    synopsis_lines = synopsis.splitlines()
    try:
        first_heading = next(
            index
            for index, line in enumerate(synopsis_lines)
            if line.strip() == first_title
        )
    except StopIteration:
        return synopsis
    return "\n".join(synopsis_lines[:first_heading]).strip()


def resolve(url: str) -> ResolvedNovel | None:
    """Return the record, parsed chapters, and synopsis for a downloaded novel."""
    record = record_for_url(url)
    if record is None:
        return None
    path = local_path(record)
    if path is None or not path.exists():
        return None
    chapters = chapters_for(url, record)
    pattern = chapter_patterns.get(url)
    synopsis_chapter = local_synopsis(path)
    synopsis = synopsis_chapter.body if synopsis_chapter else (record.synopsis or "")
    synopsis = trim_synopsis_at_first_chapter(synopsis, chapters)
    # 52shuku novels are all Chinese; an uploaded novel might be English, so
    # detect its language from the text to drive pinyin on/off. Sample bodies
    # only, since a generated "Front matter"/"第n节" title would skew a sample.
    language = "zh"
    if record.category == "uploads":
        language = detect_language("".join(ch.body for ch in chapters[:3])[:2000])
    return ResolvedNovel(
        id=slug_for(record) or url,
        url=url,
        title=record.title,
        author=record.author,
        category=record.category,
        tags=list(record.tags),
        synopsis=synopsis,
        chapters=chapters,
        kind="novel",
        language=language,
        chapter_mode="custom" if pattern else _chapter_mode(chapters, url),
        chapter_pattern=pattern,
        chapter_examples=chapter_patterns.get_examples(url),
        record=record,
    )


def resolve_slug(slug: str) -> ResolvedNovel | None:
    """Resolve a "<category>/<stem>" slug to a downloaded novel, or None."""
    url = url_for_slug(slug)
    return resolve(url) if url is not None else None


def resolve_file(rel: str) -> ResolvedNovel | None:
    """Resolve a library-relative file path (e.g. "uploads/Yurify/foo.txt") to its
    metadata-backed novel record, so opening subfolder uploads from the file
    browser preserves full metadata, synopsis, and yurified status."""
    cleaned = rel.strip().lstrip("/")
    for url, record in _records().items():
        if record.file == cleaned:
            return resolve(url)
    return None


def resolve_path(rawid: str) -> ResolvedNovel | None:
    """Resolve a raw browse path (e.g. "GL/foo.txt") to a readable novel, or None.

    This is the file-explorer read path: it opens .txt files that aren't in the
    metadata store, so there's no NovelRecord. Chapters and language come from
    the file itself. The rawid doubles as the progress/cache key.
    """
    try:
        path = browse.safe_join(rawid)
    except ValueError:
        return None
    if not path.is_file() or browse.classify(path) != "text":
        return None

    mtime_ns = path.stat().st_mtime_ns
    with _cache_lock:
        cached = _chapter_cache.get(rawid)
        if cached is not None and cached[0] == mtime_ns:
            _chapter_cache.move_to_end(rawid)
            chapters = cached[1]
        else:
            chapters = None
    if chapters is None:
        chapters = (
            fallback_chapters(read_text_smart(path))
            if chapter_patterns.sections_only(rawid)
            else raw_chapters(
                path,
                chapter_patterns.get(rawid),
                chapter_patterns.effective_patterns(),
            )
        )
        with _cache_lock:
            _chapter_cache[rawid] = (mtime_ns, chapters)
            _chapter_cache.move_to_end(rawid)
            while len(_chapter_cache) > _CACHE_SIZE:
                _chapter_cache.popitem(last=False)

    sample = "".join(ch.body for ch in chapters[:3])[:2000]
    pattern = chapter_patterns.get(rawid)
    return ResolvedNovel(
        id=rawid,
        url=rawid,
        title=path.stem,
        author="",
        category="",
        tags=[],
        synopsis="",
        chapters=chapters,
        kind="text",
        language=detect_language(sample),
        chapter_mode="custom" if pattern else _chapter_mode(chapters, rawid),
        chapter_pattern=pattern,
        chapter_examples=chapter_patterns.get_examples(rawid),
        record=None,
    )


def _chapter_mode(chapters: list[Chapter], key: str) -> str:
    if chapter_patterns.sections_only(key):
        return "sections"
    return (
        "fallback"
        if chapters and all(is_section_title(chapter.title) for chapter in chapters)
        else "detected"
    )


def _version_for_target(path: Path | None, record: NovelRecord | None) -> str:
    """Stat-only version token combining file mtime and category metadata mtime."""
    if path is None or not path.is_file():
        return ""
    file_mtime = path.stat().st_mtime_ns
    meta_mtime = 0
    if record is not None and record.category:
        meta_path = category_dir(record.category) / "metadata.jsonl"
        if meta_path.is_file():
            meta_mtime = meta_path.stat().st_mtime_ns
    return f"{file_mtime}:{meta_mtime}"


def file_version(resolved: ResolvedNovel) -> str:
    """Version token for a resolved novel (changes whenever its .txt or metadata changes)."""
    if resolved.record is not None:
        path = local_path(resolved.record)
    else:
        try:
            path = browse.safe_join(resolved.id)
        except ValueError:
            path = None
    return _version_for_target(path, resolved.record)


def quick_version(nid: str) -> str | None:
    """Fast stat-only version lookup for a frontend nid without reading file contents."""
    url = url_for_slug(nid)
    record = record_for_url(url) if url is not None else None
    if record is None:
        cleaned = nid.strip().lstrip("/")
        for rec in _records().values():
            if rec.file == cleaned:
                record = rec
                break
    if record is None and "." in nid.rsplit("/", 1)[-1]:
        url2 = url_for_slug(nid.rsplit(".", 1)[0])
        record = record_for_url(url2) if url2 is not None else None
    if record is not None:
        return _version_for_target(local_path(record), record) or None
    try:
        path = browse.safe_join(nid)
    except ValueError:
        path = None
    if path is not None and path.is_file() and browse.classify(path) == "text":
        return _version_for_target(path, None) or None
    return None


def source_text(resolved: ResolvedNovel) -> str:
    """Return the original book text used to preview a custom heading regex."""
    if resolved.record is not None:
        path = local_path(resolved.record)
    else:
        try:
            path = browse.safe_join(resolved.id)
        except ValueError:
            path = None
    if path is None or not path.is_file():
        return ""
    return read_text_smart(path)


def invalidate(url: str) -> None:
    global _records_cache, _records_mtimes, _slug_cache
    with _cache_lock:
        _chapter_cache.pop(url, None)
    with _records_lock:
        _records_cache = None  # a download added/changed a metadata record
        _records_mtimes = None
        _slug_cache = None


def invalidate_all_chapters() -> None:
    with _cache_lock:
        _chapter_cache.clear()
