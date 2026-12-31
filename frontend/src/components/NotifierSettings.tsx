import React, { useCallback, useEffect, useState } from 'react';
import { Pencil, Send, Trash2 } from 'lucide-react';
import { api } from '../api';
import type {
  CapabilitiesResponse,
  NotifierCapability,
  NotifierPayload,
  NotifierResponse,
  NotifyFn,
  ProxyPolicy,
} from '../types';
import { GsConfirmDialog } from './primitives/GsConfirmDialog';
import { GsInspectorDrawer } from './primitives/GsInspectorDrawer';
import { GsMultiSelect } from './primitives/GsMultiSelect';
import { GsSchemaFields, defaultsFromSchema } from './primitives/GsSchemaFields';
import { GsSegmented } from './primitives/GsSegmented';
import { GsStatusChip } from './primitives/GsStatusChip';
import { GsToggleSwitch } from './primitives/GsToggleSwitch';

interface Props {
  notify: NotifyFn;
  capabilities: CapabilitiesResponse;
  openTrigger: number;
}

interface NotifierForm {
  name: string;
  channel_type: string;
  enabled: boolean;
  proxy_policy: ProxyPolicy;
  config: Record<string, unknown>;
}

function defaultConfigFor(
  cap: NotifierCapability | undefined,
  eventValues: string[]
): Record<string, unknown> {
  return { ...defaultsFromSchema(cap?.config_schema), events: eventValues };
}

export const NotifierSettings: React.FC<Props> = ({ notify, capabilities, openTrigger }) => {
  const eventCatalog = capabilities.notification_events;
  const allEventValues = eventCatalog.map((item) => item.value);
  const eventLabel = (value: string) => eventCatalog.find((item) => item.value === value)?.label || value;
  const [notifiers, setNotifiers] = useState<NotifierResponse[]>([]);
  const [loading, setLoading] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [editing, setEditing] = useState<NotifierResponse | null>(null);
  const [form, setForm] = useState<NotifierForm>({
    name: '',
    channel_type: capabilities.notifiers[0]?.channel_type || '',
    enabled: true,
    proxy_policy: capabilities.proxy_policies[0]?.value || '',
    config: defaultConfigFor(capabilities.notifiers[0], allEventValues),
  });
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [cooldown, setCooldown] = useState('360');
  const [deleteTarget, setDeleteTarget] = useState<NotifierResponse | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const capFor = useCallback(
    (channelType: string): NotifierCapability | undefined =>
      capabilities.notifiers.find((n) => n.channel_type === channelType),
    [capabilities]
  );

  const selectedCap = capFor(form.channel_type);
  const proxyOptions = capabilities.proxy_policies.map((item) => ({ value: item.value, label: item.label }));

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [rows, settings] = await Promise.all([api.listNotifiers(), api.getSystemSettings()]);
      setNotifiers(rows);
      setCooldown(String(settings.notification_cooldown_minutes));
    } catch (err) {
      notify(err instanceof Error ? err.message : '通知渠道加载失败', 'error');
    } finally {
      setLoading(false);
    }
  }, [notify]);

  useEffect(() => {
    load();
  }, [load]);

  const openCreate = () => {
    const cap = capabilities.notifiers[0];
    setEditing(null);
    setForm({
      name: '',
      channel_type: cap?.channel_type || '',
      enabled: true,
      proxy_policy: capabilities.proxy_policies[0]?.value || '',
      config: defaultConfigFor(cap, allEventValues),
    });
    setDrawerOpen(true);
  };

  useEffect(() => {
    if (openTrigger > 0) openCreate();
  }, [openTrigger]);

  const openEdit = (row: NotifierResponse) => {
    const cap = capFor(row.channel_type);
    const cfg: Record<string, unknown> = { ...row.config };
    if (!Array.isArray(cfg.events)) cfg.events = allEventValues;
    const secrets = cap?.secret_fields || [];
    secrets.forEach((field) => {
      if (cfg[field] === undefined) cfg[field] = '';
    });
    setEditing(row);
    setForm({
      name: row.name,
      channel_type: row.channel_type,
      enabled: row.enabled,
      proxy_policy: row.proxy_policy,
      config: { ...defaultsFromSchema(cap?.config_schema), ...cfg },
    });
    setDrawerOpen(true);
  };

  const onChannelChange = (channelType: string) => {
    const cap = capFor(channelType);
    setForm((prev) => ({
      ...prev,
      channel_type: channelType,
      config: defaultConfigFor(cap, Array.isArray(prev.config.events) ? (prev.config.events as string[]) : allEventValues),
    }));
  };

  const buildPayload = (): NotifierPayload => ({
    name: form.name.trim(),
    channel_type: form.channel_type,
    enabled: form.enabled,
    config: form.config,
    proxy_policy: form.proxy_policy || capabilities.proxy_policies[0]?.value || '',
  });

  const save = async () => {
    if (!form.name.trim() || !form.channel_type) {
      notify('请填写渠道名称与类型', 'error');
      return;
    }
    setSaving(true);
    try {
      const cooldownValue = Number(cooldown);
      if (Number.isFinite(cooldownValue) && cooldownValue >= 0) {
        await api.updateSystemSettings({ notification_cooldown_minutes: cooldownValue });
      }
      const payload = buildPayload();
      if (editing) await api.updateNotifier(editing.id, payload);
      else await api.createNotifier(payload);
      notify(editing ? '渠道已更新' : '渠道已创建', 'success');
      setDrawerOpen(false);
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '保存失败', 'error');
    } finally {
      setSaving(false);
    }
  };

  const testInDrawer = async () => {
    setTesting(true);
    try {
      const res = await api.testAdhocNotifier(buildPayload(), editing?.id || null);
      notify(res.message, res.ok ? 'success' : 'error');
    } catch (err) {
      notify(err instanceof Error ? err.message : '测试失败', 'error');
    } finally {
      setTesting(false);
    }
  };

  const testSaved = async (row: NotifierResponse) => {
    setBusyId(row.id);
    try {
      const res = await api.testSavedNotifier(row.id);
      notify(res.message, res.ok ? 'success' : 'error');
    } catch (err) {
      notify(err instanceof Error ? err.message : '测试失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const confirmDelete = async () => {
    if (!deleteTarget) return;
    setBusyId(deleteTarget.id);
    try {
      await api.deleteNotifier(deleteTarget.id);
      notify('渠道已删除', 'success');
      setDeleteTarget(null);
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '删除失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  return (
    <>
      <section className="canvas canvas--list" aria-label="通知渠道列表">
        <header className="canvas-header">
          <h2 className="gs-title-lg">通知渠道</h2>
          {loading && <span className="gs-caption">加载中</span>}
        </header>
        {notifiers.length === 0 ? (
          <div className="gs-empty">
            <span className="gs-empty-icon" aria-hidden="true">
              <Send size={20} />
            </span>
            <span>暂无渠道</span>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="gs-table table--cards table--notifiers">
              <thead>
                <tr>
                  <th>名称</th>
                  <th>渠道类型</th>
                  <th>代理策略</th>
                  <th>订阅事件</th>
                  <th>状态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {notifiers.map((row) => {
                  const cap = capFor(row.channel_type);
                  const events = Array.isArray(row.config.events)
                    ? (row.config.events as string[])
                    : allEventValues;
                  return (
                    <tr key={row.id}>
                      <td data-label="名称">
                        <span className="cell-main">{row.name}</span>
                      </td>
                      <td data-label="渠道类型">
                        <span>{cap?.display_name || row.channel_type}</span>
                      </td>
                      <td data-label="代理策略">
                        <span>{proxyOptions.find((o) => o.value === row.proxy_policy)?.label || row.proxy_policy}</span>
                      </td>
                      <td data-label="订阅事件">
                        <span className="gs-inline-actions">
                          {events.slice(0, 2).map((ev) => (
                            <GsStatusChip key={ev} tone="info">
                              {eventLabel(ev)}
                            </GsStatusChip>
                          ))}
                          {events.length > 2 && <span className="gs-mono gs-caption">+{events.length - 2}</span>}
                        </span>
                      </td>
                      <td data-label="状态">
                        <GsStatusChip tone={row.enabled ? 'online' : 'neutral'}>{row.enabled ? '启用' : '暂停'}</GsStatusChip>
                      </td>
                      <td data-label="操作" className="cell-actions">
                        <span className="cell-actions-inner">
                          <button
                            type="button"
                            className="gs-btn gs-btn-subtle gs-btn-compact"
                            onClick={() => testSaved(row)}
                            disabled={busyId === row.id}
                          >
                            测试推送
                          </button>
                          <button type="button" className="gs-btn gs-btn-subtle gs-btn-compact" onClick={() => openEdit(row)}>
                            <Pencil size={14} aria-hidden="true" />
                            编辑
                          </button>
                          <button
                            type="button"
                            className="gs-btn gs-btn-danger-soft gs-btn-compact"
                            onClick={() => setDeleteTarget(row)}
                          >
                            <Trash2 size={14} aria-hidden="true" />
                            删除
                          </button>
                        </span>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <GsInspectorDrawer
        open={drawerOpen}
        title={editing ? '编辑渠道' : '新增渠道'}
        onClose={() => setDrawerOpen(false)}
        footer={
          <>
            <button type="button" className="gs-btn gs-btn-secondary" onClick={testInDrawer} disabled={testing}>
              {testing && <span className="gs-spinner" aria-hidden="true" />}
              测试推送
            </button>
            <button type="button" className="gs-btn gs-btn-secondary" onClick={() => setDrawerOpen(false)}>
              取消
            </button>
            <button type="button" className="gs-btn gs-btn-primary" onClick={save} disabled={saving} aria-busy={saving ? 'true' : undefined}>
              {saving && <span className="gs-spinner" aria-hidden="true" />}
              保存
            </button>
          </>
        }
      >
        <form className="gs-form" onSubmit={(e) => { e.preventDefault(); save(); }}>
          <div className="gs-form-grid">
            <div className="gs-field">
              <label className="gs-label" htmlFor="notif-name">名称</label>
              <input id="notif-name" className="gs-input" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
            </div>
            <div className="gs-field">
              <label className="gs-label" htmlFor="notif-channel">渠道类型</label>
              <select
                id="notif-channel"
                className="gs-select"
                value={form.channel_type}
                onChange={(e) => onChannelChange(e.target.value)}
              >
                {capabilities.notifiers.map((cap) => (
                  <option key={cap.channel_type} value={cap.channel_type}>
                    {cap.display_name}
                  </option>
                ))}
              </select>
            </div>
            <div className="gs-field">
              <span className="gs-label">启用</span>
              <div className="gs-switch-row">
                <span className="gs-caption">{form.enabled ? '已启用' : '已关闭'}</span>
                <GsToggleSwitch checked={form.enabled} onChange={(checked) => setForm({ ...form, enabled: checked })} label="启用" />
              </div>
            </div>
            <div className="gs-field">
              <label className="gs-label" htmlFor="notif-cooldown">冷却时长</label>
              <div className="gs-input-wrap">
                <input
                  id="notif-cooldown"
                  className="gs-input gs-mono"
                  inputMode="numeric"
                  value={cooldown}
                  onChange={(e) => setCooldown(e.target.value)}
                />
                <span className="gs-suffix">分钟</span>
              </div>
            </div>
          </div>

          <div className="gs-field">
            <span className="gs-label">代理策略</span>
            <GsSegmented
              options={proxyOptions}
              value={form.proxy_policy}
              onChange={(value) => setForm({ ...form, proxy_policy: value })}
              ariaLabel="代理策略"
            />
          </div>

          <div className="gs-field">
            <span className="gs-label">订阅事件</span>
            <GsMultiSelect
              options={eventCatalog.map((item) => ({ value: item.value, label: item.label }))}
              value={Array.isArray(form.config.events) ? (form.config.events as string[]) : []}
              onChange={(value) => setForm((prev) => ({ ...prev, config: { ...prev.config, events: value } }))}
              ariaLabel="订阅事件"
            />
          </div>

          <div className="gs-form-section">
            <h3 className="gs-title-lg">渠道配置</h3>
            <GsSchemaFields
              key={form.channel_type}
              schema={selectedCap?.config_schema}
              secretFields={selectedCap?.secret_fields || []}
              maskedSecret={capabilities.masked_secret}
              values={form.config}
              onChange={(next) => setForm((prev) => ({ ...prev, config: next }))}
            />
          </div>
        </form>
      </GsInspectorDrawer>

      <GsConfirmDialog
        open={deleteTarget !== null}
        title="删除渠道"
        target={deleteTarget?.name}
        message="删除后不可恢复。"
        confirmLabel="删除"
        danger
        busy={deleteTarget ? busyId === deleteTarget.id : false}
        onConfirm={confirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />
    </>
  );
};
