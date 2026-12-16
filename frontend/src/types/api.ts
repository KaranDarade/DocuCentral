export type OrgRole = "admin" | "reviewer" | "viewer";

export interface UserResponse {
  id: string;
  email: string;
  full_name: string;
  is_active: boolean;
  created_at: string;
}

export interface AuthResponse {
  user: UserResponse;
  active_organization_id: string | null;
}

export interface SessionResponse {
  id: string;
  active_organization_id: string | null;
  ip_address: string | null;
  user_agent: string | null;
  last_seen_at: string;
  idle_expires_at: string;
  absolute_expires_at: string;
  created_at: string;
  is_current: boolean;
}

export interface OrganizationResponse {
  id: string;
  name: string;
  slug: string;
  lifecycle_status?: string;
  lifecycle_generation?: number;
  deactivation_requested_at?: string | null;
  deactivated_at?: string | null;
  deactivation_reason?: string | null;
  created_at: string;
  role: OrgRole | null;
}

export interface OrgLifecycleStatusResponse {
  id: string;
  name: string;
  slug: string;
  lifecycle_status: string;
  lifecycle_generation: number;
  deactivation_requested_at: string | null;
  deactivated_at: string | null;
  deactivation_reason: string | null;
  active_running_jobs: number;
  active_execution_leases: number;
  created_at: string;
}

export interface MemberResponse {
  id: string;
  user_id: string;
  email: string;
  full_name: string;
  role: OrgRole;
  created_at: string;
}

export interface InviteResponse {
  id: string;
  organization_id: string;
  email: string;
  role: OrgRole;
  expires_at: string;
  accepted_at: string | null;
  revoked_at: string | null;
  created_at: string;
  status?: "pending" | "accepted" | "revoked" | "expired";
}

export interface InvitePreviewResponse {
  organization_id: string;
  organization_name: string;
  email: string;
  role: OrgRole;
  expires_at: string;
}

export interface AuditEventResponse {
  id: string;
  organization_id: string;
  actor_user_id: string | null;
  actor_name: string;
  actor_email?: string | null;
  action: string;
  summary: string;
  resource_type: string;
  resource_id: string | null;
  document_id?: string | null;
  document_filename?: string | null;
  document_is_archived?: boolean;
  metadata_json: Record<string, unknown>;
  created_at: string;
}

export interface AuditEventListResponse {
  items: AuditEventResponse[];
  total: number;
  limit: number;
  offset: number;
  visibility_scope?: string | null;
}

export type AuditAssistantProviderMode =
  | "local_deterministic"
  | "local_ollama"
  | "external_cloud";

export type AuditHighlightEvidenceType =
  | "event"
  | "action_aggregate"
  | "actor_aggregate"
  | "period_comparison";

export interface ConversationQuestionTurn {
  question: string;
}

export interface AuditAssistantQueryRequest {
  question: string;
  conversation_history: ConversationQuestionTurn[];
}

export interface AuditHighlightItem {
  text: string;
  evidence_type: AuditHighlightEvidenceType;
  event_ids: string[];
  event_aliases: string[];
  aggregate_key: string | null;
}

export interface AuditActionCountItem {
  action: string;
  count: number;
}

export interface AuditActorCountItem {
  actor_user_id: string | null;
  actor_name: string;
  actor_email: string | null;
  count: number;
}

export interface AuditPeriodComparisonResponse {
  primary_total: number;
  comparison_total: number;
  delta: number;
}

export interface AuditAggregateSummaryResponse {
  total_matching: number;
  returned_count: number;
  truncated: boolean;
  action_counts: AuditActionCountItem[];
  top_actors: AuditActorCountItem[];
  comparison_counts: AuditPeriodComparisonResponse | null;
}

export interface AppliedAuditFiltersResponse {
  actions: string[];
  actor: string | null;
  resource_type: string | null;
  document_query: string | null;
  search_query: string | null;
  date_from: string | null;
  date_to: string | null;
  comparison_date_from: string | null;
  comparison_date_to: string | null;
  sort_order: "desc" | "asc";
  limit: number;
  include_assistant_usage: boolean;
}

export interface AuditAssistantProviderMetadata {
  provider: string;
  model: string;
  external_ai_enabled: boolean;
  degraded: boolean;
  mode: AuditAssistantProviderMode;
}

export interface AuditAssistantQueryResponse {
  status: "answered" | "no_results" | "needs_clarification" | "out_of_scope";
  summary: string;
  highlights: AuditHighlightItem[];
  limitations: string | null;
  explanation_source:
    | "ai"
    | "deterministic_local"
    | "deterministic_fallback"
    | "system_guardrail";
  applied_filters: AppliedAuditFiltersResponse;
  aggregates: AuditAggregateSummaryResponse;
  ambiguous_actors: string[];
  events: AuditEventResponse[];
  provider_metadata: AuditAssistantProviderMetadata;
}

export interface AuditAssistantPromptSuggestion {
  label: string;
  question: string;
  category: string;
}

export interface AuditAssistantCapabilities {
  actions: string[];
  resource_types: string[];
  max_question_length: number;
  max_history_turns: number;
  max_results_per_query: number;
  max_lookback_days: number;
  read_only: boolean;
}

export interface AuditAssistantSuggestionsResponse {
  suggestions: AuditAssistantPromptSuggestion[];
  capabilities: AuditAssistantCapabilities;
  external_ai_enabled: boolean;
  provider_mode: AuditAssistantProviderMode;
  provider_label: string;
  model_label: string;
}

export interface DocumentVersionResponse {
  id: string;
  version_number: number;
  mime_type: string;
  size_bytes: number;
  content_sha256: string;
  page_count: number | null;
  created_at: string;
}

export interface DocumentResponse {
  id: string;
  organization_id: string;
  title: string;
  original_filename: string;
  mime_type: string;
  size_bytes: number;
  content_sha256: string;
  status: string;
  current_version: number;
  document_type_slug: string | null;
  uploaded_by_user_id: string | null;
  tags: string[];
  metadata_json: Record<string, unknown>;
  last_error: string | null;
  created_at: string;
  updated_at: string;
}

export interface DocumentDetailResponse extends DocumentResponse {
  versions: DocumentVersionResponse[];
}

export interface DocumentListResponse {
  items: DocumentResponse[];
  total: number;
}

export interface DocumentPageResponse {
  id: string;
  page_number: number;
  extracted_text: string;
  ocr_used: boolean;
  ocr_confidence: number | null;
  width: number | null;
  height: number | null;
  char_count: number;
}

export interface ExtractedFieldResponse {
  id: string;
  field_key: string;
  field_label: string;
  field_type: string;
  raw_value: string | null;
  normalized_value: Record<string, unknown> | null;
  raw_confidence: number;
  calibrated_confidence: number | null;
  source_page: number | null;
  source_quote: string | null;
  is_verified: boolean;
  verified_at: string | null;
}

export interface ValidationResultResponse {
  id: string;
  rule_key: string;
  rule_label: string;
  severity: string;
  passed: boolean;
  message: string;
  field_keys: string[];
}

export interface DocumentExtractionResponse {
  document_id: string;
  document_type_slug: string | null;
  status: string;
  fields: ExtractedFieldResponse[];
  validations: ValidationResultResponse[];
}

export interface ReviewQueueItemResponse {
  id: string;
  organization_id: string;
  document_id: string;
  version_number: number;
  status: string;
  priority: number;
  assigned_to_user_id: string | null;
  reason: string;
  completed_by_user_id: string | null;
  completed_at: string | null;
  created_at: string;
  updated_at: string;
  document_title: string | null;
  document_type_slug: string | null;
}

export interface ReviewDecisionResponse {
  id: string;
  review_task_id: string;
  document_id: string;
  actor_user_id: string | null;
  decision: string;
  comment: string;
  field_diffs: Record<string, { before?: string | null; after?: string | null }>;
  created_at: string;
}

export interface ReviewWorkspaceResponse {
  task: ReviewQueueItemResponse;
  document: DocumentResponse;
  pages: DocumentPageResponse[];
  fields: ExtractedFieldResponse[];
  validations: ValidationResultResponse[];
  decisions: ReviewDecisionResponse[];
}

export interface SearchHitResponse {
  chunk_id: string;
  document_id: string;
  document_title: string;
  page_number: number;
  excerpt: string;
  score: number;
}

export interface CitationItem {
  index: number;
  chunk_id: string;
  document_id: string;
  document_title: string;
  page_number: number;
  excerpt: string;
  score: number;
}

export interface ConversationResponse {
  id: string;
  title: string;
  document_ids: string[];
  created_at: string;
  updated_at: string;
}

export interface ConversationMessageResponse {
  id: string;
  conversation_id: string;
  role: "user" | "assistant";
  content: string;
  citations: CitationItem[];
  prompt_tokens: number;
  completion_tokens: number;
  created_at: string;
}

export interface ConversationDetailResponse extends ConversationResponse {
  messages: ConversationMessageResponse[];
}

export interface WorkflowRuleResponse {
  id: string;
  name: string;
  trigger_event: string;
  condition_json: Record<string, unknown>;
  actions_json: Array<Record<string, unknown>>;
  is_active: boolean;
  created_at: string;
}

export interface WorkflowExecutionResponse {
  id: string;
  workflow_rule_id: string;
  document_id: string | null;
  trigger_event: string;
  status: string;
  actions_taken: string[];
  error_message: string | null;
  created_at: string;
}

export interface WebhookDeliveryResponse {
  id: string;
  workflow_rule_id: string | null;
  target_url: string;
  event_type: string;
  response_status: number | null;
  success: boolean;
  error_message: string | null;
  created_at: string;
}

export interface NotificationResponse {
  id: string;
  kind: string;
  title: string;
  body: string;
  link_path: string | null;
  is_read: boolean;
  read_at: string | null;
  created_at: string;
}

export interface NotificationListResponse {
  items: NotificationResponse[];
  unread_count: number;
}

export interface NotificationPreferenceSchema {
  in_app_enabled: boolean;
  email_enabled: boolean;
  notify_on_review: boolean;
  notify_on_workflow: boolean;
}

export interface DocumentTypeResponse {
  id: string;
  organization_id: string;
  slug: string;
  name: string;
  description: string;
  field_schema: Record<string, unknown>[];
  validation_rules: Record<string, unknown>[];
  is_active: boolean;
  created_at: string;
}

export interface EvalDatasetResponse {
  id: string;
  name: string;
  document_type_slug: string | null;
  description: string;
  created_at: string;
}

export interface EvalRunResponse {
  id: string;
  dataset_id: string;
  provider: string;
  model_name: string;
  calibration_count: number;
  holdout_count: number;
  classification_accuracy: number;
  field_exact_f1: number;
  raw_ece: number;
  calibrated_ece: number;
  raw_brier: number;
  calibrated_brier: number;
  calibration_params: Record<string, unknown>;
  created_at: string;
}

export interface AIOpsSummaryResponse {
  total_ai_runs: number;
  avg_latency_ms: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  jobs: Record<string, number>;
  latest_eval_run: EvalRunResponse | null;
}

export interface AIRunResponse {
  id: string;
  document_id: string | null;
  version_number: number | null;
  task_type: string;
  provider: string;
  model_name: string;
  status: string;
  prompt_tokens: number;
  completion_tokens: number;
  latency_ms: number;
  error_message: string | null;
  created_at: string;
}

export interface MessageResponse {
  message: string;
}

export interface ApiErrorPayload {
  error: {
    code: string;
    message: string;
    request_id?: string | null;
  };
}

export interface DevOutboxSummary {
  id: string;
  kind: string;
  to: string;
  subject: string;
  action_url: string;
  created_at: string;
}

export interface DevOutboxMessage extends DevOutboxSummary {
  body: string;
  html_body: string | null;
}

export interface DevOutboxListResponse {
  items: DevOutboxSummary[];
  total: number;
  max_capacity: number;
}

export interface DevOutboxClearResponse {
  cleared: number;
  message: string;
}
