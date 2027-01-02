import { useEffect, useState } from "react";
import { api, type NovelDetail } from "../api/client";
import { useReader } from "../store/reader";
import { currentRoute, linkProps, novelPath } from "../routing";
import { PagedChapterList } from "./PagedChapterList";
import { formatCount } from "../format";

const CAT_LABEL: Record<string, string> = { gl: "百合", yanqing: "言情" };
const catLabel = (c: string) => CAT_LABEL[c] ?? c;

// The collapsed synopsis shows at most this many characters, then "View full".
const SYNOPSIS_CAP = 250;

// A novel's landing page, in the shape of a 52shuku novel page: title, tags,
// synopsis, and the full chapter list. This is a statically-designed page (its
// own fixed typography, matching the Discover/Library pages) — it deliberately
// does NOT follow the reader's per-user font/pinyin settings.
export function NovelPage() {
  const route = currentRoute();
  const id = route.page === "novel" ? route.id : "";
  const openNovel = useReader((s) => s.openNovel);

  const [novel, setNovel] = useState<NovelDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [synopsisOpen, setSynopsisOpen] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  useEffect(() => {
    if (!id) return;
    let alive = true;
    setNovel(null);
    setError(null);
    api
      .novel(id)
      .then((n) => alive && setNovel(n))
      .catch((e) => alive && setError(e?.message ?? "Could not open novel"));
    return () => {
      alive = false;
    };
  }, [id]);

  // Silently keep chapter list and progress badge fresh while a yurified novel is rewriting.
  const isRewriting = novel?.yurified?.status === "rewriting";
  const novelSlug = novel?.slug ?? "";
  const novelVersion = novel?.version ?? "";
  useEffect(() => {
    if (!isRewriting || !novelSlug) return;
    let alive = true;
    const poll = () => {
      if (document.hidden) return;
      api
        .novelChapters(novelSlug, novelVersion)
        .then((update) => {
          if (!alive || !update.changed) return;
          setNovel((cur) =>
            cur && cur.slug === novelSlug
              ? {
                  ...cur,
                  version: update.version,
                  total: update.total,
                  total_words: update.total_words,
                  chapters: update.chapters,
                  yurified: update.yurified ?? cur.yurified,
                }
              : cur,
          );
        })
        .catch(() => {});
    };
    const timer = window.setInterval(poll, 15_000);
    const onVisibility = () => {
      if (!document.hidden) poll();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      alive = false;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [isRewriting, novelSlug, novelVersion]);

  if (error) return <div className="stage-note">{error}</div>;
  if (!novel) return <div className="stage-note">Opening…</div>;

  const resumeLabel = novel.position > 0 ? `Continue · ch ${novel.position + 1}` : "Start reading";
  const downloadName = `${novel.download_path?.split("/").pop() ?? `${novel.title}.txt`}`;
  const long = novel.synopsis.length > SYNOPSIS_CAP;
  const avgWords = novel.total > 0 ? Math.round(novel.total_words / novel.total) : 0;
  const synopsisText = long && !synopsisOpen
    ? `${novel.synopsis.slice(0, SYNOPSIS_CAP)}…`
    : novel.synopsis;

  const yuri = novel.yurified ?? null;
  const visibleTags = novel.tags.filter(
    (t) => !(yuri && t.toLowerCase() === "yurified"),
  );
  const yuriBadge = yuri
    ? yuri.status === "rewriting"
      ? yuri.total > 0
        ? `Yurified · ${yuri.rewritten}/${yuri.total} chapters rewritten`
        : "Yurified · Rewriting"
      : "Yurified · Complete"
    : null;

  return (
    <div className="scroll-root">
      <div className="novel-page">
        <header className="novel-page-hero">
          <h1 className="novel-page-title">{novel.title}</h1>
          <p className="novel-page-byline">
            {novel.author || "—"}
            {novel.category ? ` · ${catLabel(novel.category)}` : ""}
            {novel.total ? ` · ${novel.total} chapters` : ""}
            {novel.total_words ? ` · ${formatCount(novel.total_words)} words` : ""}
            {avgWords ? ` · ${formatCount(avgWords)} per chapter` : ""}
          </p>
          {(yuriBadge || visibleTags.length > 0) && (
            <div className="novel-page-tags">
              {yuriBadge && (
                <span
                  className={`lib-tag lib-tag-yurified${yuri?.status === "rewriting" ? " is-rewriting" : ""}`}
                >
                  {yuriBadge}
                </span>
              )}
              {visibleTags.map((t) => (
                <span key={t} className="lib-tag">{t}</span>
              ))}
            </div>
          )}
          <div className="novel-page-actions">
            <button className="btn-seal" onClick={() => openNovel(novel.slug)}>
              {resumeLabel}
            </button>
            {yuri?.original_slug && (
              <a className="btn-outline" {...linkProps(novelPath(yuri.original_slug))}>
                Original version
              </a>
            )}
            {novel.download_path && (
              <button
                className="btn-outline"
                onClick={() => {
                  setSaveError(null);
                  api
                    .saveFile(novel.download_path!, downloadName)
                    .catch((e) => setSaveError(e?.message ?? "Download failed"));
                }}
              >
                Download .txt
              </button>
            )}
          </div>
          {saveError && <p className="novel-page-error">{saveError}</p>}
          {/* Raw file-explorer novels key on a path, not a real source url. */}
          {/^https?:\/\//.test(novel.url) && (
            <p className="novel-page-source">
              <a href={novel.url} target="_blank" rel="noopener noreferrer">
                View source page ↗
              </a>
            </p>
          )}
        </header>

        {novel.synopsis && (
          <section className="novel-page-section">
            <div className="dsc-section-label">Synopsis</div>
            <p className="novel-synopsis">{synopsisText}</p>
            {long && (
              <button className="synopsis-toggle" onClick={() => setSynopsisOpen((v) => !v)}>
                {synopsisOpen ? "Show less" : "View full"}
              </button>
            )}
          </section>
        )}

        <section className="novel-page-section">
          <div className="dsc-section-label">Chapters</div>
          <PagedChapterList
            chapters={novel.chapters}
            current={novel.position}
            className="novel-page-toc"
            showWords
            onSelect={(chapter) => openNovel(novel.slug, { chapter, line: null })}
          />
        </section>
      </div>
    </div>
  );
}
