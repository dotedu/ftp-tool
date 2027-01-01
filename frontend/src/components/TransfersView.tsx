import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { ArrowDownToLine, Clock, History, Pause, Play, RefreshCw, X } from 'lucide-react';
import { api, formatBytes, formatDateTime, formatEta, formatSpeed } from '../api';
import type {
  DownloadingTransferItem,
  NotifyFn,
  RecentTransferItem,
  TransfersSnapshot,
} from '../types';
import { GsConfirmDialog } from './primitives/GsConfirmDialog';
import { GsStatusChip } from './primitives/GsStatusChip';
import type { StatusTone } from './primitives/GsStatusChip';
import { PageHeader } from './primitives/PageHeader';

interface Props {
  notify: NotifyFn;
}

type TabKey = 'downloading' | 'queued' | 'paused' | 'recent';

const TABS: Array<{ key: TabKey; label: string }> = [
  { key: 'downloading', label: '下载中' },
  { key: 'queued', label: '排队中' },
  { key: 'paused', label: '已暂停' },
  { key: 'recent', label: '近期完成' },
];

const RECENT_STATUS: Record<string, { label: string; tone: StatusTone }> = {
  completed: { label: '完成', tone: 'online' },
  failed: { label: '失败', tone: 'danger' },
  skipped: { label: '跳过', tone: 'neutral' },
};

const POLL_INTERVAL_MS = 1700;

export const TransfersView: React.FC<Props> = ({ notify }) => {
  const [snapshot, setSnapshot] = useState<TransfersSnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [tab, setTab] = useState<TabKey>('downloading');
  const [jobFilter, setJobFilter] = useState('');
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [cancelTarget, setCancelTarget] = useState<DownloadingTransferItem | null>(null);
  const [cancelling, setCancelling] = useState(false);

  const load = useCallback(
    async (silent = false) => {
      if (!silent) setLoading(true);
      try {
        setSnapshot(await api.getTransfers());
      } catch (err) {
        if (!silent) notify(err instanceof Error ? err.message : '下载列表加载失败', 'error');
      } finally {
        if (!silent) setLoading(false);
      }
    },
    [notify]
  );

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    let timer: number | undefined;
    const stop = () => {
      if (timer !== undefined) {
        window.clearInterval(timer);
        timer = undefined;
      }
    };
    const start = () => {
      if (timer === undefined) timer = window.setInterval(() => load(true), POLL_INTERVAL_MS);
    };
    const onVisibility = () => {
      if (document.hidden) {
        stop();
      } else {
        load(true);
        start();
      }
    };
    if (!document.hidden) start();
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      stop();
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [load]);

  const jobOptions = useMemo(() => {
    if (!snapshot) return [];
    const map = new Map<string, string>();
    snapshot.downloading.forEach((item) => map.set(item.job_id, item.job_name));
    snapshot.queued.forEach((item) => map.set(item.job_id, item.job_name));
    snapshot.paused.forEach((item) => map.set(item.job_id, item.job_name));
    snapshot.recent.forEach((item) => map.set(item.job_id, item.job_name));
    return Array.from(map.entries()).map(([id, name]) => ({ id, name }));
  }, [snapshot]);

  const matchesFilter = useCallback(
    (jobId: string) => !jobFilter || jobId === jobFilter,
    [jobFilter]
  );

  const pauseDownload = async (item: DownloadingTransferItem) => {
    const key = `pause:${item.job_id}:${item.remote_path}`;
    setBusyKey(key);
    try {
      await api.pauseJob(item.job_id);
      notify(`已请求暂停 ${item.job_name}`, 'info');
      await load(true);
    } catch (err) {
      notify(err instanceof Error ? err.message : '暂停失败', 'error');
    } finally {
      setBusyKey(null);
    }
  };

  const confirmCancelDownload = async () => {
    if (!cancelTarget) return;
    setCancelling(true);
    try {
      await api.cancelJob(cancelTarget.job_id);
      notify(`已请求取消 ${cancelTarget.job_name}`, 'info');
      setCancelTarget(null);
      await load(true);
    } catch (err) {
      notify(err instanceof Error ? err.message : '取消失败', 'error');
    } finally {
      setCancelling(false);
    }
  };

  const resumePausedJob = async (jobId: string, jobName: string) => {
    const key = `resume:${jobId}`;
    setBusyKey(key);
    try {
      await api.resumeJob(jobId);
      notify(`已继续 ${jobName}`, 'success');
      await load(true);
    } catch (err) {
      notify(err instanceof Error ? err.message : '继续失败', 'error');
    } finally {
      setBusyKey(null);
    }
  };

  const summary = snapshot?.summary;
  const downloading = (snapshot?.downloading || []).filter((item) => matchesFilter(item.job_id));
  const queued = (snapshot?.queued || []).filter((item) => matchesFilter(item.job_id));
  const paused = (snapshot?.paused || []).filter((item) => matchesFilter(item.job_id));
  const recent = (snapshot?.recent || []).filter((item) => matchesFilter(item.job_id));

  const renderEmpty = (icon: React.ReactNode, text: string) => (
    <div className="gs-empty">
      <span className="gs-empty-icon" aria-hidden="true">
        {icon}
      </span>
      <span>{text}</span>
    </div>
  );

  const renderDownloading = () => {
    if (downloading.length === 0) return renderEmpty(<ArrowDownToLine size={20} />, '暂无下载中的文件');
    return (
      <div className="table-wrap">
        <table className="gs-table table--cards table--downloads">
          <thead>
            <tr>
              <th>文件</th>
              <th>进度</th>
              <th>速率</th>
              <th>ETA</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {downloading.map((item) => {
              const key = `pause:${item.job_id}:${item.remote_path}`;
              const percent = Math.max(0, Math.min(100, Number(item.percent) || 0));
              return (
                <tr key={`${item.job_id}:${item.rule_id}:${item.remote_path}`}>
                  <td data-label="文件">
                    <span className="cell--stack">
                      <span className="cell-main">{item.filename}</span>
                      <span className="cell-sub gs-mono">
                        {item.job_name} · {item.rule_name}
                      </span>
                    </span>
                  </td>
                  <td data-label="进度">
                    <span className="transfers-progress">
                      <progress className="gs-progress" value={percent} max={100} aria-label="文件进度" />
                      <span className="cell-sub gs-mono">
                        {formatBytes(item.downloaded_bytes)} / {formatBytes(item.total_bytes)} ·{' '}
                        {percent.toFixed(1)}%
                        <span className="transfers-progress-extra">
                          {' '}· {formatSpeed(item.speed_bps)} · {formatEta(item.eta_seconds)}
                        </span>
                      </span>
                    </span>
                  </td>
                  <td data-label="速率">
                    <span className="gs-mono">{formatSpeed(item.speed_bps)}</span>
                  </td>
                  <td data-label="ETA">
                    <span className="gs-mono">{formatEta(item.eta_seconds)}</span>
                  </td>
                  <td data-label="操作" className="cell-actions">
                    <span className="cell-actions-inner">
                      <button
                        type="button"
                        className="gs-btn gs-btn-subtle gs-btn-compact"
                        onClick={() => pauseDownload(item)}
                        disabled={busyKey === key}
                      >
                        <Pause size={14} aria-hidden="true" />
                        暂停
                      </button>
                      <button
                        type="button"
                        className="gs-btn gs-btn-danger-soft gs-btn-compact"
                        onClick={() => setCancelTarget(item)}
                      >
                        <X size={14} aria-hidden="true" />
                        取消
                      </button>
                    </span>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    );
  };

  const renderQueued = () => {
    if (queued.length === 0) return renderEmpty(<Clock size={20} />, '队列为空');
    return (
      <>
        {snapshot && snapshot.queued_total > snapshot.queued.length && (
          <div className="transfers-notice">
            仅展示前 {snapshot.queued.length} / 共 {snapshot.queued_total} 项
          </div>
        )}
        <div className="table-wrap">
          <table className="gs-table table--cards table--transfers">
            <thead>
              <tr>
                <th>文件</th>
                <th>预计大小</th>
              </tr>
            </thead>
            <tbody>
              {queued.map((item) => (
                <tr key={`${item.job_id}:${item.rule_id}:${item.remote_path}`}>
                  <td data-label="文件">
                    <span className="cell--stack">
                      <span className="cell-main">{item.filename}</span>
                      <span className="cell-sub gs-mono">
                        {item.job_name} · {item.rule_name}
                      </span>
                    </span>
                  </td>
                  <td data-label="预计大小">
                    <span className="gs-mono">{formatBytes(item.total_bytes)}</span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </>
    );
  };

  const renderPaused = () => {
    if (paused.length === 0) return renderEmpty(<Pause size={20} />, '暂无暂停任务');
    return (
      <div className="table-wrap">
        <table className="gs-table table--cards table--transfers">
          <thead>
            <tr>
              <th>任务</th>
              <th>暂停时间</th>
              <th>生效目标根</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {paused.map((item) => {
              const key = `resume:${item.job_id}`;
              return (
                <tr key={item.job_id}>
                  <td data-label="任务">
                    <span className="cell--stack">
                      <span className="cell-main">{item.job_name}</span>
                      <span className="cell-sub">规则 {item.rules_count}</span>
                    </span>
                  </td>
                  <td data-label="暂停时间">
                    <span className="cell--stack">
                      <span className="cell-value gs-mono">{formatDateTime(item.last_run_at)}</span>
                      <span className="cell-sub">{item.last_error || '用户暂停'}</span>
                    </span>
                  </td>
                  <td data-label="生效目标根">
                    <span className="gs-mono transfers-path">{item.effective_target_root}</span>
                  </td>
                  <td data-label="操作" className="cell-actions">
                    <span className="cell-actions-inner">
                      <button
                        type="button"
                        className="gs-btn gs-btn-primary gs-btn-compact"
                        onClick={() => resumePausedJob(item.job_id, item.job_name)}
                        disabled={busyKey === key}
                      >
                        <Play size={14} aria-hidden="true" />
                        继续
                      </button>
                    </span>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    );
  };

  const recentDetail = (item: RecentTransferItem) => {
    if (item.status === 'completed') return formatBytes(item.total_bytes || item.downloaded_bytes);
    return item.error || formatBytes(item.total_bytes || item.downloaded_bytes);
  };

  const renderRecent = () => {
    if (recent.length === 0) return renderEmpty(<History size={20} />, '暂无近期完成');
    return (
      <div className="table-wrap">
        <table className="gs-table table--cards table--transfers">
          <thead>
            <tr>
              <th>文件</th>
              <th>状态</th>
              <th>大小/原因</th>
            </tr>
          </thead>
          <tbody>
            {recent.map((item) => {
              const status = RECENT_STATUS[item.status] || { label: item.status, tone: 'neutral' as StatusTone };
              return (
                <tr key={`${item.job_id}:${item.rule_id}:${item.remote_path}:${item.finished_at}`}>
                  <td data-label="文件">
                    <span className="cell--stack">
                      <span className="cell-main">{item.filename}</span>
                      <span className="cell-sub gs-mono">
                        {item.job_name} · {item.rule_name}
                      </span>
                    </span>
                  </td>
                  <td data-label="状态">
                    <GsStatusChip tone={status.tone}>{status.label}</GsStatusChip>
                  </td>
                  <td data-label="大小/原因">
                    <span className="transfers-reason">{recentDetail(item)}</span>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    );
  };

  return (
    <>
      <PageHeader
        title="下载列表"
        actions={
          <button type="button" className="gs-btn gs-btn-secondary" onClick={() => load()} disabled={loading}>
            <RefreshCw size={16} aria-hidden="true" />
            刷新
          </button>
        }
      />

      <section className="canvas" aria-label="传输概览">
        <div className="gs-kpi-grid">
          <div className="gs-kpi-cell">
            <span className="gs-kpi-label">下载中</span>
            <span className="gs-kpi-value gs-mono">{summary?.active_files ?? 0}</span>
            <span className="gs-kpi-sub">当前文件</span>
          </div>
          <div className="gs-kpi-cell">
            <span className="gs-kpi-label">排队中</span>
            <span className="gs-kpi-value gs-mono">{summary?.queued_files ?? 0}</span>
            <span className="gs-kpi-sub">等待下载</span>
          </div>
          <div className="gs-kpi-cell">
            <span className="gs-kpi-label">总速率</span>
            <span className="gs-kpi-value gs-mono">{formatSpeed(summary?.total_speed_bps)}</span>
            <span className="gs-kpi-sub">实时汇总</span>
          </div>
          <div className="gs-kpi-cell">
            <span className="gs-kpi-label">活跃任务</span>
            <span className="gs-kpi-value gs-mono">{summary?.active_jobs ?? 0}</span>
            <span className="gs-kpi-sub">
              {summary && summary.paused_jobs > 0 ? `已暂停 ${summary.paused_jobs}` : '运行中'}
            </span>
          </div>
        </div>
      </section>

      <section className="canvas canvas--list" aria-label="传输列表">
        <div className="canvas-toolbar transfers-toolbar">
          <div className="gs-tabs" role="tablist" aria-label="下载分类">
            {TABS.map((item) => (
              <button
                key={item.key}
                type="button"
                role="tab"
                aria-selected={tab === item.key}
                className="gs-tab"
                onClick={() => setTab(item.key)}
              >
                {item.label}
              </button>
            ))}
          </div>
          {jobOptions.length > 1 && (
            <select
              className="gs-select transfers-filter"
              aria-label="按任务筛选"
              value={jobFilter}
              onChange={(e) => setJobFilter(e.target.value)}
            >
              <option value="">全部任务</option>
              {jobOptions.map((job) => (
                <option key={job.id} value={job.id}>
                  {job.name}
                </option>
              ))}
            </select>
          )}
        </div>

        {!snapshot ? (
          <div className="canvas-section">
            <div className="gs-skeleton" />
            <div className="gs-skeleton" />
          </div>
        ) : tab === 'downloading' ? (
          renderDownloading()
        ) : tab === 'queued' ? (
          renderQueued()
        ) : tab === 'paused' ? (
          renderPaused()
        ) : (
          renderRecent()
        )}
      </section>

      <GsConfirmDialog
        open={cancelTarget !== null}
        title="取消下载"
        target={cancelTarget ? `${cancelTarget.job_name} · ${cancelTarget.filename}` : undefined}
        message="将停止该任务并保留断点文件。"
        confirmLabel="取消下载"
        danger
        busy={cancelling}
        onConfirm={confirmCancelDownload}
        onCancel={() => setCancelTarget(null)}
      />
    </>
  );
};
