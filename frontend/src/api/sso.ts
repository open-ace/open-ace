/**
 * SSO API - Single Sign-On management API calls
 */

import { apiClient } from './client';

// Types
export type ProviderType = 'oauth2' | 'oidc' | 'saml' | 'ldap';

export interface SSOProvider {
  name: string;
  type: ProviderType;
  is_enabled: boolean;
  tenant_id?: number; // Issue #3591: Tenant ID for authenticated requests
  is_predefined?: boolean;
  client_id?: string;
  redirect_uri?: string;
  scope?: string;
  authorization_url?: string;
  token_url?: string;
  userinfo_url?: string;
  issuer_url?: string;
}

export interface PredefinedProvider {
  name: string;
  type: ProviderType;
  display_name: string;
  icon?: string;
}

export interface RegisterProviderRequest {
  name: string;
  provider_type?: ProviderType;
  client_id?: string;
  client_secret?: string;
  redirect_uri?: string;
  scope?: string;
  predefined?: boolean;
  authorization_url?: string;
  token_url?: string;
  userinfo_url?: string;
  issuer_url?: string;
  tenant_id?: number;
  extra_params?: Record<string, unknown>;
}

export interface SSOProviderDetail extends SSOProvider {
  tenant_id?: number;
  extra_params?: Record<string, unknown>;
  has_client_secret?: boolean; // Issue #3551: Indicates if provider has saved password
  created_at?: string;
  updated_at?: string;
}

export interface UpdateProviderRequest {
  client_id?: string;
  client_secret?: string;
  redirect_uri?: string;
  scope?: string;
  authorization_url?: string;
  token_url?: string;
  userinfo_url?: string;
  issuer_url?: string;
  extra_params?: Record<string, unknown>;
  updated_at?: string;
}

export interface SSOIdentity {
  provider_name: string;
  provider_user_id: string;
  created_at: string;
  last_used_at?: string;
}

export interface SSOSession {
  user_id: number;
  provider_name: string;
  access_token: string;
  expires_at: string;
  created_at: string;
}

export interface TestConnectionCheck {
  check: string;
  success: boolean;
  error?: string | null;
  skipped?: boolean;
  url?: string;
  details?: Record<string, unknown>; // Issue #3548: bind_status, search_status, reachable, etc.
}

export interface TestConnectionResult {
  success: boolean;
  results: TestConnectionCheck[];
}

// API
export const ssoApi = {
  /**
   * Get SSO providers.
   * Issue #3547: Added tenantSlug parameter for unauthenticated requests (login page).
   *
   * @param tenantOrSlug - Can be either:
   *   - tenantSlug (string): Tenant slug for unauthenticated requests (login page)
   *   - tenantId (number): Tenant ID for authenticated requests (admin UI, backward compatible)
   */
  async getProviders(tenantOrSlug?: number | string): Promise<{
    registered: SSOProvider[];
    predefined: PredefinedProvider[];
  }> {
    const queryParams: Record<string, string> = {};
    if (typeof tenantOrSlug === 'string' && tenantOrSlug) {
      // String parameter: treat as tenant_slug (for login page)
      queryParams.tenant_slug = tenantOrSlug;
    } else if (typeof tenantOrSlug === 'number') {
      // Number parameter: treat as tenant_id (for admin UI, backward compatible)
      queryParams.tenant_id = String(tenantOrSlug);
    }
    return apiClient.get<{
      registered: SSOProvider[];
      predefined: PredefinedProvider[];
    }>('/api/sso/providers', queryParams);
  },

  async registerProvider(data: RegisterProviderRequest): Promise<void> {
    await apiClient.post<{ message: string }>('/api/sso/providers', data);
  },

  async enableProvider(providerName: string): Promise<void> {
    await apiClient.patch<{ message: string }>(`/api/sso/providers/${providerName}/enable`);
  },

  async disableProvider(providerName: string): Promise<void> {
    await apiClient.patch<{ message: string }>(`/api/sso/providers/${providerName}/disable`);
  },

  async getProviderDetail(providerName: string): Promise<SSOProviderDetail> {
    return apiClient.get<SSOProviderDetail>(`/api/sso/providers/${providerName}`);
  },

  async testProviderConnection(providerName: string): Promise<TestConnectionResult> {
    return apiClient.post<TestConnectionResult>(`/api/sso/providers/${providerName}/test`);
  },

  async updateProvider(providerName: string, data: UpdateProviderRequest): Promise<void> {
    await apiClient.put<{ message: string }>(`/api/sso/providers/${providerName}`, data);
  },

  async startLogin(
    providerName: string,
    redirectUri?: string
  ): Promise<{ authorization_url: string; state: string }> {
    const queryParams: Record<string, string> = { json: 'true' };
    if (redirectUri) queryParams.redirect_uri = redirectUri;

    return apiClient.get<{ authorization_url: string; state: string }>(
      `/api/sso/login/${providerName}`,
      queryParams
    );
  },

  async getSession(): Promise<SSOSession> {
    return apiClient.get<SSOSession>('/api/sso/session');
  },

  async logout(): Promise<void> {
    await apiClient.delete<{ message: string }>('/api/sso/session');
  },

  async getUserIdentities(userId: number): Promise<{ user_id: number; identities: SSOIdentity[] }> {
    return apiClient.get<{ user_id: number; identities: SSOIdentity[] }>(
      `/api/sso/identities/${userId}`
    );
  },

  async unlinkIdentity(userId: number, providerName: string): Promise<void> {
    await apiClient.delete<{ message: string }>(`/api/sso/identities/${userId}/${providerName}`);
  },
};
