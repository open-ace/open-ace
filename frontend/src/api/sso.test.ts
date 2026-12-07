import { describe, it, expect, vi, beforeEach } from 'vitest';
import { ssoApi } from './sso';
import { apiClient } from './client';

vi.mock('./client', () => ({
  apiClient: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));

describe('ssoApi.testProviderConnection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('posts to the provider test endpoint', async () => {
    const response = {
      success: true,
      results: [{ check: 'ldap_connection', success: true }],
    };
    vi.mocked(apiClient.post).mockResolvedValueOnce(response as never);

    const result = await ssoApi.testProviderConnection('corporate-ad');

    expect(apiClient.post).toHaveBeenCalledWith('/api/sso/providers/corporate-ad/test');
    expect(result.results[0].check).toBe('ldap_connection');
  });
});
