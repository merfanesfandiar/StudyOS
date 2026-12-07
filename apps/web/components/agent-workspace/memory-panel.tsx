"use client";

import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";
import { errorMessage } from "@/lib/error-message";
import type {
  Citation,
  GroundedAnswer,
  IndexStatus,
  MemoryCategory,
  MemoryEntry,
  MemorySourceType,
  RetrievalMode,
  RetrievalResult,
} from "@/lib/memory-types";
import type { Translate } from "@/lib/i18n/translate";

const CATEGORIES: MemoryCategory[] = [
  "STUDENT_PROFILE",
  "COURSE",
  "ASSIGNMENT",
  "EPISODIC",
  "SEMANTIC",
  "PROCEDURAL",
];

const SOURCE_TYPES: MemorySourceType[] = [
  "USER_FACT",
  "SYSTEM_OBSERVATION",
  "LLM_SUMMARY",
  "SOURCE_EVIDENCE",
];

const MODES: RetrievalMode[] = ["HYBRID", "SEMANTIC", "LEXICAL"];

/**
 * Academic memory and retrieval transparency for one assignment.
 *
 * Two deliberate constraints shape this panel:
 *
 * * Memory is a set of records with provenance, not a hidden profile. A model
 *   summary is shown as pending until a person reviews it, and every row can be
 *   edited or deleted from here.
 * * An answer is only shown as grounded when the API returned citations that
 *   resolve to stored chunks. When the backend abstains, the panel shows the
 *   abstention and no invented evidence.
 */
export function MemoryPanel({
  t,
  assignmentId,
}: {
  t: Translate;
  assignmentId: string;
}) {
  const [memories, setMemories] = useState<MemoryEntry[]>([]);
  const [index, setIndex] = useState<IndexStatus | null>(null);
  const [memoryError, setMemoryError] = useState("");
  const [loading, setLoading] = useState(true);

  const [query, setQuery] = useState("");
  const [mode, setMode] = useState<RetrievalMode>("HYBRID");
  const [external, setExternal] = useState(false);
  const [retrievalError, setRetrievalError] = useState("");
  const [retrievalBusy, setRetrievalBusy] = useState<"search" | "answer" | null>(null);
  const [hits, setHits] = useState<RetrievalResult | null>(null);
  const [answer, setAnswer] = useState<GroundedAnswer | null>(null);
  const [resolved, setResolved] = useState<Record<string, string>>({});
  const [citationError, setCitationError] = useState("");

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingValue, setEditingValue] = useState("");
  const [busyId, setBusyId] = useState<string | null>(null);

  const [adding, setAdding] = useState(false);
  const [draftCategory, setDraftCategory] = useState<MemoryCategory>("ASSIGNMENT");
  const [draftSource, setDraftSource] = useState<MemorySourceType>("USER_FACT");
  const [draftKey, setDraftKey] = useState("");
  const [draftValue, setDraftValue] = useState("");
  const [draftConsent, setDraftConsent] = useState(false);
  const [createError, setCreateError] = useState("");

  const loadMemories = useCallback(async () => {
    const page = await api.memories({
      assignment_id: assignmentId,
      include_expired: true,
      page_size: 50,
    });
    setMemories(page.items);
  }, [assignmentId]);

  useEffect(() => {
    let active = true;
    Promise.all([api.memories({
      assignment_id: assignmentId,
      include_expired: true,
      page_size: 50,
    }), api.retrievalIndexStatus()]).then(
      ([page, status]) => {
        if (!active) return;
        setMemories(page.items);
        setIndex(status);
        setMemoryError("");
        setLoading(false);
      },
      (caught: unknown) => {
        if (!active) return;
        setMemoryError(errorMessage(caught, t, "workspace.memory.loadFailed"));
        setLoading(false);
      },
    );
    return () => {
      active = false;
    };
  }, [assignmentId, t]);

  async function createEntry() {
    setBusyId("create");
    setCreateError("");
    try {
      await api.createMemory({
        category: draftCategory,
        key: draftKey,
        value: draftValue,
        source_type: draftSource,
        assignment_id: assignmentId,
        consent_granted: draftConsent,
      });
      setDraftKey("");
      setDraftValue("");
      setDraftConsent(false);
      setAdding(false);
      await loadMemories();
    } catch (caught) {
      setCreateError(errorMessage(caught, t, "workspace.memory.createFailed"));
    } finally {
      setBusyId(null);
    }
  }

  async function saveEdit(entry: MemoryEntry) {
    setBusyId(entry.id);
    setMemoryError("");
    try {
      await api.updateMemory(entry.id, { value: editingValue });
      setEditingId(null);
      await loadMemories();
    } catch (caught) {
      setMemoryError(errorMessage(caught, t, "workspace.memory.updateFailed"));
    } finally {
      setBusyId(null);
    }
  }

  async function review(entry: MemoryEntry, status: "APPROVED" | "REJECTED") {
    setBusyId(entry.id);
    setMemoryError("");
    try {
      await api.reviewMemory(entry.id, status);
      await loadMemories();
    } catch (caught) {
      setMemoryError(errorMessage(caught, t, "workspace.memory.reviewFailed"));
    } finally {
      setBusyId(null);
    }
  }

  async function remove(entry: MemoryEntry) {
    setBusyId(entry.id);
    setMemoryError("");
    try {
      await api.deleteMemory(entry.id);
      await loadMemories();
    } catch (caught) {
      setMemoryError(errorMessage(caught, t, "workspace.memory.deleteFailed"));
    } finally {
      setBusyId(null);
    }
  }

  async function runRetrieval(kind: "search" | "answer") {
    if (!query.trim()) return;
    setRetrievalBusy(kind);
    setRetrievalError("");
    setCitationError("");
    setHits(null);
    setAnswer(null);
    setResolved({});
    try {
      if (kind === "search") {
        setHits(await api.retrievalSearch(assignmentId, { query, mode }));
      } else {
        setAnswer(
          await api.retrievalAnswer(assignmentId, {
            query,
            mode,
            include_external_knowledge: external,
          }),
        );
      }
    } catch (caught) {
      setRetrievalError(errorMessage(caught, t, "workspace.memory.retrievalFailed"));
    } finally {
      setRetrievalBusy(null);
    }
  }

  async function openCitation(citation: Citation) {
    setCitationError("");
    try {
      const detail = await api.citation(citation.chunk_id);
      setResolved((previous) => ({ ...previous, [citation.chunk_id]: detail.content }));
    } catch (caught) {
      setCitationError(errorMessage(caught, t, "workspace.memory.citationFailed"));
    }
  }

  const currentMemories = memories.filter((entry) => entry.review_status !== "SUPERSEDED");

  return (
    <section className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm font-semibold">{t("workspace.memory.title")}</h3>
        {index && (
          <span className="text-[10px] text-[var(--color-ink-subtle)]" dir="ltr">
            {t("workspace.memory.indexCounts", {
              chunks: index.chunks,
              current: index.embedded_current,
              stale: index.embedded_stale,
            })}
          </span>
        )}
      </div>

      {/* Retrieval ---------------------------------------------------------- */}
      <div className="rounded-[var(--radius-card)] border border-[var(--color-line)] p-2">
        <label className="block text-xs font-medium" htmlFor="memory-query">
          {t("workspace.memory.askLabel")}
        </label>
        <input
          id="memory-query"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder={t("workspace.memory.askPlaceholder")}
          className="mt-1 w-full rounded-md border border-[var(--color-line)] bg-transparent px-2 py-1 text-sm"
        />
        <div className="mt-1.5 flex flex-wrap items-center gap-2 text-xs">
          <label className="flex items-center gap-1">
            <span>{t("workspace.memory.mode")}</span>
            <select
              value={mode}
              onChange={(event) => setMode(event.target.value as RetrievalMode)}
              className="rounded border border-[var(--color-line)] bg-transparent px-1 py-0.5"
            >
              {MODES.map((item) => (
                <option key={item} value={item}>
                  {item}
                </option>
              ))}
            </select>
          </label>
          <label className="flex items-center gap-1">
            <input
              type="checkbox"
              checked={external}
              onChange={(event) => setExternal(event.target.checked)}
            />
            <span>{t("workspace.memory.allowExternal")}</span>
          </label>
          <button
            type="button"
            onClick={() => void runRetrieval("search")}
            disabled={retrievalBusy !== null || !query.trim()}
            className="btn-ghost px-2 py-0.5"
          >
            {retrievalBusy === "search"
              ? t("workspace.memory.searching")
              : t("workspace.memory.search")}
          </button>
          <button
            type="button"
            onClick={() => void runRetrieval("answer")}
            disabled={retrievalBusy !== null || !query.trim()}
            className="btn-primary px-2 py-0.5"
          >
            {retrievalBusy === "answer"
              ? t("workspace.memory.answering")
              : t("workspace.memory.answer")}
          </button>
        </div>

        {retrievalError && (
          <p className="mt-2 text-xs text-[var(--color-critical)]" role="alert">
            {retrievalError}
          </p>
        )}

        {hits && (
          <div className="mt-2 space-y-1">
            <p className="text-[10px] text-[var(--color-ink-subtle)]">
              {hits.abstained
                ? t("workspace.memory.nothingFound")
                : t("workspace.memory.hitCount", { count: hits.results.length })}
            </p>
            <ul className="space-y-1">
              {hits.results.map((hit) => (
                <li key={hit.chunk_id} className="rounded bg-[var(--color-surface-sunken)] px-2 py-1">
                  <p className="flex items-baseline justify-between gap-2 text-xs">
                    <span className="truncate font-medium">{hit.filename}</span>
                    <span className="shrink-0 text-[10px] text-[var(--color-ink-subtle)]" dir="ltr">
                      {hit.locator}
                    </span>
                  </p>
                  <p className="mt-0.5 line-clamp-2 text-xs text-[var(--color-ink-muted)]">
                    {hit.quote}
                  </p>
                  <p className="mt-0.5 text-[10px] text-[var(--color-ink-subtle)]" dir="ltr">
                    {t("workspace.memory.scoreLine", {
                      score: hit.score.toFixed(3),
                      semantic: hit.semantic_score === null ? "—" : hit.semantic_score.toFixed(3),
                      lexical: hit.lexical_score === null ? "—" : hit.lexical_score.toFixed(3),
                    })}
                  </p>
                </li>
              ))}
            </ul>
          </div>
        )}

        {answer && (
          <div className="mt-2 rounded bg-[var(--color-surface-sunken)] p-2">
            <p className="text-[10px] uppercase tracking-wide text-[var(--color-ink-subtle)]">
              {answer.grounded
                ? t("workspace.memory.grounded")
                : answer.abstained
                  ? t("workspace.memory.abstained")
                  : t("workspace.memory.ungrounded")}
            </p>
            {/* Model output is untrusted text: rendered as text, never HTML. */}
            <p className="mt-1 whitespace-pre-wrap text-sm">{answer.answer}</p>
            {answer.external_knowledge && (
              <p className="mt-1 text-xs text-[var(--color-warning)]">
                {t("workspace.memory.externalNotice")}
              </p>
            )}
            {answer.citations.length > 0 && (
              <ul className="mt-2 space-y-1">
                {answer.citations.map((citation) => (
                  <li key={`${citation.chunk_id}-${citation.number}`}>
                    <button
                      type="button"
                      onClick={() => void openCitation(citation)}
                      className="w-full rounded border border-[var(--color-line)] px-2 py-1 text-start text-xs hover:bg-[var(--color-surface)]"
                    >
                      <span className="font-medium">
                        [{citation.number}] {citation.filename}
                      </span>
                      <span className="ms-1 text-[10px] text-[var(--color-ink-subtle)]" dir="ltr">
                        {citation.locator}
                      </span>
                      <span className="mt-0.5 block line-clamp-2 text-[var(--color-ink-muted)]">
                        {citation.quote}
                      </span>
                    </button>
                    {resolved[citation.chunk_id] && (
                      <div className="mt-1 rounded bg-[var(--color-surface)] p-2">
                        <p className="whitespace-pre-wrap text-xs">{resolved[citation.chunk_id]}</p>
                        <button
                          type="button"
                          onClick={() =>
                            void api.downloadDocument(citation.document_id, citation.filename)
                          }
                          className="btn-ghost mt-1 px-2 py-0.5 text-[10px]"
                        >
                          {t("workspace.context.download")}
                        </button>
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            )}
            {citationError && <p className="mt-1 text-xs text-[var(--color-critical)]">{citationError}</p>}
            {answer.warnings.length > 0 && (
              <ul className="mt-1 space-y-0.5 text-[10px] text-[var(--color-ink-subtle)]">
                {answer.warnings.map((warning, position) => (
                  <li key={`${warning}-${position}`}>{warning}</li>
                ))}
              </ul>
            )}
            <p className="mt-1 text-[10px] text-[var(--color-ink-subtle)]" dir="ltr">
              {t("workspace.memory.tokens", {
                used: answer.used_tokens,
                budget: answer.budget,
              })}
              {answer.model ? ` · ${answer.model}` : ""} · {answer.prompt_version}
            </p>
          </div>
        )}
      </div>

      {/* Memory entries ----------------------------------------------------- */}
      <div>
        <div className="flex items-center justify-between gap-2">
          <p className="text-xs font-medium">{t("workspace.memory.entries")}</p>
          <button
            type="button"
            onClick={() => setAdding((open) => !open)}
            className="btn-ghost px-2 py-0.5 text-xs"
          >
            {adding ? t("action.cancel") : t("workspace.memory.add")}
          </button>
        </div>

        {adding && (
          <div className="mt-1 space-y-1 rounded border border-dashed border-[var(--color-line)] p-2">
            <div className="flex flex-wrap gap-1">
              <select
                value={draftCategory}
                onChange={(event) => setDraftCategory(event.target.value as MemoryCategory)}
                className="rounded border border-[var(--color-line)] bg-transparent px-1 py-0.5 text-xs"
                aria-label={t("workspace.memory.category")}
              >
                {CATEGORIES.map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </select>
              <select
                value={draftSource}
                onChange={(event) => setDraftSource(event.target.value as MemorySourceType)}
                className="rounded border border-[var(--color-line)] bg-transparent px-1 py-0.5 text-xs"
                aria-label={t("workspace.memory.source")}
              >
                {SOURCE_TYPES.map((item) => (
                  <option key={item} value={item}>
                    {item}
                  </option>
                ))}
              </select>
            </div>
            <input
              value={draftKey}
              onChange={(event) => setDraftKey(event.target.value)}
              placeholder={t("workspace.memory.key")}
              className="w-full rounded border border-[var(--color-line)] bg-transparent px-2 py-1 text-xs"
            />
            <textarea
              value={draftValue}
              onChange={(event) => setDraftValue(event.target.value)}
              placeholder={t("workspace.memory.value")}
              rows={2}
              className="w-full rounded border border-[var(--color-line)] bg-transparent px-2 py-1 text-xs"
            />
            <label className="flex items-start gap-1 text-[10px] text-[var(--color-ink-muted)]">
              <input
                type="checkbox"
                checked={draftConsent}
                onChange={(event) => setDraftConsent(event.target.checked)}
                className="mt-0.5"
              />
              <span>{t("workspace.memory.consent")}</span>
            </label>
            {createError && <p className="text-xs text-[var(--color-critical)]">{createError}</p>}
            <button
              type="button"
              onClick={() => void createEntry()}
              disabled={busyId === "create" || !draftKey.trim() || !draftValue.trim()}
              className="btn-primary px-2 py-0.5 text-xs"
            >
              {t("action.save")}
            </button>
          </div>
        )}

        {memoryError && (
          <p className="mt-1 text-xs text-[var(--color-critical)]" role="alert">
            {memoryError}
          </p>
        )}
        {loading && <p className="mt-1 text-xs text-[var(--color-ink-muted)]">{t("action.loading")}</p>}
        {!loading && currentMemories.length === 0 && (
          <p className="mt-1 text-xs text-[var(--color-ink-muted)]">{t("workspace.memory.empty")}</p>
        )}
        <ul className="mt-1 space-y-1">
          {currentMemories.map((entry) => (
            <li key={entry.id} className="rounded border border-[var(--color-line)] px-2 py-1">
              <div className="flex items-start justify-between gap-2">
                <div className="min-w-0">
                  <p className="truncate text-xs font-medium">
                    {entry.key}{" "}
                    <span className="font-normal text-[10px] text-[var(--color-ink-subtle)]" dir="ltr">
                      {entry.category} · {entry.source_type} · {entry.review_status}
                    </span>
                  </p>
                  {editingId === entry.id ? (
                    <div className="mt-1 space-y-1">
                      <textarea
                        value={editingValue}
                        onChange={(event) => setEditingValue(event.target.value)}
                        rows={2}
                        className="w-full rounded border border-[var(--color-line)] bg-transparent px-2 py-1 text-xs"
                      />
                      <div className="flex gap-1">
                        <button
                          type="button"
                          onClick={() => void saveEdit(entry)}
                          disabled={busyId === entry.id}
                          className="btn-primary px-2 py-0.5 text-[10px]"
                        >
                          {t("action.save")}
                        </button>
                        <button
                          type="button"
                          onClick={() => setEditingId(null)}
                          className="btn-ghost px-2 py-0.5 text-[10px]"
                        >
                          {t("action.cancel")}
                        </button>
                      </div>
                    </div>
                  ) : (
                    <p className="mt-0.5 text-xs text-[var(--color-ink-muted)]">{entry.value}</p>
                  )}
                  {entry.sensitivity === "SENSITIVE" && (
                    <p className="mt-0.5 text-[10px] text-[var(--color-warning)]">
                      {t("workspace.memory.sensitive")}
                    </p>
                  )}
                  {entry.warnings.map((warning, position) => (
                    <p
                      key={`${warning}-${position}`}
                      className="mt-0.5 text-[10px] text-[var(--color-ink-subtle)]"
                    >
                      {warning}
                    </p>
                  ))}
                </div>
                <div className="flex shrink-0 flex-col gap-1 text-[10px]">
                  {entry.review_status === "PENDING" && (
                    <>
                      <button
                        type="button"
                        onClick={() => void review(entry, "APPROVED")}
                        disabled={busyId === entry.id}
                        className="btn-primary px-1.5 py-0.5"
                      >
                        {t("workspace.memory.approve")}
                      </button>
                      <button
                        type="button"
                        onClick={() => void review(entry, "REJECTED")}
                        disabled={busyId === entry.id}
                        className="btn-ghost px-1.5 py-0.5"
                      >
                        {t("workspace.memory.reject")}
                      </button>
                    </>
                  )}
                  {editingId !== entry.id && (
                    <button
                      type="button"
                      onClick={() => {
                        setEditingId(entry.id);
                        setEditingValue(entry.value);
                      }}
                      className="btn-ghost px-1.5 py-0.5"
                    >
                      {t("action.edit")}
                    </button>
                  )}
                  <button
                    type="button"
                    onClick={() => void remove(entry)}
                    disabled={busyId === entry.id}
                    className="btn-danger px-1.5 py-0.5"
                  >
                    {t("action.delete")}
                  </button>
                </div>
              </div>
            </li>
          ))}
        </ul>
        <p className="mt-1 text-[10px] text-[var(--color-ink-subtle)]">
          {t("workspace.memory.retentionNote")}
        </p>
      </div>
    </section>
  );
}
