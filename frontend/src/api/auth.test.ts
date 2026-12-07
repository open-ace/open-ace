import { describe, it, expect, vi, beforeEach } from 'vitest';
import { authApi } from './auth';
import { apiClient } from './client';

vi.mock('./client', () => ({
  apiClient: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
  },
}));

describe('authApi.ldapLogin', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('posts credentials to the LDAP login endpoint', async () => {
    const response = { success: true, user: { id: 1, username: 'alice' } };
    vi.mocked(apiClient.post).mockResolvedValueOnce(response as never);

    await authApi.ldapLogin({ username: 'alice', password: 'secret' });

    expect(apiClient.post).toHaveBeenCalledWith('/api/auth/ldap/login', {
      username: 'alice',
      password: 'secret',
    });
  });
});
