import React, { useEffect, useRef, useState } from 'react';
import { Check, ChevronDown, X } from 'lucide-react';

export interface MultiSelectOption {
  value: string;
  label: string;
}

interface Props {
  options: MultiSelectOption[];
  value: string[];
  onChange: (value: string[]) => void;
  ariaLabel?: string;
  placeholder?: string;
  disabled?: boolean;
}

export const GsMultiSelect: React.FC<Props> = ({
  options,
  value,
  onChange,
  ariaLabel,
  placeholder = '请选择',
  disabled,
}) => {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement | null>(null);
  const listId = useRef(`gs-multi-${Math.random().toString(36).slice(2, 9)}`);

  useEffect(() => {
    if (!open) return;
    const onDocDown = (event: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(event.target as Node)) setOpen(false);
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        setOpen(false);
      }
    };
    document.addEventListener('mousedown', onDocDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDocDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  const toggle = (optValue: string) => {
    if (value.includes(optValue)) onChange(value.filter((v) => v !== optValue));
    else onChange([...value, optValue]);
  };

  const visible = value.slice(0, 3);
  const overflow = value.length - visible.length;
  const labelOf = (val: string) => options.find((o) => o.value === val)?.label || val;

  return (
    <div className="gs-multi" ref={rootRef}>
      <div
        className="gs-multi-control"
        role="combobox"
        tabIndex={disabled ? -1 : 0}
        aria-expanded={open}
        aria-controls={listId.current}
        aria-haspopup="listbox"
        aria-label={ariaLabel}
        aria-disabled={disabled ? 'true' : undefined}
        onClick={() => {
          if (!disabled) setOpen((v) => !v);
        }}
        onKeyDown={(event) => {
          if (disabled) return;
          if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            setOpen((v) => !v);
          }
        }}
      >
        {value.length === 0 ? (
          <span className="gs-multi-placeholder">{placeholder}</span>
        ) : (
          <span className="gs-multi-tags">
            {visible.map((val) => (
              <span key={val} className="gs-multi-tag">
                {labelOf(val)}
                <button
                  type="button"
                  className="gs-multi-tag-remove"
                  aria-label={`移除${labelOf(val)}`}
                  onClick={(event) => {
                    event.stopPropagation();
                    onChange(value.filter((v) => v !== val));
                  }}
                >
                  <X size={12} aria-hidden="true" />
                </button>
              </span>
            ))}
            {overflow > 0 && <span className="gs-multi-more">+{overflow}</span>}
          </span>
        )}
        <span className="gs-multi-chevron" aria-hidden="true">
          <ChevronDown size={16} />
        </span>
      </div>
      {open && (
        <div className="gs-multi-popover" id={listId.current} role="listbox" aria-multiselectable="true" aria-label={ariaLabel}>
          <div className="gs-multi-header">
            <span>已选 {value.length}</span>
            <span className="gs-inline-actions">
              <button type="button" className="gs-btn gs-btn-subtle gs-btn-compact" onClick={() => onChange(options.map((o) => o.value))}>
                全选
              </button>
              <button type="button" className="gs-btn gs-btn-subtle gs-btn-compact" onClick={() => onChange([])}>
                清空
              </button>
            </span>
          </div>
          {options.map((opt) => {
            const selected = value.includes(opt.value);
            return (
              <button
                key={opt.value}
                type="button"
                role="option"
                aria-selected={selected}
                className="gs-multi-option"
                onClick={() => toggle(opt.value)}
              >
                <span>{opt.label}</span>
                {selected && <Check size={16} aria-hidden="true" />}
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
};
