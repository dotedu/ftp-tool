import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { Plus, RefreshCw, Trash2, Pencil, PlugZap, KeyRound } from 'lucide-react';
import { api } from '../api';
import type {
  CapabilitiesResponse,
  ConnectionPayload,
  ConnectionResponse,
  ConnectionTestResult,
  NotifyFn,
  ProxyPolicy,
  TransportCapability,
} from '../types';
import { GsConfirmDialog } from './primitives/GsConfirmDialog';
import { GsInspectorDrawer } from './primitives/GsInspectorDrawer';
import { GsSchemaFields, defaultsFromSchema } from './primitives/GsSchemaFields';
import { GsSegmented } from './primitives/GsSegmented';
import { GsStatusChip } from './primitives/GsStatusChip';
import { PageHeader } from './primitives/PageHeader';

interface Props {
  notify: NotifyFn;
  capabilities: CapabilitiesResponse;
}

interface FormState {
  name: string;
  protocol: string;
  host: string;
  port: string;
  username: string;
  proxy_policy: ProxyPolicy;
  timeout_seconds: string;
  max_concurrent_sessions: string;
  options: Record<string, unknown>;
  host_key_type: string;
  host_key_base64: string;
  host_key_fingerprint: string;
}

function makeForm(
  protocol: string,
  cap: TransportCapability | undefined,
  capabilities: CapabilitiesResponse
): FormState {
  return {
    name: '',
    protocol,
    host: '',
    port: cap ? String(cap.default_port) : '',
    username: '',
    proxy_policy: capabilities.proxy_policies[0]?.value || '',
    timeout_seconds: '30',
    max_concurrent_sessions: '2',
    options: defaultsFromSchema(cap?.config_schema),
    host_key_type: '',
    host_key_base64: '',
    host_key_fingerprint: '',
  };
}

export const ConnectionsView: React.FC<Props> = ({ notify, capabilities }) => {
  const [connections, setConnections] = useState<ConnectionResponse[]>([]);
  const [loading, setLoading] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [editing, setEditing] = useState<ConnectionResponse | null>(null);
  const [form, setForm] = useState<FormState>(() =>
    makeForm(capabilities.transports[0]?.protocol_id || '', capabilities.transports[0], capabilities)
  );
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<ConnectionTestResult | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<ConnectionResponse | null>(null);
  const [resetTarget, setResetTarget] = useState<ConnectionResponse | null>(null);
  const [busyId, setBusyId] = useState<string | null>(null);

  const capFor = useCallback(
    (protocol: string): TransportCapability | undefined =>
      capabilities.transports.find((t) => t.protocol_id === protocol),
    [capabilities]
  );

  const selectedCap = useMemo(() => capFor(form.protocol), [capFor, form.protocol]);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setConnections(await api.listConnections());
    } catch (err) {
      notify(err instanceof Error ? err.message : '连接加载失败', 'error');
    } finally {
      setLoading(false);
    }
  }, [notify]);

  useEffect(() => {
    load();
  }, [load]);

  const openCreate = () => {
    const first = capabilities.transports[0];
    setEditing(null);
    setForm(makeForm(first?.protocol_id || '', first, capabilities));
    setTestResult(null);
    setDrawerOpen(true);
  };

  const openEdit = (conn: ConnectionResponse) => {
    const cap = capFor(conn.protocol);
    setEditing(conn);
    setForm({
      name: conn.name,
      protocol: conn.protocol,
      host: conn.host,
      port: String(conn.port),
      username: conn.username,
      proxy_policy: conn.proxy_policy,
      timeout_seconds: String(conn.timeout_seconds),
      max_concurrent_sessions: String(conn.max_concurrent_sessions),
      options: { ...defaultsFromSchema(cap?.config_schema), ...(conn.options || {}) },
      host_key_type: conn.host_key_type || '',
      host_key_base64: '',
      host_key_fingerprint: conn.host_key_fingerprint || '',
    });
    setTestResult(null);
    setDrawerOpen(true);
  };

  const onProtocolChange = (protocol: string) => {
    const cap = capFor(protocol);
    setForm((prev) => ({
      ...prev,
      protocol,
      port: cap ? String(cap.default_port) : prev.port,
      options: defaultsFromSchema(cap?.config_schema),
      host_key_type: '',
      host_key_base64: '',
      host_key_fingerprint: '',
    }));
    setTestResult(null);
  };

  const buildPayload = (): ConnectionPayload => ({
    name: form.name.trim(),
    protocol: form.protocol,
    host: form.host.trim(),
    port: form.port ? Number(form.port) : null,
    username: form.username.trim(),
    proxy_policy: form.proxy_policy || capabilities.proxy_policies[0]?.value || '',
    timeout_seconds: Number(form.timeout_seconds) || 30,
    max_concurrent_sessions: Number(form.max_concurrent_sessions) || 2,
    options: form.options,
    host_key_type: form.host_key_type || null,
    host_key_base64: form.host_key_base64 || null,
    host_key_fingerprint: form.host_key_fingerprint || null,
  });

  const save = async () => {
    if (!form.name.trim() || !form.host.trim() || !form.username.trim()) {
      notify('请填写名称、主机与用户名', 'error');
      return;
    }
    setSaving(true);
    try {
      const payload = buildPayload();
      if (editing) await api.updateConnection(editing.id, payload);
      else await api.createConnection(payload);
      notify(editing ? '连接已更新' : '连接已创建', 'success');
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
    setTestResult(null);
    try {
      const res = await api.testAdhocConnection(buildPayload(), editing?.id || null);
      setTestResult(res);
      if (res.ok && res.host_key_base64 && selectedCap?.supports_host_key_pinning) {
        setForm((prev) => ({
          ...prev,
          host_key_type: res.host_key_type || '',
          host_key_base64: res.host_key_base64 || '',
          host_key_fingerprint: res.host_key_fingerprint || '',
        }));
      }
      notify(res.message, res.ok ? 'success' : 'error');
    } catch (err) {
      notify(err instanceof Error ? err.message : '测试失败', 'error');
    } finally {
      setTesting(false);
    }
  };

  const testSaved = async (conn: ConnectionResponse) => {
    setBusyId(conn.id);
    try {
      const res = await api.testSavedConnection(conn.id);
      notify(res.message, res.ok ? 'success' : 'error');
      if (res.ok) await load();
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
      await api.deleteConnection(deleteTarget.id);
      notify('连接已删除', 'success');
      setDeleteTarget(null);
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '删除失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const confirmReset = async () => {
    if (!resetTarget) return;
    setBusyId(resetTarget.id);
    try {
      await api.resetConnectionHostKey(resetTarget.id);
      notify('主机密钥已重置', 'success');
      setResetTarget(null);
      await load();
    } catch (err) {
      notify(err instanceof Error ? err.message : '重置失败', 'error');
    } finally {
      setBusyId(null);
    }
  };

  const proxyOptions = capabilities.proxy_policies.map((item) => ({ value: item.value, label: item.label }));

  return (
    <>
      <PageHeader
        title="连接配置"
        actions={
          <button type="button" className="gs-btn gs-btn-primary" onClick={openCreate}>
            <Plus size={16} aria-hidden="true" />
            新建连接
          </button>
        }
      />

      <section className="canvas canvas--list" aria-label="连接列表">
        <header className="canvas-header">
          <h2 className="gs-title-lg">连接列表</h2>
          <button type="button" className="gs-btn gs-btn-subtle gs-btn-compact" onClick={load} disabled={loading}>
            <RefreshCw size={14} aria-hidden="true" />
            刷新
          </button>
        </header>
        {connections.length === 0 ? (
          <div className="gs-empty">
            <span className="gs-empty-icon" aria-hidden="true">
              <PlugZap size={20} />
            </span>
            <span>暂无连接</span>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="gs-table table--cards table--connections">
              <thead>
                <tr>
                  <th>名称</th>
                  <th>协议</th>
                  <th>主机端口</th>
                  <th>代理策略</th>
                  <th>主机密钥</th>
                  <th>会话</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {connections.map((conn) => {
                  const cap = capFor(conn.protocol);
                  const supportsPin = Boolean(cap?.supports_host_key_pinning);
                  return (
                    <tr key={conn.id}>
                      <td data-label="名称">
                        <span className="cell-main">{conn.name}</span>
                      </td>
                      <td data-label="协议">
                        <span className="gs-mono">{cap?.display_name || conn.protocol.toUpperCase()}</span>
                      </td>
                      <td data-label="主机端口">
                        <span className="cell--stack">
                          <span className="cell-value gs-mono">
                            {conn.host}:{conn.port}
                          </span>
                          <span className="cell-sub">{conn.username}</span>
                        </span>
                      </td>
                      <td data-label="代理策略">
                        <span>{proxyOptions.find((o) => o.value === conn.proxy_policy)?.label || conn.proxy_policy}</span>
                      </td>
                      <td data-label="主机密钥">
                        {supportsPin ? (
                          conn.host_key_pinned ? (
                            <span className="cell--stack cell-key-stack">
                              <span
                                className="cell-value host-key-fingerprint gs-mono"
                                title={`${conn.host_key_type || ''} ${conn.host_key_fingerprint || ''}`.trim()}
                              >
                                {conn.host_key_type} {conn.host_key_fingerprint}
                              </span>
                              <button
                                type="button"
                                className="gs-btn gs-btn-danger-soft gs-btn-compact"
                                onClick={() => setResetTarget(conn)}
                              >
                                <KeyRound size={14} aria-hidden="true" />
                                重置密钥
                              </button>
                            </span>
                          ) : (
                            <GsStatusChip tone="warn">待锁定</GsStatusChip>
                          )
                        ) : (
                          <span className="gs-caption">—</span>
                        )}
                      </td>
                      <td data-label="会话">
                        <span className="gs-mono">
                          {conn.active_sessions}/{conn.max_concurrent_sessions}
                        </span>
                      </td>
                      <td data-label="操作" className="cell-actions">
                        <span className="cell-actions-inner">
                          <button
                            type="button"
                            className="gs-btn gs-btn-subtle gs-btn-compact"
                            onClick={() => testSaved(conn)}
                            disabled={busyId === conn.id}
                          >
                            测试
                          </button>
                          <button type="button" className="gs-btn gs-btn-subtle gs-btn-compact" onClick={() => openEdit(conn)}>
                            <Pencil size={14} aria-hidden="true" />
                            编辑
                          </button>
                          <button
                            type="button"
                            className="gs-btn gs-btn-danger-soft gs-btn-compact"
                            onClick={() => setDeleteTarget(conn)}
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
        title={editing ? '编辑连接' : '新建连接'}
        onClose={() => setDrawerOpen(false)}
        footer={
          <>
            <button type="button" className="gs-btn gs-btn-secondary" onClick={testInDrawer} disabled={testing}>
              {testing && <span className="gs-spinner" aria-hidden="true" />}
              测试连接
            </button>
            <button type="button" className="gs-btn gs-btn-secondary" onClick={() => setDrawerOpen(false)}>
              取消
            </button>
            <button
              type="button"
              className="gs-btn gs-btn-primary"
              onClick={save}
              disabled={saving}
              aria-busy={saving ? 'true' : undefined}
            >
              {saving && <span className="gs-spinner" aria-hidden="true" />}
              保存
            </button>
          </>
        }
      >
        <form className="gs-form" onSubmit={(e) => { e.preventDefault(); save(); }}>
          <div className="gs-form-grid">
            <div className="gs-field">
              <label className="gs-label" htmlFor="conn-name">名称</label>
              <input id="conn-name" className="gs-input" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
            </div>
            <div className="gs-field">
              <label className="gs-label" htmlFor="conn-protocol">协议</label>
              <select id="conn-protocol" className="gs-select" value={form.protocol} onChange={(e) => onProtocolChange(e.target.value)}>
                {capabilities.transports.map((t) => (
                  <option key={t.protocol_id} value={t.protocol_id}>
                    {t.display_name}
                  </option>
                ))}
              </select>
            </div>
            <div className="gs-field">
              <label className="gs-label" htmlFor="conn-host">主机</label>
              <input id="conn-host" className="gs-input gs-mono" value={form.host} onChange={(e) => setForm({ ...form, host: e.target.value })} />
            </div>
            <div className="gs-field">
              <label className="gs-label" htmlFor="conn-port">端口</label>
              <input id="conn-port" className="gs-input gs-mono" inputMode="numeric" value={form.port} onChange={(e) => setForm({ ...form, port: e.target.value })} />
            </div>
            <div className="gs-field">
              <label className="gs-label" htmlFor="conn-user">用户名</label>
              <input id="conn-user" className="gs-input" value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} />
            </div>
            <div className="gs-field">
              <label className="gs-label" htmlFor="conn-timeout">超时</label>
              <div className="gs-input-wrap">
                <input id="conn-timeout" className="gs-input gs-mono" inputMode="numeric" value={form.timeout_seconds} onChange={(e) => setForm({ ...form, timeout_seconds: e.target.value })} />
                <span className="gs-suffix">s</span>
              </div>
            </div>
            <div className="gs-field">
              <label className="gs-label" htmlFor="conn-maxsessions">最大会话</label>
              <input
                id="conn-maxsessions"
                className="gs-input gs-mono"
                inputMode="numeric"
                value={form.max_concurrent_sessions}
                onChange={(e) => setForm({ ...form, max_concurrent_sessions: e.target.value })}
              />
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

          <div className="gs-form-section">
            <h3 className="gs-title-lg">协议参数</h3>
            <GsSchemaFields
              key={form.protocol}
              schema={selectedCap?.config_schema}
              secretFields={selectedCap?.secret_fields || []}
              maskedSecret={capabilities.masked_secret}
              values={form.options}
              onChange={(next) => setForm((prev) => ({ ...prev, options: next }))}
            />
          </div>

          {selectedCap?.supports_host_key_pinning && (
            <div className="gs-field">
              <span className="gs-label">主机密钥</span>
              <div className="gs-test-result-line">
                {form.host_key_fingerprint ? (
                  <GsStatusChip tone="online">已锁定</GsStatusChip>
                ) : (
                  <GsStatusChip tone="warn">待锁定</GsStatusChip>
                )}
                <span className="gs-mono gs-caption">{form.host_key_fingerprint || '—'}</span>
              </div>
            </div>
          )}

          {testResult && (
            <div className={`gs-banner ${testResult.ok ? 'gs-banner--success' : 'gs-banner--error'}`} role="status">
              <div className="gs-test-result">
                <div className="gs-test-result-line">
                  <GsStatusChip tone={testResult.ok ? 'online' : 'danger'}>{testResult.ok ? '成功' : '失败'}</GsStatusChip>
                  <span>{testResult.message}</span>
                </div>
                {testResult.ok && (
                  <span className="gs-mono gs-caption">
                    {testResult.host_key_fingerprint || testResult.host_key || ''} {testResult.latency_ms ? `${testResult.latency_ms} ms` : ''}
                  </span>
                )}
              </div>
            </div>
          )}
        </form>
      </GsInspectorDrawer>

      <GsConfirmDialog
        open={deleteTarget !== null}
        title="删除连接"
        target={deleteTarget?.name}
        message="删除后不可恢复。"
        confirmLabel="删除"
        danger
        busy={deleteTarget ? busyId === deleteTarget.id : false}
        onConfirm={confirmDelete}
        onCancel={() => setDeleteTarget(null)}
      />
      <GsConfirmDialog
        open={resetTarget !== null}
        title="重置主机密钥"
        target={resetTarget?.name}
        message="下次连接将重新锁定主机密钥。"
        confirmLabel="重置密钥"
        danger
        busy={resetTarget ? busyId === resetTarget.id : false}
        onConfirm={confirmReset}
        onCancel={() => setResetTarget(null)}
      />
    </>
  );
};
