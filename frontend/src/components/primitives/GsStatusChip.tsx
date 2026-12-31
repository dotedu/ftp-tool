import React from 'react';

export type StatusTone = 'online' | 'info' | 'warn' | 'danger' | 'preempt' | 'neutral';

interface Props {
  tone?: StatusTone;
  children: React.ReactNode;
}

export const GsStatusChip: React.FC<Props> = ({ tone = 'neutral', children }) => (
  <span className={`gs-status-chip gs-status-chip--${tone}`}>
    <span className="gs-status-chip__dot" aria-hidden="true" />
    {children}
  </span>
);
