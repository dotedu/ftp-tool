import React, { useRef } from 'react';
import { createPortal } from 'react-dom';
import { X } from 'lucide-react';
import { useFocusTrap } from './useFocusTrap';

interface Props {
  open: boolean;
  title: string;
  onClose: () => void;
  children: React.ReactNode;
  footer?: React.ReactNode;
}

export const GsInspectorDrawer: React.FC<Props> = ({ open, title, onClose, children, footer }) => {
  const panelRef = useRef<HTMLDivElement | null>(null);
  useFocusTrap(open, onClose, panelRef);
  if (!open) return null;
  return createPortal(
    <>
      <div className="gs-drawer-scrim" onClick={onClose} aria-hidden="true" />
      <aside className="gs-drawer" role="dialog" aria-modal="true" aria-label={title} ref={panelRef}>
        <header className="gs-drawer-header">
          <h2 className="gs-title-lg">{title}</h2>
          <button type="button" className="gs-btn gs-btn-subtle gs-btn-icon" aria-label="关闭" onClick={onClose}>
            <X size={18} aria-hidden="true" />
          </button>
        </header>
        <div className="gs-drawer-body">{children}</div>
        {footer && <footer className="gs-drawer-footer">{footer}</footer>}
      </aside>
    </>,
    document.body
  );
};
