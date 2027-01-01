import type {
  AuthStatus,
  CapabilitiesResponse,
  ConnectionPayload,
  ConnectionResponse,
  ConnectionTestResult,
  CronPreviewResponse,
  DirectoryRulePayload,
  JobPayload,
  JobResponse,
  JobRunRecord,
  LogEntry,
  NetworkProxyConfig,
  NetworkProxyConfigResponse,
  NotifierPayload,
  NotifierResponse,
  NotifierTestResult,
  OverviewResponse,
  RouteTestResult,
  RulePreviewResult,
  SystemSettings,
  SystemSettingsUpdate,
  TransfersSnapshot,
} from './types';

const TOKEN_KEY = 'fileflow_auth_token';

export function getStoredToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setStoredToken(token: string | null): void {
  if (token) {
    localStorage.setItem(TOKEN_KEY, token);
  } else {
    localStorage.removeItem(TOKEN_KEY);
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers || {});
  if (!headers.has('Content-Type') && init.body) {
    headers.set('Content-Type', 'application/json');
  }
  const token = getStoredToken();
  if (token) {
    headers.set('Authorization', `Bearer ${token}`);
  }
  const res = await fetch(path, {
    ...init,
    headers,
    credentials: 'same-origin',
  });
  if (res.status === 401) {
    window.dispatchEvent(new CustomEvent('fileflow:unauthorized'));
  }
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const errJson = await res.json();
      detail = errJson.detail || errJson.message || detail;
    } catch {
      const txt = await res.text();
      if (txt) detail = txt;
    }
    throw new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
  }
  return (await res.json()) as T;
}

export const api = {
  authStatus: () => request<AuthStatus>('/api/auth/status'),
  login: async (payload: { username?: string; password?: string; token?: string }) => {
    const res = await request<{ ok: boolean; token: string; username: string }>(
      '/api/auth/login',
      { method: 'POST', body: JSON.stringify(payload) }
    );
    if (res.token) setStoredToken(res.token);
    return res;
  },
  logout: async () => {
    await request('/api/auth/logout', { method: 'POST' });
    setStoredToken(null);
  },
  getCapabilities: () => request<CapabilitiesResponse>('/api/capabilities'),
  getOverview: () => request<OverviewResponse>('/api/overview'),
  getTransfers: () => request<TransfersSnapshot>('/api/transfers'),

  listConnections: () => request<ConnectionResponse[]>('/api/connections'),
  createConnection: (payload: ConnectionPayload) =>
    request<ConnectionResponse>('/api/connections', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateConnection: (id: string, payload: ConnectionPayload) =>
    request<ConnectionResponse>(`/api/connections/${encodeURIComponent(id)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteConnection: (id: string) =>
    request<{ deleted: boolean }>(`/api/connections/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    }),
  testSavedConnection: (id: string) =>
    request<ConnectionTestResult>(`/api/connections/${encodeURIComponent(id)}/test`, {
      method: 'POST',
    }),
  testAdhocConnection: (connection: ConnectionPayload, existingId?: string | null) =>
    request<ConnectionTestResult>('/api/connections/test', {
      method: 'POST',
      body: JSON.stringify({ existing_id: existingId || null, connection }),
    }),
  resetConnectionHostKey: (id: string) =>
    request<ConnectionResponse>(`/api/connections/${encodeURIComponent(id)}/reset-host-key`, {
      method: 'POST',
    }),

  getNetworkProxy: () => request<NetworkProxyConfigResponse>('/api/network/proxy'),
  saveNetworkProxy: (payload: NetworkProxyConfig) =>
    request<NetworkProxyConfigResponse>('/api/network/proxy', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  testRoute: (payload: {
    target_host: string;
    target_port: number;
    proxy_policy: string;
    probe: boolean;
    timeout_seconds?: number;
  }) =>
    request<RouteTestResult>('/api/network/route-test', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  listNotifiers: () => request<NotifierResponse[]>('/api/notifiers'),
  createNotifier: (payload: NotifierPayload) =>
    request<NotifierResponse>('/api/notifiers', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  updateNotifier: (id: string, payload: NotifierPayload) =>
    request<NotifierResponse>(`/api/notifiers/${encodeURIComponent(id)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteNotifier: (id: string) =>
    request<{ deleted: boolean }>(`/api/notifiers/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    }),
  testSavedNotifier: (id: string) =>
    request<NotifierTestResult>(`/api/notifiers/${encodeURIComponent(id)}/test`, {
      method: 'POST',
    }),
  testAdhocNotifier: (notifier: NotifierPayload, existingId?: string | null) =>
    request<NotifierTestResult>('/api/notifiers/test', {
      method: 'POST',
      body: JSON.stringify({ existing_id: existingId || null, notifier }),
    }),

  listJobs: () => request<JobResponse[]>('/api/jobs'),
  createJob: (payload: JobPayload) =>
    request<JobResponse>('/api/jobs', { method: 'POST', body: JSON.stringify(payload) }),
  updateJob: (id: string, payload: JobPayload) =>
    request<JobResponse>(`/api/jobs/${encodeURIComponent(id)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
  deleteJob: (id: string) =>
    request<{ deleted: boolean }>(`/api/jobs/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  toggleJob: (id: string, enabled: boolean) =>
    request<JobResponse>(`/api/jobs/${encodeURIComponent(id)}/toggle`, {
      method: 'POST',
      body: JSON.stringify({ enabled }),
    }),
  runJobNow: (id: string) =>
    request<{ run_id: string; status: string }>(`/api/jobs/${encodeURIComponent(id)}/run`, {
      method: 'POST',
    }),
  cancelJob: (id: string) =>
    request<{ job_id: string; run_id: string; status: string }>(
      `/api/jobs/${encodeURIComponent(id)}/cancel`,
      { method: 'POST' }
    ),
  pauseJob: (id: string) =>
    request<{ job_id: string; job_name?: string; run_id?: string; status: string }>(
      `/api/jobs/${encodeURIComponent(id)}/pause`,
      { method: 'POST' }
    ),
  resumeJob: (id: string) =>
    request<{ job_id?: string; job_name?: string; run_id?: string; status: string }>(
      `/api/jobs/${encodeURIComponent(id)}/resume`,
      { method: 'POST' }
    ),
  runRuleNow: (jobId: string, ruleId: string) =>
    request<{ run_id: string; status: string }>(
      `/api/jobs/${encodeURIComponent(jobId)}/rules/${encodeURIComponent(ruleId)}/run`,
      { method: 'POST' }
    ),
  previewSavedRule: (jobId: string, ruleId: string) =>
    request<RulePreviewResult>(
      `/api/jobs/${encodeURIComponent(jobId)}/rules/${encodeURIComponent(ruleId)}/preview`,
      { method: 'POST' }
    ),
  previewDraftRule: (payload: {
    connection_ref: string;
    job_id?: string | null;
    job_name?: string;
    target_root?: string | null;
    rule: DirectoryRulePayload;
  }) =>
    request<RulePreviewResult>('/api/jobs/preview-rule', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  resetRuleDedup: (jobId: string, ruleId: string) =>
    request<{ cleared_records: number; rule_name: string }>(
      `/api/jobs/${encodeURIComponent(jobId)}/rules/${encodeURIComponent(ruleId)}/dedup`,
      { method: 'DELETE' }
    ),
  previewCron: (schedule: string, count = 5) =>
    request<CronPreviewResponse>('/api/jobs/preview-cron', {
      method: 'POST',
      body: JSON.stringify({ schedule, count }),
    }),

  listRuns: (jobId?: string, limit = 50) => {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (jobId) qs.set('job_id', jobId);
    return request<JobRunRecord[]>(`/api/runs?${qs.toString()}`);
  },
  queryLogs: (params: {
    job_id?: string;
    rule_id?: string;
    run_id?: string;
    level?: string;
    search?: string;
    limit?: number;
  }) => {
    const qs = new URLSearchParams();
    if (params.job_id) qs.set('job_id', params.job_id);
    if (params.rule_id) qs.set('rule_id', params.rule_id);
    if (params.run_id) qs.set('run_id', params.run_id);
    if (params.level) qs.set('level', params.level);
    if (params.search) qs.set('search', params.search);
    qs.set('limit', String(params.limit || 250));
    return request<LogEntry[]>(`/api/logs?${qs.toString()}`);
  },
  buildLogStreamUrl: (params: { job_id?: string; rule_id?: string; level?: string }) => {
    const qs = new URLSearchParams();
    if (params.job_id) qs.set('job_id', params.job_id);
    if (params.rule_id) qs.set('rule_id', params.rule_id);
    if (params.level) qs.set('level', params.level);
    const token = getStoredToken();
    if (token) qs.set('token', token);
    const query = qs.toString();
    return `/api/logs/stream${query ? `?${query}` : ''}`;
  },
  buildLogDownloadUrl: () => {
    const token = getStoredToken();
    return token ? `/api/logs/download?token=${encodeURIComponent(token)}` : '/api/logs/download';
  },

  getSystemSettings: () => request<SystemSettings>('/api/system/settings'),
  updateSystemSettings: (payload: SystemSettingsUpdate) =>
    request<SystemSettings>('/api/system/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    }),
};

export function formatBytes(bytes?: number | null): string {
  if (bytes === null || bytes === undefined || bytes <= 0) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let val = bytes;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return `${val >= 100 || idx === 0 ? val.toFixed(0) : val.toFixed(2)} ${units[idx]}`;
}

export function formatSpeed(bytesPerSecond?: number | null): string {
  if (!bytesPerSecond || bytesPerSecond <= 0) return '0.00 MB/s';
  return `${(bytesPerSecond / (1024 * 1024)).toFixed(2)} MB/s`;
}

export function formatEta(seconds?: number | null): string {
  if (seconds === null || seconds === undefined) return '—';
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (m < 60) return `${m}m ${rem}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

export function formatDateTime(iso?: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString('zh-CN', {
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
}

export function localDatetimeInputToUtcIso(localVal: string): string {
  if (!localVal) return '';
  const d = new Date(localVal);
  if (Number.isNaN(d.getTime())) return localVal;
  return d.toISOString().replace('.000Z', 'Z');
}

export function utcIsoToLocalDatetimeInput(isoVal?: string | null): string {
  if (!isoVal) return '';
  const d = new Date(isoVal);
  if (Number.isNaN(d.getTime())) return '';
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(
    d.getHours()
  )}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
