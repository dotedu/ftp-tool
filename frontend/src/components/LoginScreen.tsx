import React, { useState } from 'react';
import { KeyRound, Lock } from 'lucide-react';
import { api } from '../api';

interface Props {
  onLoggedIn: () => void;
}

export const LoginScreen: React.FC<Props> = ({ onLoggedIn }) => {
  const [mode, setMode] = useState<'password' | 'token'>('password');
  const [username, setUsername] = useState('admin');
  const [password, setPassword] = useState('');
  const [token, setToken] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setLoading(true);
    setError(null);
    try {
      if (mode === 'token') await api.login({ token });
      else await api.login({ username, password });
      onLoggedIn();
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败');
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="gs-login-page">
      <div className="gs-login-box">
        <div className="gs-login-head">
          <h1 className="gs-title-lg">FileFlow Puller</h1>
          <div className="gs-sub">SFTP / FTP 多目录同步控制台</div>
        </div>
        <form className="gs-login-body" onSubmit={submit}>
          <div className="gs-inline-actions">
            <button
              type="button"
              className={`gs-btn gs-btn-compact ${mode === 'password' ? 'gs-btn-secondary' : 'gs-btn-subtle'}`}
              onClick={() => setMode('password')}
            >
              <Lock size={14} aria-hidden="true" />
              账号登录
            </button>
            <button
              type="button"
              className={`gs-btn gs-btn-compact ${mode === 'token' ? 'gs-btn-secondary' : 'gs-btn-subtle'}`}
              onClick={() => setMode('token')}
            >
              <KeyRound size={14} aria-hidden="true" />
              Token 登录
            </button>
          </div>
          {error && (
            <div className="gs-banner gs-banner--error" role="alert">
              {error}
            </div>
          )}
          {mode === 'password' ? (
            <>
              <div className="gs-field">
                <label className="gs-label" htmlFor="login-username">
                  账号
                </label>
                <input
                  id="login-username"
                  className="gs-input"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  autoComplete="username"
                  required
                />
              </div>
              <div className="gs-field">
                <label className="gs-label" htmlFor="login-password">
                  密码
                </label>
                <input
                  id="login-password"
                  className="gs-input"
                  type="password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  autoComplete="current-password"
                  required
                />
              </div>
            </>
          ) : (
            <div className="gs-field">
              <label className="gs-label" htmlFor="login-token">
                API Token
              </label>
              <input
                id="login-token"
                className="gs-input gs-mono"
                value={token}
                onChange={(e) => setToken(e.target.value)}
                required
              />
            </div>
          )}
          <div className="gs-form-actions">
            <button type="submit" className="gs-btn gs-btn-primary" disabled={loading} aria-busy={loading ? 'true' : undefined}>
              {loading && <span className="gs-spinner" aria-hidden="true" />}
              登录
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};
