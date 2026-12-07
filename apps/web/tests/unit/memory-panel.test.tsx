import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryPanel } from "@/components/agent-workspace/memory-panel";
import type { Translate } from "@/lib/i18n/translate";
import { renderWithPreferences } from "./render";

const t = ((key: string) => String(key)) as Translate;
const fetchMock = vi.fn<typeof fetch>();

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const memory = {
  id: "m1",
  workspace_id: "w1",
  category: "ASSIGNMENT",
  scope: "ASSIGNMENT",
  key: "citation_style",
  value: "APA 7",
  structured_value: null,
  source_type: "USER_FACT",
  source_ref: null,
  confidence: 1,
  sensitivity: "NORMAL",
  consent_granted: false,
  review_status: "APPROVED",
  course_id: null,
  assignment_id: "a1",
  reviewed_at: new Date().toISOString(),
  superseded_by_id: null,
  expires_at: null,
  created_at: new Date().toISOString(),
  updated_at: new Date().toISOString(),
  warnings: [],
};

const pending = {
  ...memory,
  id: "m2",
  key: "revision_habit",
  value: "Review notes the same evening.",
  source_type: "LLM_SUMMARY",
  review_status: "PENDING",
  warnings: ["Written by a model; waiting for review."],
};

const indexStatus = {
  workspace_id: "w1",
  embedding_identity: { model: "mock", version: "1", dimension: 256 },
  documents_indexed: 1,
  chunks: 4,
  embedded_current: 4,
  embedded_stale: 0,
  chunks_without_current_embedding: 0,
  vector_spaces: [],
  ingestion: { READY: 1 },
};

function answer(overrides: Record<string, unknown> = {}) {
  return {
    query_id: "q1",
    query: "What method was used?",
    answer: "The study used ordinary least squares regression [1].",
    citations: [
      {
        number: 1,
        chunk_id: "c1",
        document_id: "d1",
        filename: "study.md",
        document_version: 1,
        page: null,
        heading: "Methods",
        locator: "section 1",
        quote: "We used ordinary least squares regression.",
        score: 0.9,
      },
    ],
    abstained: false,
    grounded: true,
    external_knowledge: false,
    confidence: 0.8,
    warnings: [],
    used_tokens: 40,
    budget: 2000,
    model: "mock",
    prompt_version: "rag-v1",
    latency_ms: 4,
    ...overrides,
  };
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  fetchMock.mockImplementation((input) => {
    const url = String(input);
    if (url.includes("/retrieval/index-status")) return Promise.resolve(jsonResponse(indexStatus));
    if (url.includes("/retrieval/answer")) return Promise.resolve(jsonResponse(answer()));
    if (url.includes("/retrieval/citations/c1")) {
      return Promise.resolve(
        jsonResponse({
          chunk_id: "c1",
          document_id: "d1",
          filename: "study.md",
          document_version: 1,
          page: null,
          heading: "Methods",
          ordinal: 0,
          locator: "section 1",
          content: "We used ordinary least squares regression.",
          chunker_version: "v1",
          download_url: "/api/v1/documents/d1/download",
        }),
      );
    }
    if (url.includes("/memory?")) {
      return Promise.resolve(
        jsonResponse({ items: [memory, pending], total: 2, page: 1, page_size: 50 }),
      );
    }
    return Promise.resolve(jsonResponse({ error: { message: "not found" } }, 404));
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("MemoryPanel", () => {
  it("lists memory with provenance and exposes review for model-written entries", async () => {
    renderWithPreferences(<MemoryPanel t={t} assignmentId="a1" />);
    expect(await screen.findByText(/citation_style/)).toBeTruthy();
    expect(screen.getByText("APA 7")).toBeTruthy();
    expect(screen.getByText(/revision_habit/)).toBeTruthy();
    expect(screen.getByText("Written by a model; waiting for review.")).toBeTruthy();
    expect(screen.getByText("workspace.memory.approve")).toBeTruthy();
    expect(screen.getByText("workspace.memory.indexCounts")).toBeTruthy();
  });

  it("renders a grounded answer and resolves its citation to stored content", async () => {
    renderWithPreferences(<MemoryPanel t={t} assignmentId="a1" />);
    await screen.findByText(/citation_style/);

    fireEvent.change(screen.getByLabelText("workspace.memory.askLabel"), {
      target: { value: "What method was used?" },
    });
    fireEvent.click(screen.getByText("workspace.memory.answer"));

    expect(await screen.findByText("workspace.memory.grounded")).toBeTruthy();
    const citationButton = await screen.findByText(/study.md/);
    fireEvent.click(citationButton);
    await waitFor(() =>
      expect(screen.getByText("We used ordinary least squares regression.")).toBeTruthy(),
    );
  });

  it("shows the backend's abstention instead of inventing evidence", async () => {
    fetchMock.mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/retrieval/index-status")) return Promise.resolve(jsonResponse(indexStatus));
      if (url.includes("/retrieval/answer")) {
        return Promise.resolve(
          jsonResponse(
            answer({
              answer: "I could not find that in your stored sources.",
              citations: [],
              abstained: true,
              grounded: false,
              confidence: null,
            }),
          ),
        );
      }
      if (url.includes("/memory?")) {
        return Promise.resolve(
          jsonResponse({ items: [], total: 0, page: 1, page_size: 50 }),
        );
      }
      return Promise.resolve(jsonResponse({}, 404));
    });

    renderWithPreferences(<MemoryPanel t={t} assignmentId="a1" />);
    await screen.findByText("workspace.memory.empty");
    fireEvent.change(screen.getByLabelText("workspace.memory.askLabel"), {
      target: { value: "Unknown question" },
    });
    fireEvent.click(screen.getByText("workspace.memory.answer"));

    expect(await screen.findByText("workspace.memory.abstained")).toBeTruthy();
    expect(
      screen.getByText("I could not find that in your stored sources."),
    ).toBeTruthy();
  });
});
