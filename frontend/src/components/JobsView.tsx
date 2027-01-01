import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Plus, RefreshCw, Play, Square, Pause, Pencil, Trash2, ChevronDown, ChevronUp,
  Copy, ArrowUp, ArrowDown, ListChecks, Eye, RotateCcw, Ban, Power,
} from 'lucide-react';
import { api, formatDateTime, localDatetimeInputToUtcIso, utcIsoToLocalDatetimeInput } from '../api';
import type {
  CapabilitiesResponse,
  ConnectionResponse,
  CronPreviewResponse,
  DirectoryRulePayload,
  ExecutionMode,
  JobPayload,
  JobResponse,
  NotifyFn,
  RulePreviewResult,
  TimeFilterMode,
} from '../types';
import { GsConfirmDialog } from './primitives/GsConfirmDialog';
import { GsInspectorDrawer } from './primitives/GsInspectorDrawer';
import { GsSegmented } from './primitives/GsSegmented';
import { GsStatusChip } from './primitives/GsStatusChip';
import type { StatusTone } from './primitives/GsStatusChip';
import { GsToggleSwitch } from './primitives/GsToggleSwitch';
import { PageHeader } from './primitives/PageHeader';
import { PreviewDrawer } from './PreviewDrawer';

interface Props {
  notify: NotifyFn;
  capabilities: CapabilitiesResponse;
}

const CRON_PRESETS = [
  { value: '*/30 * * * *', label: '每 30 分钟' },
  { value: '0 * * * *', label: '每小时' },
  { value: '0 */2 * * *', label: '每 2 小时' },
  { value: '0 2 * * *', label: '每日 02:00' },
  { value: '0 3 * * 1', label: '每周一 03:00' },
];

const STATUS_LABEL: Record<string, string> = {
  idle: '空闲',
  running: '运行中',
  success: '成功',
  partial: '部分',
  failed: '失败',
  cancelled: '已停止',
  paused: '已暂停',
  skipped_locked: '跳过',
};

const STATUS_TONE: Record<string, StatusTone> = {
  idle: 'neutral',
  running: 'info',
  success: 'online',
  partial: 'warn',
  failed: 'danger',
  cancelled: 'neutral',
  paused: 'warn',
  skipped_locked: 'neutral',
};

interface PathConfig {
  downloadDir: string;
  allowedRoots: string[];
  isContainer: boolean;
}

const DEFAULT_PATH_CONFIG: PathConfig = {
  downloadDir: '/download',
  allowedRoots: ['/download'],
  isContainer: false,
};

const WINDOWS_DRIVE_RE = /^[a-zA-Z]:/;

interface DestinationPreview {
  path: string;
  danger: boolean;
}

function isAbsolutePath(raw: string): boolean {
  return raw.startsWith('/') || raw.startsWith('\\') || WINDOWS_DRIVE_RE.test(raw);
}

function normalizeAbsolutePath(raw: string): string {
  const slashed = raw.replace(/\\/g, '/');
  const driveMatch = slashed.match(/^[a-zA-Z]:/);
  const prefix = driveMatch ? driveMatch[0] : '';
  const rest = prefix ? slashed.slice(prefix.length) : slashed;
  const leading = rest.startsWith('/');
  const segments: string[] = [];
  rest.split('/').forEach((seg) => {
    if (!seg || seg === '.') return;
    if (seg === '..') {
      if (segments.length > 0 && segments[segments.length - 1] !== '..') segments.pop();
      else if (!prefix) segments.push('..');
      return;
    }
    segments.push(seg);
  });
  return `${prefix}${leading ? '/' : ''}${segments.join('/')}`;
}

function isWithinRoot(root: string, target: string): boolean {
  const normalizedRoot = normalizeAbsolutePath(root).replace(/\/+$/, '');
  const normalizedTarget = normalizeAbsolutePath(target).replace(/\/+$/, '');
  return normalizedTarget === normalizedRoot || normalizedTarget.startsWith(`${normalizedRoot}/`);
}

function normalizeRuleSubdir(raw: string): { value: string; error?: string } {
  const text = raw.trim().replace(/\\/g, '/');
  if (!text) return { value: '' };
  if (text.startsWith('/') || WINDOWS_DRIVE_RE.test(text)) {
    return { value: '', error: '本地子目录须为相对路径' };
  }
  const parts = text.split('/').filter((seg) => seg && seg !== '.');
  if (parts.includes('..')) return { value: '', error: '本地子目录不能包含 ..' };
  return { value: parts.join('/') };
}

function joinDisplayPath(root: string, subdir: string): string {
  const sep = root.includes('\\') ? '\\' : '/';
  const base = root.replace(/[\\/]+$/, '');
  const segments = subdir.split('/').filter(Boolean);
  return [base || sep, ...segments].join(sep);
}

function describeDestination(
  targetRoot: string,
  remotePath: string,
  targetSubdir: string,
  config: PathConfig
): DestinationPreview {
  const rawRoot = targetRoot.trim();
  let rootDisplay = config.downloadDir;
  if (rawRoot) {
    const slashed = rawRoot.replace(/\\/g, '/');
    if (isAbsolutePath(slashed)) {
      const resolved = normalizeAbsolutePath(slashed);
      const roots = config.allowedRoots.length > 0 ? config.allowedRoots : [config.downloadDir];
      if (config.isContainer && !roots.some((allowed) => isWithinRoot(allowed, resolved))) {
        return { path: `越界：${resolved} 不在允许下载根目录内`, danger: true };
      }
      rootDisplay = WINDOWS_DRIVE_RE.test(rawRoot) ? rawRoot.replace(/[\\/]+$/, '') : resolved;
    } else {
      const parts = slashed.split('/').filter((seg) => seg && seg !== '.');
      if (parts.includes('..')) return { path: '目标根目录不能包含 ..', danger: true };
      rootDisplay = joinDisplayPath(config.downloadDir, parts.join('/'));
    }
  }
  const subdir = normalizeRuleSubdir(targetSubdir);
  if (subdir.error) return { path: subdir.error, danger: true };
  let effectiveSubdir = subdir.value;
  if (!effectiveSubdir) {
    const trimmedRemote = remotePath.trim().replace(/\/+$/, '');
    effectiveSubdir = trimmedRemote.split('/').pop() || 'root';
  }
  return { path: joinDisplayPath(rootDisplay, effectiveSubdir), danger: false };
}

const EXECUTION_OPTIONS = [
  { value: 'serial', label: '串行' },
  { value: 'parallel', label: '并行' },
];

interface RuleForm {
  key: string;
  id: string | null;
  name: string;
  enabled: boolean;
  remote_path: string;
  target_subdir: string;
  recursive: boolean;
  exclude_dirs: string;
  time_mode: TimeFilterMode;
  time_value: string;
  time_start: string;
  time_end: string;
  include: string;
  exclude: string;
  min_file_size: string;
  max_file_size: string;
  delete_remote_after_download: boolean;
}

interface JobForm {
  name: string;
  enabled: boolean;
  run_on_startup: boolean;
  schedule: string;
  connection_ref: string;
  target_root: string;
  mode: ExecutionMode;
  max_parallel_rules: string;
  retry_count: string;
  retry_delay_seconds: string;
  timeout_seconds: string;
  resume_download: boolean;
  rules: RuleForm[];
}

let ruleKeySeed = 1;
function newRule(): RuleForm {
  ruleKeySeed += 1;
  return {
    key: `rule-${ruleKeySeed}`,
    id: null,
    name: `规则 ${ruleKeySeed}`,
    enabled: true,
    remote_path: '/',
    target_subdir: '',
    recursive: false,
    exclude_dirs: '',
    time_mode: 'none',
    time_value: '',
    time_start: '',
    time_end: '',
    include: '',
    exclude: '',
    min_file_size: '',
    max_file_size: '',
    delete_remote_after_download: false,
  };
}

function ruleFromResponse(rule: JobResponse['directory_rules'][number]): RuleForm {
  ruleKeySeed += 1;
  const tf = rule.time_filter;
  return {
    key: `rule-${ruleKeySeed}`,
    id: rule.id,
    name: rule.name,
    enabled: rule.enabled,
    remote_path: rule.remote_path,
    target_subdir: rule.target_subdir || '',
    recursive: rule.recursive,
    exclude_dirs: (rule.exclude_dirs || []).join(', '),
    time_mode: tf.mode || 'none',
    time_value: tf.mode === 'last' ? tf.value || '' : tf.value || '',
    time_start: tf.start || '',
    time_end: tf.end || '',
    include: (rule.include || []).join(', '),
    exclude: (rule.exclude || []).join(', '),
    min_file_size: rule.min_file_size === null || rule.min_file_size === undefined ? '' : String(rule.min_file_size),
    max_file_size: rule.max_file_size === null || rule.max_file_size === undefined ? '' : String(rule.max_file_size),
    delete_remote_after_download: rule.delete_remote_after_download,
  };
}

function splitList(value: string): string[] {
  return value
    .split(/[,\n]/)
    .map((v) => v.trim())
    .filter(Boolean);
}

function ruleToPayload(rule: RuleForm): DirectoryRulePayload {
  const time_filter =
    rule.time_mode === 'none'
      ? { mode: 'none' as TimeFilterMode }
      : rule.time_mode === 'range'
      ? { mode: 'range' as TimeFilterMode, start: rule.time_start || null, end: rule.time_end || null }
      : { mode: rule.time_mode, value: rule.time_value || null };
  const minSize = rule.min_file_size.trim();
  const maxSize = rule.max_file_size.trim();
  return {
    id: rule.id || undefined,
    name: rule.name.trim(),
    enabled: rule.enabled,
    remote_path: rule.remote_path.trim() || '/',
    target_subdir: rule.target_subdir.trim(),
    recursive: rule.recursive,
    exclude_dirs: splitList(rule.exclude_dirs),
    time_filter,
    include: splitList(rule.include),
    exclude: splitList(rule.exclude),
    min_file_size: minSize ? minSize : null,
    max_file_size: maxSize ? maxSize : null,
    delete_remote_after_download: rule.delete_remote_after_download,
  };
}

function emptyJobForm(connections: ConnectionResponse[]): JobForm {
  return {
    name: '',
    enabled: true,
    run_on_startup: false,
    schedule: '*/30 * * * *',
    connection_ref: connections[0]?.id || '',
    target_root: '',
    mode: 'serial',
    max_parallel_rules: '1',
    retry_count: '3',
    retry_delay_seconds: '3',
    timeout_seconds: '60',
    resume_download: true,
    rules: [newRule()],
  };
}

export const JobsView: React.FC<Props> = ({ notify, capabilities }) => {
  const timeModeOptions = capabilities.time_filter_modes;
  const [jobs, setJobs] = useState<JobResponse[]>([]);
  const [connections, setConnections] = useState<ConnectionResponse[]>([]);
  const [loading, setLoading] = useState(false);
  const [expandedJobId, setExpandedJobId] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [editing, setEditing] = useState<JobResponse | null>(null);
  const [form, setForm] = useState<JobForm>(() => emptyJobForm([]));
  const [saving, setSaving] = useState(false);
  const [cronPreview, setCronPreview] = useState<CronPreviewResponse | null>(null);
  const [cronLoading, setCronLoading] = useState(false);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewTitle, setPreviewTitle] = useState('规则预览');
  const [previewResult, setPreviewResult] = useState<RulePreviewResult | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState<JobResponse | null>(null);
  const [confirmCancel, setConfirmCancel] = useState<JobResponse | null>(null);
  const [confirmDedup, setConfirmDedup] = useState<{ job: JobResponse; ruleId: string; ruleName: string } | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [pathConfig, setPathConfig] = useState<PathConfig>(DEFAULT_PATH_CONFIG);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [jobList, connList, overview] = await Promise.all([
        api.listJobs(),
        api.listConnections(),
        api.getOverview(),
      ]);
      setJobs(jobList);
      setConnections(connList);
      const downloadDir = overview.download_dir || DEFAULT_PATH_CONFIG.downloadDir;
      setPathConfig({
        downloadDir,
        allowedRoots:
          overview.allowed_download_roots && overview.allowed_download_roots.length > 0
            ? overview.allowed_download_roots
            : [downloadDir],
        isContainer: Boolean(overview.is_container),
      });
    } catch (err) {
      notify(err instanceof Error ? err.message : '任务加载失败', 'error');
    } finally {
      setLoading(false);
    }
  }, [notify]);

  useEffect(() => {
    load();
  }, [load]);

  const loadCronPreview = useCallback(async (schedule: string) => {
    if (!schedule.trim()) {
      setCronPreview(null);
      return;
    }
    setCronLoading(true);
    try {
      setCronPreview(await api.previewCron(schedule, 5));
    } catch (err) {
      setCronPreview({ valid: false, timezone: '', error: err instanceof Error ? err.message : 'Cron 预览失败', next_runs: [] });
    } finally {
      setCronLoading(false);
    }
  }, []);

  const openCreate = () => {
    setEditing(null);
    const initial = emptyJobForm(connections);
    setForm(initial);
    setCronPreview(null);
    setDrawerOpen(true);
    loadCronPreview(initial.schedule);
  };

  const openEdit = (job: JobResponse) => {
    setEditing(job);
    setForm({
      name: job.name,
      enabled: job.enabled,
      run_on_startup: job.run_on_startup,
      schedule: job.schedule,
      connection_ref: job.connection_id,
      target_root: job.target_root || '',
      mode: job.execution.mode,
      max_parallel_rules: String(job.execution.max_parallel_rules),
      retry_count: String(job.execution.retry_count),
      retry_delay_seconds: String(job.execution.retry_delay_seconds),
      timeout_seconds: String(job.execution.timeout_seconds),
      resume_download: job.execution.resume_download,
      rules: job.directory_rules.map(ruleFromResponse),
    });
    setCronPreview(null);
    setDrawerOpen(true);
    loadCronPreview(job.schedule);
  };

  const updateRule = (index: number, patch: Partial<RuleForm>) => {
    setForm((prev) => {
      const rules = prev.rules.slice();
      rules[index] = { ...rules[index], ...patch };
      return { ...prev, rules };
    });
  };

  const addRule = () => setForm((prev) => ({ ...prev, rules: [...prev.rules, newRule()] }));
  const duplicateRule = (index: number) => {
    setForm((prev) => {
      const rules = prev.rules.slice();
      const source = rules[index];
      const copy: RuleForm = { ...source, key: `rule-${++ruleKeySeed}`, id: null, name: `${source.name} 副本` };
      rules.splice(index + 1, 0, copy);
      return { ...prev, rules };
    });
  };
  const removeRule = (index: number) => setForm((prev) => ({ ...prev, rules: prev.rules.filter((_, i) => i !== index) }));
  const moveRule = (index: number, delta: number) => {
    setForm((prev) => {
      const target = index + delta;
      if (target < 0 || target >= prev.rules.length) return prev;
      const rules = prev.rules.slice();
      const [item] = rules.splice(index, 1);
      rules.splice(target, 0, item);
      return { ...prev, rules };
    });
  };

  const buildPayload = (): JobPayload => ({
    name: form.name.trim(),
    enabled: form.enabled,
    run_on_startup: form.run_on_startup,
    schedule: form.schedule.trim(),
    connection_ref: form.connection_ref,
    target_root: form.target_root.trim() || null,
    execution: {
      mode: form.mode,
      max_parallel_rules: form.mode === 'parallel' ? Number(form.max_parallel_rules) || 1 : 1,
      retry_count: Number(form.retry_count) || 0,
      retry_delay_seconds: Number(form.retry_delay_seconds) || 0.1,
      timeout_seconds: Number(form.timeout_seconds) || 60,
      resume_download: form.resume_download,
    },
    directory_rules: form.rules.map(ruleToPayload),
  });

  const saveJob = async () => {
    if (!form.name.trim() || !form.connection_ref || form.rules.length === 0) {
      notify('请填写任务名称、关联连接与至少一条规则', 'error');
      return;
    }
    setSaving(true);
    try {
      const payload = buildPayload();
      if (editing) await api.updateJob(editing.id, payload);
      else await api.createJob(payload);
      notify(editing ? '任务已更新' : '任务已创建', 'success');
      setDrawerOpen(false);
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '保存失败', 'error');
    } finally {
      setSaving(false);
    }
  };

  const runJob = async (job: JobResponse) => {
    setBusyId(job.id);
    try {
      await api.runJobNow(job.id);
      notify(`已触发 ${job.name}`, 'success');
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '运行失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const toggleJob = async (job: JobResponse) => {
    setBusyId(job.id);
    try {
      await api.toggleJob(job.id, !job.enabled);
      notify(job.enabled ? '任务已停用' : '任务已启用', 'success');
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '操作失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const pauseJob = async (job: JobResponse) => {
    setBusyId(job.id);
    try {
      await api.pauseJob(job.id);
      notify(`已请求暂停 ${job.name}`, 'info');
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '暂停失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const resumeJob = async (job: JobResponse) => {
    setBusyId(job.id);
    try {
      await api.resumeJob(job.id);
      notify(`已继续 ${job.name}`, 'success');
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '继续失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const runRule = async (job: JobResponse, ruleId: string) => {
    setBusyId(job.id);
    try {
      await api.runRuleNow(job.id, ruleId);
      notify('已触发单条规则', 'success');
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '运行失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const openSavedPreview = async (job: JobResponse, ruleId: string, ruleName: string) => {
    setPreviewTitle(`规则预览 · ${ruleName}`);
    setPreviewResult(null);
    setPreviewOpen(true);
    setPreviewLoading(true);
    try {
      setPreviewResult(await api.previewSavedRule(job.id, ruleId));
    } catch (err) {
      notify(err instanceof Error ? err.message : '预览失败', 'error');
      setPreviewOpen(false);
    } finally {
      setPreviewLoading(false);
    }
  };

  const openDraftPreview = async (rule: RuleForm) => {
    if (!form.connection_ref) {
      notify('请先选择关联连接', 'error');
      return;
    }
    setPreviewTitle(`规则预览 · ${rule.name || '草稿'}`);
    setPreviewResult(null);
    setPreviewOpen(true);
    setPreviewLoading(true);
    try {
      setPreviewResult(
        await api.previewDraftRule({
          connection_ref: form.connection_ref,
          job_name: form.name || '草稿任务',
          target_root: form.target_root.trim() || null,
          rule: ruleToPayload(rule),
        })
      );
    } catch (err) {
      notify(err instanceof Error ? err.message : '预览失败', 'error');
      setPreviewOpen(false);
    } finally {
      setPreviewLoading(false);
    }
  };

  const doDeleteJob = async () => {
    if (!confirmDelete) return;
    setBusyId(confirmDelete.id);
    try {
      await api.deleteJob(confirmDelete.id);
      notify('任务已删除', 'success');
      setConfirmDelete(null);
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '删除失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const doCancelJob = async () => {
    if (!confirmCancel) return;
    setBusyId(confirmCancel.id);
    try {
      await api.cancelJob(confirmCancel.id);
      notify(`已请求停止 ${confirmCancel.name}`, 'info');
      setConfirmCancel(null);
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '停止失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const doResetDedup = async () => {
    if (!confirmDedup) return;
    setBusyId(confirmDedup.job.id);
    try {
      const res = await api.resetRuleDedup(confirmDedup.job.id, confirmDedup.ruleId);
      notify(`已重置 ${res.rule_name}（${res.cleared_records}）`, 'success');
      setConfirmDedup(null);
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '重置失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const parallelOptions = useMemo(() => EXECUTION_OPTIONS, []);

  return (
    <>
      <PageHeader
        title="同步任务"
        actions={
          <button type="button" className="gs-btn gs-btn-primary" onClick={openCreate}>
            <Plus size={16} aria-hidden="true" />
            新建任务
          </button>
        }
      />

      <section className="canvas canvas--list" aria-label="任务列表">
        <header className="canvas-header">
          <h2 className="gs-title-lg">任务列表</h2>
          <button type="button" className="gs-btn gs-btn-subtle gs-btn-compact" onClick={load} disabled={loading}>
            <RefreshCw size={14} aria-hidden="true" />
            刷新
          </button>
        </header>
        {jobs.length === 0 ? (
          <div className="gs-empty">
            <span className="gs-empty-icon" aria-hidden="true">
              <ListChecks size={20} />
            </span>
            <span>暂无任务</span>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="gs-table table--cards table--jobs">
              <thead>
                <tr>
                  <th>任务名称</th>
                  <th>关联连接</th>
                  <th>Cron</th>
                  <th>下次触发</th>
                  <th>规则</th>
                  <th>状态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {jobs.map((job) => {
                  const expanded = expandedJobId === job.id;
                  return (
                    <React.Fragment key={job.id}>
                      <tr>
                        <td data-label="任务名称">
                          <span className="cell-main">{job.name}</span>
                        </td>
                        <td data-label="连接" className="job-meta">
                          <span className="cell--stack">
                            <span className="cell-value">{job.connection_ref}</span>
                            <span className="cell-sub gs-mono">{job.connection_host}</span>
                          </span>
                        </td>
                        <td data-label="Cron" className="job-meta">
                          <span className="gs-mono">{job.schedule}</span>
                        </td>
                        <td data-label="下次触发" className="job-meta">
                          <span className="gs-mono">{formatDateTime(job.next_run_at)}</span>
                        </td>
                        <td data-label="规则" className="job-meta">
                          <span className="gs-mono">{job.directory_rules.length}</span>
                        </td>
                        <td data-label="状态">
                          <GsStatusChip tone={STATUS_TONE[job.last_status] || 'neutral'}>
                            {STATUS_LABEL[job.last_status] || job.last_status}
                          </GsStatusChip>
                        </td>
                        <td data-label="操作" className="cell-actions">
                          <span className="cell-actions-inner job-actions">
                            <span className="job-action-group">
                              {job.is_running ? (
                                <>
                                  <button
                                    type="button"
                                    className="gs-btn gs-btn-danger-soft gs-btn-compact"
                                    onClick={() => setConfirmCancel(job)}
                                  >
                                    <Square size={14} aria-hidden="true" />
                                    停止运行
                                  </button>
                                  <button
                                    type="button"
                                    className="gs-btn gs-btn-subtle gs-btn-compact"
                                    onClick={() => pauseJob(job)}
                                    disabled={busyId === job.id}
                                  >
                                    <Pause size={14} aria-hidden="true" />
                                    暂停
                                  </button>
                                </>
                              ) : job.last_status === 'paused' ? (
                                <button
                                  type="button"
                                  className="gs-btn gs-btn-secondary gs-btn-compact"
                                  onClick={() => resumeJob(job)}
                                  disabled={busyId === job.id}
                                >
                                  <Play size={14} aria-hidden="true" />
                                  继续
                                </button>
                              ) : (
                                <button
                                  type="button"
                                  className="gs-btn gs-btn-subtle gs-btn-compact"
                                  onClick={() => runJob(job)}
                                  disabled={busyId === job.id}
                                >
                                  <Play size={14} aria-hidden="true" />
                                  立即运行
                                </button>
                              )}
                              <button
                                type="button"
                                className="gs-btn gs-btn-subtle gs-btn-compact"
                                onClick={() => toggleJob(job)}
                                disabled={busyId === job.id}
                              >
                                {job.enabled ? <Ban size={14} aria-hidden="true" /> : <Power size={14} aria-hidden="true" />}
                                {job.enabled ? '停用' : '启用'}
                              </button>
                            </span>
                            <span className="job-action-group">
                              <button
                                type="button"
                                className="gs-btn gs-btn-subtle gs-btn-compact"
                                onClick={() => setExpandedJobId(expanded ? null : job.id)}
                              >
                                {expanded ? <ChevronUp size={14} aria-hidden="true" /> : <ChevronDown size={14} aria-hidden="true" />}
                                规则
                              </button>
                              <button type="button" className="gs-btn gs-btn-subtle gs-btn-compact" onClick={() => openEdit(job)}>
                                <Pencil size={14} aria-hidden="true" />
                                编辑
                              </button>
                              <button
                                type="button"
                                className="gs-btn gs-btn-danger-soft gs-btn-compact"
                                onClick={() => setConfirmDelete(job)}
                              >
                                <Trash2 size={14} aria-hidden="true" />
                                删除
                              </button>
                            </span>
                          </span>
                        </td>
                      </tr>
                      {expanded && (
                        <tr>
                          <td colSpan={7} data-label="规则">
                            <div className="gs-rule-list">
                              {job.directory_rules.map((rule) => (
                                <div className="gs-rule-item" key={rule.id}>
                                  <div className="gs-rule-info">
                                    <span className="cell-main">{rule.name}</span>
                                    <span className="gs-mono gs-caption">{rule.remote_path}</span>
                                    <span className="gs-caption">
                                      {rule.recursive ? '递归' : '单层'} · 去重 {rule.dedup_records_count}
                                    </span>
                                  </div>
                                  <div className="gs-rule-actions">
                                    <button
                                      type="button"
                                      className="gs-btn gs-btn-subtle gs-btn-compact"
                                      onClick={() => runRule(job, rule.id)}
                                      disabled={busyId === job.id}
                                    >
                                      <Play size={14} aria-hidden="true" />
                                      单跑规则
                                    </button>
                                    <button
                                      type="button"
                                      className="gs-btn gs-btn-subtle gs-btn-compact"
                                      onClick={() => openSavedPreview(job, rule.id, rule.name)}
                                    >
                                      <Eye size={14} aria-hidden="true" />
                                      规则预览
                                    </button>
                                    <button
                                      type="button"
                                      className="gs-btn gs-btn-danger-soft gs-btn-compact"
                                      onClick={() => setConfirmDedup({ job, ruleId: rule.id, ruleName: rule.name })}
                                    >
                                      <RotateCcw size={14} aria-hidden="true" />
                                      重置去重
                                    </button>
                                  </div>
                                </div>
                              ))}
                            </div>
                          </td>
                        </tr>
                      )}
                    </React.Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <GsInspectorDrawer
        open={drawerOpen}
        title={editing ? '编辑任务' : '新建任务'}
        onClose={() => setDrawerOpen(false)}
        footer={
          <>
            <button type="button" className="gs-btn gs-btn-secondary" onClick={() => setDrawerOpen(false)}>
              取消
            </button>
            <button type="button" className="gs-btn gs-btn-primary" onClick={saveJob} disabled={saving} aria-busy={saving ? 'true' : undefined}>
              {saving && <span className="gs-spinner" aria-hidden="true" />}
              保存
            </button>
          </>
        }
      >
        <form className="gs-form" onSubmit={(e) => { e.preventDefault(); saveJob(); }}>
          <div className="gs-form-section">
            <h3 className="gs-title-lg">基本信息</h3>
            <div className="gs-form-grid">
              <div className="gs-field">
                <label className="gs-label" htmlFor="job-name">任务名称</label>
                <input id="job-name" className="gs-input" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
              </div>
              <div className="gs-field">
                <span className="gs-label">启用</span>
                <div className="gs-switch-row">
                  <span className="gs-caption">{form.enabled ? '已启用' : '已暂停'}</span>
                  <GsToggleSwitch checked={form.enabled} onChange={(checked) => setForm({ ...form, enabled: checked })} label="启用" />
                </div>
              </div>
              <div className="gs-field">
                <span className="gs-label">启动即运行</span>
                <div className="gs-switch-row">
                  <span className="gs-caption">{form.run_on_startup ? '已开启' : '已关闭'}</span>
                  <GsToggleSwitch
                    id="job-run-on-startup"
                    checked={form.run_on_startup}
                    onChange={(checked) => setForm({ ...form, run_on_startup: checked })}
                    label="启动即运行"
                  />
                </div>
              </div>
              <div className="gs-field">
                <label className="gs-label" htmlFor="job-conn">关联连接</label>
                <select
                  id="job-conn"
                  className="gs-select"
                  value={form.connection_ref}
                  onChange={(e) => setForm({ ...form, connection_ref: e.target.value })}
                >
                  <option value="">请选择</option>
                  {connections.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name}
                    </option>
                  ))}
                </select>
              </div>
              <div className="gs-field">
                <label className="gs-label" htmlFor="job-preset">Cron 预设</label>
                <select
                  id="job-preset"
                  className="gs-select"
                  value={CRON_PRESETS.some((p) => p.value === form.schedule) ? form.schedule : ''}
                  onChange={(e) => {
                    if (!e.target.value) return;
                    setForm({ ...form, schedule: e.target.value });
                    loadCronPreview(e.target.value);
                  }}
                >
                  <option value="">自定义</option>
                  {CRON_PRESETS.map((p) => (
                    <option key={p.value} value={p.value}>
                      {p.label}
                    </option>
                  ))}
                </select>
              </div>
              <div className="gs-field">
                <label className="gs-label" htmlFor="job-schedule">Cron 表达式</label>
                <input
                  id="job-schedule"
                  className="gs-input gs-mono"
                  value={form.schedule}
                  onChange={(e) => setForm({ ...form, schedule: e.target.value })}
                  onBlur={(e) => loadCronPreview(e.target.value)}
                />
              </div>
            </div>
            <div className="gs-inline-actions">
              <button
                type="button"
                className="gs-btn gs-btn-secondary gs-btn-compact"
                onClick={() => loadCronPreview(form.schedule)}
                disabled={cronLoading}
              >
                {cronLoading && <span className="gs-spinner" aria-hidden="true" />}
                预览触发
              </button>
            </div>
            {cronPreview && (
              <div className="gs-mode-preview">
                {cronPreview.valid ? (
                  <div className="gs-cron-runs">
                    {cronPreview.next_runs.map((run) => (
                      <div className="gs-cron-run" key={run.utc}>
                        <span className="gs-mono">{run.local}</span>
                        <span className="gs-mono">{run.utc}</span>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="gs-error-text" role="alert">{cronPreview.error}</div>
                )}
              </div>
            )}
            <details className="gs-advanced">
              <summary className="gs-advanced-summary">高级设置</summary>
              <div className="gs-advanced-body">
                <div className="gs-field">
                  <label className="gs-label" htmlFor="job-root">目标根目录</label>
                  <input
                    id="job-root"
                    className="gs-input gs-mono"
                    placeholder={`默认 ${pathConfig.downloadDir}`}
                    value={form.target_root}
                    onChange={(e) => setForm({ ...form, target_root: e.target.value })}
                  />
                </div>
              </div>
            </details>
          </div>

          <div className="gs-form-section">
            <h3 className="gs-title-lg">执行策略</h3>
            <div className="gs-form-grid">
              <div className="gs-field">
                <span className="gs-label">执行模式</span>
                <GsSegmented
                  options={parallelOptions}
                  value={form.mode}
                  onChange={(value) => setForm({ ...form, mode: value as ExecutionMode })}
                  ariaLabel="执行模式"
                />
              </div>
              {form.mode === 'parallel' && (
                <div className="gs-field">
                  <label className="gs-label" htmlFor="job-parallel">最大并发</label>
                  <input
                    id="job-parallel"
                    className="gs-input gs-mono"
                    inputMode="numeric"
                    value={form.max_parallel_rules}
                    onChange={(e) => setForm({ ...form, max_parallel_rules: e.target.value })}
                  />
                </div>
              )}
              <div className="gs-field">
                <label className="gs-label" htmlFor="job-retries">重试次数</label>
                <input
                  id="job-retries"
                  className="gs-input gs-mono"
                  inputMode="numeric"
                  value={form.retry_count}
                  onChange={(e) => setForm({ ...form, retry_count: e.target.value })}
                />
              </div>
              <div className="gs-field">
                <label className="gs-label" htmlFor="job-delay">重试间隔</label>
                <div className="gs-input-wrap">
                  <input
                    id="job-delay"
                    className="gs-input gs-mono"
                    inputMode="decimal"
                    value={form.retry_delay_seconds}
                    onChange={(e) => setForm({ ...form, retry_delay_seconds: e.target.value })}
                  />
                  <span className="gs-suffix">s</span>
                </div>
              </div>
              <div className="gs-field">
                <label className="gs-label" htmlFor="job-timeout">超时时间</label>
                <div className="gs-input-wrap">
                  <input
                    id="job-timeout"
                    className="gs-input gs-mono"
                    inputMode="numeric"
                    value={form.timeout_seconds}
                    onChange={(e) => setForm({ ...form, timeout_seconds: e.target.value })}
                  />
                  <span className="gs-suffix">s</span>
                </div>
              </div>
              <div className="gs-field">
                <span className="gs-label">断点续传</span>
                <div className="gs-switch-row">
                  <span className="gs-caption">{form.resume_download ? '已启用' : '已关闭'}</span>
                  <GsToggleSwitch
                    checked={form.resume_download}
                    onChange={(checked) => setForm({ ...form, resume_download: checked })}
                    label="断点续传"
                  />
                </div>
              </div>
            </div>
          </div>

          <div className="gs-form-section">
            <div className="gs-rule-editor-head">
              <h3 className="gs-title-lg">目录规则</h3>
              <button type="button" className="gs-btn gs-btn-secondary gs-btn-compact" onClick={addRule}>
                <Plus size={14} aria-hidden="true" />
                新增规则
              </button>
            </div>
            {form.rules.map((rule, index) => (
              <div className="gs-rule-editor" key={rule.key}>
                <div className="gs-rule-editor-head">
                  <span className="gs-strong">规则 {index + 1}</span>
                  <div className="gs-inline-actions">
                    <button type="button" className="gs-btn gs-btn-subtle gs-btn-icon gs-btn-compact" aria-label="上移" onClick={() => moveRule(index, -1)}>
                      <ArrowUp size={14} aria-hidden="true" />
                    </button>
                    <button type="button" className="gs-btn gs-btn-subtle gs-btn-icon gs-btn-compact" aria-label="下移" onClick={() => moveRule(index, 1)}>
                      <ArrowDown size={14} aria-hidden="true" />
                    </button>
                    <button type="button" className="gs-btn gs-btn-subtle gs-btn-icon gs-btn-compact" aria-label="复制" onClick={() => duplicateRule(index)}>
                      <Copy size={14} aria-hidden="true" />
                    </button>
                    <button type="button" className="gs-btn gs-btn-danger-soft gs-btn-icon gs-btn-compact" aria-label="删除规则" onClick={() => removeRule(index)}>
                      <Trash2 size={14} aria-hidden="true" />
                    </button>
                  </div>
                </div>
                <div className="gs-form-grid">
                  <div className="gs-field">
                    <label className="gs-label" htmlFor={`rule-name-${rule.key}`}>规则名称</label>
                    <input
                      id={`rule-name-${rule.key}`}
                      className="gs-input"
                      value={rule.name}
                      onChange={(e) => updateRule(index, { name: e.target.value })}
                    />
                  </div>
                  <div className="gs-field">
                    <label className="gs-label" htmlFor={`rule-remote-${rule.key}`}>远端路径</label>
                    <input
                      id={`rule-remote-${rule.key}`}
                      className="gs-input gs-mono"
                      value={rule.remote_path}
                      onChange={(e) => updateRule(index, { remote_path: e.target.value })}
                    />
                  </div>
                  <div className="gs-field">
                    <label className="gs-label" htmlFor={`rule-subdir-${rule.key}`}>本地子目录</label>
                    <input
                      id={`rule-subdir-${rule.key}`}
                      className="gs-input"
                      placeholder="多级如 快思聪/firmware/rmc4"
                      value={rule.target_subdir}
                      onChange={(e) => updateRule(index, { target_subdir: e.target.value })}
                    />
                    {(() => {
                      const preview = describeDestination(
                        form.target_root,
                        rule.remote_path,
                        rule.target_subdir,
                        pathConfig
                      );
                      return (
                        <div
                          className={`gs-path-preview${preview.danger ? ' gs-path-preview--danger' : ''}`}
                          role={preview.danger ? 'alert' : undefined}
                        >
                          <span className="gs-path-preview-label">实际落盘</span>
                          <span className="gs-path-preview-value gs-mono" title={preview.path}>
                            {preview.path}
                          </span>
                        </div>
                      );
                    })()}
                  </div>
                  <div className="gs-field">
                    <span className="gs-label">规则开关</span>
                    <div className="gs-toggle-inline">
                      <span className="gs-inline-actions">
                        <span className="gs-caption">启用</span>
                        <GsToggleSwitch checked={rule.enabled} onChange={(checked) => updateRule(index, { enabled: checked })} label="启用规则" />
                      </span>
                      <span className="gs-inline-actions">
                        <span className="gs-caption">递归</span>
                        <GsToggleSwitch checked={rule.recursive} onChange={(checked) => updateRule(index, { recursive: checked })} label="递归" />
                      </span>
                      <span className="gs-inline-actions">
                        <span className="gs-caption">下载后删远端</span>
                        <GsToggleSwitch
                          checked={rule.delete_remote_after_download}
                          onChange={(checked) => updateRule(index, { delete_remote_after_download: checked })}
                          label="下载后删远端"
                        />
                      </span>
                    </div>
                  </div>
                  <div className="gs-field">
                    <label className="gs-label" htmlFor={`rule-time-${rule.key}`}>时间模式</label>
                    <select
                      id={`rule-time-${rule.key}`}
                      className="gs-select"
                      value={rule.time_mode}
                      onChange={(e) => updateRule(index, { time_mode: e.target.value as TimeFilterMode })}
                    >
                      {timeModeOptions.map((m) => (
                        <option key={m.value} value={m.value}>
                          {m.label}
                        </option>
                      ))}
                    </select>
                  </div>
                  {(rule.time_mode === 'since' || rule.time_mode === 'before') && (
                    <div className="gs-field">
                      <label className="gs-label" htmlFor={`rule-timeval-${rule.key}`}>
                        {rule.time_mode === 'since' ? '起始时间' : '截止时间'}
                      </label>
                      <input
                        id={`rule-timeval-${rule.key}`}
                        className="gs-input gs-mono"
                        type="datetime-local"
                        value={utcIsoToLocalDatetimeInput(rule.time_value)}
                        onChange={(e) => updateRule(index, { time_value: localDatetimeInputToUtcIso(e.target.value) })}
                      />
                      {rule.time_value && <span className="gs-mono gs-caption">{rule.time_value}</span>}
                    </div>
                  )}
                  {rule.time_mode === 'last' && (
                    <div className="gs-field">
                      <label className="gs-label" htmlFor={`rule-timelast-${rule.key}`}>最近时长</label>
                      <input
                        id={`rule-timelast-${rule.key}`}
                        className="gs-input gs-mono"
                        placeholder="30d"
                        value={rule.time_value}
                        onChange={(e) => updateRule(index, { time_value: e.target.value })}
                      />
                    </div>
                  )}
                  {rule.time_mode === 'range' && (
                    <>
                      <div className="gs-field">
                        <label className="gs-label" htmlFor={`rule-start-${rule.key}`}>起始时间</label>
                        <input
                          id={`rule-start-${rule.key}`}
                          className="gs-input gs-mono"
                          type="datetime-local"
                          value={utcIsoToLocalDatetimeInput(rule.time_start)}
                          onChange={(e) => updateRule(index, { time_start: localDatetimeInputToUtcIso(e.target.value) })}
                        />
                        {rule.time_start && <span className="gs-mono gs-caption">{rule.time_start}</span>}
                      </div>
                      <div className="gs-field">
                        <label className="gs-label" htmlFor={`rule-end-${rule.key}`}>结束时间</label>
                        <input
                          id={`rule-end-${rule.key}`}
                          className="gs-input gs-mono"
                          type="datetime-local"
                          value={utcIsoToLocalDatetimeInput(rule.time_end)}
                          onChange={(e) => updateRule(index, { time_end: localDatetimeInputToUtcIso(e.target.value) })}
                        />
                        {rule.time_end && <span className="gs-mono gs-caption">{rule.time_end}</span>}
                      </div>
                    </>
                  )}
                  <div className="gs-field">
                    <label className="gs-label" htmlFor={`rule-include-${rule.key}`}>包含模式</label>
                    <input
                      id={`rule-include-${rule.key}`}
                      className="gs-input gs-mono"
                      placeholder="*.puf, *.bin"
                      value={rule.include}
                      onChange={(e) => updateRule(index, { include: e.target.value })}
                    />
                  </div>
                  <div className="gs-field">
                    <label className="gs-label" htmlFor={`rule-exclude-${rule.key}`}>排除模式</label>
                    <input
                      id={`rule-exclude-${rule.key}`}
                      className="gs-input gs-mono"
                      placeholder="*beta*"
                      value={rule.exclude}
                      onChange={(e) => updateRule(index, { exclude: e.target.value })}
                    />
                  </div>
                  <div className="gs-field">
                    <label className="gs-label" htmlFor={`rule-excludedirs-${rule.key}`}>排除目录</label>
                    <input
                      id={`rule-excludedirs-${rule.key}`}
                      className="gs-input gs-mono"
                      placeholder="archive, temp*"
                      value={rule.exclude_dirs}
                      onChange={(e) => updateRule(index, { exclude_dirs: e.target.value })}
                    />
                  </div>
                  <div className="gs-field">
                    <label className="gs-label" htmlFor={`rule-minsize-${rule.key}`}>最小体积</label>
                    <input
                      id={`rule-minsize-${rule.key}`}
                      className="gs-input gs-mono"
                      placeholder="0"
                      value={rule.min_file_size}
                      onChange={(e) => updateRule(index, { min_file_size: e.target.value })}
                    />
                  </div>
                  <div className="gs-field">
                    <label className="gs-label" htmlFor={`rule-maxsize-${rule.key}`}>最大体积</label>
                    <input
                      id={`rule-maxsize-${rule.key}`}
                      className="gs-input gs-mono"
                      placeholder="10MB"
                      value={rule.max_file_size}
                      onChange={(e) => updateRule(index, { max_file_size: e.target.value })}
                    />
                  </div>
                </div>
                <div className="gs-inline-actions">
                  <button type="button" className="gs-btn gs-btn-secondary gs-btn-compact" onClick={() => openDraftPreview(rule)}>
                    <Eye size={14} aria-hidden="true" />
                    预览规则
                  </button>
                </div>
              </div>
            ))}
          </div>
        </form>
      </GsInspectorDrawer>

      <PreviewDrawer
        open={previewOpen}
        title={previewTitle}
        result={previewResult}
        loading={previewLoading}
        onClose={() => setPreviewOpen(false)}
      />

      <GsConfirmDialog
        open={confirmDelete !== null}
        title="删除任务"
        target={confirmDelete?.name}
        message="删除后规则与去重记录将同时移除。"
        confirmLabel="删除"
        danger
        busy={confirmDelete ? busyId === confirmDelete.id : false}
        onConfirm={doDeleteJob}
        onCancel={() => setConfirmDelete(null)}
      />
      <GsConfirmDialog
        open={confirmCancel !== null}
        title="停止运行"
        target={confirmCancel?.name}
        message="停止将保留断点文件，可稍后续传。"
        confirmLabel="停止"
        danger
        busy={confirmCancel ? busyId === confirmCancel.id : false}
        onConfirm={doCancelJob}
        onCancel={() => setConfirmCancel(null)}
      />
      <GsConfirmDialog
        open={confirmDedup !== null}
        title="重置去重"
        target={confirmDedup ? `${confirmDedup.job.name} / ${confirmDedup.ruleName}` : undefined}
        message="重置后该规则已下载文件将重新参与过滤。"
        confirmLabel="重置"
        danger
        busy={confirmDedup ? busyId === confirmDedup.job.id : false}
        onConfirm={doResetDedup}
        onCancel={() => setConfirmDedup(null)}
      />
    </>
  );
};
