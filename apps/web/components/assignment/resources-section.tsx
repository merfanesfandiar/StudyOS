"use client";

import { ChangeEvent, useState } from "react";
import { api } from "@/lib/api";
import { errorMessage } from "@/lib/error-message";
import { formatFileSize } from "@/lib/format";
import type { MessageKey } from "@/lib/i18n/messages";
import type { IngestionJob } from "@/lib/memory-types";
import type { AssignmentSpecification, Document } from "@/lib/types";
import { usePreferences } from "@/components/preferences-provider";
import { Alert } from "@/components/ui";

const INGESTION_POLL_MS = 1500;
const INGESTION_POLL_ATTEMPTS = 40;
const TERMINAL_INGESTION = new Set(["READY", "PARTIAL", "UNSUPPORTED", "FAILED"]);

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Poll a queued ingestion job without an unbounded spinner.
 *
 * Recursion keeps every observed job immutable, so React sees a fresh value on
 * each update instead of a reassigned local. The attempt cap turns a stuck
 * worker into a visible status rather than a request that never settles.
 */
async function pollIngestion(
  documentId: string,
  remaining: number,
  onUpdate: (job: IngestionJob) => void,
): Promise<void> {
  if (remaining <= 0) return;
  await sleep(INGESTION_POLL_MS);
  const [latest] = await api.documentIngestion(documentId, 1);
  if (!latest) return;
  onUpdate(latest);
  if (!TERMINAL_INGESTION.has(latest.status)) {
    await pollIngestion(documentId, remaining - 1, onUpdate);
  }
}

/** Uploaded evidence. StudyOS stores and serves it; it does not interpret it. */
export function ResourcesSection({
  specification,
  onChanged,
}: {
  specification: AssignmentSpecification;
  onChanged: () => Promise<void>;
}) {
  const [pending, setPending] = useState<string | null>(null);
  // The caught value and the key for its fallback are kept together, so the
  // message is chosen at render time from the catalogue rather than at catch
  // time. Catching a non-ApiError here means something below the API layer
  // broke, and each operation has its own way of saying so.
  const [failure, setFailure] = useState<{ caught: unknown; key: MessageKey } | null>(null);
  const [notice, setNotice] = useState("");
  // The latest ingestion attempt for a document, kept only after the student
  // explicitly triggers indexing. Nothing is indexed automatically on upload.
  const [jobs, setJobs] = useState<Record<string, IngestionJob>>({});
  const { t, formatDate } = usePreferences();
  const { resources, assignment } = specification;

  const error = failure ? errorMessage(failure.caught, t, failure.key) : "";

  async function upload(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    if (!file) return;
    setPending("upload");
    setFailure(null);
    setNotice("");
    try {
      await api.uploadDocument(assignment.id, file);
      setNotice(t("resources.uploaded", { name: file.name }));
      await onChanged();
    } catch (caught) {
      setFailure({ caught, key: "resources.uploadFailed" });
    } finally {
      event.target.value = "";
      setPending(null);
    }
  }

  async function download(item: Document) {
    setFailure(null);
    try {
      await api.downloadDocument(item.id, item.filename);
    } catch (caught) {
      setFailure({ caught, key: "resources.downloadFailed" });
    }
  }

  async function index(item: Document) {
    setPending(item.id);
    setFailure(null);
    setNotice("");
    try {
      const first = await api.ingestDocument(item.id);
      setJobs((previous) => ({ ...previous, [item.id]: first }));
      if (!TERMINAL_INGESTION.has(first.status)) {
        await pollIngestion(item.id, INGESTION_POLL_ATTEMPTS, (latest) => {
          setJobs((previous) => ({ ...previous, [item.id]: latest }));
        });
      }
    } catch (caught) {
      setFailure({ caught, key: "resources.indexFailed" });
    } finally {
      setPending(null);
    }
  }

  async function remove(item: Document) {
    if (!window.confirm(t("resources.deleteConfirm", { name: item.filename }))) return;
    setPending(item.id);
    setFailure(null);
    setNotice("");
    try {
      await api.deleteDocument(item.id);
      setNotice(t("resources.deleted", { name: item.filename }));
      await onChanged();
    } catch (caught) {
      setFailure({ caught, key: "resources.deleteFailed" });
    } finally {
      setPending(null);
    }
  }

  return (
    <section className="card p-6" data-testid="resources-section" id="resources">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2 className="section-title">{t("resources.title")}</h2>
          <p className="mt-1 text-sm text-[var(--color-ink-subtle)]">
            {t("resources.description")}
          </p>
        </div>
        <span className="rounded-full bg-[var(--color-surface-sunken)] px-2.5 py-1 text-xs font-bold text-[var(--color-ink-muted)]">
          {resources.length}
        </span>
      </div>

      {error ? (
        <div className="mt-4">
          <Alert>{error}</Alert>
        </div>
      ) : null}
      {notice ? (
        <div className="mt-4">
          <Alert tone="success">{notice}</Alert>
        </div>
      ) : null}

      <div className="mt-5 space-y-3">
        {resources.map((item) => (
          <article
            className="flex items-center justify-between gap-3 rounded-xl border border-[var(--color-line)] p-4"
            data-testid="document-item"
            key={item.id}
          >
            <div className="min-w-0">
              <p className="truncate font-semibold text-[var(--color-ink)]">{item.filename}</p>
              <p className="mt-1 text-xs text-[var(--color-ink-subtle)]">
                {formatFileSize(item.size)} · {item.mime_type} · {formatDate(item.created_at)}
              </p>
              {jobs[item.id] && (
                <p className="mt-1 text-xs text-[var(--color-ink-muted)]" data-testid="ingestion-status">
                  <span className="font-mono text-[10px]" dir="ltr">
                    {jobs[item.id].status}
                  </span>{" "}
                  ·{" "}
                  {t("resources.indexSummary", {
                    chunks: jobs[item.id].chunk_count,
                    embedded: jobs[item.id].embedded_count,
                  })}
                  {(jobs[item.id].status === "PENDING" ||
                    jobs[item.id].status === "PROCESSING") && (
                    <span className="block text-[10px] text-[var(--color-ink-subtle)]">
                      {t("resources.indexBackground")}
                    </span>
                  )}
                  {jobs[item.id].warning && (
                    <span className="block text-[10px] text-[var(--color-ink-muted)]">
                      {jobs[item.id].warning}
                    </span>
                  )}
                  {jobs[item.id].last_error && (
                    <span className="block text-[10px] text-[var(--color-critical)]">
                      {jobs[item.id].last_error}
                    </span>
                  )}
                </p>
              )}
            </div>
            <div className="flex shrink-0 gap-2">
              <button
                className="btn-ghost"
                disabled={pending === item.id}
                onClick={() => void index(item)}
                type="button"
              >
                {pending === item.id ? t("resources.indexing") : t("resources.index")}
              </button>
              <button
                className="btn-secondary"
                onClick={() => void download(item)}
                type="button"
              >
                {t("resources.download")}
              </button>
              <button
                aria-label={t("resources.deleteNamed", { name: item.filename })}
                className="text-sm font-semibold text-[var(--color-critical)]"
                disabled={pending === item.id}
                onClick={() => void remove(item)}
                type="button"
              >
                {t("action.delete")}
              </button>
            </div>
          </article>
        ))}
        {resources.length === 0 ? (
          <p className="rounded-xl border border-dashed border-[var(--color-line)] p-4 text-sm text-[var(--color-ink-subtle)]">
            {t("resources.empty")}
          </p>
        ) : null}
      </div>

      <label className="btn-secondary mt-5 w-full">
        {pending === "upload" ? t("resources.uploading") : t("resources.upload")}
        <input
          accept=".pdf,.txt,.docx,.md,.zip,.png,.jpg,.jpeg,.py,.js,.jsx,.ts,.tsx,.java,.c,.h,.cpp,.hpp,.cs,.go,.rs,.rb,.php,.swift,.kt,.sql,.html,.css,.scss,.json,.yaml,.yml,.sh,.toml,.xml"
          className="sr-only"
          data-testid="document-upload"
          disabled={pending !== null}
          onChange={(event) => void upload(event)}
          type="file"
        />
      </label>
    </section>
  );
}
