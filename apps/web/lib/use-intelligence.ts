"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { errorMessage } from "@/lib/error-message";
import type { AssignmentInsights } from "@/lib/intelligence-types";
import type { Translate } from "@/lib/i18n/translate";

interface InsightsState {
  insights: AssignmentInsights | null;
  loading: boolean;
  error: string;
}

const INITIAL: InsightsState = { insights: null, loading: true, error: "" };

/**
 * Read the recorded estimates for one assignment's latest run.
 *
 * `refreshKey` is deliberately part of the dependency list: a run that moves
 * from RUNNING to COMPLETED may have had its outcomes attached, and the panel
 * should reflect the same run the rest of the workspace is showing. The hook
 * never retries, never synthesises a value, and treats "no estimates" as a
 * normal, displayable state.
 */
export function useIntelligenceInsights(
  t: Translate,
  assignmentId: string | null,
  refreshKey: string | null,
) {
  const [state, setState] = useState<InsightsState>(INITIAL);

  useEffect(() => {
    if (!assignmentId) return;
    let active = true;
    api.intelligenceInsights(assignmentId).then(
      (result) => {
        if (!active) return;
        setState({ insights: result, loading: false, error: "" });
      },
      (caught: unknown) => {
        if (!active) return;
        setState((previous) => ({
          ...previous,
          loading: false,
          error: errorMessage(caught, t, "workspace.intelligence.loadFailed"),
        }));
      },
    );
    return () => {
      active = false;
    };
  }, [assignmentId, refreshKey, t]);

  return state;
}
