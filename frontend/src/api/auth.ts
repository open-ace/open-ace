/**
 * Auth API - Authentication related API calls
 */

import { apiClient } from './client';
import type { User } from '@/types';

export interface AuthCheckResponse {
  authenticated: boolean;
  user?: User;
}

export interface LoginRequest {
  username: string;
  password: string;
}

/** LDAP/Active Directory direct-bind login payload.
 * Issue #3540: provider_name is now required.
 */
export interface LDAPLoginRequest {
  username: string;
  password: string;
  provider_name: string;
}

export interface LoginResponse {
  success: boolean;
  user?: User;
  message?: string;
}

export const authApi = {
  /**
   * Check authentication status
   */
  async checkAuth(): Promise<AuthCheckResponse> {
    const response = await apiClient.get<AuthCheckResponse>('/api/auth/check');
    return response;
  },

  /**
   * Login
   */
  async login(credentials: LoginRequest): Promise<LoginResponse> {
    const response = await apiClient.post<LoginResponse>('/api/auth/login', credentials);
    return response;
  },

  /**
   * LDAP / Active Directory direct-bind login.
   * Issue #3540: provider_name is required - password is only sent to the
   * specified provider, preventing cross-tenant password leakage.
   */
  async ldapLogin(credentials: LDAPLoginRequest): Promise<LoginResponse> {
    const response = await apiClient.post<LoginResponse>('/api/auth/ldap/login', credentials);
    return response;
  },

  /**
   * Logout
   */
  async logout(): Promise<void> {
    await apiClient.post('/api/auth/logout');
  },

  /**
   * Get current user
   */
  async getCurrentUser(): Promise<User | null> {
    try {
      const response = await apiClient.get<{ user: User }>('/api/auth/me');
      return response.user;
    } catch {
      return null;
    }
  },

  /**
   * Upload avatar
   */
  async uploadAvatar(file: File): Promise<{ success: boolean; avatar_url?: string }> {
    const formData = new FormData();
    formData.append('file', file);

    const response = await fetch('/api/user/avatar', {
      method: 'POST',
      body: formData,
      credentials: 'include',
    });

    if (!response.ok) {
      const data = await response.json().catch(() => ({ error: 'Upload failed' }));
      return data;
    }

    return response.json();
  },

  /**
   * Delete avatar
   */
  async deleteAvatar(): Promise<{ success: boolean }> {
    const response = await apiClient.delete<{ success: boolean }>('/api/user/avatar');
    return response;
  },

  /**
   * Change password
   */
  async changePassword(
    currentPassword: string,
    newPassword: string
  ): Promise<{ success: boolean; message?: string }> {
    const response = await apiClient.post<{ success: boolean; message?: string }>(
      '/api/auth/change-password',
      { current_password: currentPassword, new_password: newPassword }
    );
    return response;
  },
};
