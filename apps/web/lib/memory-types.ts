/**
 * Phase 12 contracts: academic memory, ingestion, retrieval and citations.
 *
 * These mirror the API's response schemas. Nothing here is inferred by the UI:
 * a field that is absent in a response is absent in these types, so a component
 * cannot accidentally render a confidence or a page number the server never
 * produced.
 */

export type MemoryCategory =
  | "STUDENT_PROFILE"
  | "COURSE"
  | "ASSIGNMENT"
  | "EPISODIC"
  | "SEMANTIC"
  | "PROCEDURAL";

export type MemoryScope = "USER" | "WORKSPACE" | "COURSE" | "ASSIGNMENT";

export type MemorySourceType =
  | "USER_FACT"
  | "SYSTEM_OBSERVATION"
  | "LLM_SUMMARY"
  | "SOURCE_EVIDENCE";

export type MemoryReviewStatus = "PENDING" | "APPROVED" | "REJECTED" | "SUPERSEDED";

export type MemorySensitivity = "NORMAL" | "SENSITIVE";

export type IngestionStatus =
  | "PENDING"
  | "PROCESSING"
  | "READY"
  | "PARTIAL"
  | "UNSUPPORTED"
  | "FAILED";

export type RetrievalMode = "SEMANTIC" | "LEXICAL" | "HYBRID";

export interface MemoryEntry {
  id: string;
  workspace_id: string;
  category: MemoryCategory;
  scope: MemoryScope;
  key: string;
  value: string;
  structured_value: Record<string, unknown> | null;
  source_type: MemorySourceType;
  source_ref: string | null;
  confidence: number;
  sensitivity: MemorySensitivity;
  consent_granted: boolean;
  review_status: MemoryReviewStatus;
  course_id: string | null;
  assignment_id: string | null;
  reviewed_at: string | null;
  superseded_by_id: string | null;
  expires_at: string | null;
  created_at: string;
  updated_at: string;
  /** Policy notes regenerated on every read, e.g. "pending review". */
  warnings: string[];
}

export interface MemoryPage {
  items: MemoryEntry[];
  total: number;
  page: number;
  page_size: number;
}

export interface MemoryCreateInput {
  category: MemoryCategory;
  key: string;
  value: string;
  structured_value?: Record<string, unknown> | null;
  scope?: MemoryScope;
  course_id?: string | null;
  assignment_id?: string | null;
  source_type?: MemorySourceType;
  source_ref?: string | null;
  confidence?: number;
  consent_granted?: boolean;
  sensitivity?: MemorySensitivity;
}

export interface MemoryUpdateInput {
  value?: string;
  structured_value?: Record<string, unknown> | null;
  consent_granted?: boolean;
  sensitivity?: MemorySensitivity;
}

export interface IngestionJob {
  id: string;
  document_id: string;
  document_version_id: string | null;
  status: IngestionStatus;
  attempts: number;
  failure_code: string | null;
  last_error: string | null;
  /** Non-fatal note: OCR was used, or an archive member was skipped. */
  warning?: string | null;
  section_count: number;
  chunk_count: number;
  embedded_count: number;
  token_estimate: number;
  embedding_model: string | null;
  embedding_version: string | null;
  embedding_dimension: number | null;
  started_at: string | null;
  finished_at: string | null;
  /** Set while a queued job waits for its next attempt. */
  next_attempt_at?: string | null;
  created_at: string;
}

export interface DocumentChunk {
  id: string;
  ordinal: number;
  section_ordinal: number | null;
  heading: string | null;
  page: number | null;
  char_start: number;
  char_end: number;
  token_estimate: number;
  chunker_version: string;
  content: string;
  embedded: boolean;
}

export interface ChunkPage {
  items: DocumentChunk[];
  total: number;
}

export interface RetrievalRequest {
  query: string;
  mode?: RetrievalMode;
  limit?: number;
  token_budget?: number | null;
  document_ids?: string[];
}

export interface AnswerRequest extends RetrievalRequest {
  include_external_knowledge?: boolean;
  conversation_id?: string | null;
}

export interface RetrievalHit {
  chunk_id: string;
  document_id: string;
  filename: string;
  document_version: number;
  page: number | null;
  heading: string | null;
  ordinal: number;
  locator: string;
  quote: string;
  score: number;
  semantic_score: number | null;
  lexical_score: number | null;
  token_estimate: number;
}

export interface RetrievalResult {
  query_id: string | null;
  query: string;
  mode: string;
  abstained: boolean;
  candidate_count: number;
  used_tokens: number;
  budget: number;
  warnings: string[];
  results: RetrievalHit[];
}

export interface Citation {
  number: number;
  chunk_id: string;
  document_id: string;
  filename: string;
  document_version: number;
  page: number | null;
  heading: string | null;
  locator: string;
  quote: string;
  score: number;
}

export interface GroundedAnswer {
  query_id: string;
  query: string;
  answer: string;
  citations: Citation[];
  abstained: boolean;
  grounded: boolean;
  external_knowledge: boolean;
  confidence: number | null;
  warnings: string[];
  used_tokens: number;
  budget: number;
  model: string | null;
  prompt_version: string;
  latency_ms: number;
}

export interface CitationDetail {
  chunk_id: string;
  document_id: string;
  filename: string;
  document_version: number;
  page: number | null;
  heading: string | null;
  ordinal: number;
  locator: string;
  content: string;
  chunker_version: string;
  download_url: string;
}

export interface RetrievalHistoryItem {
  id: string;
  query: string;
  mode: string;
  abstained: boolean;
  grounded: boolean;
  external_knowledge: boolean;
  used_tokens: number;
  token_budget: number;
  answer_text: string | null;
  model: string | null;
  created_at: string;
  citations: Record<string, unknown>[];
}

export interface IndexStatus {
  workspace_id: string;
  embedding_identity: Record<string, unknown>;
  documents_indexed: number;
  chunks: number;
  embedded_current: number;
  embedded_stale: number;
  chunks_without_current_embedding: number;
  vector_spaces: Record<string, unknown>[];
  ingestion: Record<string, number>;
}
