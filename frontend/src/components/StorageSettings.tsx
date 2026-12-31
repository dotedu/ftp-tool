import React, { useCallback, useEffect, useState } from 'react';
import { api, formatBytes } from '../api';
import type { CapabilitiesResponse, NotifyFn, SystemSettings } from '../types';
import { GsSegmented } from './primitives/GsSegmented';
import { GsStatusChip } from './primitives/GsStatusChip';
import { GsToggleSwitch } from './primitives/GsToggleSwitch';

interface Props {
  notify: NotifyFn;
  capabilities: CapabilitiesResponse;
}

export const StorageSettings: React.FC<Props> = ({ notify, capabilities }) => {
  const logLevelOptions = capabilities.log_levels.map((item) => ({ value: item.value, label: item.label }));
  const [settings, setSettings] = useState<SystemSettings | null>(null);
  const [diskFree, setDiskFree] = useState<number | null>(null);
  const [saving, setSaving] = useState(false);
  const [minFree, setMinFree] = useState('512');
  const [retentionDays, setRetentionDays] = useState('7');
  const [readTimeout, setReadTimeout] = useState('15');
  const [defaultUid, setDefaultUid] = useState('');
  const [defaultGid, setDefaultGid] = useState('');
  const [logLevel, setLogLevel] = useState('info');
  const [authEnabled, setAuthEnabled] = useState(false);

  const load = useCallback(async () => {
    try {
      const [st, ov] = await Promise.all([api.getSystemSettings(), api.getOverview()]);
      setSettings(st);
      setDiskFree(ov.disk_remaining_bytes);
      setMinFree(String(st.min_free_disk_mb));
      setRetentionDays(String(st.part_retention_days));
      setReadTimeout(String(st.socket_read_timeout_seconds));
      setDefaultUid(st.default_uid === null || st.default_uid === undefined ? '' : String(st.default_uid));
      setDefaultGid(st.default_gid === null || st.default_gid === undefined ? '' : String(st.default_gid));
      setLogLevel(st.log_level);
      setAuthEnabled(st.auth_enabled);
    } catch (err) {
      notify(err instanceof Error ? err.message : '设置加载失败', 'error');
    }
  }, [notify]);

  useEffect(() => {
    load();
  }, [load]);

  const save = async () => {
    setSaving(true);
    try {
      const uid = defaultUid.trim();
      const gid = defaultGid.trim();
      const saved = await api.updateSystemSettings({
        log_level: logLevel,
        min_free_disk_mb: Number(minFree) || 0,
        part_retention_days: Number(retentionDays) || 0,
        socket_read_timeout_seconds: Number(readTimeout) || 15,
        auth_enabled: authEnabled,
        default_uid: uid ? Number(uid) : null,
        clear_default_uid: !uid,
        default_gid: gid ? Number(gid) : null,
        clear_default_gid: !gid,
      });
      setSettings(saved);
      notify('设置已保存', 'success');
    } catch (err) {
      notify(err instanceof Error ? err.message : '保存失败', 'error');
    } finally {
      setSaving(false);
    }
  };

  if (!settings) {
    return (
      <section className="canvas">
        <div className="canvas-section">
          <div className="gs-skeleton" />
          <div className="gs-skeleton" />
        </div>
      </section>
    );
  }

  return (
    <div className="gs-settings-layout">
      <section className="canvas" aria-label="运行时元数据">
        <header className="canvas-header">
          <h2 className="gs-title-lg">运行状态</h2>
        </header>
        <div className="canvas-section">
          <dl className="gs-kv-grid">
            <div>
              <dt>加密状态</dt>
              <dd>
                <GsStatusChip tone={settings.credential_encryption_enabled ? 'online' : 'warn'}>
                  {settings.credential_encryption_enabled ? '已启用' : '明文模式'}
                </GsStatusChip>
              </dd>
            </div>
            <div>
              <dt>下载目录</dt>
              <dd className="gs-mono">{settings.paths.download_dir}</dd>
            </div>
            <div>
              <dt>磁盘可用</dt>
              <dd className="gs-mono">{formatBytes(diskFree)}</dd>
            </div>
            <div>
              <dt>数据库</dt>
              <dd className="gs-mono">{settings.paths.db_path}</dd>
            </div>
            <div>
              <dt>日志文件</dt>
              <dd className="gs-mono">{settings.paths.log_file}</dd>
            </div>
            <div>
              <dt>时区</dt>
              <dd className="gs-mono">{settings.timezone}</dd>
            </div>
          </dl>
        </div>
      </section>

      <section className="canvas" aria-label="存储与安全设置">
        <header className="canvas-header">
          <h2 className="gs-title-lg">存储安全</h2>
        </header>
        <div className="canvas-section">
          <form className="gs-form" onSubmit={(e) => { e.preventDefault(); save(); }}>
            <div className="gs-form-grid">
              <div className="gs-field">
                <label className="gs-label" htmlFor="set-minfree">最低水位</label>
                <div className="gs-input-wrap">
                  <input
                    id="set-minfree"
                    className="gs-input gs-mono"
                    inputMode="numeric"
                    value={minFree}
                    onChange={(e) => setMinFree(e.target.value)}
                  />
                  <span className="gs-suffix">MB</span>
                </div>
              </div>
              <div className="gs-field">
                <label className="gs-label" htmlFor="set-retention">保留天数</label>
                <div className="gs-input-wrap">
                  <input
                    id="set-retention"
                    className="gs-input gs-mono"
                    inputMode="numeric"
                    value={retentionDays}
                    onChange={(e) => setRetentionDays(e.target.value)}
                  />
                  <span className="gs-suffix">天</span>
                </div>
              </div>
              <div className="gs-field">
                <label className="gs-label" htmlFor="set-timeout">读超时</label>
                <div className="gs-input-wrap">
                  <input
                    id="set-timeout"
                    className="gs-input gs-mono"
                    inputMode="decimal"
                    value={readTimeout}
                    onChange={(e) => setReadTimeout(e.target.value)}
                  />
                  <span className="gs-suffix">s</span>
                </div>
              </div>
              <div className="gs-field">
                <label className="gs-label" htmlFor="set-uid">默认 UID</label>
                <input id="set-uid" className="gs-input gs-mono" inputMode="numeric" value={defaultUid} onChange={(e) => setDefaultUid(e.target.value)} />
              </div>
              <div className="gs-field">
                <label className="gs-label" htmlFor="set-gid">默认 GID</label>
                <input id="set-gid" className="gs-input gs-mono" inputMode="numeric" value={defaultGid} onChange={(e) => setDefaultGid(e.target.value)} />
              </div>
              <div className="gs-field">
                <span className="gs-label">日志级别</span>
                <GsSegmented options={logLevelOptions} value={logLevel} onChange={setLogLevel} ariaLabel="日志级别" />
              </div>
              <div className="gs-field">
                <span className="gs-label">登录认证</span>
                <div className="gs-switch-row">
                  <span className="gs-caption">{authEnabled ? '已启用' : '已关闭'}</span>
                  <GsToggleSwitch checked={authEnabled} onChange={setAuthEnabled} label="登录认证" />
                </div>
              </div>
            </div>
            <div className="gs-form-actions">
              <button type="button" className="gs-btn gs-btn-primary" onClick={save} disabled={saving} aria-busy={saving ? 'true' : undefined}>
                {saving && <span className="gs-spinner" aria-hidden="true" />}
                保存设置
              </button>
            </div>
          </form>
        </div>
      </section>
    </div>
  );
};
