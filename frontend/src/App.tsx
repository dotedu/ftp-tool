import React, { useCallback, useEffect, useState } from 'react';
import {
  LayoutDashboard,
  Server,
  FolderSync,
  ScrollText,
  Settings,
  LogOut,
  Moon,
  Sun,
  Activity,
  ArrowDownToLine,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import { api } from './api';
import type { CapabilitiesResponse, NotifyFn } from './types';
import { LoginScreen } from './components/LoginScreen';
import { DashboardView } from './components/DashboardView';
import { JobsView } from './components/JobsView';
import { ConnectionsView } from './components/ConnectionsView';
import { LogsView } from './components/LogsView';
import { SettingsView } from './components/SettingsView';
import { TransfersView } from './components/TransfersView';

type TabKey = 'dashboard' | 'transfers' | 'jobs' | 'connections' | 'logs' | 'settings';

interface NavItem {
  key: TabKey;
  label: string;
  icon: LucideIcon;
}

const NAV_ITEMS: NavItem[] = [
  { key: 'dashboard', label: '概览', icon: LayoutDashboard },
  { key: 'transfers', label: '下载列表', icon: ArrowDownToLine },
  { key: 'jobs', label: '同步任务', icon: FolderSync },
  { key: 'connections', label: '连接配置', icon: Server },
  { key: 'logs', label: '运行日志', icon: ScrollText },
  { key: 'settings', label: '系统设置', icon: Settings },
];

const THEME_KEY = 'fileflow-theme';

interface ToastItem {
  id: number;
  message: string;
  tone: 'info' | 'success' | 'error';
}

export const App: React.FC = () => {
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    const saved = localStorage.getItem(THEME_KEY);
    return saved === 'dark' ? 'dark' : 'light';
  });
  const [authChecked, setAuthChecked] = useState(false);
  const [authEnabled, setAuthEnabled] = useState(false);
  const [authenticated, setAuthenticated] = useState(false);
  const [capabilities, setCapabilities] = useState<CapabilitiesResponse | null>(null);
  const [activeTab, setActiveTab] = useState<TabKey>('dashboard');
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  useEffect(() => {
    document.body.setAttribute('data-surface', 'console');
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem(THEME_KEY, theme);
  }, [theme]);

  const notify: NotifyFn = useCallback((message, tone = 'info') => {
    const id = Date.now() + Math.random();
    setToasts((prev) => [...prev, { id, message, tone }]);
    window.setTimeout(() => setToasts((prev) => prev.filter((t) => t.id !== id)), 4200);
  }, []);

  const refreshAuth = useCallback(async () => {
    try {
      const st = await api.authStatus();
      setAuthEnabled(st.auth_enabled);
      setAuthenticated(st.authenticated);
    } catch {
      setAuthenticated(false);
    } finally {
      setAuthChecked(true);
    }
  }, []);

  useEffect(() => {
    refreshAuth();
    const onUnauth = () => setAuthenticated(false);
    window.addEventListener('fileflow:unauthorized', onUnauth);
    return () => window.removeEventListener('fileflow:unauthorized', onUnauth);
  }, [refreshAuth]);

  useEffect(() => {
    if (!authenticated) return;
    api
      .getCapabilities()
      .then(setCapabilities)
      .catch((err) => notify(err instanceof Error ? err.message : '能力加载失败', 'error'));
  }, [authenticated, notify]);

  const current = NAV_ITEMS.find((item) => item.key === activeTab) || NAV_ITEMS[0];

  if (!authChecked) {
    return (
      <div className="gs-shell">
        <div className="gs-page">
          <div className="gs-skeleton" />
          <div className="gs-skeleton" />
        </div>
      </div>
    );
  }

  if (authEnabled && !authenticated) {
    return <LoginScreen onLoggedIn={refreshAuth} />;
  }

  const renderView = () => {
    if (!capabilities) {
      return (
        <div className="gs-page">
          <div className="gs-skeleton" />
          <div className="gs-skeleton" />
        </div>
      );
    }
    if (activeTab === 'dashboard') {
      return <DashboardView notify={notify} onNavigateTransfers={() => setActiveTab('transfers')} />;
    }
    if (activeTab === 'transfers') return <TransfersView notify={notify} />;
    if (activeTab === 'jobs') return <JobsView notify={notify} capabilities={capabilities} />;
    if (activeTab === 'connections') return <ConnectionsView notify={notify} capabilities={capabilities} />;
    if (activeTab === 'logs') return <LogsView notify={notify} />;
    return <SettingsView notify={notify} capabilities={capabilities} />;
  };

  return (
    <div className="gs-shell">
      <aside className="gs-sidebar" aria-label="主导航">
        <div className="gs-brand">
          <span className="gs-brand-mark" aria-hidden="true">
            <Activity size={20} />
          </span>
          <span>FileFlow</span>
        </div>
        <nav className="gs-nav">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const active = item.key === activeTab;
            return (
              <button
                key={item.key}
                type="button"
                className={`gs-nav-item ${active ? 'gs-nav-item--active' : ''}`}
                aria-current={active ? 'page' : undefined}
                onClick={() => setActiveTab(item.key)}
              >
                <Icon size={18} aria-hidden="true" />
                {item.label}
              </button>
            );
          })}
        </nav>
      </aside>

      <div className="gs-main">
        <header className="gs-topbar">
          <span className="gs-topbar-title">{current.label}</span>
          <div className="gs-topbar-actions">
            <button
              type="button"
              className="gs-btn gs-btn-subtle gs-btn-icon"
              aria-label={theme === 'dark' ? '切换亮色' : '切换暗色'}
              title={theme === 'dark' ? '切换亮色' : '切换暗色'}
              onClick={() => setTheme((t) => (t === 'dark' ? 'light' : 'dark'))}
            >
              {theme === 'dark' ? <Sun size={18} aria-hidden="true" /> : <Moon size={18} aria-hidden="true" />}
            </button>
            {authEnabled && (
              <button
                type="button"
                className="gs-btn gs-btn-subtle gs-btn-icon"
                aria-label="退出登录"
                title="退出登录"
                onClick={async () => {
                  await api.logout().catch(() => undefined);
                  setAuthenticated(false);
                }}
              >
                <LogOut size={18} aria-hidden="true" />
              </button>
            )}
          </div>
        </header>
        <main className="gs-page">{renderView()}</main>
      </div>

      <nav className="gs-bottom-nav" aria-label="主导航">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon;
          const active = item.key === activeTab;
          return (
            <button
              key={item.key}
              type="button"
              className={`gs-bottom-nav-item ${active ? 'gs-bottom-nav-item--active' : ''}`}
              aria-current={active ? 'page' : undefined}
              onClick={() => setActiveTab(item.key)}
            >
              <Icon size={20} aria-hidden="true" />
              <span>{item.label}</span>
            </button>
          );
        })}
      </nav>

      {toasts.length > 0 && (
        <div className="gs-toast-stack" aria-live="polite">
          {toasts.map((t) => (
            <div key={t.id} className={`gs-banner gs-banner--${t.tone}`}>
              {t.message}
            </div>
          ))}
        </div>
      )}
    </div>
  );
};
