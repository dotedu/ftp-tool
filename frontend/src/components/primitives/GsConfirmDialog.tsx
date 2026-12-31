import React, { useRef } from 'react';
import { createPortal } from 'react-dom';
import { useFocusTrap } from './useFocusTrap';

interface Props {
  open: boolean;
  title: string;
  target?: string;
  message: string;
  confirmLabel?: string;
  danger?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export const GsConfirmDialog: React.FC<Props> = ({
  open,
  title,
  target,
  message,
  confirmLabel = '确认',
  danger,
  busy,
  onConfirm,
  onCancel,
}) => {
  const panelRef = useRef<HTMLDivElement | null>(null);
  useFocusTrap(open, onCancel, panelRef);
  if (!open) return null;
  return createPortal(
    <div className="gs-modal-scrim" onClick={onCancel}>
      <div
        className="gs-modal"
        role="dialog"
        aria-modal="true"
        aria-label={title}
        ref={panelRef}
        onClick={(event) => event.stopPropagation()}
      >
        <header className="gs-modal-header">
          <h2 className="gs-title-lg">{title}</h2>
        </header>
        <div className="gs-modal-body">
          {target && <div className="gs-strong">{target}</div>}
          <div className="gs-text-sm">{message}</div>
        </div>
        <footer className="gs-modal-footer">
          <button type="button" className="gs-btn gs-btn-secondary" onClick={onCancel} disabled={busy}>
            取消
          </button>
          <button
            type="button"
            className={`gs-btn ${danger ? 'gs-btn-danger' : 'gs-btn-primary'}`}
            onClick={onConfirm}
            disabled={busy}
            aria-busy={busy ? 'true' : undefined}
            data-autofocus="true"
          >
            {busy && <span className="gs-spinner" aria-hidden="true" />}
            {confirmLabel}
          </button>
        </footer>
      </div>
    </div>,
    document.body
  );
};
