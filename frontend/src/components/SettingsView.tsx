import React, { useState } from 'react';
import { Plus } from 'lucide-react';
import type { CapabilitiesResponse, NotifyFn } from '../types';
import { PageHeader } from './primitives/PageHeader';
import { ProxySettings } from './ProxySettings';
import { NotifierSettings } from './NotifierSettings';
import { StorageSettings } from './StorageSettings';

interface Props {
  notify: NotifyFn;
  capabilities: CapabilitiesResponse;
}

type SettingsTab = 'proxy' | 'notifiers' | 'storage';

const TABS: Array<{ key: SettingsTab; label: string }> = [
  { key: 'proxy', label: '旁路由' },
  { key: 'notifiers', label: '通知推送' },
  { key: 'storage', label: '存储安全' },
];

export const SettingsView: React.FC<Props> = ({ notify, capabilities }) => {
  const [tab, setTab] = useState<SettingsTab>('proxy');
  const [notifierTrigger, setNotifierTrigger] = useState(0);

  const changeTab = (next: SettingsTab) => {
    setTab(next);
    setNotifierTrigger(0);
  };

  return (
    <>
      <PageHeader
        title="系统设置"
        actions={
          tab === 'notifiers' ? (
            <button type="button" className="gs-btn gs-btn-primary" onClick={() => setNotifierTrigger((n) => n + 1)}>
              <Plus size={16} aria-hidden="true" />
              新增渠道
            </button>
          ) : undefined
        }
      />
      <div className="gs-tabs" role="tablist" aria-label="系统设置分组">
        {TABS.map((item) => (
          <button
            key={item.key}
            type="button"
            role="tab"
            aria-selected={tab === item.key}
            className="gs-tab"
            onClick={() => changeTab(item.key)}
          >
            {item.label}
          </button>
        ))}
      </div>
      {tab === 'proxy' && <ProxySettings notify={notify} capabilities={capabilities} />}
      {tab === 'notifiers' && (
        <NotifierSettings notify={notify} capabilities={capabilities} openTrigger={notifierTrigger} />
      )}
      {tab === 'storage' && <StorageSettings notify={notify} capabilities={capabilities} />}
    </>
  );
};
