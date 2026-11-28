/**
 * Intelligence estimates returned by the API.
 *
 * Every field that was not measured is absent, not defaulted. The UI renders
 * only what the backend recorded; it never invents a value to fill the panel.
 */
export interface InsightEstimate {
  kind: "DURATION_MINUTES" | "FAILURE_PROBABILITY" | string;
  minutes?: number | null;
  low_minutes?: number | null;
  high_minutes?: number | null;
  probability?: number | null;
  low?: number | null;
  high?: number | null;
  predicted_failure?: boolean | null;
  confidence?: number | null;
  source: "MODEL" | "BASELINE" | string;
  model_version: string;
  explanation: string;
  sample_count?: number | null;
  recorded_at: string;
}

export interface TaskInsight {
  task_id: string;
  task_key: string;
  title: string;
  duration?: InsightEstimate | null;
  failure?: InsightEstimate | null;
}

export interface AssignmentInsights {
  available: boolean;
  reason?: string | null;
  run_id?: string | null;
  recorded_at?: string | null;
  tasks: TaskInsight[];
  disclaimer: string;
}
