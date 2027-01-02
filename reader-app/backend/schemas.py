"""Pydantic response models for the reader API."""
from __future__ import annotations

from pydantic import BaseModel


class RegisterIn(BaseModel):
    username: str
    password: str


class LoginIn(BaseModel):
    username: str
    password: str


class UserOut(BaseModel):
    username: str
    created: str = ""


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class ReadingItem(BaseModel):
    url: str
    nid: str
    slug: str | None = None
    title: str
    author: str = ""
    category: str = ""
    position: int = 0
    line: int | None = None
    total: int | None = None
    updated: str = ""
    tags: list[str] = []
    synopsis: str = ""


class YurifiedInfo(BaseModel):
    status: str  # "rewriting" | "complete"
    rewritten: int = 0
    total: int = 0
    tier: str = ""
    original_slug: str | None = None
    original_title: str = ""


class ShelfItem(BaseModel):
    id: str  # route id: metadata slug or raw browse path
    title: str
    author: str = ""
    category: str = ""
    kind: str = "novel"  # "novel" | "text" | "doc"
    language: str = "zh"
    downloaded: bool = True  # False while a novel is still downloading
    url: str = ""  # progress/download key (52shuku url or browse path)
    position: int = 0
    total: int | None = None
    updated: str = ""  # last read; "" if never opened
    added: str = ""
    tags: list[str] = []
    synopsis: str = ""
    archived: bool = False  # in the Archive rather than the main Library list
    yurified: YurifiedInfo | None = None


class ArchiveIn(BaseModel):
    id: str
    archived: bool = True


class SearchItem(BaseModel):
    url: str
    nid: str
    slug: str | None = None
    title: str
    author: str = ""
    category: str = ""
    downloaded: bool = False
    chapter_count: int | None = None


class BrowseEntry(BaseModel):
    name: str
    path: str  # browse-root-relative posix path
    kind: str  # "dir" | "text" | "doc" | "other"
    size: int | None = None
    managed: bool = False  # admins may rename/delete it (uploads subtree only)


class BrowseListing(BaseModel):
    path: str  # "" at the root
    parent: str | None = None  # None at the root; "" means the root is the parent
    entries: list[BrowseEntry]


class ChapterStub(BaseModel):
    index: int
    title: str
    words: int = 0


class Token(BaseModel):
    t: str
    py: str | None = None


class NovelDetail(BaseModel):
    url: str
    nid: str
    slug: str
    title: str
    author: str = ""
    category: str = ""
    tags: list[str] = []
    synopsis: str = ""
    synopsis_tokens: list[Token] = []
    downloaded: bool = True
    total: int
    total_words: int = 0
    position: int = 0
    line: int | None = None
    anchor_version: int = 2
    chapters: list[ChapterStub]
    kind: str = "novel"  # "novel" = metadata-backed, "text" = raw browsed file
    language: str = "zh"  # "zh" | "en" — drives pinyin/ruby on the client
    chapter_mode: str = "detected"  # "detected" | "fallback" | "custom" | "sections"
    chapter_pattern: str | None = None
    chapter_examples: list[str] = []
    # Browse-relative path of the source .txt, when it can be downloaded.
    download_path: str | None = None
    yurified: YurifiedInfo | None = None
    version: str = ""


class NovelChaptersOut(BaseModel):
    changed: bool = True
    version: str = ""
    total: int = 0
    total_words: int = 0
    chapters: list[ChapterStub] = []
    yurified: YurifiedInfo | None = None


class ChapterContent(BaseModel):
    index: int
    title: str
    total: int
    words: int = 0
    tokens: list[Token]
    prev: int | None = None
    next: int | None = None


class JoinLinesOut(BaseModel):
    ok: bool
    joins: int          # sentences rejoined
    splits: int         # bad merges from an earlier run undone
    chapters: int       # chapter count after the rewrite (should be unchanged)
    backup: str | None  # where the untouched original was kept, if one was made


class SimplifyOut(BaseModel):
    ok: bool
    converted: int      # traditional characters rewritten
    chapters: int       # chapter count after the rewrite (should be unchanged)
    backup: str | None  # where the untouched original was kept, if one was made


class RenameIn(BaseModel):
    path: str      # browse-relative path of the file to rename
    name: str      # new file name (not a path); the extension is kept


class FileMetaIn(BaseModel):
    path: str  # browse path of an uploads .txt
    title: str
    author: str = ""
    tags: list[str] = []
    synopsis: str = ""
    status: str = ""


class FileMetaOut(FileMetaIn):
    indexed: bool  # False: no record yet, so these are guesses from the file


class FileOpOut(BaseModel):
    ok: bool
    path: str          # where the file ended up ("" when it was deleted)
    indexed: bool      # whether an uploads metadata record moved with it


class ProgressIn(BaseModel):
    position: int
    line: int | None = None  # null page top; v2 stores a stable character offset
    anchor_version: int = 2
    reset: bool = False  # force the bookmark to (position, line), even backward


class ProgressOut(BaseModel):
    ok: bool
    position: int
    line: int | None = None
    anchor_version: int = 2
    updated: str


class BookmarkIn(BaseModel):
    chapter: int
    line: int | None = None  # null = the top of the chapter
    chapter_title: str = ""
    excerpt: str = ""  # a few words of the bookmarked line, to recognise it by


class BookmarkOut(BaseModel):
    id: str
    chapter: int
    chapter_title: str = ""
    line: int | None = None
    excerpt: str = ""
    created: str = ""


class ChapterPatternPreviewIn(BaseModel):
    sample: str = ""
    pattern: str = ""


class ChapterPatternIn(BaseModel):
    pattern: str
    sample: str = ""


class ChapterPatternOut(BaseModel):
    pattern: str
    matches: int
    chapters: int = 0
    examples: list[str] = []
    selected_chapter: int = 0


class DefineEntry(BaseModel):
    pinyin: str
    defs: list[str]


class PerChar(BaseModel):
    char: str
    pinyin: str
    defs: list[str]


class DefineOut(BaseModel):
    word: str
    entries: list[DefineEntry]
    perChar: list[PerChar]
