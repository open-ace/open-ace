/**
 * Login Page Component
 * Issue #3271: Supports custom branding from system-level and tenant-level configuration
 */

import React, { useState, useEffect } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAppStore } from '@/store';
import { useAuth } from '@/hooks';
import { Button } from '@/components/common';
import { authApi, ssoApi, systemApi, type SSOProvider, type BrandingConfig } from '@/api';
import type { Language } from '@/types';
import './Login.css';

// Default branding configuration
const DEFAULT_BRANDING: BrandingConfig = {
  logo_url: null,
  system_name: null,
  welcome_message: {},
  copyright_text: null,
  is_custom: false,
};

// Translations (fallback when branding is not configured)
const translations: Record<Language, Record<string, string>> = {
  en: {
    title: 'Open ACE',
    subtitle: 'Please sign in to continue',
    username: 'Username',
    password: 'Password',
    usernamePlaceholder: 'Enter your username',
    passwordPlaceholder: 'Enter your password',
    signIn: 'Sign In',
    signingIn: 'Signing in...',
    loginSuccess: 'Login successful! Redirecting...',
    invalidCredentials: 'Invalid username or password',
    errorOccurred: 'An error occurred',
    defaultCredentials: 'Default admin credentials:',
    changePasswordNotice: 'Change the default password after first login!',
    copyright: '© 2026 Open ACE. All rights reserved.',
    orSignInWith: 'Or sign in with',
    signInWith: 'Sign in with',
    ssoLoginSuccess: 'SSO login successful! Redirecting...',
    ssoLoginFailed: 'SSO login failed. Please try again.',
    ssoAuthFailed: 'SSO authentication failed.',
    ssoInvalidRequest: 'Invalid SSO request.',
    ldapLoginTitle: 'Domain account',
    ldapLoginHint: 'Sign in with your LDAP / Active Directory account.',
    ldapLoginFailed: 'LDAP login failed. Check your domain account and password.',
    ldapSelectProvider: 'Select directory',
    ldapUsingProvider: 'Using {provider}',
    ldapProviderRequired: 'Please select a directory to sign in',
  },
  zh: {
    title: 'Open ACE',
    subtitle: '请登录以继续',
    username: '用户名',
    password: '密码',
    usernamePlaceholder: '请输入用户名',
    passwordPlaceholder: '请输入密码',
    signIn: '登录',
    signingIn: '登录中...',
    loginSuccess: '登录成功！正在跳转...',
    invalidCredentials: '用户名或密码错误',
    errorOccurred: '发生错误',
    defaultCredentials: '默认管理员账号：',
    changePasswordNotice: '首次登录后请修改默认密码！',
    copyright: '© 2026 Open ACE. 保留所有权利。',
    orSignInWith: '或使用以下方式登录',
    signInWith: '使用',
    ssoLoginSuccess: 'SSO 登录成功！正在跳转...',
    ssoLoginFailed: 'SSO 登录失败，请重试。',
    ssoAuthFailed: 'SSO 认证失败。',
    ssoInvalidRequest: '无效的 SSO 请求。',
    ldapLoginTitle: '域账号登录',
    ldapLoginHint: '使用 LDAP / Active Directory 域账号和密码登录。',
    ldapLoginFailed: 'LDAP 登录失败，请检查域账号和密码。',
    ldapSelectProvider: '选择目录',
    ldapUsingProvider: '使用 {provider}',
    ldapProviderRequired: '请选择要登录的目录',
  },
  ja: {
    title: 'Open ACE',
    subtitle: '続行するにはサインインしてください',
    username: 'ユーザー名',
    password: 'パスワード',
    usernamePlaceholder: 'ユーザー名を入力',
    passwordPlaceholder: 'パスワードを入力',
    signIn: 'サインイン',
    signingIn: 'サインイン中...',
    loginSuccess: 'ログイン成功！リダイレクト中...',
    invalidCredentials: 'ユーザー名またはパスワードが無効です',
    errorOccurred: 'エラーが発生しました',
    defaultCredentials: 'デフォルトの管理者認証情報：',
    changePasswordNotice: '初回ログイン後にデフォルトパスワードを変更してください！',
    copyright: '© 2026 Open ACE. All rights reserved.',
    orSignInWith: 'または以下でサインイン',
    signInWith: 'サインイン',
    ssoLoginSuccess: 'SSOログイン成功！リダイレクト中...',
    ssoLoginFailed: 'SSOログインに失敗しました。もう一度お試しください。',
    ssoAuthFailed: 'SSO認証に失敗しました。',
    ssoInvalidRequest: '無効なSSOリクエストです。',
    ldapLoginTitle: 'ドメインアカウント',
    ldapLoginHint: 'LDAP / Active Directory アカウントでサインインします。',
    ldapLoginFailed: 'LDAPログインに失敗しました。アカウントとパスワードを確認してください。',
    ldapSelectProvider: 'ディレクトリを選択',
    ldapUsingProvider: '{provider} を使用',
    ldapProviderRequired: 'サインインするディレクトリを選択してください',
  },
  ko: {
    title: 'Open ACE',
    subtitle: '계속하려면 로그인하세요',
    username: '사용자 이름',
    password: '비밀번호',
    usernamePlaceholder: '사용자 이름 입력',
    passwordPlaceholder: '비밀번호 입력',
    signIn: '로그인',
    signingIn: '로그인 중...',
    loginSuccess: '로그인 성공! 리디렉션 중...',
    invalidCredentials: '사용자 이름 또는 비밀번호가 잘못되었습니다',
    errorOccurred: '오류가 발생했습니다',
    defaultCredentials: '기본 관리자 자격 증명:',
    changePasswordNotice: '첫 로그인 후 기본 비밀번호를 변경하세요!',
    copyright: '© 2026 Open ACE. All rights reserved.',
    orSignInWith: '또는 다음으로 로그인',
    signInWith: '로그인',
    ssoLoginSuccess: 'SSO 로그인 성공! 리디렉션 중...',
    ssoLoginFailed: 'SSO 로그인 실패. 다시 시도하세요.',
    ssoAuthFailed: 'SSO 인증 실패.',
    ssoInvalidRequest: '잘못된 SSO 요청.',
    ldapLoginTitle: '도메인 계정',
    ldapLoginHint: 'LDAP / Active Directory 계정으로 로그인하세요.',
    ldapLoginFailed: 'LDAP 로그인에 실패했습니다. 계정과 비밀번호를 확인하세요.',
    ldapSelectProvider: '디렉토리 선택',
    ldapUsingProvider: '{provider} 사용',
    ldapProviderRequired: '로그인할 디렉토리를 선택하세요',
  },
};

function getTranslation(key: string, language: Language): string {
  return translations[language]?.[key] || translations.en[key] || key;
}

function getProviderIcon(name: string): string {
  const icons: Record<string, string> = {
    google: 'bi-google',
    microsoft: 'bi-microsoft',
    github: 'bi-github',
    okta: 'bi-shield-lock',
  };
  return icons[name.toLowerCase()] || 'bi-key';
}

export const Login: React.FC = () => {
  const navigate = useNavigate();
  const { language, setLanguage } = useAppStore();
  const { login, isAuthenticated } = useAuth();

  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');
  const [loading, setLoading] = useState(false);
  const [showDefaultCredentials, setShowDefaultCredentials] = useState(false);

  // SSO state
  const [ssoProviders, setSsoProviders] = useState<SSOProvider[]>([]);
  const [ssoLoading, setSsoLoading] = useState(false);

  // LDAP state (kept separate from the local password login form)
  // Issue #3540: User must explicitly select a provider
  const [selectedLdapProvider, setSelectedLdapProvider] = useState<string | null>(null);
  const [ldapUsername, setLdapUsername] = useState('');
  const [ldapPassword, setLdapPassword] = useState('');
  const [ldapError, setLdapError] = useState('');
  const [ldapLoading, setLdapLoading] = useState(false);

  // Issue #3271: Branding state
  const [branding, setBranding] = useState<BrandingConfig>(DEFAULT_BRANDING);
  const [logoLoadError, setLogoLoadError] = useState(false);

  // Check if already authenticated
  useEffect(() => {
    // Handle SSO callback parameters
    const params = new URLSearchParams(window.location.search);
    const ssoSuccess = params.get('sso_success');
    const ssoError = params.get('sso_error');
    const tenant = params.get('tenant'); // Issue #3271: Tenant identification

    // Clean up URL parameters
    if (ssoSuccess || ssoError) {
      window.history.replaceState({}, '', '/login');
    }

    // Handle SSO success - session cookie is already set by backend
    if (ssoSuccess === '1') {
      setSuccess(getTranslation('ssoLoginSuccess', language));
      setTimeout(() => {
        window.location.reload();
      }, 500);
      return;
    }

    // Handle SSO error
    if (ssoError) {
      switch (ssoError) {
        case 'auth_failed':
          setError(getTranslation('ssoAuthFailed', language));
          break;
        case 'invalid_request':
          setError(getTranslation('ssoInvalidRequest', language));
          break;
        default:
          setError(getTranslation('ssoLoginFailed', language));
      }
    }

    if (isAuthenticated) {
      navigate('/');
    }

    // Check if default credentials should be shown (development mode)
    const isDev = import.meta.env.DEV;
    setShowDefaultCredentials(isDev);

    // Issue #3271: Fetch branding configuration
    const fetchBranding = async () => {
      try {
        const brandingConfig = await systemApi.getPublicBranding(tenant ?? undefined);
        setBranding(brandingConfig);
      } catch (err) {
        console.log('Branding config fetch failed (using defaults):', err);
        // Use default branding on error
        setBranding(DEFAULT_BRANDING);
      }
    };
    fetchBranding();
  }, [navigate, isAuthenticated, language]);

  // Check if SSO is enabled at system level
  useEffect(() => {
    const fetchSSOConfig = async () => {
      setSsoLoading(true);
      try {
        // Check if SSO is enabled at system level
        const { sso_enabled } = await systemApi.getSSOEnabled();

        if (sso_enabled) {
          // Issue #3547: Read tenant from URL directly to avoid state timing issues
          const params = new URLSearchParams(window.location.search);
          const tenant = params.get('tenant');
          const result = await ssoApi.getProviders(tenant ?? undefined);
          const enabledProviders = result.registered.filter((p) => p.is_enabled);
          setSsoProviders(enabledProviders);
        }
      } catch (err) {
        // Silently ignore - SSO may not be configured
        console.log('SSO config fetch failed (may not be configured):', err);
      } finally {
        setSsoLoading(false);
      }
    };

    fetchSSOConfig();
  }, []); // Issue #3547: Empty deps - tenant read directly from URL to avoid timing issues

  // Issue #3540: Derive LDAP/OAuth providers from ssoProviders.
  // These must be defined BEFORE the useEffect that depends on them.
  const ldapProviders = ssoProviders.filter((provider) => provider.type === 'ldap');
  const oauthProviders = ssoProviders.filter((provider) => provider.type !== 'ldap');

  // Issue #3540: Auto-select single LDAP provider
  useEffect(() => {
    if (!ssoLoading && ldapProviders.length === 1 && !selectedLdapProvider) {
      setSelectedLdapProvider(ldapProviders[0].name);
    }
  }, [ssoLoading, ldapProviders, selectedLdapProvider]);

  const handleSSOLogin = async (providerName: string) => {
    try {
      const redirectUri = `${window.location.origin}/login`;
      const result = await ssoApi.startLogin(providerName, redirectUri);
      window.location.href = result.authorization_url;
    } catch (err) {
      console.error('Failed to start SSO login:', err);
      setError(getTranslation('errorOccurred', language));
    }
  };

  const handleLdapSubmit = async (e: React.FormEvent) => {
    e.preventDefault();

    // Issue #3540: provider_name is required
    if (!selectedLdapProvider) {
      setLdapError(getTranslation('ldapProviderRequired', language));
      return;
    }

    setLdapError('');
    setLdapLoading(true);
    try {
      const response = await authApi.ldapLogin({
        username: ldapUsername,
        password: ldapPassword,
        provider_name: selectedLdapProvider,
      });
      if (response.success) {
        setSuccess(getTranslation('ssoLoginSuccess', language));
        setTimeout(() => {
          window.location.reload();
        }, 500);
      } else {
        setLdapError(getTranslation('ldapLoginFailed', language));
      }
    } catch (err: unknown) {
      console.error('LDAP login failed:', err);
      setLdapError(getTranslation('ldapLoginFailed', language));
    } finally {
      setLdapLoading(false);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setSuccess('');
    setLoading(true);

    try {
      const response = await login({ username, password });

      if (response.success && response.user) {
        setSuccess(getTranslation('loginSuccess', language));
        // Redirect after short delay
        setTimeout(() => {
          navigate('/');
        }, 500);
      } else {
        setError(getTranslation('invalidCredentials', language));
      }
    } catch (err: unknown) {
      const error = err as Error;
      setError(error.message ?? getTranslation('errorOccurred', language));
    } finally {
      setLoading(false);
    }
  };

  const handleLanguageChange = (lang: Language) => {
    setLanguage(lang);
  };

  // Issue #3271: Get welcome message with fallback
  const getWelcomeMessage = (): string => {
    // Try current language first
    if (branding.welcome_message[language]) {
      return branding.welcome_message[language];
    }
    // Fallback to English
    if (branding.welcome_message.en) {
      return branding.welcome_message.en;
    }
    // Fallback to default translation
    return getTranslation('subtitle', language);
  };

  // Issue #3271: Get system name with fallback
  const getSystemName = (): string => {
    return branding.system_name ?? getTranslation('title', language);
  };

  // Issue #3271: Get copyright text with fallback
  const getCopyrightText = (): string => {
    return branding.copyright_text ?? getTranslation('copyright', language);
  };

  // Issue #3271: Handle logo load error
  const handleLogoError = () => {
    setLogoLoadError(true);
  };

  // Issue #3271: Render logo (custom or default)
  const renderLogo = () => {
    if (branding.logo_url && !logoLoadError) {
      return (
        <img
          src={branding.logo_url}
          alt="Logo"
          className="login-custom-logo"
          onError={handleLogoError}
        />
      );
    }
    // Default SVG logo
    return (
      <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
        <defs>
          <linearGradient id="login-icon-grad" x1="0" x2="1" y1="0" y2="1">
            <stop offset="0" stopColor="#667eea" />
            <stop offset="1" stopColor="#764ba2" />
          </linearGradient>
        </defs>
        <rect width="100" height="100" rx="20" fill="url(#login-icon-grad)" />
        <path
          d="M30 40h40M30 60h40M35 30v40M65 30v40M25 50h50"
          stroke="white"
          strokeWidth="8"
          strokeLinecap="round"
          fill="none"
        />
      </svg>
    );
  };
  // ldapProviders and oauthProviders are derived early (see line ~267)

  return (
    <div className="login-page">
      {/* Language Selector */}
      <div className="login-lang-selector">
        <select
          value={language}
          onChange={(e) => handleLanguageChange(e.target.value as Language)}
          aria-label="Select language"
        >
          <option value="en">English</option>
          <option value="zh">中文</option>
          <option value="ja">日本語</option>
          <option value="ko">한국어</option>
        </select>
      </div>

      <div className="login-container">
        <div className="login-header">
          <div className="login-logo">{renderLogo()}</div>
          <h1>{getSystemName()}</h1>
          <p>{getWelcomeMessage()}</p>
        </div>

        {error && <div className="login-error">{error}</div>}
        {success && <div className="login-success">{success}</div>}

        <form onSubmit={handleSubmit} className="login-form">
          <div className="login-form-group">
            <label htmlFor="username">{getTranslation('username', language)}</label>
            <input
              type="text"
              id="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder={getTranslation('usernamePlaceholder', language)}
              autoComplete="username"
              required
              autoFocus
            />
          </div>

          <div className="login-form-group">
            <label htmlFor="password">{getTranslation('password', language)}</label>
            <input
              type="password"
              id="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={getTranslation('passwordPlaceholder', language)}
              autoComplete="current-password"
              required
            />
          </div>

          <Button type="submit" variant="primary" fullWidth loading={loading} disabled={loading}>
            {loading ? getTranslation('signingIn', language) : getTranslation('signIn', language)}
          </Button>
        </form>

        {/* LDAP / Active Directory login */}
        {/* Issue #3540: User must explicitly select a provider */}
        {!ssoLoading && ldapProviders.length > 0 && (
          <div className="login-sso-section login-ldap-section">
            <div className="login-sso-divider">
              <span>{getTranslation('ldapLoginTitle', language)}</span>
            </div>
            <small className="d-block text-muted mb-2">
              {getTranslation('ldapLoginHint', language)}
            </small>
            {ldapError && <div className="login-error">{ldapError}</div>}
            <form onSubmit={handleLdapSubmit} className="login-form" id="ldap-login-form">
              {/* Provider selector: show dropdown for multiple providers, auto-select for single */}
              {ldapProviders.length > 1 ? (
                <div className="login-form-group">
                  <label htmlFor="ldap-provider">
                    {getTranslation('ldapSelectProvider', language)}
                  </label>
                  <select
                    id="ldap-provider"
                    value={selectedLdapProvider ?? ''}
                    onChange={(e) => setSelectedLdapProvider(e.target.value || null)}
                    required
                  >
                    <option value="">{getTranslation('ldapSelectProvider', language)}</option>
                    {ldapProviders.map((provider) => (
                      <option key={provider.name} value={provider.name}>
                        {provider.name}
                      </option>
                    ))}
                  </select>
                </div>
              ) : (
                <div className="login-form-group">
                  <small className="d-block text-muted mb-2">
                    {getTranslation('ldapUsingProvider', language).replace(
                      '{provider}',
                      ldapProviders[0]?.name ?? ''
                    )}
                  </small>
                </div>
              )}
              <div className="login-form-group">
                <label htmlFor="ldap-username">{getTranslation('username', language)}</label>
                <input
                  type="text"
                  id="ldap-username"
                  value={ldapUsername}
                  onChange={(e) => setLdapUsername(e.target.value)}
                  placeholder={getTranslation('usernamePlaceholder', language)}
                  autoComplete="username"
                  required
                />
              </div>
              <div className="login-form-group">
                <label htmlFor="ldap-password">{getTranslation('password', language)}</label>
                <input
                  type="password"
                  id="ldap-password"
                  value={ldapPassword}
                  onChange={(e) => setLdapPassword(e.target.value)}
                  placeholder={getTranslation('passwordPlaceholder', language)}
                  autoComplete="current-password"
                  required
                />
              </div>
              <Button
                type="submit"
                variant="outline-primary"
                fullWidth
                loading={ldapLoading}
                disabled={ldapLoading || (ldapProviders.length > 1 && !selectedLdapProvider)}
              >
                {ldapLoading
                  ? getTranslation('signingIn', language)
                  : getTranslation('signIn', language)}
              </Button>
            </form>
          </div>
        )}

        {/* SSO Login Buttons (OAuth/OIDC/SAML only) */}
        {!ssoLoading && oauthProviders.length > 0 && (
          <div className="login-sso-section">
            <div className="login-sso-divider">
              <span>{getTranslation('orSignInWith', language)}</span>
            </div>
            <div className="login-sso-buttons">
              {oauthProviders.map((provider) => (
                <Button
                  key={provider.name}
                  variant="outline-secondary"
                  fullWidth
                  onClick={() => handleSSOLogin(provider.name)}
                  className="login-sso-btn"
                >
                  <i className={`bi ${getProviderIcon(provider.name)} me-2`} />
                  {getTranslation('signInWith', language)} {provider.name}
                </Button>
              ))}
            </div>
          </div>
        )}

        {showDefaultCredentials && (
          <div className="login-default-credentials">
            <p>
              {getTranslation('defaultCredentials', language)} <strong>admin / admin123</strong>
            </p>
            <p className="warning">{getTranslation('changePasswordNotice', language)}</p>
          </div>
        )}

        <div className="login-footer">
          <p>{getCopyrightText()}</p>
        </div>
      </div>
    </div>
  );
};

export default Login;
