"use client";

import type { InsightEstimate, TaskInsight } from "@/lib/intelligence-types";
import type { Translate } from "@/lib/i18n/translate";
import { useIntelligenceInsights } from "@/lib/use-intelligence";

/**
 * Estimates for the tasks of the most recent run on this assignment.
 *
 * Three rules shape what is rendered:
 *
 * * nothing is shown unless the backend recorded it — an unavailable estimate
 *   yields the backend's own reason, never a placeholder number;
 * * every value carries its provenance and, where the backend supplied one, a
 *   range; and
 * * the panel says "estimate", because a prediction that reads like a fact is
 *   the failure mode this whole layer is designed to avoid.
 */
export function IntelligencePanel({
  t,
  assignmentId,
  runId,
  runStatus,
}: {
  t: Translate;
  assignmentId: string;
  /** Identity/status of the run whose estimates are shown, used as a refresh key. */
  runId: string | null;
  runStatus: string | null;
}) {
  const refreshKey = runId ? `${runId}:${runStatus ?? ""}` : null;
  const { insights, loading, error } = useIntelligenceInsights(t, assignmentId, refreshKey);

  return (
    <section>
      <h3 className="text-sm font-semibold">{t("workspace.intelligence.title")}</h3>
      {loading && (
        <p className="mt-1 text-sm text-[var(--color-ink-muted)]">
          {t("workspace.intelligence.loading")}
        </p>
      )}
      {!loading && error && (
        <p className="mt-1 text-sm text-[var(--color-critical)]" role="alert">
          {error}
        </p>
      )}
      {!loading && !error && insights && !insights.available && (
        <p className="mt-1 text-sm text-[var(--color-ink-muted)]">
          {insights.reason ?? t("workspace.intelligence.unavailable")}
        </p>
      )}
      {!loading && !error && insights?.available && (
        <>
          <ul className="mt-2 space-y-2 text-sm">
            {insights.tasks.slice(0, 5).map((task) => (
              <TaskEstimate key={task.task_id} t={t} task={task} />
            ))}
          </ul>
          {insights.tasks.length > 5 && (
            <p className="mt-1 text-xs text-[var(--color-ink-subtle)]">
              {t("workspace.intelligence.more", { count: insights.tasks.length - 5 })}
            </p>
          )}
          <p className="mt-2 text-xs text-[var(--color-ink-subtle)]">{insights.disclaimer}</p>
        </>
      )}
    </section>
  );
}

function TaskEstimate({ t, task }: { t: Translate; task: TaskInsight }) {
  const elevated = task.failure?.predicted_failure === true;
  return (
    <li className="rounded-[var(--radius-card)] border border-[var(--color-line)] px-2 py-1.5">
      <p className="truncate font-medium">{task.title}</p>
      {task.duration && (
        <>
          <DurationLine t={t} estimate={task.duration} />
          <SourceLine t={t} estimate={task.duration} />
        </>
      )}
      {task.failure && task.failure.probability !== null && task.failure.probability !== undefined && (
        <>
          <p className="text-xs text-[var(--color-ink-muted)]">
            {failureMessage(t, task.failure, elevated)}
          </p>
          <SourceLine t={t} estimate={task.failure} />
        </>
      )}
    </li>
  );
}

function failureMessage(t: Translate, estimate: InsightEstimate, elevated: boolean) {
  const percent = Math.round((estimate.probability ?? 0) * 100);
  const hasRange =
    estimate.low !== null &&
    estimate.low !== undefined &&
    estimate.high !== null &&
    estimate.high !== undefined;
  if (elevated) {
    return hasRange
      ? t("workspace.intelligence.elevatedRiskRange", {
          percent,
          low: Math.round((estimate.low ?? 0) * 100),
          high: Math.round((estimate.high ?? 0) * 100),
        })
      : t("workspace.intelligence.elevatedRisk", { percent });
  }
  return hasRange
    ? t("workspace.intelligence.failureRiskRange", {
        percent,
        low: Math.round((estimate.low ?? 0) * 100),
        high: Math.round((estimate.high ?? 0) * 100),
      })
    : t("workspace.intelligence.failureRisk", { percent });
}

function SourceLine({ t, estimate }: { t: Translate; estimate: InsightEstimate }) {
  return (
    <p className="text-[10px] text-[var(--color-ink-subtle)]" dir="ltr">
      {estimate.source === "MODEL"
        ? t("workspace.intelligence.model")
        : t("workspace.intelligence.baseline")}{" "}
      · {estimate.model_version}
    </p>
  );
}

function DurationLine({ t, estimate }: { t: Translate; estimate: InsightEstimate }) {
  if (estimate.minutes === null || estimate.minutes === undefined) return null;
  const hasRange =
    estimate.low_minutes !== null &&
    estimate.low_minutes !== undefined &&
    estimate.high_minutes !== null &&
    estimate.high_minutes !== undefined;
  return (
    <p className="text-xs text-[var(--color-ink-muted)]">
      {hasRange
        ? t("workspace.intelligence.durationRange", {
            minutes: Math.round(estimate.minutes),
            low: Math.round(estimate.low_minutes ?? 0),
            high: Math.round(estimate.high_minutes ?? 0),
          })
        : t("workspace.intelligence.duration", {
            minutes: Math.round(estimate.minutes),
          })}
    </p>
  );
}
