import React, { useCallback, useEffect, useState } from 'react';
import { RefreshCw, Square, Activity, ArrowDownToLine } from 'lucide-react';
import { api, formatBytes, formatDateTime, formatEta, formatSpeed } from '../api';
import type { ActiveRunProgress, NotifyFn, OverviewResponse } from '../types';
import { GsConfirmDialog } from './primitives/GsConfirmDialog';
import { GsStatusChip } from './primitives/GsStatusChip';
import type { StatusTone } from './primitives/GsStatusChip';
import { PageHeader } from './primitives/PageHeader';

interface Props {
  notify: NotifyFn;
  onNavigateTransfers: () => void;
}

const STATUS_LABEL: Record<string, string> = {
  success: '成功',
  running: '运行中',
  cancelling: '停止中',
  cancelled: '已停止',
  failed: '失败',
  partial: '部分',
  skipped_locked: '跳过',
  idle: '空闲',
};

const STATUS_TONE: Record<string, StatusTone> = {
  success: 'online',
  running: 'info',
  cancelling: 'warn',
  cancelled: 'neutral',
  failed: 'danger',
  partial: 'warn',
  skipped_locked: 'neutral',
  idle: 'neutral',
};

function labelStatus(status: string): string {
  return STATUS_LABEL[status] || status || '空闲';
}

function toneStatus(status: string): StatusTone {
  return STATUS_TONE[status] || 'neutral';
}

export const DashboardView: React.FC<Props> = ({ notify, onNavigateTransfers }) => {
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [cancelTarget, setCancelTarget] = useState<ActiveRunProgress | null>(null);
  const [cancelling, setCancelling] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setOverview(await api.getOverview());
    } catch (err) {
      notify(err instanceof Error ? err.message : '概览加载失败', 'error');
    } finally {
      setLoading(false);
    }
  }, [notify]);

  useEffect(() => {
    load();
    const timer = window.setInterval(load, 3000);
    return () => window.clearInterval(timer);
  }, [load]);

  const confirmCancel = async () => {
    if (!cancelTarget) return;
    setCancelling(true);
    try {
      await api.cancelJob(cancelTarget.job_id);
      notify(`已请求停止 ${cancelTarget.job_name}`, 'info');
      setCancelTarget(null);
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '停止失败', 'error');
    } finally {
      setCancelling(false);
    }
  };

  if (!overview) {
    return (
      <>
        <PageHeader title="概览" />
        <div className="canvas">
          <div className="canvas-section">
            <div className="gs-skeleton" />
            <div className="gs-skeleton" />
          </div>
        </div>
      </>
    );
  }

  const stats = overview.stats;
  const activeRuns = overview.active_runs || [];
  const totalSpeedBps = activeRuns.reduce((sum, run) => sum + (Number(run.speed_bps) || 0), 0);

  return (
    <>
      <PageHeader
        title="概览"
        actions={
          <button type="button" className="gs-btn gs-btn-secondary" onClick={load} disabled={loading}>
            <RefreshCw size={16} aria-hidden="true" />
            刷新
          </button>
        }
      />

      <section className="canvas" aria-label="关键指标">
        <div className="gs-kpi-grid">
          <div className="gs-kpi-cell">
            <span className="gs-kpi-label">任务总数</span>
            <span className="gs-kpi-value gs-mono">{stats.jobs_total}</span>
            <span className="gs-kpi-sub">启用 {stats.jobs_enabled}</span>
          </div>
          <div className="gs-kpi-cell">
            <span className="gs-kpi-label">活跃运行</span>
            <span className="gs-kpi-value gs-mono">{activeRuns.length}</span>
            <span className="gs-kpi-sub">会话 {overview.active_sessions_total}</span>
          </div>
          <div className="gs-kpi-cell">
            <span className="gs-kpi-label">累计文件</span>
            <span className="gs-kpi-value gs-mono">{stats.downloaded_files_total}</span>
            <span className="gs-kpi-sub">{formatBytes(stats.downloaded_bytes_total)}</span>
          </div>
          <div className="gs-kpi-cell">
            <span className="gs-kpi-label">磁盘可用</span>
            <span className="gs-kpi-value gs-mono">{formatBytes(overview.disk_remaining_bytes)}</span>
            <span className="gs-kpi-sub">{overview.server_time.timezone}</span>
          </div>
          <div className="gs-kpi-cell">
            <span className="gs-kpi-label">凭据加密</span>
            <span className="gs-kpi-value">
              <GsStatusChip tone={overview.credential_encryption_enabled ? 'online' : 'warn'}>
                {overview.credential_encryption_enabled ? '已加密' : '明文'}
              </GsStatusChip>
            </span>
            <span className="gs-kpi-sub">{overview.server_time.local.slice(11, 19)}</span>
          </div>
        </div>
      </section>

      <section className="canvas" aria-label="活跃下载">
        <header className="canvas-header">
          <div className="gs-inline-actions">
            <h2 className="gs-title-lg">活跃下载</h2>
            <span className="gs-caption gs-mono">总速率 {formatSpeed(totalSpeedBps)}</span>
          </div>
          <button
            type="button"
            className="gs-btn gs-btn-secondary gs-btn-compact"
            onClick={onNavigateTransfers}
          >
            <ArrowDownToLine size={14} aria-hidden="true" />
            查看下载列表
          </button>
        </header>
        {activeRuns.length === 0 ? (
          <div className="gs-empty">
            <span className="gs-empty-icon" aria-hidden="true">
              <ArrowDownToLine size={20} />
            </span>
            <span>暂无活跃下载</span>
          </div>
        ) : (
          activeRuns.map((run) => (
            <div className="gs-active-run" key={run.job_id}>
              <div className="gs-active-run-head">
                <div className="gs-inline-actions">
                  <span className="gs-strong">{run.job_name}</span>
                  {run.cancelling ? (
                    <GsStatusChip tone="warn">停止中</GsStatusChip>
                  ) : (
                    <GsStatusChip tone="info">运行中</GsStatusChip>
                  )}
                </div>
                <button
                  type="button"
                  className="gs-btn gs-btn-danger-soft gs-btn-compact"
                  onClick={() => setCancelTarget(run)}
                >
                  <Square size={14} aria-hidden="true" />
                  停止运行
                </button>
              </div>
              <div className="gs-active-run-meta">
                <span>规则 {run.current_rule || '—'}</span>
                <span className="gs-mono">{run.current_file || '—'}</span>
              </div>
              <progress className="gs-progress" value={run.percent} max={100} aria-label="进度" />
              <div className="gs-active-run-stats">
                <span className="gs-mono">{run.percent.toFixed(1)}%</span>
                <span className="gs-mono">{formatSpeed(run.speed_bps)}</span>
                <span className="gs-mono">ETA {formatEta(run.eta_seconds)}</span>
                <span className="gs-mono">
                  {formatBytes(run.file_downloaded_bytes)} / {formatBytes(run.file_total_bytes)}
                </span>
                <span className="gs-mono">
                  文件 {run.files_completed}/{run.files_total}
                </span>
              </div>
            </div>
          ))
        )}
      </section>

      <section className="canvas canvas--list" aria-label="任务状态与最近运行">
        <header className="canvas-header">
          <h2 className="gs-title-lg">任务状态</h2>
          <span className="gs-caption">共 {overview.jobs.length} 项</span>
        </header>
        {overview.jobs.length === 0 ? (
          <div className="gs-empty">
            <span className="gs-empty-icon" aria-hidden="true">
              <Activity size={20} />
            </span>
            <span>暂无任务</span>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="gs-table table--cards">
              <thead>
                <tr>
                  <th>任务</th>
                  <th>连接</th>
                  <th>Cron</th>
                  <th>规则</th>
                  <th>状态</th>
                  <th>最近运行</th>
                </tr>
              </thead>
              <tbody>
                {overview.jobs.map((job) => (
                  <tr key={job.id}>
                    <td data-label="任务">
                      <span className="cell-main">{job.name}</span>
                    </td>
                    <td data-label="连接">
                      <span className="cell--stack">
                        <span className="cell-value">{job.connection_ref}</span>
                        <span className="cell-sub gs-mono">{job.connection_host}</span>
                      </span>
                    </td>
                    <td data-label="Cron">
                      <span className="gs-mono">{job.schedule}</span>
                    </td>
                    <td data-label="规则">
                      <span className="gs-mono">{job.directory_rules.length}</span>
                    </td>
                    <td data-label="状态">
                      <GsStatusChip tone={toneStatus(job.last_status)}>{labelStatus(job.last_status)}</GsStatusChip>
                    </td>
                    <td data-label="最近运行">
                      <span className="gs-mono">{formatDateTime(job.last_run_at)}</span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <header className="canvas-header">
          <h2 className="gs-title-lg">最近运行</h2>
        </header>
        <div className="table-wrap">
          <table className="gs-table table--cards">
            <thead>
              <tr>
                <th>任务</th>
                <th>状态</th>
                <th>文件</th>
                <th>体积</th>
                <th>开始时间</th>
              </tr>
            </thead>
            <tbody>
              {overview.recent_runs.slice(0, 8).map((run) => (
                <tr key={run.id}>
                  <td data-label="任务">
                    <span className="cell-main">{run.job_name}</span>
                  </td>
                  <td data-label="状态">
                    <GsStatusChip tone={toneStatus(run.status)}>{labelStatus(run.status)}</GsStatusChip>
                  </td>
                  <td data-label="文件">
                    <span className="gs-mono">{run.downloaded_files}</span>
                  </td>
                  <td data-label="体积">
                    <span className="gs-mono">{formatBytes(run.downloaded_bytes)}</span>
                  </td>
                  <td data-label="开始时间">
                    <span className="gs-mono">{formatDateTime(run.started_at)}</span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <GsConfirmDialog
        open={cancelTarget !== null}
        title="停止运行"
        target={cancelTarget?.job_name}
        message="停止将保留断点文件，可稍后续传。"
        confirmLabel="停止运行"
        danger
        busy={cancelling}
        onConfirm={confirmCancel}
        onCancel={() => setCancelTarget(null)}
      />
    </>
  );
};
