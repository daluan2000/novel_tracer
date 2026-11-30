import type { NovelChunk } from './types'

export interface GraphSpan {
  chunk_id: string; section_id: string; section_title: string | null
  start_char: number; end_char: number; start_line: number; end_line: number; quote: string
}
export interface GraphGroup { id: string; spans: GraphSpan[] }
export interface GraphNode {
  id: string; name: string; type: string; aliases: string[]
  first_mention?: GraphSpan; match_kind?: string
  name_forms?: Array<{ name: string; kind: 'full_name' | 'given_name' | 'address' | 'alias' | 'proper_name' }>
  person_name?: { family_name: string | null; given_name: string | null } | null
  identity_evidence?: string[]
}
export interface GraphUnresolved {
  mention_id: string; surface: string; type: string; anchor: GraphSpan
  contexts: GraphSpan[]; candidates: GraphNode[]; reason: string
}
export interface GraphEdge {
  id: string; source: string; target: string; type: string
  polarity: 'affirmed' | 'denied'; statement_mode: 'narration' | 'character_claim'
  evidence_total: number; evidence_groups: GraphGroup[]
}
export interface GraphMeta {
  graph_version: string; truncated: boolean; truncation_reason: string | null; search_complete: boolean
  source_complete?: boolean; processing_complete?: boolean; skipped_by_phase?: Partial<Record<GraphJob['phase'], number>>; skipped_unit_count?: number; skipped_characters?: number
}
export interface GraphResult extends GraphMeta {
  nodes: GraphNode[]; edges: GraphEdge[]; paths: Array<{ node_ids: string[]; edge_ids: string[] }>
}
export interface GraphPage<T> extends GraphMeta { items: T[]; offset: number; limit: number; total: number }
export interface GraphQualityStats {
  candidates_before: Record<string, number>; candidates_after: Record<string, number>
  entities_after?: Record<string, number>; filtered_reasons: Record<string, number>
  minimum_mentions: number; ambiguous_count: number; identity_rejected_count: number; batch_request_count: number
  mention_count?: number; resolved_mentions?: number; pending_mentions?: number; pending_facts?: number; binding_coverage?: number
}
export interface GraphJob {
  job_id: string; graph_version: string
  status: 'queued' | 'building' | 'stopping' | 'completed' | 'failed' | 'stopped'
  phase: 'extracting' | 'resolving' | 'cataloging' | 'linking' | 'auditing' | 'materializing' | 'publishing'
  stop_requested: boolean; can_resume: boolean; error_code: string | null
  novel_id?: string; failed_unit_count?: number; interruption_count?: number
  recovery_state?: 'processing' | 'supplementing' | 'blocked'; latest_error?: GraphRequestError | null
  coverage?: GraphCoverage
  extraction: GraphProgress; resolution: GraphProgress
  catalog?: GraphProgress; binding?: GraphProgress; audit?: GraphProgress
  entity_count: number; relation_count: number; elapsed_seconds: number
  phase_elapsed_seconds?: Partial<Record<GraphJob['phase'], number>>
  phase_model_seconds?: Partial<Record<GraphJob['phase'], number>>
  quality_stats?: GraphQualityStats | null
  usage: { request_count: number; reported_input_tokens: number; reported_output_tokens: number; unknown_request_count: number; failed_request_count: number }
  events: Array<{ code: string; level: string; created_at: string }>
}
export interface GraphProgress { completed: number; total: number; cached?: number; failed?: number; pending?: number; skipped?: number }
export interface GraphRequestError {
  code: string; summary: string; fatal: boolean; retryable: boolean
  exception_type?: string | null; http_status?: number | null; provider_code?: string | null; request_id?: string | null
  provider_message?: string | null; provider_type?: string | null; parameter?: string | null
}
export interface GraphBuildFailure {
  unit_id: string; phase: GraphJob['phase']; attempts: number; round: number; updated_at: string
  location: { chunk_id?: string; section_id?: string; section_title?: string | null; start_char?: number; end_char?: number } | null
  error: GraphRequestError
  latest_attempt_id?: string | null; disposition?: 'pending' | 'skipped'; can_skip?: boolean; can_undo?: boolean
  skip_blocked_reason?: string | null; undo_blocked_reason?: string | null
}
export interface GraphFailurePage { items: GraphBuildFailure[]; total: number; offset: number; limit: number }
export interface GraphCoverage { source_complete: boolean; processing_complete?: boolean; skipped_by_phase?: Partial<Record<GraphJob['phase'], number>>; skipped_unit_count: number; skipped_characters: number }
export interface GraphSkipRange { unit_id: string; input_hash: string; phase?: GraphJob['phase']; section_id?: string; section_title?: string | null; start_char?: number; end_char?: number; impact_summary?: string; affected_mention_count?: number; affected_entity_count?: number; reason?: string; created_at?: string }
export interface GraphStageEvent { event_id: number; code: string; level: string; created_at: string; phase: GraphJob['phase'] | null; details: Record<string, unknown> }
export interface GraphEventPage { items: GraphStageEvent[]; total: number; offset: number; limit: number }
export interface GraphCoveragePage extends GraphCoverage { items: GraphSkipRange[]; total: number; offset: number; limit: number }
export interface GraphRequestSnapshot { model: string; messages: Array<{ role: string; content: unknown }>; tools?: unknown[]; tool_choice?: unknown; parameters?: Record<string, unknown>; schema_name?: string }
export interface GraphRequestLog {
  attempt_id: string; job_id: string; graph_version: string; unit_id: string; phase: string
  status: 'started' | 'completed' | 'failed' | 'interrupted'; unit_status: string | null; disposition: string
  started_at: string | null; finished_at: string | null; elapsed_ms: number | null
  error_code: string | null; http_status: number | null; provider_code: string | null; request_id: string | null; error_summary: string | null
  usage: { input_tokens?: number | null; output_tokens?: number | null } | null; content_origin: string
}
export interface GraphRequestPage { items: GraphRequestLog[]; total: number; offset: number; limit: number }
export interface GraphRequestDetail {
  attempt: GraphRequestLog; request: GraphRequestSnapshot | null; response: unknown; error: Partial<GraphRequestError>
  content_origin: 'captured' | 'reconstructed' | 'unavailable'; reconstruction_limits: string[]
  decisions: Array<{ decision_id: number; action: 'skip' | 'undo'; reason: string; created_at: string }>
  can_skip: boolean; can_undo: boolean; location: GraphSkipRange | null; core_text?: string
  skip_blocked_reason?: string | null; undo_blocked_reason?: string | null
}
export interface GraphRequestFilters { job_id?: string; status?: string; phase?: string; unit_id?: string; error_code?: string; started_after?: string; started_before?: string }
export interface GraphBuildLogPage { items: Array<{ job_id: string; version: string; status: string; created_at: string }>; total: number; offset: number; limit: number }
export interface GraphSkipRequest { graph_version: string; unit_ids: string[]; reason: string }
export interface GraphSkipPreview { graph_version: string; unit_count: number; items: GraphSkipRange[]; skipped_characters?: number; message: string }
export interface GraphStatus {
  available: boolean; active_version: string | null; error_code: string | null
  configured: boolean; model_name: string | null; source_characters: number; estimated_extraction_units: number
  request_timeout_seconds?: number | null; timeout_retries?: number | null; max_output_tokens?: number | null
  extraction_concurrency?: number | null; resolution_concurrency?: number | null; rate_limit_retries?: number | null
  job: GraphJob | null; counts?: { entity_count: number; relation_count: number }
  coverage?: GraphCoverage
  revision?: { operation: GraphRevisionOperation; pending_corrections: number }
  ontology: { entity_types: string[]; relation_types: Array<{ type: string; label: string; symmetric: boolean }> }
}
export interface GraphFilters { startChapterId?: string; endChapterId?: string; entityTypes?: string[]; relationTypes?: string[] }
export interface GraphContext { span: GraphSpan; chunks: NovelChunk[] }

export type GraphRevisionOperation = 'build' | 'merge' | 'restore' | 'correction'
export interface GraphRevision {
  coverage?: GraphCoverage
  version: string; parent_version: string | null; operation: GraphRevisionOperation
  created_at: string; details: Record<string, unknown>; restored_from: string | null
  entity_count: number; relation_count: number; current: boolean; can_restore: boolean
  restore_blocked_reason: string | null
}
export interface GraphHistory {
  graph_version: string | null; items: GraphRevision[]; total: number; offset: number; limit: number
}
export interface GraphMergeRequest {
  version: string; entity_ids: string[]; canonical_name: string; replaces_correction_id?: string
}
export interface GraphMergePreview {
  graph_version: string
  entities: Array<{ id: string; name: string; aliases: string[]; mention_count: number }>
  target: { id: string; name: string; aliases: string[]; mention_count: number; mention_count_before: number }
  relation_count_before: number; relation_count_after: number; self_relations_removed: number
}
export interface GraphCorrection {
  id: string; basis_version: string; source_name: string; target_name: string
  entity_names?: string[]
  status: 'applied' | 'satisfied' | 'pending' | 'skipped'; reason: string | null
}
export interface GraphMutation { graph_version: string; operation: GraphRevisionOperation; details: Record<string, unknown> }
