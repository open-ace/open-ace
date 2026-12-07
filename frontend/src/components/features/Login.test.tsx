import { render, screen, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';
import { vi, describe, it, expect, beforeEach } from 'vitest';
import { Login } from './Login';
import { authApi, ssoApi, systemApi } from '@/api';

vi.mock('react-router-dom', () => ({
  useNavigate: () => vi.fn(),
}));

vi.mock('@/store', () => ({
  useAppStore: () => ({ language: 'en', setLanguage: vi.fn() }),
}));

vi.mock('@/hooks', () => ({
  useAuth: () => ({ login: vi.fn(), isAuthenticated: false }),
}));

vi.mock('@/api', () => ({
  authApi: { ldapLogin: vi.fn() },
  ssoApi: { getProviders: vi.fn(), startLogin: vi.fn() },
  systemApi: {
    getSSOEnabled: vi.fn(),
    getPublicBranding: vi.fn(),
  },
}));

vi.mock('@/components/common', () => ({
  Button: ({
    children,
    onClick,
    type,
  }: {
    children: React.ReactNode;
    onClick?: () => void;
    type?: string;
  }) => (
    <button type={type || 'button'} onClick={onClick}>
      {children}
    </button>
  ),
}));

describe('Login LDAP form', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(systemApi.getSSOEnabled).mockResolvedValue({ sso_enabled: true });
    vi.mocked(systemApi.getPublicBranding).mockResolvedValue({
      logo_url: null,
      system_name: null,
      welcome_message: {},
      copyright_text: null,
      is_custom: false,
    });
    vi.mocked(ssoApi.getProviders).mockResolvedValue({
      registered: [{ name: 'corporate-ad', type: 'ldap', is_enabled: true }],
      predefined: [],
    });
    vi.mocked(authApi.ldapLogin).mockResolvedValue({ success: false });
  });

  it('submits LDAP credentials without rendering an OAuth button for LDAP', async () => {
    render(<Login />);

    expect(await screen.findByText('Domain account')).toBeInTheDocument();
    expect(screen.queryByText(/corporate-ad/i)).not.toBeInTheDocument();

    fireEvent.change(document.getElementById('ldap-username')!, {
      target: { value: 'alice' },
    });
    fireEvent.change(document.getElementById('ldap-password')!, {
      target: { value: 'secret' },
    });
    fireEvent.click(document.querySelector('#ldap-login-form button')!);

    await vi.waitFor(() => {
      expect(authApi.ldapLogin).toHaveBeenCalledWith({ username: 'alice', password: 'secret' });
    });
  });
});
