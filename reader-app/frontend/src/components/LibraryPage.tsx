import { useEffect, useMemo, useState } from "react";
import { api, type ShelfItem, type SearchItem } from "../api/client";
import { useAuth } from "../store/auth";
import { useDownloads, type DlState } from "../store/downloads";
import { DownloadDialog } from "./DownloadDialog";
import { FileBrowser } from "./FileBrowser";
import { currentRoute, libraryPath, navigate, novelPath, writeUrl } from "../routing";

const isNovelUrl = (s: string) =>
  /^https?:\/\/(www\.)?52shuku\.net\/[^/]+\/.+\.html$/i.test(s.trim());

const CAT_LABEL: Record<string, string> = { gl: "百合", yanqing: "言情" };
const catLabel = (c: string) => CAT_LABEL[c] ?? c;

// The shelf takes ~1s to come back from the backend, so cache the last result
// per user in localStorage and show it instantly, then refresh in the
// background (stale-while-revalidate).
const SHELF_CACHE_PREFIX = "reader:library:shelf:";

function readShelfCache(username: string): ShelfItem[] {
  try {
    const raw = localStorage.getItem(SHELF_CACHE_PREFIX + username);
    const parsed = raw ? JSON.parse(raw) : null;
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function writeShelfCache(username: string, items: ShelfItem[]) {
  try {
    localStorage.setItem(SHELF_CACHE_PREFIX + username, JSON.stringify(items));
  } catch {
    /* quota or private mode — the network fetch still works, just no cache */
  }
}

function pct(position: number, total: number | null): number {
  if (!total) return 0;
  return Math.min(100, Math.round(((position + 1) / total) * 100));
}

// Fetch a downloadable file and save it through a temporary anchor. The blob
// carries the auth header (a plain <a href> can't), so downloads stay logged-in.
async function saveDoc(item: { id: string; title: string }) {
  const blob = await api.downloadFile(item.id);
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = item.id.split("/").pop() || item.title;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

// A card for a shelf novel whose file isn't here yet. Shows live page progress
// while downloading (with a × to cancel it), an error with dismiss on failure,
// or a Download/retry button when there's no active download (e.g. after a
// reload).
function DownloadingCard({
  item,
  title,
  dl,
  onRetry,
  onDismiss,
  onCancel,
}: {
  item?: ShelfItem; // full metadata for a shelf-backed download (author, tags, synopsis)
  title?: string; // fallback name when there's no shelf item yet
  dl?: DlState;
  onRetry?: () => void;
  onDismiss?: () => void;
  onCancel?: () => void; // stop a queued/running download and drop the novel
}) {
  const running = dl?.status === "queued" || dl?.status === "running";
  const errored = dl?.status === "error";
  const pctDone = dl && dl.total > 0 ? Math.round((dl.done / dl.total) * 100) : 0;
  const name = item?.title ?? title ?? dl?.title ?? "";
  const tags = item?.tags ?? [];
  return (
    <div className="lib-card-wrap">
      <div className={`lib-card is-downloading${errored ? " is-error" : ""}`}>
        <div className="lib-card-head">
          <h3 className="lib-card-title">{name}</h3>
          {item && (item.author || item.category) && (
            <span className="lib-card-author">
              {item.author || "—"}
              {item.category ? ` · ${catLabel(item.category)}` : ""}
            </span>
          )}
        </div>
        {item?.synopsis && <p className="lib-card-synopsis">{item.synopsis}</p>}
        {tags.length > 0 && (
          <div className="lib-card-tags">
            {tags.slice(0, 4).map((t) => (
              <span key={t} className="lib-tag">{t}</span>
            ))}
          </div>
        )}
        {running ? (
          <div className="lib-card-foot">
            <span className="lib-bar" aria-hidden>
              <span className="lib-bar-fill" style={{ width: `${pctDone}%` }} />
            </span>
            <span className="lib-card-meta">
              {dl?.total ? `Downloading… ${dl.done}/${dl.total}` : "Queued…"}
            </span>
          </div>
        ) : (
          <div className="lib-card-foot lib-card-dl-idle">
            <span className="lib-card-meta">{errored ? dl?.error : "Tap to download this novel."}</span>
            {onRetry && (
              <button className="result-download" onClick={onRetry}>
                {errored ? "Retry" : "Download"}
              </button>
            )}
          </div>
        )}
      </div>
      {(running ? onCancel : onDismiss) && (
        <button
          className="lib-card-remove"
          onClick={running ? onCancel : onDismiss}
          aria-label={running ? "Cancel download" : "Remove"}
          title={running ? "Cancel download" : "Remove"}
        >
          <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden>
            <path d="M2.5 2.5l7 7M9.5 2.5l-7 7" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
          </svg>
        </button>
      )}
    </div>
  );
}

function yurifiedLabel(y: NonNullable<ShelfItem["yurified"]>): string {
  if (y.status === "rewriting") {
    return y.total > 0 ? `Yurified · ${y.rewritten}/${y.total}` : "Yurified · Rewriting";
  }
  return "Yurified";
}

// One novel on the shelf. `actions` are the small round buttons in the
// top-right corner (archive / unarchive, remove), shown on hover.
function ShelfCard({
  item,
  onOpen,
  actions,
}: {
  item: ShelfItem;
  onOpen: () => void;
  actions: { label: string; icon: JSX.Element; onClick: () => void }[];
}) {
  const yuri = item.yurified ?? null;
  const visibleTags = (item.tags ?? []).filter(
    (t) => !(yuri && t.toLowerCase() === "yurified"),
  );
  return (
    <div className="lib-card-wrap">
      <button className="lib-card" onClick={() => onOpen()}>
        <div className="lib-card-head">
          <h3 className="lib-card-title">{item.title}</h3>
          <span className="lib-card-author">
            {item.author || (item.kind === "doc" ? "Document" : "—")}
            {item.category ? ` · ${catLabel(item.category)}` : ""}
            {item.language === "en" ? " · EN" : ""}
          </span>
        </div>
        {item.synopsis && <p className="lib-card-synopsis">{item.synopsis}</p>}
        {(yuri || visibleTags.length > 0) && (
          <div className="lib-card-tags">
            {yuri && (
              <span
                className={`lib-tag lib-tag-yurified${yuri.status === "rewriting" ? " is-rewriting" : ""}`}
              >
                {yurifiedLabel(yuri)}
              </span>
            )}
            {visibleTags.slice(0, yuri ? 3 : 4).map((t) => (
              <span key={t} className="lib-tag">{t}</span>
            ))}
          </div>
        )}
        <div className="lib-card-foot">
          {item.kind === "doc" ? (
            <span className="lib-card-meta">Download file</span>
          ) : (
            <>
              <span className="lib-bar" aria-hidden>
                <span className="lib-bar-fill" style={{ width: `${pct(item.position, item.total)}%` }} />
              </span>
              <span className="lib-card-meta">
                ch {item.position + 1}{item.total ? `/${item.total}` : ""} · {pct(item.position, item.total)}%
              </span>
            </>
          )}
        </div>
      </button>
      <div className="lib-card-actions">
        {actions.map((action) => (
          <button
            key={action.label}
            className="lib-card-remove"
            onClick={action.onClick}
            aria-label={action.label}
            title={action.label}
          >
            {action.icon}
          </button>
        ))}
      </div>
    </div>
  );
}

const ICON_REMOVE = (
  <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden>
    <path d="M2.5 2.5l7 7M9.5 2.5l-7 7" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
  </svg>
);
// A box with a lid: into the archive / back out (arrow flips).
const archiveIcon = (out: boolean) => (
  <svg width="12" height="12" viewBox="0 0 12 12" aria-hidden fill="none" stroke="currentColor" strokeWidth="1.2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="1.5" y="2" width="9" height="2.5" rx="0.5" />
    <path d="M2.5 4.5v5h7v-5" />
    <path d={out ? "M6 8.5V5.8M4.8 7L6 5.8 7.2 7" : "M6 5.8v2.7M4.8 7.3L6 8.5l1.2-1.2"} />
  </svg>
);

const ICON_FOLDER = (
  <svg width="13" height="13" viewBox="0 0 12 12" aria-hidden fill="none" stroke="currentColor" strokeWidth="1.2" strokeLinejoin="round">
    <path d="M1.5 3a.5.5 0 0 1 .5-.5h2.6l1 1.1H10a.5.5 0 0 1 .5.5v5.4a.5.5 0 0 1-.5.5H2a.5.5 0 0 1-.5-.5z" />
  </svg>
);

// A large overlay for the Library's side tools (file browser, archive). Escape
// closes it, unless a dialog of its own (upload, rename…) is open on top.
function LibraryModal({
  label,
  title,
  onClose,
  children,
}: {
  label: string;
  title: string;
  onClose: () => void;
  children: React.ReactNode;
}) {
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && document.querySelectorAll(".modal-layer").length === 1) onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="modal-layer" role="dialog" aria-modal="true" aria-label={title}>
      <button className="modal-scrim" onClick={onClose} aria-label="Close" />
      <section className="modal-card lib-modal">
        <div className="modal-head">
          <div>
            <div className="section-label">{label}</div>
            <h2 className="modal-title">{title}</h2>
          </div>
          <button className="modal-close" onClick={onClose} aria-label="Close">×</button>
        </div>
        <div className="lib-modal-body">{children}</div>
      </section>
    </div>
  );
}

export function LibraryPage() {
  const user = useAuth((s) => s.user);
  const ready = useAuth((s) => s.ready);
  const downloads = useDownloads((s) => s.map);
  const startDownload = useDownloads((s) => s.start);
  const clearDownload = useDownloads((s) => s.clear);
  const cancelDownload = useDownloads((s) => s.cancel);

  const [shelf, setShelf] = useState<ShelfItem[]>(() =>
    user ? readShelfCache(user.username) : [],
  );
  const route = currentRoute();
  const initialBrowsePath = route.page === "library" ? route.path : "";
  const [query, setQuery] = useState(route.page === "library" ? route.q : "");
  const [results, setResults] = useState<SearchItem[]>([]);
  const [searching, setSearching] = useState(false);
  const [browseOpen, setBrowseOpen] = useState(!!initialBrowsePath);
  const [archiveOpen, setArchiveOpen] = useState(false);

  const refreshShelf = () => {
    if (!user) {
      setShelf([]);
      return;
    }
    // Paint the cached shelf immediately, then reconcile with the server.
    setShelf(readShelfCache(user.username));
    api
      .shelf()
      .then((items) => {
        setShelf(items);
        writeShelfCache(user.username, items);
      })
      .catch(() => {});
  };
  useEffect(refreshShelf, [user]);

  // Re-fetch the shelf whenever a download changes phase (a novel is added on
  // start, and flips to downloaded when it finishes). Keyed on statuses only, so
  // per-page progress ticks don't spam the network.
  const dlSignature = Object.values(downloads)
    .map((d) => `${d.url}:${d.status}`)
    .sort()
    .join("|");
  useEffect(() => {
    if (user) refreshShelf();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dlSignature]);

  // Silently refresh shelf progress while any yurified novel on the shelf is rewriting.
  const hasRewritingYuri = shelf.some((it) => it.yurified?.status === "rewriting");
  useEffect(() => {
    if (!user || !hasRewritingYuri) return;
    let alive = true;
    const poll = () => {
      if (document.hidden) return;
      api
        .shelf()
        .then((items) => {
          if (!alive) return;
          setShelf(items);
          writeShelfCache(user.username, items);
        })
        .catch(() => {});
    };
    const timer = window.setInterval(poll, 30_000);
    const onVisibility = () => {
      if (!document.hidden) poll();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      alive = false;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [user, hasRewritingYuri]);

  const removeItem = (item: ShelfItem) => {
    setShelf((cur) => cur.filter((it) => it.id !== item.id)); // optimistic
    api
      .removeFromShelf(item.id)
      .then((items) => {
        setShelf(items);
        if (user) writeShelfCache(user.username, items);
      })
      .catch(refreshShelf);
  };

  // Archived novels keep their progress and settings; they just leave the main
  // list for the collapsible Archive below it.
  const active = shelf.filter((it) => !it.archived);
  const archived = shelf.filter((it) => it.archived);

  const archiveItem = (item: ShelfItem, archive: boolean) => {
    setShelf((cur) => cur.map((it) => (it.id === item.id ? { ...it, archived: archive } : it))); // optimistic
    api
      .archiveShelfItem(item.id, archive)
      .then((items) => {
        setShelf(items);
        if (user) writeShelfCache(user.username, items);
      })
      .catch(refreshShelf);
  };

  const openItem = (item: ShelfItem) => {
    if (item.kind === "doc") saveDoc(item).catch(() => {});
    else navigate(novelPath(item.id));
  };

  const pastedUrl = useMemo(() => (isNovelUrl(query) ? query.trim() : null), [query]);

  useEffect(() => {
    const q = query.trim();
    if (!q || pastedUrl) {
      setResults([]);
      return;
    }
    let alive = true;
    setSearching(true);
    const handle = window.setTimeout(() => {
      api
        .search(q)
        .then((r) => alive && setResults(r))
        .catch(() => alive && setResults([]))
        .finally(() => alive && setSearching(false));
    }, 250);
    return () => {
      alive = false;
      window.clearTimeout(handle);
    };
  }, [query, pastedUrl]);

  // Downloads with no shelf card yet (the brief gap before the first refresh).
  const shelfUrls = new Set(shelf.map((s) => s.url));
  const orphanDownloads = Object.values(downloads).filter(
    (d) => d.status !== "done" && !shelfUrls.has(d.url),
  );

  return (
    <div className="library">
      <header className="lib-hero">
        <span className="seal-glyph small" aria-hidden>读</span>
        <h1 className="lib-title">Library</h1>
        <p className="lib-sub">
          Your shelf of novels. Search the catalogue, browse your files, or paste
          a 52shuku link to download something new.
        </p>
        <div className="lib-search-wrap">
          <input
            className="lib-search"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              writeUrl(libraryPath(e.target.value));
            }}
            placeholder="Search titles, or paste a 52shuku link…"
            spellCheck={false}
            autoComplete="off"
          />
        </div>
      </header>

      {pastedUrl && user && (
        <div className="lib-panel">
          <DownloadDialog
            url={pastedUrl}
            onDone={(nid) => {
              setQuery("");
              writeUrl(libraryPath());
              refreshShelf();
              navigate(novelPath(nid));
            }}
          />
        </div>
      )}
      {pastedUrl && !user && (
        <div className="lib-panel">
          <div className="login-note">Log in from the account button to download this novel.</div>
        </div>
      )}

      {!pastedUrl && query.trim() && (
        <section className="lib-section">
          <div className="dsc-section-label">{searching ? "Searching…" : "Results"}</div>
          <ul className="lib-results">
            {results.map((r) => {
              const dl = downloads[r.url];
              const running = dl?.status === "queued" || dl?.status === "running";
              const downloaded = r.downloaded || dl?.status === "done";
              return (
                <li key={r.nid} className={`lib-result${!downloaded && !running ? " is-faded" : ""}`}>
                  <button
                    className="lib-result-main"
                    disabled={!downloaded}
                    onClick={() => downloaded && navigate(novelPath(r.slug ?? dl?.slug ?? r.nid))}
                    title={downloaded ? "" : "Not downloaded yet"}
                  >
                    <span className="lib-result-title">{r.title}</span>
                    <span className="lib-result-meta">
                      {r.author || "—"}
                      {r.category ? ` · ${catLabel(r.category)}` : ""}
                      {running && (
                        <em className="tag-meta">
                          {" · "}
                          {dl?.total ? `downloading ${dl.done}/${dl.total}` : "downloading…"}
                        </em>
                      )}
                      {!downloaded && !running && <em className="tag-meta"> · metadata only</em>}
                    </span>
                  </button>
                  {!downloaded && (
                    <button
                      className="result-download"
                      disabled={!user || running}
                      title={user ? "Download this novel" : "Log in to download"}
                      onClick={() => startDownload(r.url)}
                    >
                      {running ? "Downloading…" : "Download"}
                    </button>
                  )}
                </li>
              );
            })}
            {!searching && results.length === 0 && <li className="empty">No matches.</li>}
          </ul>
        </section>
      )}

      {!query.trim() && (
        <section className="lib-section">
          <div className="lib-shelf-head">
            <div className="dsc-section-label">Your library</div>
            <div className="lib-tools">
              <button className="lib-tool" onClick={() => setBrowseOpen(true)}>
                {ICON_FOLDER}
                Browse files
              </button>
              <button className="lib-tool" onClick={() => setArchiveOpen(true)}>
                {archiveIcon(false)}
                Archive
                {archived.length > 0 && <span className="lib-tool-count">{archived.length}</span>}
              </button>
            </div>
          </div>
          {active.length === 0 && orphanDownloads.length === 0 ? (
            <div className="dsc-note dsc-idle">
              {!ready
                ? " " /* auth still restoring — don't flash the logged-out prompt */
                : user
                ? "Nothing yet. Browse your files above, search, or find something on Discover."
                : "Log in from the account button to keep a library."}
            </div>
          ) : (
            <div className="lib-grid">
              {orphanDownloads.map((d) => (
                <DownloadingCard
                  key={d.url}
                  title={d.title}
                  dl={d}
                  onRetry={() => startDownload(d.url)}
                  onDismiss={() => clearDownload(d.url)}
                  onCancel={() => void cancelDownload(d.url)}
                />
              ))}
              {active.map((r) => {
                const dl = downloads[r.url];
                if (!r.downloaded) {
                  return (
                    <DownloadingCard
                      key={r.id}
                      item={r}
                      dl={dl}
                      onRetry={() => startDownload(r.url)}
                      onDismiss={() => {
                        clearDownload(r.url);
                        removeItem(r);
                      }}
                      onCancel={() => {
                        // The server drops the shelf entry as part of cancelling.
                        setShelf((cur) => cur.filter((it) => it.id !== r.id));
                        cancelDownload(r.url).finally(refreshShelf);
                      }}
                    />
                  );
                }
                return (
                  <ShelfCard
                    key={r.id}
                    item={r}
                    onOpen={() => openItem(r)}
                    actions={[
                      { label: "Move to archive", icon: archiveIcon(false), onClick: () => archiveItem(r, true) },
                      { label: "Remove from library", icon: ICON_REMOVE, onClick: () => removeItem(r) },
                    ]}
                  />
                );
              })}
            </div>
          )}
        </section>
      )}

      {browseOpen && (
        <LibraryModal
          label="Library"
          title="Browse files"
          onClose={() => {
            setBrowseOpen(false);
            writeUrl(libraryPath()); // drop the folder the browser left in the URL
          }}
        >
          <FileBrowser initialPath={initialBrowsePath} onChange={refreshShelf} />
        </LibraryModal>
      )}

      {archiveOpen && (
        <LibraryModal label="Library" title="Archive" onClose={() => setArchiveOpen(false)}>
          {archived.length === 0 ? (
            <div className="dsc-note dsc-idle">
              Nothing archived. Use the box button on a library card to move a novel here;
              its progress and settings stay as they are.
            </div>
          ) : (
            <div className="lib-grid">
              {archived.map((r) => (
                <ShelfCard
                  key={r.id}
                  item={r}
                  onOpen={() => openItem(r)}
                  actions={[
                    { label: "Move back to library", icon: archiveIcon(true), onClick: () => archiveItem(r, false) },
                    { label: "Remove from library", icon: ICON_REMOVE, onClick: () => removeItem(r) },
                  ]}
                />
              ))}
            </div>
          )}
        </LibraryModal>
      )}
    </div>
  );
}
