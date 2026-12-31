import React from 'react';
import { formatBytes, formatDateTime } from '../api';
import type { RulePreviewResult, SkipReason } from '../types';
import { GsInspectorDrawer } from './primitives/GsInspectorDrawer';
import { GsStatusChip } from './primitives/GsStatusChip';
import type { StatusTone } from './primitives/GsStatusChip';

interface Props {
  open: boolean;
  title: string;
  result: RulePreviewResult | null;
  loading: boolean;
  onClose: () => void;
}

const REASON_LABEL: Record<SkipReason, string> = {
  WillDownload: '待下载',
  Outdated: '过期',
  Excluded: '排除',
  NotIncluded: '未含',
  SizeFiltered: '大小',
  AlreadyDownloaded: '已下载',
  DigestExists: '同摘要',
};

const REASON_TONE: Record<SkipReason, StatusTone> = {
  WillDownload: 'info',
  Outdated: 'warn',
  Excluded: 'neutral',
  NotIncluded: 'neutral',
  SizeFiltered: 'warn',
  AlreadyDownloaded: 'online',
  DigestExists: 'online',
};

export const PreviewDrawer: React.FC<Props> = ({ open, title, result, loading, onClose }) => (
  <GsInspectorDrawer
    open={open}
    title={title}
    onClose={onClose}
    footer={
      <button type="button" className="gs-btn gs-btn-secondary" onClick={onClose}>
        关闭
      </button>
    }
  >
    {loading && (
      <div className="gs-form-section">
        <div className="gs-skeleton" />
        <div className="gs-skeleton" />
      </div>
    )}
    {!loading && !result && <div className="gs-empty">暂无预览结果</div>}
    {!loading && result && (
      <>
        <dl className="gs-kv-grid">
          <div>
            <dt>规则</dt>
            <dd>{result.rule_name}</dd>
          </div>
          <div>
            <dt>远端路径</dt>
            <dd className="gs-mono">{result.remote_path}</dd>
          </div>
          <div>
            <dt>目标目录</dt>
            <dd className="gs-mono">{result.effective_target_dir}</dd>
          </div>
          <div>
            <dt>枚举文件</dt>
            <dd className="gs-mono">{result.enumerated_files}</dd>
          </div>
          <div>
            <dt>待下载</dt>
            <dd className="gs-mono">
              {result.will_download_count} / {formatBytes(result.will_download_bytes)}
            </dd>
          </div>
          <div>
            <dt>跳过</dt>
            <dd className="gs-mono">{result.skipped_count}</dd>
          </div>
        </dl>
        {result.pruned_dirs.length > 0 && (
          <div className="gs-form-section">
            <h3 className="gs-title-lg">剪枝目录</h3>
            <div className="gs-inline-actions">
              {result.pruned_dirs.map((dir) => (
                <span key={dir} className="gs-mono gs-caption">
                  {dir}
                </span>
              ))}
            </div>
          </div>
        )}
        <div className="gs-form-section">
          <h3 className="gs-title-lg">文件明细</h3>
          <div className="table-wrap">
            <table className="gs-table table--cards">
              <thead>
                <tr>
                  <th>文件</th>
                  <th>体积</th>
                  <th>动作</th>
                  <th>原因</th>
                </tr>
              </thead>
              <tbody>
                {result.files.slice(0, 200).map((file) => (
                  <tr key={file.remote_path}>
                    <td data-label="文件">
                      <span className="cell--stack">
                        <span className="cell-value gs-mono">{file.relative_path}</span>
                        <span className="cell-sub gs-mono">{formatDateTime(file.mtime_utc)}</span>
                      </span>
                    </td>
                    <td data-label="体积">
                      <span className="gs-mono">{formatBytes(file.size)}</span>
                    </td>
                    <td data-label="动作">
                      <GsStatusChip tone={file.action === 'download' ? 'info' : 'neutral'}>
                        {file.action === 'download' ? '下载' : '跳过'}
                      </GsStatusChip>
                    </td>
                    <td data-label="原因">
                      <GsStatusChip tone={REASON_TONE[file.reason] || 'neutral'}>
                        {REASON_LABEL[file.reason] || file.reason}
                      </GsStatusChip>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </>
    )}
  </GsInspectorDrawer>
);
