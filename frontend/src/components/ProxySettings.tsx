import React, { useCallback, useEffect, useState } from 'react';
import { ArrowDown, ArrowUp, Plus, Trash2 } from 'lucide-react';
import { api } from '../api';
import type {
  CapabilitiesResponse,
  NetworkProxyConfigResponse,
  NetworkRoutingRule,
  NotifyFn,
  RouteAction,
  RouteTestResult,
} from '../types';
import { GsSegmented } from './primitives/GsSegmented';
import { GsStatusChip } from './primitives/GsStatusChip';
import { GsToggleSwitch } from './primitives/GsToggleSwitch';

interface Props {
  notify: NotifyFn;
  capabilities: CapabilitiesResponse;
}

interface RuleRow extends NetworkRoutingRule {
  localKey: string;
}

let ruleSeed = 1;

function toRow(rule: NetworkRoutingRule): RuleRow {
  ruleSeed += 1;
  return { ...rule, localKey: rule.id || `new-rule-${ruleSeed}` };
}

export const ProxySettings: React.FC<Props> = ({ notify, capabilities }) => {
  const proxyDialers = capabilities.dialers.filter((d) => d.is_proxy);
  const protocolOptions = proxyDialers.map((d) => ({ value: d.scheme, label: d.display_name }));
  const ruleTypeOptions = capabilities.route_rule_types;
  const actionOptions = capabilities.route_actions.map((item) => ({ value: item.value, label: item.label }));
  const defaultActionInitial = actionOptions[actionOptions.length - 1]?.value || '';
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [enabled, setEnabled] = useState(false);
  const [protocol, setProtocol] = useState(protocolOptions[0]?.value || '');
  const [host, setHost] = useState('');
  const [port, setPort] = useState(String(proxyDialers[0]?.default_port ?? ''));
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [defaultPolicy, setDefaultPolicy] = useState<RouteAction>(defaultActionInitial);
  const [rules, setRules] = useState<RuleRow[]>([]);
  const [testHost, setTestHost] = useState('');
  const [testPort, setTestPort] = useState('22');
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<RouteTestResult | null>(null);

  const applyConfig = (cfg: NetworkProxyConfigResponse) => {
    setEnabled(cfg.enabled);
    setProtocol(protocolOptions.some((o) => o.value === cfg.protocol) ? cfg.protocol : protocolOptions[0]?.value || '');
    setHost(cfg.host);
    setPort(String(cfg.port));
    setUsername(cfg.username || '');
    setPassword(cfg.has_password ? capabilities.masked_secret : '');
    setDefaultPolicy(cfg.default_policy);
    setRules(cfg.rules.map(toRow));
  };

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const cfg = await api.getNetworkProxy();
      applyConfig(cfg);
    } catch (err) {
      notify(err instanceof Error ? err.message : '代理配置加载失败', 'error');
    } finally {
      setLoading(false);
    }
  }, [notify]);

  useEffect(() => {
    load();
  }, [load]);

  const updateRule = (index: number, patch: Partial<RuleRow>) => {
    setRules((prev) => {
      const next = prev.slice();
      next[index] = { ...next[index], ...patch };
      return next;
    });
  };

  const addRule = () => {
    ruleSeed += 1;
    setRules((prev) => [
      ...prev,
      {
        id: '',
        localKey: `new-rule-${ruleSeed}`,
        enabled: true,
        type: ruleTypeOptions[0]?.value || '',
        pattern: '',
        action: defaultActionInitial,
        remark: '',
      },
    ]);
  };

  const removeRule = (index: number) => setRules((prev) => prev.filter((_, i) => i !== index));
  const moveRule = (index: number, delta: number) => {
    setRules((prev) => {
      const target = index + delta;
      if (target < 0 || target >= prev.length) return prev;
      const next = prev.slice();
      const [item] = next.splice(index, 1);
      next.splice(target, 0, item);
      return next;
    });
  };

  const save = async () => {
    setSaving(true);
    try {
      const saved = await api.saveNetworkProxy({
        enabled,
        protocol,
        host: host.trim(),
        port: Number(port) || capabilities.dialers.find((d) => d.scheme === protocol)?.default_port || 0,
        username: username.trim() || null,
        password: password === '' ? null : password,
        default_policy: defaultPolicy,
        rules: rules.map(({ localKey, ...rule }) => ({ ...rule, pattern: rule.pattern.trim() })),
      });
      applyConfig(saved);
      notify('代理配置已保存', 'success');
    } catch (err) {
      notify(err instanceof Error ? err.message : '保存失败', 'error');
    } finally {
      setSaving(false);
    }
  };

  const runTest = async () => {
    if (!testHost.trim()) {
      notify('请填写目标主机', 'error');
      return;
    }
    setTesting(true);
    setTestResult(null);
    try {
      const res = await api.testRoute({
        target_host: testHost.trim(),
        target_port: Number(testPort) || 22,
        proxy_policy: capabilities.proxy_policies[0]?.value || '',
        probe: true,
        timeout_seconds: 5,
      });
      setTestResult(res);
      notify(res.message, res.ok ? 'success' : 'error');
    } catch (err) {
      notify(err instanceof Error ? err.message : '路由测试失败', 'error');
    } finally {
      setTesting(false);
    }
  };

  const onProtocolChange = (next: string) => {
    setProtocol(next);
    const dialer = capabilities.dialers.find((d) => d.scheme === next);
    if (dialer?.default_port) setPort(String(dialer.default_port));
  };

  return (
    <div className="gs-settings-layout">
      <section className="canvas" aria-label="旁路由配置">
        <header className="canvas-header">
          <h2 className="gs-title-lg">旁路由配置</h2>
          {loading && <span className="gs-caption">加载中</span>}
        </header>
        <div className="canvas-section">
          <form className="gs-form gs-form--wide" onSubmit={(e) => { e.preventDefault(); save(); }}>
            <div className="gs-form-section">
              <div className="gs-form-grid">
                <div className="gs-field">
                  <span className="gs-label">启用代理</span>
                  <div className="gs-switch-row">
                    <span className="gs-caption">{enabled ? '已启用' : '已关闭'}</span>
                    <GsToggleSwitch checked={enabled} onChange={setEnabled} label="启用代理" />
                  </div>
                </div>
                <div className="gs-field">
                  <label className="gs-label" htmlFor="proxy-protocol">代理协议</label>
                  <select id="proxy-protocol" className="gs-select" value={protocol} onChange={(e) => onProtocolChange(e.target.value)}>
                    {protocolOptions.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="gs-field">
                  <label className="gs-label" htmlFor="proxy-host">主机</label>
                  <input id="proxy-host" className="gs-input gs-mono" value={host} onChange={(e) => setHost(e.target.value)} />
                </div>
                <div className="gs-field">
                  <label className="gs-label" htmlFor="proxy-port">端口</label>
                  <input id="proxy-port" className="gs-input gs-mono" inputMode="numeric" value={port} onChange={(e) => setPort(e.target.value)} />
                </div>
                <div className="gs-field">
                  <label className="gs-label" htmlFor="proxy-user">用户名</label>
                  <input id="proxy-user" className="gs-input" value={username} onChange={(e) => setUsername(e.target.value)} />
                </div>
                <div className="gs-field">
                  <label className="gs-label" htmlFor="proxy-pass">密码</label>
                  <input
                    id="proxy-pass"
                    className="gs-input"
                    type="password"
                    autoComplete="new-password"
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                  />
                </div>
                <div className="gs-field">
                  <span className="gs-label">默认动作</span>
                  <GsSegmented
                    options={actionOptions}
                    value={defaultPolicy}
                    onChange={setDefaultPolicy}
                    ariaLabel="默认动作"
                  />
                </div>
              </div>
            </div>

            <div className="gs-form-section">
              <div className="gs-rule-editor-head">
                <h3 className="gs-title-lg">分流规则</h3>
                <button type="button" className="gs-btn gs-btn-secondary gs-btn-compact" onClick={addRule}>
                  <Plus size={14} aria-hidden="true" />
                  新增规则
                </button>
              </div>
              <div className="table-wrap">
                <table className="gs-table table--cards">
                  <thead>
                    <tr>
                      <th>启用</th>
                      <th>类型</th>
                      <th>表达式</th>
                      <th>动作</th>
                      <th>操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {rules.map((rule, index) => (
                      <tr key={rule.localKey}>
                        <td data-label="启用">
                          <GsToggleSwitch checked={rule.enabled} onChange={(checked) => updateRule(index, { enabled: checked })} label="启用规则" />
                        </td>
                        <td data-label="类型">
                          <select
                            className="gs-select"
                            aria-label="规则类型"
                            value={rule.type}
                            onChange={(e) => updateRule(index, { type: e.target.value })}
                          >
                            {ruleTypeOptions.map((t) => (
                              <option key={t.value} value={t.value}>
                                {t.label}
                              </option>
                            ))}
                          </select>
                        </td>
                        <td data-label="表达式">
                          <input
                            className="gs-input gs-mono"
                            aria-label="匹配表达式"
                            value={rule.pattern}
                            onChange={(e) => updateRule(index, { pattern: e.target.value })}
                          />
                        </td>
                        <td data-label="动作">
                          <GsSegmented
                            options={actionOptions}
                            value={rule.action}
                            onChange={(value) => updateRule(index, { action: value })}
                            ariaLabel="规则动作"
                          />
                        </td>
                        <td data-label="操作" className="cell-actions">
                          <span className="cell-actions-inner">
                            <button type="button" className="gs-btn gs-btn-subtle gs-btn-icon gs-btn-compact" aria-label="上移" onClick={() => moveRule(index, -1)}>
                              <ArrowUp size={14} aria-hidden="true" />
                            </button>
                            <button type="button" className="gs-btn gs-btn-subtle gs-btn-icon gs-btn-compact" aria-label="下移" onClick={() => moveRule(index, 1)}>
                              <ArrowDown size={14} aria-hidden="true" />
                            </button>
                            <button type="button" className="gs-btn gs-btn-danger-soft gs-btn-icon gs-btn-compact" aria-label="删除规则" onClick={() => removeRule(index)}>
                              <Trash2 size={14} aria-hidden="true" />
                            </button>
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>

            <div className="gs-form-actions">
              <button type="button" className="gs-btn gs-btn-primary" onClick={save} disabled={saving} aria-busy={saving ? 'true' : undefined}>
                {saving && <span className="gs-spinner" aria-hidden="true" />}
                保存配置
              </button>
            </div>
          </form>
        </div>
      </section>

      <section className="canvas" aria-label="路由测试">
        <header className="canvas-header">
          <h2 className="gs-title-lg">路由测试</h2>
        </header>
        <div className="gs-route-test">
          <div className="gs-route-test-grid">
            <div className="gs-field">
              <label className="gs-label" htmlFor="route-host">目标主机</label>
              <input id="route-host" className="gs-input gs-mono" value={testHost} onChange={(e) => setTestHost(e.target.value)} />
            </div>
            <div className="gs-field">
              <label className="gs-label" htmlFor="route-port">目标端口</label>
              <input id="route-port" className="gs-input gs-mono" inputMode="numeric" value={testPort} onChange={(e) => setTestPort(e.target.value)} />
            </div>
            <button type="button" className="gs-btn gs-btn-secondary" onClick={runTest} disabled={testing}>
              {testing && <span className="gs-spinner" aria-hidden="true" />}
              路由测试
            </button>
          </div>
          {testResult && (
            <div className="gs-test-result">
              <div className="gs-test-result-line">
                <GsStatusChip tone="info">{testResult.action}</GsStatusChip>
                <span>{testResult.matched_rule}</span>
              </div>
              <div className="gs-test-result-line">
                <span className="gs-mono gs-caption">{testResult.target}</span>
                {testResult.latency_ms !== null && <span className="gs-mono gs-caption">{testResult.latency_ms} ms</span>}
              </div>
            </div>
          )}
        </div>
      </section>
    </div>
  );
};
