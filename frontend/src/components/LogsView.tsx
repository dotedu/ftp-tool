import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Download, RefreshCw, ScrollText, Search } from 'lucide-react';
import { api, formatDateTime } from '../api';
import type { JobResponse, LogEntry, NotifyFn } from '../types';
import { GsStatusChip } from './primitives/GsStatusChip';
import type { StatusTone } from './primitives/GsStatusChip';
import { GsToggleSwitch } from './primitives/GsToggleSwitch';
import { PageHeader } from './primitives/PageHeader';

interface Props {
  notify: NotifyFn;
}

const PAGE_SIZE = 50;

const LEVEL_TONE: Record<string, StatusTone> = {
  DEBUG: 'neutral',
  INFO: 'info',
  WARNING: 'warn',
  WARN: 'warn',
  ERROR: 'danger',
};

export const LogsView: React.FC<Props> = ({ notify }) => {
  const [jobs, setJobs] = useState<JobResponse[]>([]);
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [loading, setLoading] = useState(false);
  const [jobId, setJobId] = useState('');
  const [ruleId, setRuleId] = useState('');
  const [level, setLevel] = useState('');
  const [search, setSearch] = useState('');
  const [streaming, setStreaming] = useState(false);
  const [page, setPage] = useState(1);
  const streamRef = useRef<EventSource | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await api.queryLogs({
        job_id: jobId || undefined,
        rule_id: ruleId || undefined,
        level: level || undefined,
        search: search || undefined,
        limit: 500,
      });
      setLogs(data);
      setPage(1);
    } catch (err) {
      notify(err instanceof Error ? err.message : '日志加载失败', 'error');
    } finally {
      setLoading(false);
    }
  }, [jobId, ruleId, level, search, notify]);

  useEffect(() => {
    api.listJobs().then(setJobs).catch(() => undefined);
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    if (!streaming) {
      streamRef.current?.close();
      streamRef.current = null;
      return;
    }
    const url = api.buildLogStreamUrl({
      job_id: jobId || undefined,
      rule_id: ruleId || undefined,
      level: level || undefined,
    });
    const source = new EventSource(url);
    streamRef.current = source;
    source.onmessage = (event) => {
      try {
        const entry = JSON.parse(event.data) as LogEntry;
        setLogs((prev) => [...prev, entry].slice(-500));
      } catch {
        return;
      }
    };
    source.onerror = () => {
      setStreaming(false);
      source.close();
    };
    return () => {
      source.close();
      if (streamRef.current === source) streamRef.current = null;
    };
  }, [streaming, jobId, ruleId, level]);

  const selectedJob = useMemo(() => jobs.find((j) => j.id === jobId), [jobs, jobId]);
  const pageCount = Math.max(1, Math.ceil(logs.length / PAGE_SIZE));
  const pageItems = logs.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);

  return (
    <>
      <PageHeader
        title="运行日志"
        actions={
          <a className="gs-btn gs-btn-secondary" href={api.buildLogDownloadUrl()} download>
            <Download size={16} aria-hidden="true" />
            下载日志
          </a>
        }
      />

      <section className="canvas canvas--list" aria-label="日志列表">
        <div className="canvas-toolbar logs-toolbar">
          <div className="gs-field">
            <label className="gs-label" htmlFor="log-job">任务</label>
            <select id="log-job" className="gs-select" value={jobId} onChange={(e) => setJobId(e.target.value)}>
              <option value="">全部</option>
              {jobs.map((job) => (
                <option key={job.id} value={job.id}>
                  {job.name}
                </option>
              ))}
            </select>
          </div>
          <div className="gs-field">
            <label className="gs-label" htmlFor="log-rule">规则</label>
            <select id="log-rule" className="gs-select" value={ruleId} onChange={(e) => setRuleId(e.target.value)}>
              <option value="">全部</option>
              {(selectedJob?.directory_rules || []).map((rule) => (
                <option key={rule.id} value={rule.id}>
                  {rule.name}
                </option>
              ))}
            </select>
          </div>
          <div className="gs-field">
            <label className="gs-label" htmlFor="log-level">级别</label>
            <select id="log-level" className="gs-select" value={level} onChange={(e) => setLevel(e.target.value)}>
              <option value="">全部</option>
              <option value="DEBUG">DEBUG</option>
              <option value="INFO">INFO</option>
              <option value="WARNING">WARN</option>
              <option value="ERROR">ERROR</option>
            </select>
          </div>
          <div className="gs-field">
            <label className="gs-label" htmlFor="log-search">关键字</label>
            <input
              id="log-search"
              className="gs-input"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') load(); }}
              placeholder="搜索"
            />
          </div>
          <div className="gs-field">
            <span className="gs-label">实时流</span>
            <div className="gs-switch-row">
              <GsToggleSwitch checked={streaming} onChange={setStreaming} label="实时流" />
            </div>
          </div>
          <button type="button" className="gs-btn gs-btn-secondary" onClick={load} disabled={loading}>
            <RefreshCw size={16} aria-hidden="true" />
            查询
          </button>
        </div>

        <div className="table-count">
          <span className="gs-mono">共 {logs.length} 条</span>
          <span className="pager">
            <button
              type="button"
              className="gs-btn gs-btn-subtle gs-btn-compact"
              disabled={page <= 1}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
            >
              上一页
            </button>
            <span className="gs-mono">
              {page}/{pageCount}
            </span>
            <button
              type="button"
              className="gs-btn gs-btn-subtle gs-btn-compact"
              disabled={page >= pageCount}
              onClick={() => setPage((p) => Math.min(pageCount, p + 1))}
            >
              下一页
            </button>
          </span>
        </div>

        {logs.length === 0 && !loading ? (
          <div className="gs-empty">
            <span className="gs-empty-icon" aria-hidden="true">
              <ScrollText size={20} />
            </span>
            <span>暂无日志</span>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="gs-table table--cards table--logs">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>级别</th>
                  <th>任务</th>
                  <th>规则</th>
                  <th>消息</th>
                </tr>
              </thead>
              <tbody>
                {pageItems.map((entry, idx) => (
                  <tr key={`${entry.timestamp}-${entry.id ?? idx}`}>
                    <td data-label="时间">
                      <span className="gs-mono">{formatDateTime(entry.timestamp)}</span>
                    </td>
                    <td data-label="级别">
                      <GsStatusChip tone={LEVEL_TONE[entry.level] || 'neutral'}>{entry.level === 'WARNING' ? 'WARN' : entry.level}</GsStatusChip>
                    </td>
                    <td data-label="任务" className={entry.job_name ? 'log-meta' : 'log-meta log-meta--empty'}>
                      <span>{entry.job_name || '—'}</span>
                    </td>
                    <td data-label="规则" className={entry.rule_name ? 'log-meta' : 'log-meta log-meta--empty'}>
                      <span>{entry.rule_name || '—'}</span>
                    </td>
                    <td data-label="消息" className="logs-message">
                      <span className="cell--stack">
                        <span className="cell-value">{entry.message}</span>
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
};
