import { cleanup, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { IntelligencePanel } from "@/components/agent-workspace/intelligence-panel";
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

function insights(overrides: Record<string, unknown> = {}) {
  return {
    available: true,
    run_id: "r1",
    recorded_at: new Date().toISOString(),
    disclaimer: "Estimates, not guarantees.",
    tasks: [
      {
        task_id: "t1",
        task_key: "T1",
        title: "Draft the essay",
        duration: {
          kind: "DURATION_MINUTES",
          minutes: 42,
          low_minutes: 20,
          high_minutes: 70,
          source: "BASELINE",
          model_version: "baseline-v1:type-median",
          explanation: "Median of 12 tasks.",
          sample_count: 12,
          recorded_at: new Date().toISOString(),
        },
        failure: {
          kind: "FAILURE_PROBABILITY",
          probability: 0.62,
          low: 0.5,
          high: 0.72,
          predicted_failure: true,
          source: "MODEL",
          model_version: "linear-v1:v2",
          explanation: "Promoted model.",
          recorded_at: new Date().toISOString(),
        },
      },
      {
        task_id: "t2",
        task_key: "T2",
        title: "Review the draft",
        failure: {
          kind: "FAILURE_PROBABILITY",
          probability: 0.2,
          predicted_failure: false,
          source: "MODEL",
          model_version: "linear-v1:v2",
          explanation: "Promoted model.",
          recorded_at: new Date().toISOString(),
        },
      },
    ],
    ...overrides,
  };
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("IntelligencePanel", () => {
  it("renders recorded estimates with provenance", async () => {
    fetchMock.mockImplementation(() => Promise.resolve(jsonResponse(insights())));
    renderWithPreferences(
      <IntelligencePanel t={t} assignmentId="a1" runId="r1" runStatus="COMPLETED" />,
    );
    expect(await screen.findByText("Draft the essay")).toBeTruthy();
    expect(screen.getByText("workspace.intelligence.durationRange")).toBeTruthy();
    expect(screen.getByText("workspace.intelligence.elevatedRiskRange")).toBeTruthy();
    expect(screen.getByText("workspace.intelligence.failureRisk")).toBeTruthy();
    expect(screen.getAllByText(/workspace.intelligence.baseline/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/workspace.intelligence.model/).length).toBeGreaterThan(0);
    expect(screen.getByText(/Estimates, not guarantees/)).toBeTruthy();
  });

  it("shows the backend's reason instead of a placeholder", async () => {
    fetchMock.mockImplementation(() =>
      Promise.resolve(
        jsonResponse(
          insights({
            available: false,
            reason: "No estimates were recorded for the most recent run.",
            tasks: [],
          }),
        ),
      ),
    );
    renderWithPreferences(
      <IntelligencePanel t={t} assignmentId="a1" runId={null} runStatus={null} />,
    );
    await waitFor(() =>
      expect(
        screen.getByText("No estimates were recorded for the most recent run."),
      ).toBeTruthy(),
    );
    expect(screen.queryByText("Draft the essay")).toBeNull();
  });

  it("renders an error when the read fails", async () => {
    fetchMock.mockImplementation(() =>
      Promise.resolve(jsonResponse({ error: { message: "boom" } }, 500)),
    );
    renderWithPreferences(
      <IntelligencePanel t={t} assignmentId="a1" runId="r1" runStatus="RUNNING" />,
    );
    expect(await screen.findByRole("alert")).toBeTruthy();
  });
});
