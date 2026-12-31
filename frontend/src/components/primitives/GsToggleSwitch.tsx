import React from 'react';

interface Props {
  checked: boolean;
  onChange: (checked: boolean) => void;
  label?: string;
  id?: string;
  disabled?: boolean;
}

export const GsToggleSwitch: React.FC<Props> = ({ checked, onChange, label, id, disabled }) => (
  <button
    id={id}
    type="button"
    role="switch"
    aria-checked={checked}
    aria-label={label}
    className="gs-switch"
    disabled={disabled}
    onClick={() => onChange(!checked)}
  >
    <span className="gs-switch__thumb" aria-hidden="true" />
  </button>
);
