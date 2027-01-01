import React from 'react';

export type StatusTone = 'online' | 'info' | 'warn' | 'danger' | 'preempt' | 'neutral';

const STATUS_LABEL: Record<string, string> = {
  idle: '空闲',
  running: '运行中',
  cancelling: '停止中',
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
  cancelling: 'warn',
  success: 'online',
  partial: 'warn',
  failed: 'danger',
  cancelled: 'neutral',
  paused: 'warn',
  skipped_locked: 'neutral',
};

export function statusLabel(status: string): string {
  return STATUS_LABEL[status] || status || '空闲';
}

export function statusTone(status: string): StatusTone {
  return STATUS_TONE[status] || 'neutral';
}

interface Props {
  tone?: StatusTone;
  status?: string;
  children?: React.ReactNode;
}

export const GsStatusChip: React.FC<Props> = ({ tone, status, children }) => {
  const resolvedTone = tone ?? (status ? statusTone(status) : 'neutral');
  return (
    <span className={`gs-status-chip gs-status-chip--${resolvedTone}`}>
      <span className="gs-status-chip__dot" aria-hidden="true" />
      {children ?? (status ? statusLabel(status) : null)}
    </span>
  );
};
