import React, { useEffect, useId, useState } from 'react';
import type { JsonSchema, JsonSchemaProperty } from '../../types';
import { GsMultiSelect } from './GsMultiSelect';
import { GsSegmented } from './GsSegmented';
import { GsToggleSwitch } from './GsToggleSwitch';

interface Props {
  schema: JsonSchema | undefined;
  secretFields?: string[];
  maskedSecret: string;
  values: Record<string, unknown>;
  onChange: (next: Record<string, unknown>) => void;
  disabled?: boolean;
}

export function defaultsFromSchema(schema: JsonSchema | undefined): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  Object.entries(schema?.properties || {}).forEach(([key, prop]) => {
    if (prop.default !== undefined) out[key] = prop.default;
    else if (prop.enum && prop.enum.length > 0) out[key] = prop.enum[0];
    else if (prop.type === 'boolean') out[key] = false;
    else if (prop.type === 'array') out[key] = [];
    else if (prop.type === 'object') out[key] = {};
    else out[key] = '';
  });
  return out;
}

function isFieldVisible(prop: JsonSchemaProperty, values: Record<string, unknown>): boolean {
  const condition = prop.visible_when;
  if (!condition) return true;
  return Object.entries(condition).every(([key, expected]) => {
    const actual = values[key];
    if (Array.isArray(expected)) return expected.includes(actual as never);
    return actual === expected || String(actual ?? '') === String(expected);
  });
}

export const GsSchemaFields: React.FC<Props> = ({
  schema,
  secretFields = [],
  maskedSecret,
  values,
  onChange,
  disabled,
}) => {
  const idBase = useId();
  const [objectText, setObjectText] = useState<Record<string, string>>({});

  useEffect(() => {
    setObjectText({});
  }, [schema]);

  const properties = Object.entries(schema?.properties || {}).filter(([, prop]) =>
    isFieldVisible(prop, values)
  );
  if (properties.length === 0) return null;

  const setValue = (key: string, value: unknown) => {
    onChange({ ...values, [key]: value });
  };

  const labelFor = (prop: JsonSchemaProperty, value: string) =>
    prop.enum_labels?.[value] || value;

  const renderField = (key: string, prop: JsonSchemaProperty) => {
    const id = `${idBase}-${key}`;
    const label = prop.title || key;
    const value = values[key];
    const isSecret = Boolean(prop.secret) || secretFields.includes(key);

    if (prop.type === 'boolean') {
      return (
        <div className="gs-field" key={key}>
          <span className="gs-label">{label}</span>
          <div className="gs-switch-row">
            <span className="gs-caption">{value ? '已启用' : '已关闭'}</span>
            <GsToggleSwitch
              checked={Boolean(value)}
              onChange={(checked) => setValue(key, checked)}
              label={label}
              disabled={disabled}
            />
          </div>
        </div>
      );
    }

    if (prop.enum && prop.enum.length >= 2 && prop.enum.length <= 4) {
      return (
        <div className="gs-field" key={key}>
          <span className="gs-label">{label}</span>
          <GsSegmented
            options={prop.enum.map((opt) => ({ value: opt, label: labelFor(prop, opt) }))}
            value={String(value ?? '')}
            onChange={(next) => setValue(key, next)}
            ariaLabel={label}
            disabled={disabled}
          />
        </div>
      );
    }

    if (prop.enum && prop.enum.length >= 5) {
      return (
        <div className="gs-field" key={key}>
          <label className="gs-label" htmlFor={id}>{label}</label>
          <select
            id={id}
            className="gs-select"
            value={String(value ?? '')}
            disabled={disabled}
            onChange={(e) => setValue(key, e.target.value)}
          >
            {prop.enum.map((opt) => (
              <option key={opt} value={opt}>
                {labelFor(prop, opt)}
              </option>
            ))}
          </select>
        </div>
      );
    }

    const arrayEnum = prop.type === 'array' ? prop.items?.enum || prop.enum : undefined;
    if (arrayEnum && arrayEnum.length >= 4) {
      const labels = prop.items?.enum_labels || prop.enum_labels || {};
      const selected = Array.isArray(value) ? value.map((v) => String(v)) : [];
      return (
        <div className="gs-field" key={key}>
          <span className="gs-label">{label}</span>
          <GsMultiSelect
            options={arrayEnum.map((opt) => ({ value: opt, label: labels[opt] || opt }))}
            value={selected}
            onChange={(next) => setValue(key, next)}
            ariaLabel={label}
            disabled={disabled}
          />
        </div>
      );
    }

    if (prop.type === 'object') {
      const text = objectText[key] ?? JSON.stringify(value ?? {}, null, 2);
      return (
        <div className="gs-field" key={key}>
          <label className="gs-label" htmlFor={id}>{label}</label>
          <textarea
            id={id}
            className="gs-textarea gs-mono"
            value={text}
            disabled={disabled}
            onChange={(e) => {
              const nextText = e.target.value;
              setObjectText((prev) => ({ ...prev, [key]: nextText }));
              try {
                setValue(key, JSON.parse(nextText));
              } catch {
                return;
              }
            }}
          />
        </div>
      );
    }

    if (prop.multiline) {
      return (
        <div className="gs-field" key={key}>
          <label className="gs-label" htmlFor={id}>{label}</label>
          <textarea
            id={id}
            className="gs-textarea gs-mono"
            value={String(value ?? '')}
            disabled={disabled}
            onChange={(e) => setValue(key, e.target.value)}
          />
        </div>
      );
    }

    const inputType = isSecret ? 'password' : 'text';
    const numeric = prop.type === 'integer' || prop.type === 'number';
    const input = (
      <input
        id={id}
        className={`gs-input ${numeric || !isSecret ? 'gs-mono' : ''}`}
        type={inputType}
        autoComplete={isSecret ? 'new-password' : 'off'}
        inputMode={numeric ? (prop.type === 'integer' ? 'numeric' : 'decimal') : undefined}
        disabled={disabled}
        placeholder={isSecret ? maskedSecret : undefined}
        value={value === null || value === undefined ? '' : String(value)}
        onChange={(e) => {
          const raw = e.target.value;
          setValue(key, numeric && raw !== '' && !Number.isNaN(Number(raw)) ? Number(raw) : raw);
        }}
      />
    );
    return (
      <div className="gs-field" key={key}>
        <label className="gs-label" htmlFor={id}>{label}</label>
        {prop.unit ? (
          <div className="gs-input-wrap">
            {input}
            <span className="gs-suffix">{prop.unit}</span>
          </div>
        ) : (
          input
        )}
      </div>
    );
  };

  return <div className="gs-form-grid">{properties.map(([key, prop]) => renderField(key, prop))}</div>;
};
