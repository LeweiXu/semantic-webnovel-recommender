"""Reader app backend.

A thin local FastAPI server that reuses the existing webnovel/recsys packages
for all file access (chapters, library, progress, downloads) and adds offline
pinyin + dictionary annotation. Run inside the ~/venvs/recsys venv so the
editable `webnovel`/`recsys`/`scraper` imports resolve.
"""
from __future__ import annotations

import os
import threading
from collections import OrderedDict
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from scripts.repo_paths import UPLOADS_CATEGORY
from webnovel.library import (
    count_words, join_wrapped_lines, list_library, local_path, read_text_smart,
)

import admin_jobs
import annotate
import auth
import backup
import browse
import chapter_patterns
import dictionary
import download_manager
import novels
import recommend_api
import upload_api
import user_bookmarks
import user_library
import user_progress
import user_settings
from auth import current_user, optional_user, require_admin
from ids import nid_decode, nid_encode
from schemas import (
    ArchiveIn, BookmarkIn, BookmarkOut, BrowseListing, ChapterPatternIn, ChapterPatternOut,
    ChapterPatternPreviewIn, ChapterStub, DefineOut, JoinLinesOut, NovelChaptersOut, NovelDetail,
    FileMetaIn, FileMetaOut, FileOpOut, ProgressIn, ProgressOut, ReadingItem, RenameIn, SearchItem,
    ShelfItem, SimplifyOut, YurifiedInfo,
)

app = FastAPI(title="Webnovel Reader", version="1.0")
app.include_router(auth.router)
app.include_router(admin_jobs.router)

# Always retain local development origins and add configured production origins.
_cors_origins = ["http://localhost:5173", "http://127.0.0.1:5173"]
_cors_origins.extend(
    origin.strip()
    for origin in os.environ.get("NOVEL_CORS_ORIGINS", "").split(",")
    if origin.strip()
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(dict.fromkeys(_cors_origins)),
    allow_methods=["*"],
    allow_headers=["Authorization", "Content-Type"],
)

FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"


class SPAStaticFiles(StaticFiles):
    """Serve index.html for client-side routes such as /reader/<nid>."""

    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code != 404:
                raise
            return await super().get_response("index.html", scope)

# How many uploaded files one search may surface, so they stay visible without
# pushing the catalogue off the page.
MAX_FILE_HITS = 8

# Annotated chapters are pure functions of their text, so cache the token lists
# (segmentation + pinyin) to make re-scrolling and revisits instant.
_ANNO_CACHE_SIZE = 60
_anno_cache: "OrderedDict[tuple[str, int, int], list]" = OrderedDict()
_anno_lock = threading.Lock()


@app.on_event("startup")
def _warm() -> None:
    # Pay jieba's model load + pypinyin's first-call cost once at startup so the
    # first real chapter isn't slow.
    annotate.tokenize("预热分词与拼音。")
    # Push anything a restart cut off before its backup timer fired.
    backup.schedule()


def _annotated_tokens(nid: str, idx: int, body: str) -> list[dict]:
    # Include the body in the cache identity: applying a shared chapter regex
    # can change which text lives at a given chapter index.
    key = (nid, idx, hash(body))
    with _anno_lock:
        cached = _anno_cache.get(key)
        if cached is not None:
            _anno_cache.move_to_end(key)
            return cached
    tokens = annotate.tokenize(body)
    with _anno_lock:
        _anno_cache[key] = tokens
        _anno_cache.move_to_end(key)
        while len(_anno_cache) > _ANNO_CACHE_SIZE:
            _anno_cache.popitem(last=False)
    return tokens


# ── Library ──────────────────────────────────────────────────────────────────

@app.get("/api/library/reading", response_model=list[ReadingItem])
def reading(username: str = Depends(current_user)) -> list[ReadingItem]:
    records = novels.all_records()
    items: list[ReadingItem] = []
    for url, entry in user_progress.all_progress(username).items():
        record = records.get(url)
        # Raw file-explorer novels aren't in the store and key progress by their
        # browse path (not an http url); route them by that path via ``slug``.
        raw_id = url if record is None and not url.startswith(("http://", "https://")) else None
        items.append(ReadingItem(
            url=url,
            nid=nid_encode(url),
            slug=novels.slug_for(record) or raw_id,
            title=entry.get("title") or (record.title if record else url),
            author=record.author if record else "",
            category=record.category if record else "",
            position=int(entry.get("position", 0)),
            line=int(entry["line"]) if entry.get("line") is not None else None,
            total=entry.get("total"),
            updated=entry.get("updated", ""),
            tags=list(record.tags[:8]) if record else [],
            synopsis=(record.synopsis or "") if record else "",
        ))
    return items


@app.get("/api/library/search", response_model=list[SearchItem])
def search(q: str = Query(default=""), limit: int = Query(default=30, le=100)) -> list[SearchItem]:
    results = list_library(query=q, limit=limit)
    items = [
        SearchItem(
            url=r.url,
            nid=nid_encode(r.url),
            slug=novels.slug_for(r) if r.downloaded else None,
            title=r.title,
            author=r.author,
            category=r.category,
            downloaded=r.downloaded,
            chapter_count=r.chapter_count,
        )
        for r in results
    ]
    # Most uploaded files were never indexed, so the catalogue search above
    # can't see them. Match them on filename and skip any the records already
    # cover, so an indexed upload doesn't show up twice.
    indexed = {r.file for r in novels.all_records().values() if r.file}
    files = []
    for hit in browse.search(q, limit=min(limit, MAX_FILE_HITS)):
        if hit["path"] in indexed:
            continue
        files.append(SearchItem(
            url=hit["path"],
            nid=nid_encode(hit["path"]),
            # The browse path is the route id for a file with no record.
            slug=hit["path"] if hit["kind"] == "text" else None,
            title=Path(hit["name"]).stem,
            category=UPLOADS_CATEGORY,
            downloaded=True,
        ))
    # Your own files lead. The catalogue runs to tens of thousands of records
    # and would otherwise fill the page before an upload ever got a place; the
    # cap above keeps them from crowding it out in the other direction.
    return (files + items)[:limit]


# ── Personal library (the explicit shelf) ────────────────────────────────────

def _describe_shelf_id(id: str) -> dict | None:
    """Resolve a shelf id to {id, url, title, kind, language}, or None.

    Handles metadata slugs, raw .txt paths, and downloadable docs (epub/pdf/
    docx), which aren't readable but can still live on the shelf.
    """
    resolved = novels.resolve_slug(id) or novels.resolve_path(id)
    if resolved is not None:
        return {
            "id": resolved.id, "url": resolved.url, "title": resolved.title,
            "kind": resolved.kind, "language": resolved.language,
        }
    try:
        path = browse.safe_join(id)
    except ValueError:
        return None
    if path.is_file() and browse.classify(path) == "doc":
        return {"id": id, "url": id, "title": path.stem, "kind": "doc", "language": ""}
    return None


def _shelf_id_for_url(url: str, records: dict) -> str | None:
    """The route id (slug or raw path) a progress url maps to, or None if it
    can't be addressed (e.g. a downloaded-then-removed metadata record)."""
    record = records.get(url)
    if record is not None:
        return novels.slug_for(record)
    if not url.startswith(("http://", "https://")):
        return url  # raw file-explorer novel keyed by its browse path
    return None


def _yurified_info(record, records, resolved=None) -> YurifiedInfo | None:
    """Build YurifiedInfo for a record under uploads/Yurified/, resolving the
    matching non-yurified original by exact filename."""
    if record is None:
        return None
    is_yuri_file = (record.file or "").lower().startswith("uploads/yurified/")
    if not (isinstance(record.yurified, dict) or is_yuri_file):
        return None
    stored = record.yurified if isinstance(record.yurified, dict) else {}
    orig = novels.find_original_for_yurified(Path(record.file).name, records) if record.file else None
    orig_slug = novels.slug_for(orig) if orig is not None else stored.get("original_slug")
    orig_title = (orig.title if orig is not None else stored.get("original_title", "")) or ""

    if resolved is not None:
        rewritten = novels.body_chapter_count(resolved.chapters)
        total = (
            novels.body_chapter_count(novels.chapters_for(orig.url, orig))
            if orig is not None
            else int(stored.get("total") or rewritten)
        )
    else:
        rewritten = int(stored.get("rewritten") or record.chapter_count or 0)
        total = int(stored.get("total") or (orig.chapter_count if orig and orig.chapter_count else rewritten))

    status = "complete" if (total > 0 and rewritten >= total) else (stored.get("status") or "rewriting")
    if total > 0 and rewritten < total:
        status = "rewriting"
    return YurifiedInfo(
        status=status,
        rewritten=rewritten,
        total=total,
        tier=str(stored.get("tier") or ""),
        original_slug=orig_slug,
        original_title=orig_title,
    )


@app.get("/api/library/shelf", response_model=list[ShelfItem])
def shelf(username: str = Depends(current_user)) -> list[ShelfItem]:
    records = novels.all_records()
    progress = user_progress.all_progress(username)
    lib = user_library.load(username)
    removed = set(lib["removed"])
    archived = set(lib["archived"])

    # The shelf is the explicit library, plus any novel with reading progress
    # that hasn't been explicitly removed (so a reading list is never lost).
    merged: dict[str, dict] = {id: dict(entry) for id, entry in lib["items"].items()}
    for url, prog in progress.items():
        id = _shelf_id_for_url(url, records)
        if id is None or id in removed or id in merged:
            continue
        record = records.get(url)
        merged[id] = {
            "url": url,
            "title": prog.get("title") or (record.title if record else id),
            "kind": "novel" if record else "text",
            "language": "zh",
            "added": prog.get("updated", ""),
        }

    items: list[ShelfItem] = []
    for id, entry in merged.items():
        url = entry.get("url", id)
        record = records.get(url)
        prog = progress.get(url, {})
        kind = entry.get("kind", "novel")
        # A raw file / doc lives on disk already; a "novel" is only usable once
        # its metadata record has a downloaded file (still downloading otherwise).
        downloaded = kind != "novel" or (record is not None and record.downloaded)
        yurified = _yurified_info(record, records)
        total = prog.get("total")
        if record is not None and yurified is not None and record.chapter_count:
            total = record.chapter_count
        items.append(ShelfItem(
            id=id,
            title=entry.get("title") or (record.title if record else id),
            author=record.author if record else "",
            category=record.category if record else "",
            kind=kind,
            language=entry.get("language", "zh"),
            downloaded=downloaded,
            url=url,
            position=int(prog.get("position", 0)),
            total=total,
            updated=prog.get("updated", ""),
            added=entry.get("added", ""),
            tags=list(record.tags[:8]) if record else [],
            synopsis=(record.synopsis or "") if record else "",
            archived=id in archived,
            yurified=yurified,
        ))
    # Recently read floats to the top, then recently added.
    items.sort(key=lambda it: it.updated or it.added, reverse=True)
    return items


@app.post("/api/library/shelf", response_model=list[ShelfItem])
def add_to_shelf(body: dict, username: str = Depends(current_user)) -> list[ShelfItem]:
    info = _describe_shelf_id(str(body.get("id", "")))
    if info is None:
        raise HTTPException(status_code=404, detail="No such novel")
    user_library.add(
        username, info["id"], url=info["url"], title=info["title"],
        kind=info["kind"], language=info["language"],
        unarchive=True,  # adding by hand means "I want this in my library"
    )
    return shelf(username)


@app.put("/api/library/shelf/archive", response_model=list[ShelfItem])
def archive_shelf_item(body: ArchiveIn, username: str = Depends(current_user)) -> list[ShelfItem]:
    """Move a novel into the Archive (or back out). Progress and settings stay."""
    user_library.set_archived(username, body.id, body.archived)
    return shelf(username)


@app.delete("/api/library/shelf", response_model=list[ShelfItem])
def remove_from_shelf(id: str = Query(...), username: str = Depends(current_user)) -> list[ShelfItem]:
    user_library.remove(username, id)
    return shelf(username)


@app.get("/api/file/download")
def file_download(path: str = Query(...), _username: str = Depends(current_user)):
    try:
        target = browse.safe_join(path)
    except ValueError:
        raise HTTPException(status_code=404, detail="No such file")
    # "text" (.txt) as well as "doc": the reader offers the source .txt of a
    # novel for download, and the file explorer offers it per row.
    if not target.is_file() or browse.classify(target) not in ("doc", "text"):
        raise HTTPException(status_code=404, detail="No such file")
    return FileResponse(target, filename=target.name)


@app.post("/api/file/rename", response_model=FileOpOut)
def file_rename(body: RenameIn, _username: str = Depends(require_admin)) -> FileOpOut:
    """Rename a file in the uploads folder. Admin-only: it edits the library."""
    try:
        destination = browse.rename(body.path, body.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not rename the file") from exc
    indexed = upload_api.resync_record(body.path, destination)
    novels.invalidate_chapters(body.path, destination)
    backup.schedule()
    return FileOpOut(ok=True, path=destination, indexed=indexed)


def _managed_txt(path: str) -> Path:
    """An uploads .txt the admin may edit, or HTTP 400/404."""
    try:
        target = browse.safe_join(path)
        browse.assert_managed(target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not target.is_file() or browse.classify(target) != "text":
        raise HTTPException(status_code=404, detail="No such text file")
    return target


@app.get("/api/file/meta", response_model=FileMetaOut)
def file_meta(path: str = Query(...), _username: str = Depends(require_admin)) -> FileMetaOut:
    """A file's editable details (title, author, tags…). Admin-only."""
    return FileMetaOut(**upload_api.get_meta(path, _managed_txt(path)))


@app.put("/api/file/meta", response_model=FileMetaOut)
def save_file_meta(body: FileMetaIn, _username: str = Depends(require_admin)) -> FileMetaOut:
    """Save a file's details, creating its library record if it has none."""
    target = _managed_txt(body.path)
    try:
        meta = upload_api.set_meta(
            body.path, target, title=body.title, author=body.author,
            tags=body.tags, synopsis=body.synopsis, status=body.status,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return FileMetaOut(**meta)


@app.delete("/api/file", response_model=FileOpOut)
def file_delete(path: str = Query(...), _username: str = Depends(require_admin)) -> FileOpOut:
    """Delete a file from the uploads folder. Admin-only, and not undoable."""
    try:
        browse.delete(path)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not delete the file") from exc
    indexed = upload_api.resync_record(path, None)
    novels.invalidate_chapters(path)
    backup.schedule()
    return FileOpOut(ok=True, path="", indexed=indexed)


def _download_path(resolved) -> str | None:
    """Browse-relative path of a novel's .txt, or None if it can't be served.

    Downloads go through /api/file/download, which only serves paths under the
    browse root. A metadata novel's file normally lives there (the browse root
    defaults to library/), but not if NOVEL_BROWSE_DIR points elsewhere.
    """
    if resolved.record is not None:
        target = local_path(resolved.record)
    else:
        try:
            target = browse.safe_join(resolved.id)
        except ValueError:
            return None
    if target is None or not target.is_file():
        return None
    try:
        return target.resolve().relative_to(browse.BROWSE_DIR).as_posix()
    except ValueError:
        return None


# ── File explorer ────────────────────────────────────────────────────────────

@app.get("/api/browse", response_model=BrowseListing)
def browse_dir(path: str = Query(default="")) -> BrowseListing:
    try:
        return BrowseListing(**browse.list_dir(path))
    except ValueError:
        raise HTTPException(status_code=404, detail="No such folder")


# ── Upload a .txt into library/uploads/ (any logged-in user) ─────────────────

def _require_txt(file: UploadFile) -> None:
    if not (file.filename or "").lower().endswith(".txt"):
        raise HTTPException(status_code=400, detail="Only .txt files can be uploaded")


@app.post("/api/upload/detect")
async def upload_detect(
    file: UploadFile = File(...), _username: str = Depends(current_user)
) -> dict:
    _require_txt(file)
    return upload_api.detect(file.filename, await file.read())


@app.post("/api/upload")
async def upload_save(
    file: UploadFile = File(...),
    title: str = Form(...),
    author: str = Form(""),
    tags: str = Form(""),  # comma-separated
    synopsis: str = Form(""),
    status: str = Form(""),
    folder: str = Form(""),  # browse path of the folder to upload into
    _username: str = Depends(current_user),
) -> dict:
    _require_txt(file)
    raw = await file.read()
    return upload_api.save(
        file.filename, raw,
        title=title, author=author,
        tags=[t.strip() for t in tags.split(",") if t.strip()],
        synopsis=synopsis, status=status,
        subdir=_upload_subdir(folder),
    )


def _upload_subdir(folder: str) -> str:
    """The uploads/ subfolder for a browse path; anything outside uploads/ means
    the uploads root, since that's the only place uploads can go."""
    if not folder:
        return ""
    try:
        target = browse.safe_join(folder)
        root = browse.safe_join(UPLOADS_CATEGORY)
    except ValueError:
        return ""
    if target != root and root not in target.parents:
        return ""
    if target.exists() and not target.is_dir():
        raise HTTPException(status_code=400, detail="Upload folder is not a folder")
    return target.relative_to(root).as_posix() if target != root else ""


# ── Novel + chapters ─────────────────────────────────────────────────────────

def _resolve_or_404(nid: str):
    # ``nid`` is the frontend id, resolved in order of specificity:
    #  1. a "<category>/<stem>" metadata slug (downloaded 52shuku novels),
    #  2. a raw browse path like "GL/foo.txt" (the file explorer), or
    #  3. a legacy base64 url id (keeps old shared links working; no "/").
    resolved = novels.resolve_slug(nid)
    # A browse path to a metadata-backed file (e.g. "uploads/foo.txt" or
    # "uploads/Yurify/foo.txt") carries the extension and optional subfolder.
    # Match its record before falling back to a bare record-less read.
    if resolved is None:
        resolved = novels.resolve_file(nid)
    if resolved is None and "." in nid.rsplit("/", 1)[-1]:
        resolved = novels.resolve_slug(nid.rsplit(".", 1)[0])
    if resolved is None:
        resolved = novels.resolve_path(nid)
    if resolved is None and "/" not in nid:
        try:
            url = nid_decode(nid)
        except Exception:
            raise HTTPException(status_code=400, detail="Bad novel id")
        resolved = novels.resolve(url)
    if resolved is None:
        raise HTTPException(status_code=404, detail="Novel not downloaded")
    return resolved


def _plain_tokens(body: str) -> list[dict]:
    """Untokenized tokens for non-Chinese text: whole lines, no pinyin, with the
    "\\n" paragraph-break tokens the reader splits on. Skips jieba/pypinyin."""
    tokens: list[dict] = []
    for i, line in enumerate(body.split("\n")):
        if i:
            tokens.append({"t": "\n", "py": None})
        if line:
            tokens.append({"t": line, "py": None})
    return tokens


def _pattern_result(resolved, pattern: str) -> ChapterPatternOut:
    source = novels.source_text(resolved)
    matches = chapter_patterns.matches(pattern, source)
    if len(matches) < 2:
        raise HTTPException(
            status_code=422,
            detail="That regex matches fewer than two chapter headings in this book",
        )
    if len(matches) > 10_000:
        raise HTTPException(
            status_code=422,
            detail="That regex matches too many lines; make it more specific",
        )
    return ChapterPatternOut(
        pattern=pattern,
        matches=len(matches),
        examples=matches[:5],
    )


# Chapter and progress are declared before the catch-all detail route below,
# because the ``{nid:path}`` converter is greedy and would otherwise swallow the
# ``/chapter/{idx}`` and ``/progress`` suffixes.
@app.get("/api/novel/{nid:path}/chapters", response_model=NovelChaptersOut)
def novel_chapters(nid: str, since: str = Query(default="")) -> NovelChaptersOut:
    """Lightweight chapter-list and yurified-progress refresh for live reading.

    When ``since`` matches the current file/metadata mtime token, short-circuits
    with ``changed=False`` without reading or parsing the book text.
    """
    if since:
        current_version = novels.quick_version(nid)
        if current_version and current_version == since:
            return NovelChaptersOut(changed=False, version=current_version)
    resolved = _resolve_or_404(nid)
    version = novels.file_version(resolved)
    if since and version and since == version:
        return NovelChaptersOut(changed=False, version=version)
    chapter_words = [count_words(c.body, resolved.language) for c in resolved.chapters]
    return NovelChaptersOut(
        changed=True,
        version=version,
        total=len(resolved.chapters),
        total_words=sum(chapter_words),
        chapters=[
            ChapterStub(index=i, title=c.title, words=chapter_words[i])
            for i, c in enumerate(resolved.chapters)
        ],
        yurified=_yurified_info(resolved.record, novels.all_records(), resolved=resolved),
    )


@app.get("/api/novel/{nid:path}/chapter/{idx}")
def chapter(nid: str, idx: int, annotate_flag: int = Query(default=1, alias="annotate")) -> JSONResponse:
    resolved = _resolve_or_404(nid)
    total = len(resolved.chapters)
    if not (0 <= idx < total):
        raise HTTPException(status_code=404, detail="Chapter out of range")
    ch = resolved.chapters[idx]
    if annotate_flag and resolved.language != "en":
        tokens = _annotated_tokens(resolved.url, idx, ch.body)  # already [{t, py}] dicts
    elif resolved.language == "en":
        # English text has no pinyin/word-lookup; skip jieba and keep paragraphs.
        tokens = _plain_tokens(ch.body)
    else:
        tokens = [{"t": ch.body, "py": None}]
    # Return the token dicts directly; validating 2k+ token models per chapter
    # is pure overhead on a hot path. Shape matches ChapterContent.
    return JSONResponse({
        "index": idx,
        "title": ch.title,
        "total": total,
        "words": count_words(ch.body, resolved.language),
        "tokens": tokens,
        "prev": idx - 1 if idx > 0 else None,
        "next": idx + 1 if idx + 1 < total else None,
    })


@app.post(
    "/api/novel/{nid:path}/chapter-pattern/preview",
    response_model=ChapterPatternOut,
)
def preview_chapter_pattern(
    nid: str,
    body: ChapterPatternPreviewIn,
    _username: str = Depends(current_user),
) -> ChapterPatternOut:
    resolved = _resolve_or_404(nid)
    try:
        pattern = chapter_patterns.validate(body.pattern) if body.pattern.strip() else chapter_patterns.infer(body.sample)
        return _pattern_result(resolved, pattern)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.put(
    "/api/novel/{nid:path}/chapter-pattern",
    response_model=ChapterPatternOut,
)
def save_chapter_pattern(
    nid: str,
    body: ChapterPatternIn,
    _username: str = Depends(current_user),
) -> ChapterPatternOut:
    resolved = _resolve_or_404(nid)
    try:
        pattern = chapter_patterns.validate(body.pattern)
        result = _pattern_result(resolved, pattern)
        chapter_patterns.set_pattern(
            resolved.url,
            pattern,
            body.sample.splitlines(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    novels.invalidate(resolved.url)
    refreshed = _resolve_or_404(nid)
    result.chapters = len(refreshed.chapters)
    selected = next(
        (line.strip() for line in body.sample.splitlines() if line.strip()),
        "",
    )
    if selected:
        result.selected_chapter = next(
            (
                index
                for index, chapter in enumerate(refreshed.chapters)
                if chapter.title == selected
            ),
            0,
        )
    return result


@app.put(
    "/api/novel/{nid:path}/chapter-sections",
    response_model=ChapterPatternOut,
)
def use_chapter_sections(
    nid: str,
    _username: str = Depends(current_user),
) -> ChapterPatternOut:
    """Ignore chapter headings for this book and show it as 第n节 sections.
    Undone by the DELETE on /chapter-pattern, like a custom regex."""
    resolved = _resolve_or_404(nid)
    chapter_patterns.set_sections(resolved.url)
    novels.invalidate(resolved.url)
    refreshed = _resolve_or_404(nid)
    return ChapterPatternOut(pattern="", matches=0, chapters=len(refreshed.chapters))


@app.delete(
    "/api/novel/{nid:path}/chapter-pattern",
    response_model=ChapterPatternOut,
)
def delete_chapter_pattern(
    nid: str,
    _username: str = Depends(current_user),
) -> ChapterPatternOut:
    resolved = _resolve_or_404(nid)
    old = resolved.chapter_pattern or ""
    chapter_patterns.remove(resolved.url)
    novels.invalidate(resolved.url)
    refreshed = _resolve_or_404(nid)
    return ChapterPatternOut(
        pattern="",
        matches=0,
        chapters=len(refreshed.chapters),
        examples=[old] if old else [],
    )


@app.get("/api/admin/chapter-patterns")
def list_global_chapter_patterns(
    _admin: str = Depends(require_admin),
) -> list[dict]:
    return chapter_patterns.list_globals()


@app.post("/api/admin/chapter-patterns")
def add_global_chapter_pattern(
    body: dict,
    _admin: str = Depends(require_admin),
) -> dict:
    try:
        result = chapter_patterns.save_global(
            label=str(body.get("label", "")),
            pattern=str(body.get("pattern", "")),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    novels.invalidate_all_chapters()
    return result


@app.put("/api/admin/chapter-patterns/{pattern_id}")
def edit_global_chapter_pattern(
    pattern_id: str,
    body: dict,
    _admin: str = Depends(require_admin),
) -> dict:
    try:
        result = chapter_patterns.save_global(
            pattern_id=pattern_id,
            label=str(body.get("label", "")),
            pattern=str(body.get("pattern", "")),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    novels.invalidate_all_chapters()
    return result


@app.delete("/api/admin/chapter-patterns/{pattern_id}")
def delete_global_chapter_pattern(
    pattern_id: str,
    _admin: str = Depends(require_admin),
) -> dict:
    if not chapter_patterns.remove_global(pattern_id):
        raise HTTPException(status_code=404, detail="Pattern not found")
    novels.invalidate_all_chapters()
    return {"ok": True}


@app.post("/api/novel/{nid:path}/progress", response_model=ProgressOut)
def set_progress(
    nid: str, body: ProgressIn, username: str = Depends(current_user)
) -> ProgressOut:
    resolved = _resolve_or_404(nid)
    total = len(resolved.chapters)
    position = max(0, min(body.position, max(total - 1, 0)))
    line = max(0, body.line) if body.line is not None else None
    entry = user_progress.set_position(
        username, resolved.url, position, line,
        anchor_version=body.anchor_version,
        title=resolved.title, total=total, force=body.reset,
    )
    return ProgressOut(
        ok=True,
        position=int(entry.get("position", 0)),
        line=int(entry["line"]) if entry.get("line") is not None else None,
        anchor_version=int(entry.get("anchor_version", 2)),
        updated=entry.get("updated", ""),
    )


# ── Manual bookmarks (any number per novel, separate from reading progress) ──

@app.get("/api/novel/{nid:path}/bookmarks", response_model=list[BookmarkOut])
def list_bookmarks(nid: str, username: str = Depends(current_user)) -> list[BookmarkOut]:
    resolved = _resolve_or_404(nid)
    return [BookmarkOut(**row) for row in user_bookmarks.list_for(username, resolved.url)]


@app.post("/api/novel/{nid:path}/bookmarks", response_model=list[BookmarkOut])
def add_bookmark(
    nid: str, body: BookmarkIn, username: str = Depends(current_user)
) -> list[BookmarkOut]:
    resolved = _resolve_or_404(nid)
    total = len(resolved.chapters)
    chapter = max(0, min(body.chapter, max(total - 1, 0)))
    # Prefer the real heading over whatever the client sent, so a bookmark can't
    # be labelled with a title the book doesn't have.
    chapter_title = resolved.chapters[chapter].title if chapter < total else ""
    rows = user_bookmarks.add(
        username, resolved.url,
        chapter=chapter,
        line=body.line,
        chapter_title=chapter_title,
        excerpt=body.excerpt,
        title=resolved.title,
    )
    return [BookmarkOut(**row) for row in rows]


@app.delete("/api/novel/{nid:path}/bookmarks/{bookmark_id}", response_model=list[BookmarkOut])
def delete_bookmark(
    nid: str, bookmark_id: str, username: str = Depends(current_user)
) -> list[BookmarkOut]:
    resolved = _resolve_or_404(nid)
    rows = user_bookmarks.remove(username, resolved.url, bookmark_id)
    return [BookmarkOut(**row) for row in rows]


@app.post("/api/novel/{nid:path}/join-lines", response_model=JoinLinesOut)
def join_lines(nid: str, _username: str = Depends(require_admin)) -> JoinLinesOut:
    """Rejoin sentences the source hard-wrapped, editing the .txt in place.

    Admin-only, because unlike everything else in the reader this rewrites a
    file in the shared library rather than per-user state.
    """
    resolved = _resolve_or_404(nid)
    relative = _download_path(resolved)
    if relative is None:
        raise HTTPException(status_code=404, detail="No editable .txt for this novel")
    target = browse.safe_join(relative)
    original = read_text_smart(target)
    repaired, joins, splits = join_wrapped_lines(
        original,
        chapter_patterns.get(resolved.url),
        chapter_patterns.effective_patterns(),
    )
    backup_name = None
    if joins or splits:
        # Keep the untouched original once, as a dotfile so the file explorer
        # (which hides dotfiles) doesn't list it. Never overwrite an existing
        # one: a second run would otherwise replace the true original with an
        # already-edited copy.
        backup = target.with_name(f".{target.name}.bak")
        if not backup.exists():
            backup.write_text(original, encoding="utf-8")
        backup_name = backup.name
        # Write beside the target and swap, so a failure can't truncate the book.
        staged = target.with_name(f".{target.name}.tmp")
        staged.write_text(repaired, encoding="utf-8")
        os.replace(staged, target)
        novels.invalidate_chapters(resolved.url, resolved.id)
    refreshed = _resolve_or_404(nid)
    return JoinLinesOut(
        ok=True, joins=joins, splits=splits,
        chapters=len(refreshed.chapters), backup=backup_name,
    )


@app.post("/api/novel/{nid:path}/simplify", response_model=SimplifyOut)
def simplify(nid: str, _username: str = Depends(require_admin)) -> SimplifyOut:
    """Rewrite stray traditional characters as simplified, editing the .txt.

    Some downloads carry a scattering of traditional characters through
    otherwise simplified text. Admin-only for the same reason join-lines is: it
    changes a file in the shared library, not per-user state.

    Every replacement is one character for one character, so unlike join-lines
    this cannot move chapter boundaries or invalidate a saved reading anchor.
    """
    resolved = _resolve_or_404(nid)
    relative = _download_path(resolved)
    if relative is None:
        raise HTTPException(status_code=404, detail="No editable .txt for this novel")
    target = browse.safe_join(relative)
    original = read_text_smart(target)
    converted, changed = dictionary.to_simplified(original)
    backup_name = None
    if changed:
        # Same backup convention as join-lines, including never overwriting one,
        # so whichever of the two runs first leaves the pristine original there.
        backup = target.with_name(f".{target.name}.bak")
        if not backup.exists():
            backup.write_text(original, encoding="utf-8")
        backup_name = backup.name
        staged = target.with_name(f".{target.name}.tmp")
        staged.write_text(converted, encoding="utf-8")
        os.replace(staged, target)
        novels.invalidate_chapters(resolved.url, resolved.id)
    refreshed = _resolve_or_404(nid)
    return SimplifyOut(
        ok=True, converted=changed,
        chapters=len(refreshed.chapters), backup=backup_name,
    )


@app.get("/api/novel/{nid:path}", response_model=NovelDetail)
def novel_detail(nid: str, username: str | None = Depends(optional_user)) -> NovelDetail:
    resolved = _resolve_or_404(nid)
    total = len(resolved.chapters)
    # Opening a novel puts it on the shelf (the explicit library is the shelf).
    if username:
        user_library.add(
            username, resolved.id, url=resolved.url, title=resolved.title,
            kind=resolved.kind, language=resolved.language,
        )
    entry = user_progress.get_entry(username, resolved.url) if username else {}
    saved = int(entry.get("position", 0))
    position = min(saved, max(total - 1, 0))
    line = int(entry["line"]) if position == saved and entry.get("line") is not None else None
    # Annotate the synopsis too (pinyin + clickable words). The client only shows
    # it when the reader turns the synopsis-pinyin setting on; cache like chapters.
    # English novels skip annotation entirely.
    synopsis_tokens = (
        _annotated_tokens(resolved.url, -1, resolved.synopsis)
        if resolved.synopsis and resolved.language != "en"
        else []
    )
    chapter_words = [count_words(c.body, resolved.language) for c in resolved.chapters]
    return NovelDetail(
        url=resolved.url,
        nid=nid_encode(resolved.url),
        slug=resolved.id,
        title=resolved.title,
        author=resolved.author,
        category=resolved.category,
        tags=list(resolved.tags[:12]),
        synopsis=resolved.synopsis,
        synopsis_tokens=synopsis_tokens,
        downloaded=True,
        total=total,
        total_words=sum(chapter_words),
        position=position,
        line=line,
        anchor_version=int(entry.get("anchor_version", 1 if line is not None else 2)),
        chapters=[
            ChapterStub(index=i, title=c.title, words=chapter_words[i])
            for i, c in enumerate(resolved.chapters)
        ],
        kind=resolved.kind,
        language=resolved.language,
        chapter_mode=resolved.chapter_mode,
        chapter_pattern=resolved.chapter_pattern,
        chapter_examples=resolved.chapter_examples or [],
        download_path=_download_path(resolved),
        yurified=_yurified_info(resolved.record, novels.all_records(), resolved=resolved),
        version=novels.file_version(resolved),
    )


# ── Per-user settings (stored alongside progress) ────────────────────────────

@app.get("/api/settings")
def get_settings(username: str = Depends(current_user)) -> dict:
    return user_settings.get(username)


@app.put("/api/settings")
def put_settings(body: dict, username: str = Depends(current_user)) -> dict:
    return user_settings.put(username, body)


# ── Recommender (Discover page, bundled demo corpus) ─────────────────────────

@app.get("/api/discover/map")
def discover_map() -> JSONResponse:
    if not recommend_api.available():
        raise HTTPException(status_code=404, detail="Demo corpus not built")
    return JSONResponse(recommend_api.map_points())


@app.get("/api/discover/tags")
def discover_tags(limit: int = Query(default=18, le=60)) -> JSONResponse:
    if not recommend_api.available():
        raise HTTPException(status_code=404, detail="Demo corpus not built")
    return JSONResponse(recommend_api.top_tags(limit))


@app.get("/api/recommend")
def recommend(
    q: str = Query(min_length=1),
    n: int = Query(default=12, le=40),
    category: str | None = Query(default=None),
) -> JSONResponse:
    if not recommend_api.available():
        raise HTTPException(status_code=404, detail="Demo corpus not built")
    try:
        results = recommend_api.query(q, n=n, category=category)
    except Exception:
        # Free-text query needs bge-m3 (torch + sentence-transformers + a first-run
        # model download). The model-free features stay usable, so degrade softly.
        return JSONResponse({
            "results": [],
            "error": "Free-text search needs the bge-m3 model (install the full "
                     "requirements; the first query also downloads the model). "
                     "Meanwhile, click a point on the map or a result's “Similar”.",
        })
    return JSONResponse({"results": results})


@app.get("/api/similar/{nid}")
def similar(
    nid: str,
    n: int = Query(default=12, le=40),
    category: str | None = Query(default=None),
) -> JSONResponse:
    if not recommend_api.available():
        raise HTTPException(status_code=404, detail="Demo corpus not built")
    return JSONResponse(recommend_api.similar(nid, n=n, category=category))


# ── Dictionary ───────────────────────────────────────────────────────────────

@app.get("/api/define", response_model=DefineOut)
def define(response: Response, word: str = Query(min_length=1)) -> DefineOut:
    # The lookup itself is sub-millisecond; a tap costs a round trip to this
    # server and nothing else. CC-CEDICT is vendored and never changes, so let
    # the browser keep answers indefinitely and re-taps cost no network at all.
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return DefineOut(**dictionary.define(word))


# ── Download queue (server-side, survives client reloads) ────────────────────

@app.post("/api/download")
def download(body: dict, username: str = Depends(current_user)) -> dict:
    try:
        return download_manager.enqueue(body.get("url", ""), username)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/download")
def cancel_download(url: str = Query(...), username: str = Depends(current_user)) -> dict:
    """Cancel a queued/running download and remove the novel from the shelf."""
    return {"cancelled": download_manager.cancel(url, username)}


@app.get("/api/downloads")
def downloads(username: str = Depends(current_user)) -> list[dict]:
    return download_manager.snapshot(username)


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "dictionary": dictionary.ready()}


# ── Static frontend (production single-port mode) ────────────────────────────
# Mounted last so /api/* always wins. ``check_dir=False`` keeps the route
# registered even when uvicorn starts before the frontend is built; once dist/
# appears, deep-link reloads work without rebuilding the FastAPI route table.
app.mount(
    "/",
    SPAStaticFiles(directory=str(FRONTEND_DIST), html=True, check_dir=False),
    name="frontend",
)
