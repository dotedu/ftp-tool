export type ProxyPolicy = string;
export type RouteAction = string;
export type TimeFilterMode = 'none' | 'since' | 'before' | 'range' | 'last';
export type ExecutionMode = 'serial' | 'parallel';
export type SkipReason =
  | 'WillDownload'
  | 'Outdated'
  | 'Excluded'
  | 'NotIncluded'
  | 'SizeFiltered'
  | 'AlreadyDownloaded'
  | 'DigestExists';

export interface JsonSchemaProperty {
  type?: string;
  title?: string;
  enum?: string[];
  enum_labels?: Record<string, string>;
  default?: unknown;
  secret?: boolean;
  unit?: string;
  multiline?: boolean;
  visible_when?: Record<string, unknown>;
  items?: JsonSchemaProperty;
  description?: string;
}

export interface JsonSchema {
  type?: string;
  properties?: Record<string, JsonSchemaProperty>;
  required?: string[];
}

export interface CatalogOption {
  value: string;
  label: string;
}

export interface NotificationEventOption extends CatalogOption {
  default_severity: string;
}

export interface DialerCapability {
  adapter_id: string;
  scheme: string;
  display_name: string;
  contract_version: string;
  supports_remote_dns: boolean;
  supports_auth: boolean;
  secret_fields: string[];
  config_schema: JsonSchema;
  is_proxy: boolean;
  default_port: number | null;
}

export interface TransportCapability {
  adapter_id: string;
  protocol_id: string;
  display_name: string;
  contract_version: string;
  default_port: number;
  supports_host_key_pinning: boolean;
  supports_channel_multiplex: boolean;
  supports_resume_offset: boolean;
  supports_private_key: boolean;
  secret_fields: string[];
  config_schema: JsonSchema;
}

export interface NotifierCapability {
  adapter_id: string;
  channel_type: string;
  display_name: string;
  contract_version: string;
  supports_signing: boolean;
  supports_severity_level: boolean;
  secret_fields: string[];
  config_schema: JsonSchema;
}

export interface CapabilitiesResponse {
  masked_secret: string;
  dialers: DialerCapability[];
  transports: TransportCapability[];
  notifiers: NotifierCapability[];
  notification_events: NotificationEventOption[];
  route_rule_types: CatalogOption[];
  proxy_policies: CatalogOption[];
  route_actions: CatalogOption[];
  log_levels: CatalogOption[];
  time_filter_modes: CatalogOption[];
  credential_encryption_enabled: boolean;
}

export interface ConnectionPayload {
  name: string;
  protocol: string;
  host: string;
  port: number | null;
  username: string;
  proxy_policy: ProxyPolicy;
  timeout_seconds: number;
  max_concurrent_sessions: number;
  options: Record<string, unknown>;
  host_key_type?: string | null;
  host_key_base64?: string | null;
  host_key_fingerprint?: string | null;
}

export interface ConnectionResponse {
  id: string;
  name: string;
  protocol: string;
  host: string;
  port: number;
  username: string;
  proxy_policy: ProxyPolicy;
  host_key_pinned: boolean;
  host_key_type?: string | null;
  host_key_fingerprint?: string | null;
  options: Record<string, unknown>;
  timeout_seconds: number;
  max_concurrent_sessions: number;
  active_sessions: number;
  referenced_jobs_count: number;
  created_at: string;
  updated_at: string;
}

export interface ConnectionTestResult {
  ok: boolean;
  error_type?: string;
  message: string;
  protocol?: string;
  host?: string;
  working_directory?: string;
  entries_in_root?: number;
  route_action?: RouteAction;
  route_detail?: string;
  host_key?: string | null;
  host_key_type?: string | null;
  host_key_base64?: string | null;
  host_key_fingerprint?: string | null;
  host_key_newly_pinned?: boolean;
  latency_ms?: number;
}

export interface NetworkRoutingRule {
  id: string;
  enabled: boolean;
  type: string;
  pattern: string;
  action: RouteAction;
  remark: string;
}

export interface NetworkProxyConfig {
  enabled: boolean;
  protocol: string;
  host: string;
  port: number;
  username?: string | null;
  password?: string | null;
  default_policy: RouteAction;
  rules: NetworkRoutingRule[];
}

export interface NetworkProxyConfigResponse {
  enabled: boolean;
  protocol: string;
  host: string;
  port: number;
  username?: string | null;
  has_password: boolean;
  password_masked?: string | null;
  default_policy: RouteAction;
  rules: NetworkRoutingRule[];
}

export interface RouteTestResult {
  ok: boolean;
  target: string;
  action: RouteAction;
  matched_rule: string;
  proxy_summary?: string | null;
  latency_ms: number | null;
  message: string;
}

export interface NotifierPayload {
  name: string;
  channel_type: string;
  enabled: boolean;
  config: Record<string, unknown>;
  proxy_policy: ProxyPolicy;
}

export interface NotifierResponse {
  id: string;
  name: string;
  channel_type: string;
  enabled: boolean;
  config: Record<string, unknown>;
  proxy_policy: ProxyPolicy;
  created_at: string;
  updated_at: string;
}

export interface NotifierTestResult {
  ok: boolean;
  channel_type: string;
  event_type?: string;
  message: string;
}

export interface TimeFilterConfig {
  mode: TimeFilterMode;
  value?: string | null;
  start?: string | null;
  end?: string | null;
}

export interface DirectoryRulePayload {
  id?: string | null;
  name: string;
  enabled: boolean;
  remote_path: string;
  target_subdir: string;
  recursive: boolean;
  exclude_dirs: string[];
  time_filter: TimeFilterConfig;
  include: string[];
  exclude: string[];
  min_file_size?: number | string | null;
  max_file_size?: number | string | null;
  delete_remote_after_download: boolean;
}

export interface DirectoryRuleResponse extends DirectoryRulePayload {
  id: string;
  job_id: string;
  sort_order: number;
  effective_target_subdir: string;
  dedup_records_count: number;
  last_run_at?: string | null;
  last_status?: string | null;
  last_downloaded_count: number;
  last_error?: string | null;
}

export interface JobExecutionConfig {
  mode: ExecutionMode;
  max_parallel_rules: number;
  retry_count: number;
  retry_delay_seconds: number;
  timeout_seconds: number;
  resume_download: boolean;
  uid?: number | null;
  gid?: number | null;
}

export interface JobPayload {
  name: string;
  enabled: boolean;
  run_on_startup: boolean;
  schedule: string;
  connection_ref: string;
  target_root?: string | null;
  execution: JobExecutionConfig;
  directory_rules: DirectoryRulePayload[];
}

export interface JobResponse {
  id: string;
  name: string;
  enabled: boolean;
  run_on_startup: boolean;
  schedule: string;
  connection_id: string;
  connection_ref: string;
  connection_protocol: string;
  connection_host: string;
  target_root?: string | null;
  effective_target_root: string;
  execution: JobExecutionConfig;
  directory_rules: DirectoryRuleResponse[];
  is_running: boolean;
  next_run_at?: string | null;
  last_run_at?: string | null;
  last_success_at?: string | null;
  last_failure_at?: string | null;
  last_status: string;
  last_error?: string | null;
  total_downloaded: number;
  created_at: string;
  updated_at: string;
}

export interface PreviewFileItem {
  remote_path: string;
  relative_path: string;
  filename: string;
  size: number;
  mtime_utc: string;
  mtime_epoch: number;
  local_target_path: string;
  action: 'download' | 'skip';
  reason: SkipReason;
  detail?: string | null;
}

export interface RulePreviewResult {
  job_name: string;
  rule_name: string;
  remote_path: string;
  effective_target_dir: string;
  enumerated_files: number;
  pruned_dirs: string[];
  will_download_count: number;
  will_download_bytes: number;
  skipped_count: number;
  reason_counts: Record<string, number>;
  files: PreviewFileItem[];
}

export interface CronPreviewResponse {
  valid: boolean;
  timezone: string;
  error?: string;
  next_runs: Array<{ local: string; utc: string }>;
}

export interface JobRunRecord {
  id: string;
  job_id: string;
  job_name: string;
  rule_id?: string | null;
  rule_name?: string | null;
  trigger_type: string;
  status: string;
  started_at: string;
  finished_at?: string | null;
  scanned_files: number;
  downloaded_files: number;
  downloaded_bytes: number;
  skipped_files: number;
  failed_files: number;
  pruned_dirs: number;
  error_message?: string | null;
  summary: {
    tcp_connections_opened?: number;
    sessions_opened?: number;
    effective_parallel_rules?: number;
    duration_seconds?: number;
    rules?: Array<{
      rule_id: string;
      rule_name: string;
      remote_path: string;
      target_dir: string;
      scanned_files: number;
      downloaded_files: number;
      downloaded_bytes: number;
      skipped_files: number;
      failed_files: number;
      pruned_dirs: string[];
      reason_counts: Record<string, number>;
      errors: string[];
    }>;
  };
}

export interface LogEntry {
  id?: number;
  timestamp: string;
  level: string;
  logger?: string;
  job_id?: string | null;
  job_name?: string | null;
  rule_id?: string | null;
  rule_name?: string | null;
  run_id?: string | null;
  message: string;
}

export interface ActiveRunProgress {
  job_id: string;
  job_name: string;
  run_id: string;
  trigger_type: string;
  rule_id?: string | null;
  started_at: string;
  status: string;
  cancelling: boolean;
  current_file?: string | null;
  current_rule?: string | null;
  file_downloaded_bytes: number;
  file_total_bytes: number;
  percent: number;
  speed_bps: number;
  eta_seconds?: number | null;
  files_completed: number;
  files_total: number;
  downloaded_files: number;
  downloaded_bytes: number;
}

export interface TransferSummary {
  active_files: number;
  queued_files: number;
  paused_jobs: number;
  active_jobs: number;
  total_speed_bps: number;
}

export interface DownloadingTransferItem {
  job_id: string;
  job_name: string;
  rule_id: string;
  rule_name: string;
  filename: string;
  remote_path: string;
  local_path: string;
  downloaded_bytes: number;
  total_bytes: number;
  percent: number;
  speed_bps: number;
  eta_seconds?: number | null;
  started_at: string;
}

export interface QueuedTransferItem {
  job_id: string;
  job_name: string;
  rule_id: string;
  rule_name: string;
  filename: string;
  remote_path: string;
  local_path: string;
  total_bytes: number;
}

export interface PausedJobItem {
  job_id: string;
  job_name: string;
  job_enabled: boolean;
  last_status: string;
  last_run_at?: string | null;
  last_error?: string | null;
  target_root?: string | null;
  effective_target_root: string;
  rules_count: number;
}

export interface RecentTransferItem {
  job_id: string;
  job_name: string;
  rule_id: string;
  rule_name: string;
  filename: string;
  remote_path: string;
  local_path: string;
  status: string;
  downloaded_bytes: number;
  total_bytes: number;
  finished_at: string;
  error?: string | null;
}

export interface TransfersSnapshot {
  summary: TransferSummary;
  downloading: DownloadingTransferItem[];
  queued: QueuedTransferItem[];
  queued_total: number;
  paused: PausedJobItem[];
  recent: RecentTransferItem[];
}

export interface OverviewResponse {
  download_dir?: string;
  allowed_download_roots?: string[];
  is_container?: boolean;
  stats: {
    connections_count: number;
    jobs_total: number;
    jobs_enabled: number;
    dedup_records_total: number;
    success_runs: number;
    failed_runs: number;
    cancelled_runs: number;
    downloaded_files_total: number;
    downloaded_bytes_total: number;
  };
  active_runs: ActiveRunProgress[];
  active_sessions: Record<string, number>;
  active_sessions_total: number;
  server_time: {
    utc: string;
    local: string;
    timezone: string;
  };
  disk_remaining_bytes: number | null;
  credential_encryption_enabled: boolean;
  jobs: JobResponse[];
  recent_runs: JobRunRecord[];
}

export interface SystemSettings {
  log_level: string;
  timezone: string;
  default_uid: number | null;
  default_gid: number | null;
  auth_enabled: boolean;
  auth_username: string;
  using_default_password: boolean;
  min_free_disk_mb: number;
  part_retention_days: number;
  socket_read_timeout_seconds: number;
  notification_cooldown_minutes: number;
  credential_encryption_enabled: boolean;
  paths: {
    data_dir: string;
    db_path: string;
    download_dir: string;
    log_file: string;
  };
}

export interface SystemSettingsUpdate {
  log_level?: string;
  default_uid?: number | null;
  clear_default_uid?: boolean;
  default_gid?: number | null;
  clear_default_gid?: boolean;
  auth_enabled?: boolean;
  min_free_disk_mb?: number;
  part_retention_days?: number;
  socket_read_timeout_seconds?: number;
  notification_cooldown_minutes?: number;
}

export interface AuthStatus {
  auth_enabled: boolean;
  authenticated: boolean;
  username: string | null;
}

export type NotifyFn = (message: string, tone?: 'info' | 'success' | 'error') => void;
