import type {
  ActivityEvent,
  AnalysisEditRequest,
  AnalysisRequest,
  AnalysisRun,
  Assignment,
  AssignmentAnalysis,
  AssignmentFilters,
  AssignmentInput,
  AssignmentListItem,
  AssignmentSpecification,
  AuthResponse,
  Constraint,
  ConstraintInput,
  Course,
  CourseInput,
  Criterion,
  CriterionInput,
  Dashboard,
  Deliverable,
  DeliverableInput,
  Dependency,
  DependencyGraph,
  Document,
  Notification,
  PageResponse,
  PlanningContract,
  Requirement,
  RequirementInput,
  Tag,
  Technology,
  User,
  ValidationResponse,
  VersionDetail,
  VersionSummary,
} from "./types";
import type {
  AgentCapabilities,
  AgentCheckpoint,
  AgentCheckpointResolveInput,
  AgentInteraction,
  AgentInteractionResponseHistoryItem,
  AgentRun,
  AgentRunActionInput,
  AgentRunCreateInput,
  AgentRunDetail,
  RecoveryReport,
} from "./agent-types";
import type {
  ExecutionCapabilities,
  ExecutionCreateInput,
  ExecutionJob,
  ExecutionJobDetail,
} from "./execution-types";
import type {
  ModelSelection,
  PlanGenerateInput,
  PlanRegenerateInput,
  PlanSummary,
  PlanSummaryPage,
  PlanTask,
  PlanUpdateInput,
  PlanningPreferences,
  PlanningPreferencesInput,
  PlanningRun,
  TaskCreateInput,
  TaskUpdateInput,
  WorkPlan,
} from "./planning-types";
import type {
  VerificationReport,
  VerificationRunSummary,
  VerificationTriggerInput,
} from "./verification-types";
import type {
  Conversation,
  ConversationCreateInput,
  ConversationMessage,
  ConversationPage,
  ConversationUpdateInput,
  MessagePage,
} from "./conversations-types";
import type { AssignmentInsights } from "./intelligence-types";
import type {
  AnswerRequest,
  ChunkPage,
  CitationDetail,
  GroundedAnswer,
  IndexStatus,
  IngestionJob,
  MemoryCreateInput,
  MemoryEntry,
  MemoryPage,
  MemoryUpdateInput,
  RetrievalHistoryItem,
  RetrievalRequest,
  RetrievalResult,
} from "./memory-types";

const API_URL = (process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000/api/v1").replace(
  /\/$/,
  "",
);

interface ErrorBody {
  error?: {
    code?: string;
    message?: string;
    details?: unknown;
  };
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details?: unknown;

  constructor(status: number, code: string, message: string, details?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

async function parseError(response: Response): Promise<ApiError> {
  let body: ErrorBody = {};
  try {
    body = (await response.json()) as ErrorBody;
  } catch {
    body = {};
  }
  return new ApiError(
    response.status,
    body.error?.code ?? "REQUEST_FAILED",
    body.error?.message ?? "The request could not be completed.",
    body.error?.details,
  );
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  let response: Response;
  try {
    response = await fetch(`${API_URL}${path}`, {
      ...init,
      headers,
      credentials: "include",
      cache: "no-store",
    });
  } catch {
    throw new ApiError(0, "NETWORK_ERROR", "StudyOS could not reach the server.");
  }
  if (!response.ok) {
    throw await parseError(response);
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

function json(value: unknown): RequestInit {
  return { body: JSON.stringify(value) };
}

/** Build a query string, dropping empty values so URLs stay readable. */
export function queryString(
  params: Record<string, string | number | boolean | undefined>,
): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== "" && value !== null) {
      search.set(key, String(value));
    }
  }
  const encoded = search.toString();
  return encoded ? `?${encoded}` : "";
}

export const api = {
  // Phase 10: verification engine
  triggerVerification: (id: string, input: VerificationTriggerInput = {}) =>
    request<VerificationRunSummary>(`/assignments/${id}/verification`, {
      method: "POST",
      ...json(input),
    }),
  verificationRuns: (id: string, page = 1, pageSize = 5) =>
    request<{ items: VerificationRunSummary[]; total: number }>(
      `/assignments/${id}/verification${queryString({ page, page_size: pageSize })}`,
    ),
  verificationReport: (id: string, runId: string) =>
    request<VerificationReport>(`/assignments/${id}/verification/${runId}`),
  register: (input: { name: string; email: string; password: string }) =>
    request<AuthResponse>("/auth/register", { method: "POST", ...json(input) }),
  login: (input: { email: string; password: string }) =>
    request<AuthResponse>("/auth/login", { method: "POST", ...json(input) }),
  logout: () => request<void>("/auth/logout", { method: "POST" }),
  me: () => request<User>("/auth/me"),
  dashboard: () => request<Dashboard>("/dashboard"),
  notifications: () => request<PageResponse<Notification>>("/notifications"),
  markNotificationRead: (id: string) =>
    request<Notification>(`/notifications/${id}/read`, { method: "POST" }),

  courses: () => request<PageResponse<Course>>("/courses"),
  course: (id: string) => request<Course>(`/courses/${id}`),
  createCourse: (input: CourseInput) =>
    request<Course>("/courses", { method: "POST", ...json(input) }),
  updateCourse: (id: string, input: Partial<CourseInput>) =>
    request<Course>(`/courses/${id}`, { method: "PATCH", ...json(input) }),
  deleteCourse: (id: string) => request<void>(`/courses/${id}`, { method: "DELETE" }),

  assignments: (filters: AssignmentFilters = {}) =>
    request<PageResponse<AssignmentListItem>>(`/assignments${queryString({ ...filters })}`),
  assignment: (id: string) => request<Assignment>(`/assignments/${id}`),
  createAssignment: (input: AssignmentInput) =>
    request<Assignment>("/assignments", { method: "POST", ...json(input) }),
  updateAssignment: (id: string, input: Partial<AssignmentInput>) =>
    request<Assignment>(`/assignments/${id}`, { method: "PATCH", ...json(input) }),
  deleteAssignment: (id: string) => request<void>(`/assignments/${id}`, { method: "DELETE" }),

  /** The deterministic readiness gate. Marks the assignment ready. */
  markReady: (id: string) =>
    request<Assignment>(`/assignments/${id}/readiness/mark-ready`, { method: "POST" }),
  /** Reopen a ready assignment without deleting anything. */
  markIncomplete: (id: string) =>
    request<Assignment>(`/assignments/${id}/readiness/mark-incomplete`, { method: "POST" }),
  validate: (id: string) => request<ValidationResponse>(`/assignments/${id}/validate`, { method: "POST" }),
  specification: (id: string) => request<AssignmentSpecification>(`/assignments/${id}/specification`),
  summary: (id: string) => request<AssignmentSpecification["summary"]>(`/assignments/${id}/summary`),
  activity: (id: string, page = 1, pageSize = 20) =>
    request<PageResponse<ActivityEvent>>(
      `/assignments/${id}/activity${queryString({ page, page_size: pageSize })}`,
    ),
  versions: (id: string, page = 1, pageSize = 20) =>
    request<PageResponse<VersionSummary>>(
      `/assignments/${id}/versions${queryString({ page, page_size: pageSize })}`,
    ),
  version: (id: string, version: number) =>
    request<VersionDetail>(`/assignments/${id}/versions/${version}`),

  requirements: (id: string) => request<Requirement[]>(`/assignments/${id}/requirements`),
  createRequirement: (id: string, input: RequirementInput) =>
    request<Requirement>(`/assignments/${id}/requirements`, { method: "POST", ...json(input) }),
  updateRequirement: (id: string, requirementId: string, input: Partial<RequirementInput>) =>
    request<Requirement>(`/assignments/${id}/requirements/${requirementId}`, {
      method: "PATCH",
      ...json(input),
    }),
  deleteRequirement: (id: string, requirementId: string) =>
    request<void>(`/assignments/${id}/requirements/${requirementId}`, { method: "DELETE" }),
  dependencies: (id: string, requirementId: string) =>
    request<Dependency[]>(`/assignments/${id}/requirements/${requirementId}/dependencies`),
  addDependency: (id: string, requirementId: string, dependsOnId: string, note?: string) =>
    request<Dependency>(`/assignments/${id}/requirements/${requirementId}/dependencies`, {
      method: "POST",
      ...json({ depends_on_id: dependsOnId, note }),
    }),
  deleteDependency: (id: string, requirementId: string, dependencyId: string) =>
    request<void>(`/assignments/${id}/requirements/${requirementId}/dependencies/${dependencyId}`, {
      method: "DELETE",
    }),
  dependencyGraph: (id: string) => request<DependencyGraph>(`/assignments/${id}/requirements/dependency-graph`),

  constraints: (id: string) => request<Constraint[]>(`/assignments/${id}/constraints`),
  createConstraint: (id: string, input: ConstraintInput) =>
    request<Constraint>(`/assignments/${id}/constraints`, { method: "POST", ...json(input) }),
  updateConstraint: (id: string, constraintId: string, input: Partial<ConstraintInput>) =>
    request<Constraint>(`/assignments/${id}/constraints/${constraintId}`, {
      method: "PATCH",
      ...json(input),
    }),
  deleteConstraint: (id: string, constraintId: string) =>
    request<void>(`/assignments/${id}/constraints/${constraintId}`, { method: "DELETE" }),

  criteria: (id: string) => request<Criterion[]>(`/assignments/${id}/criteria`),
  createCriterion: (id: string, input: CriterionInput) =>
    request<Criterion>(`/assignments/${id}/criteria`, { method: "POST", ...json(input) }),
  updateCriterion: (id: string, criterionId: string, input: Partial<CriterionInput>) =>
    request<Criterion>(`/assignments/${id}/criteria/${criterionId}`, {
      method: "PATCH",
      ...json(input),
    }),
  deleteCriterion: (id: string, criterionId: string) =>
    request<void>(`/assignments/${id}/criteria/${criterionId}`, { method: "DELETE" }),

  deliverables: (id: string) => request<Deliverable[]>(`/assignments/${id}/deliverables`),
  createDeliverable: (id: string, input: DeliverableInput) =>
    request<Deliverable>(`/assignments/${id}/deliverables`, { method: "POST", ...json(input) }),
  updateDeliverable: (id: string, deliverableId: string, input: Partial<DeliverableInput>) =>
    request<Deliverable>(`/assignments/${id}/deliverables/${deliverableId}`, {
      method: "PATCH",
      ...json(input),
    }),
  deleteDeliverable: (id: string, deliverableId: string) =>
    request<void>(`/assignments/${id}/deliverables/${deliverableId}`, { method: "DELETE" }),

  technologies: (id: string) => request<Technology[]>(`/assignments/${id}/technologies`),
  addTechnology: (id: string, input: { name: string; version?: string; category: string }) =>
    request<Technology>(`/assignments/${id}/technologies`, { method: "POST", ...json(input) }),
  deleteTechnology: (id: string, technologyId: string) =>
    request<void>(`/assignments/${id}/technologies/${technologyId}`, { method: "DELETE" }),
  workspaceTechnologies: (workspaceId: string) =>
    request<Technology[]>(`/workspaces/${workspaceId}/technologies`),

  tags: (id: string) => request<Tag[]>(`/assignments/${id}/tags`),
  addTag: (id: string, name: string) =>
    request<Tag>(`/assignments/${id}/tags`, { method: "POST", ...json({ name }) }),
  deleteTag: (id: string, tagId: string) =>
    request<void>(`/assignments/${id}/tags/${tagId}`, { method: "DELETE" }),
  workspaceTags: (workspaceId: string) => request<Tag[]>(`/workspaces/${workspaceId}/tags`),

  documents: (id: string) => request<PageResponse<Document>>(`/assignments/${id}/documents`),
  deleteDocument: (id: string) => request<void>(`/documents/${id}`, { method: "DELETE" }),
  uploadDocument: (assignmentId: string, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<Document>(`/assignments/${assignmentId}/documents`, { method: "POST", body: form });
  },
  downloadDocument: async (id: string, filename: string) => {
    const response = await fetch(`${API_URL}/documents/${id}/download`, {
      credentials: "include",
      cache: "no-store",
    });
    if (!response.ok) {
      throw await parseError(response);
    }
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  },

  // -- Phase 3: assignment analysis -----------------------------------------
  // Review actions return the whole analysis, so a mutation and a re-read are
  // one round trip and the panel never shows a state the server rejected.

  /**
   * Analyze an assignment. Identical requests reuse the stored analysis, so
   * this is safe to call on mount; pass `force` to genuinely re-run.
   */
  analyzeAssignment: (id: string, input: AnalysisRequest = {}) =>
    request<AssignmentAnalysis>(`/assignments/${id}/analysis`, { method: "POST", ...json(input) }),
  analysisRuns: (id: string, page = 1, pageSize = 10) =>
    request<PageResponse<AnalysisRun>>(
      `/assignments/${id}/analysis/runs${queryString({ page, page_size: pageSize })}`,
    ),
  /** `"latest"` reads the newest analysis; the server maps it to the newest row. */
  analysis: (id: string, analysisId: string) =>
    analysisId === "latest"
      ? request<AssignmentAnalysis>(`/assignments/${id}/analysis`)
      : request<AssignmentAnalysis>(`/assignments/${id}/analysis/${analysisId}`),
  planningContract: (id: string, analysisId: string) =>
    request<PlanningContract>(`/assignments/${id}/analysis/${analysisId}/planning-contract`),
  /** Correct classification or overlay human findings. Never edits the brief. */
  editAnalysis: (id: string, analysisId: string, input: AnalysisEditRequest) =>
    request<AssignmentAnalysis>(`/assignments/${id}/analysis/${analysisId}`, {
      method: "PATCH",
      ...json(input),
    }),
  acceptAnalysis: (id: string, analysisId: string, note?: string) =>
    request<AssignmentAnalysis>(`/assignments/${id}/analysis/${analysisId}/accept`, {
      method: "POST",
      ...json({ note: note ?? null }),
    }),
  rejectAnalysis: (id: string, analysisId: string, note?: string) =>
    request<AssignmentAnalysis>(`/assignments/${id}/analysis/${analysisId}/reject`, {
      method: "POST",
      ...json({ note: note ?? null }),
    }),
  answerQuestion: (id: string, analysisId: string, questionId: string, answer: string) =>
    request<AssignmentAnalysis>(
      `/assignments/${id}/analysis/${analysisId}/questions/${questionId}/answer`,
      { method: "POST", ...json({ answer }) },
    ),
  dismissQuestion: (id: string, analysisId: string, questionId: string, reason?: string) =>
    request<AssignmentAnalysis>(
      `/assignments/${id}/analysis/${analysisId}/questions/${questionId}/dismiss`,
      { method: "POST", ...json({ reason: reason ?? null }) },
    ),

  // -- Phase 4: academic planning ------------------------------------------
  //
  // Generation returns 201 and the full plan; the reads never trigger
  // generation, so a list view can be rendered with no provider available.

  /** Ask for a plan. Idempotent unless `force`, so a double-click is safe. */
  generatePlan: (assignmentId: string, input: PlanGenerateInput = {}) =>
    request<WorkPlan>(`/assignments/${assignmentId}/plans`, { method: "POST", ...json(input) }),
  /** Regenerates as a new version. `scope: "MILESTONES"` calls no model. */
  regeneratePlan: (assignmentId: string, input: PlanRegenerateInput = {}) =>
    request<WorkPlan>(`/assignments/${assignmentId}/plans/regenerate`, {
      method: "POST",
      ...json(input),
    }),
  /** The newest version, or null when the assignment was never planned. */
  plan: (assignmentId: string) => request<WorkPlan | null>(`/assignments/${assignmentId}/plans`),
  /** Counts and progress for the newest version. No tasks. */
  planSummary: (assignmentId: string) =>
    request<PlanSummary>(`/assignments/${assignmentId}/plans/summary`),
  planVersions: (assignmentId: string, page = 1, pageSize = 20) =>
    request<PlanSummaryPage>(
      `/assignments/${assignmentId}/plans/versions${queryString({ page, page_size: pageSize })}`,
    ),
  planVersion: (assignmentId: string, planId: string) =>
    request<WorkPlan>(`/assignments/${assignmentId}/plans/${planId}`),
  /** A human decision. Refused for a stale plan or one with graph problems. */
  approvePlan: (assignmentId: string, planId: string) =>
    // The endpoint takes an optional `note`, so the request still needs a JSON
    // body. A bodyless POST is rejected with 422 before approval runs.
    request<WorkPlan>(`/assignments/${assignmentId}/plans/${planId}/approve`, {
      method: "POST",
      ...json({}),
    }),
  /** Plan-level fields only. Refused once approved: regenerate instead. */
  updatePlan: (assignmentId: string, planId: string, input: PlanUpdateInput) =>
    request<WorkPlan>(`/assignments/${assignmentId}/plans/${planId}`, {
      method: "PATCH",
      ...json(input),
    }),

  /** Marked user-authored, so a later regeneration preserves it. */
  addPlanTask: (assignmentId: string, planId: string, input: TaskCreateInput) =>
    request<PlanTask>(`/assignments/${assignmentId}/plans/${planId}/tasks`, {
      method: "POST",
      ...json(input),
    }),
  updatePlanTask: (assignmentId: string, planId: string, taskKey: string, input: TaskUpdateInput) =>
    request<PlanTask>(`/assignments/${assignmentId}/plans/${planId}/tasks/${taskKey}`, {
      method: "PATCH",
      ...json(input),
    }),
  deletePlanTask: (assignmentId: string, planId: string, taskKey: string) =>
    request<void>(`/assignments/${assignmentId}/plans/${planId}/tasks/${taskKey}`, {
      method: "DELETE",
    }),
  /** `taskKeys` must be the complete order; a partial list is rejected. */
  reorderPlanTasks: (assignmentId: string, planId: string, taskKeys: string[]) =>
    request<PlanTask[]>(`/assignments/${assignmentId}/plans/${planId}/tasks/reorder`, {
      method: "POST",
      ...json({ task_keys: taskKeys }),
    }),

  planPreferences: (assignmentId: string) =>
    request<PlanningPreferences>(`/assignments/${assignmentId}/plans/preferences`),
  savePlanPreferences: (assignmentId: string, input: PlanningPreferencesInput) =>
    request<PlanningPreferences>(`/assignments/${assignmentId}/plans/preferences`, {
      method: "PATCH",
      ...json(input),
    }),
  planningRuns: (assignmentId: string, page = 1, pageSize = 10) =>
    request<PageResponse<PlanningRun>>(
      `/assignments/${assignmentId}/plans/runs${queryString({ page, page_size: pageSize })}`,
    ),
  /** The router's decision, explained. Powers the "which model" panel. */
  planModelSelection: (assignmentId: string) =>
    request<ModelSelection>(`/assignments/${assignmentId}/plans/model-selection`),

  // -- Agent runtime --------------------------------------------------------
  //
  // The runtime executes an approved plan, so every route hangs off the
  // assignment and is refused by the server without one. Reads never trigger
  // work: creating a run does not start it, and starting it is a separate,
  // deliberate call. That separation is what lets a student open the workspace
  // without spending anything.

  /**
   * What the runtime can do, and what it cannot.
   *
   * Includes `absent_capabilities` on purpose. The UI shows it, so "can this run
   * my code?" is answered on screen instead of in documentation nobody opens.
   */
  agentCapabilities: (assignmentId: string) =>
    request<AgentCapabilities>(`/assignments/${assignmentId}/agent/capabilities`),

  /** Creates the run. Does not start it. Refused without an approved plan. */
  createAgentRun: (assignmentId: string, input: AgentRunCreateInput = {}) =>
    request<AgentRun>(`/assignments/${assignmentId}/agent/runs`, {
      method: "POST",
      ...json(input),
    }),
  agentRuns: (assignmentId: string) =>
    request<{ items: AgentRun[] }>(`/assignments/${assignmentId}/agent/runs`),
  agentRun: (assignmentId: string, runId: string) =>
    request<AgentRunDetail>(`/assignments/${assignmentId}/agent/runs/${runId}`),

  /** Runs to the next real wall: a question, a budget, or the end. */
  startAgentRun: (assignmentId: string, runId: string) =>
    request<AgentRunDetail>(`/assignments/${assignmentId}/agent/runs/${runId}/start`, {
      method: "POST",
    }),
  pauseAgentRun: (assignmentId: string, runId: string, note?: string) =>
    request<AgentRunDetail>(`/assignments/${assignmentId}/agent/runs/${runId}/pause`, {
      method: "POST",
      ...json({ note } as AgentRunActionInput),
    }),
  /** `note` is required to resume from blocked: it is what the student did. */
  resumeAgentRun: (assignmentId: string, runId: string, note?: string) =>
    request<AgentRunDetail>(`/assignments/${assignmentId}/agent/runs/${runId}/resume`, {
      method: "POST",
      ...json({ note } as AgentRunActionInput),
    }),
  cancelAgentRun: (assignmentId: string, runId: string, note?: string) =>
    request<AgentRunDetail>(`/assignments/${assignmentId}/agent/runs/${runId}/cancel`, {
      method: "POST",
      ...json({ note } as AgentRunActionInput),
    }),

  /** The question being asked, or null. Not an error when there is none. */
  pendingAgentCheckpoint: (assignmentId: string, runId: string) =>
    request<AgentCheckpoint | null>(
      `/assignments/${assignmentId}/agent/runs/${runId}/checkpoints/pending`,
    ),
  /**
   * Answer a question.
   *
   * `selected_option` is validated by the server against the options actually
   * offered, so a client left open from an earlier question cannot invent an
   * answer the student never saw.
   */
  resolveAgentCheckpoint: (
    assignmentId: string,
    runId: string,
    checkpointId: string,
    input: AgentCheckpointResolveInput,
  ) =>
    request<AgentRunDetail>(
      `/assignments/${assignmentId}/agent/runs/${runId}/checkpoints/${checkpointId}/resolve`,
      { method: "POST", ...json(input) },
    ),

  // -- Phase 8: interactions (HITL) ----------------------------------------
  agentInteractions: (assignmentId: string, runId: string, status?: string) => {
    const qs = status ? `?status=${encodeURIComponent(status)}` : "";
    return request<AgentInteraction[]>(
      `/assignments/${assignmentId}/agent/runs/${runId}/interactions${qs}`,
    );
  },
  agentInteraction: (assignmentId: string, runId: string, interactionId: string) =>
    request<AgentInteraction>(
      `/assignments/${assignmentId}/agent/runs/${runId}/interactions/${interactionId}`,
    ),
  createAgentInteraction: (
    assignmentId: string,
    runId: string,
    input: import("./agent-types").AgentInteractionCreateInput,
  ) =>
    request<AgentInteraction>(
      `/assignments/${assignmentId}/agent/runs/${runId}/interactions`,
      { method: "POST", ...json(input) },
    ),
  respondAgentInteraction: (
    assignmentId: string,
    runId: string,
    interactionId: string,
    input: import("./agent-types").AgentInteractionRespondInput,
  ) =>
    request<AgentInteraction>(
      `/assignments/${assignmentId}/agent/runs/${runId}/interactions/${interactionId}/respond`,
      { method: "POST", ...json(input) },
    ),
  approveAgentInteraction: (
    assignmentId: string,
    runId: string,
    interactionId: string,
    input?: import("./agent-types").AgentInteractionRespondInput,
  ) =>
    request<AgentInteraction>(
      `/assignments/${assignmentId}/agent/runs/${runId}/interactions/${interactionId}/approve`,
      { method: "POST", ...json(input ?? { action: "approve", payload: {} }) },
    ),
  rejectAgentInteraction: (
    assignmentId: string,
    runId: string,
    interactionId: string,
    input?: import("./agent-types").AgentInteractionRespondInput,
  ) =>
    request<AgentInteraction>(
      `/assignments/${assignmentId}/agent/runs/${runId}/interactions/${interactionId}/reject`,
      { method: "POST", ...json(input ?? { action: "reject", payload: {} }) },
    ),
  reviseAgentInteraction: (
    assignmentId: string,
    runId: string,
    interactionId: string,
    input: import("./agent-types").AgentInteractionRespondInput,
  ) =>
    request<AgentInteraction>(
      `/assignments/${assignmentId}/agent/runs/${runId}/interactions/${interactionId}/revise`,
      { method: "POST", ...json(input) },
    ),
  cancelAgentInteraction: (
    assignmentId: string,
    runId: string,
    interactionId: string,
    reason?: string,
  ) =>
    request<AgentInteraction>(
      `/assignments/${assignmentId}/agent/runs/${runId}/interactions/${interactionId}/cancel`,
      { method: "POST", ...json(reason ? { reason } : {}) },
    ),
  agentInteractionHistory: (assignmentId: string, runId: string, interactionId: string) =>
    request<AgentInteractionResponseHistoryItem[]>(
      `/assignments/${assignmentId}/agent/runs/${runId}/interactions/${interactionId}/history`,
    ),

  /**
   * Reclaim abandoned runs for this assignment.
   *
   * Scoped to the assignment on the server, so this can never touch another
   * student's work.
   */
  recoverAgentRuns: (assignmentId: string) =>
    request<RecoveryReport>(`/assignments/${assignmentId}/agent/recover`, { method: "POST" }),

  // -- Phase 7: sandboxed execution -----------------------------------------
  //
  // A job is submitted for an assignment the caller owns. The capability read is
  // deployment-global, not per assignment: it answers what this host can run, so
  // the UI can offer only what exists instead of offering everything and failing.

  /**
   * What this deployment can execute, and the boundary it runs it behind.
   *
   * Includes `absent_capabilities` on purpose, so "can it reach the network?" is
   * answered on screen rather than in documentation nobody opens.
   */
  executionCapabilities: () =>
    request<ExecutionCapabilities>("/executions/capabilities"),

  /** Submit code. `sync` runs it in this request; `queue` hands it to a worker. */
  createExecution: (assignmentId: string, input: ExecutionCreateInput) =>
    request<ExecutionJob>(`/assignments/${assignmentId}/executions`, {
      method: "POST",
      ...json(input),
    }),
  executionJobs: (assignmentId: string) =>
    request<PageResponse<ExecutionJob>>(`/assignments/${assignmentId}/executions`),
  executionJob: (assignmentId: string, jobId: string) =>
    request<ExecutionJobDetail>(`/assignments/${assignmentId}/executions/${jobId}`),
  cancelExecution: (assignmentId: string, jobId: string, reason?: string) =>
    request<ExecutionJob>(`/assignments/${assignmentId}/executions/${jobId}/cancel`, {
      method: "POST",
      ...json({ reason: reason ?? null }),
    }),

  // -- Agent Workspace: conversations ----------------------------------------
  //
  // The conversation layer is the durable thread the workspace renders. It does
  // not duplicate agent events or artifacts: reference messages carry pointers
  // (run_id, artifact_id, verification_run_id) and the workspace renders those
  // from their source of truth.

  createConversation: (input: ConversationCreateInput = {}) =>
    request<Conversation>("/conversations", { method: "POST", ...json(input) }),
  conversations: (params: { page?: number; page_size?: number; q?: string; status?: string } = {}) =>
    request<ConversationPage>(
      `/conversations${queryString({ ...params, page_size: params.page_size ?? 50 })}`,
    ),
  conversation: (id: string) => request<Conversation>(`/conversations/${id}`),
  updateConversation: (id: string, input: ConversationUpdateInput) =>
    request<Conversation>(`/conversations/${id}`, { method: "PATCH", ...json(input) }),
  deleteConversation: (id: string) =>
    request<Conversation>(`/conversations/${id}`, { method: "DELETE" }),
  conversationMessages: (
    id: string,
    params: { limit?: number; before?: string; after?: string } = {},
  ) =>
    request<MessagePage>(
      `/conversations/${id}/messages${queryString(params as Record<string, string | number>)}`,
    ),
  postConversationMessage: (id: string, content: string) =>
    request<ConversationMessage>(`/conversations/${id}/messages`, {
      method: "POST",
      ...json({ content, kind: "TEXT" }),
    }),
  editConversationMessage: (id: string, messageId: string, content: string) =>
    request<ConversationMessage>(`/conversations/${id}/messages/${messageId}`, {
      method: "PATCH",
      ...json({ content }),
    }),

  // -- Intelligence estimates ------------------------------------------------
  //
  // Read-only. The panel shows these or an explicit reason there are none; it
  // never renders a placeholder estimate.
  intelligenceInsights: (assignmentId: string) =>
    request<AssignmentInsights>(
      `/intelligence/insights${queryString({ assignment_id: assignmentId })}`,
    ),

  // -- Phase 12: academic memory, retrieval and citations --------------------
  //
  // Memory writes are explicit and reviewed; nothing here is inferred by the
  // client. Retrieval returns real stored locations, and a citation resolves to
  // the chunk it names or to a 404 once that chunk has been deleted.

  memories: (
    params: {
      category?: string;
      scope?: string;
      assignment_id?: string;
      course_id?: string;
      include_expired?: boolean;
      page?: number;
      page_size?: number;
    } = {},
  ) => request<MemoryPage>(`/memory${queryString(params as Record<string, string | number | boolean | undefined>)}`),
  memory: (id: string) => request<MemoryEntry>(`/memory/${id}`),
  createMemory: (input: MemoryCreateInput) =>
    request<MemoryEntry>("/memory", { method: "POST", ...json(input) }),
  updateMemory: (id: string, input: MemoryUpdateInput) =>
    request<MemoryEntry>(`/memory/${id}`, { method: "PATCH", ...json(input) }),
  reviewMemory: (id: string, status: "APPROVED" | "REJECTED") =>
    request<MemoryEntry>(`/memory/${id}/review`, { method: "POST", ...json({ status }) }),
  deleteMemory: (id: string) => request<void>(`/memory/${id}`, { method: "DELETE" }),
  pruneMemory: () => request<{ removed: number }>("/memory/prune", { method: "POST" }),

  ingestDocument: (documentId: string, force = false) =>
    request<IngestionJob>(`/documents/${documentId}/ingest`, {
      method: "POST",
      ...json({ force }),
    }),
  documentIngestion: (documentId: string, limit = 10) =>
    request<IngestionJob[]>(
      `/documents/${documentId}/ingestion${queryString({ limit })}`,
    ),
  documentChunks: (documentId: string, page = 1, pageSize = 50) =>
    request<ChunkPage>(
      `/documents/${documentId}/chunks${queryString({ page, page_size: pageSize })}`,
    ),

  retrievalSearch: (assignmentId: string, input: RetrievalRequest) =>
    request<RetrievalResult>(`/assignments/${assignmentId}/retrieval/search`, {
      method: "POST",
      ...json(input),
    }),
  retrievalAnswer: (assignmentId: string, input: AnswerRequest) =>
    request<GroundedAnswer>(`/assignments/${assignmentId}/retrieval/answer`, {
      method: "POST",
      ...json(input),
    }),
  retrievalHistory: (assignmentId: string, limit = 20) =>
    request<RetrievalHistoryItem[]>(
      `/assignments/${assignmentId}/retrieval/history${queryString({ limit })}`,
    ),
  citation: (chunkId: string) =>
    request<CitationDetail>(`/retrieval/citations/${chunkId}`),
  retrievalIndexStatus: () => request<IndexStatus>("/retrieval/index-status"),
};
