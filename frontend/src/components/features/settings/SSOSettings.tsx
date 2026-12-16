/**
 * SSOSettings Component - SSO settings page
 *
 * Features:
 * - List SSO providers
 * - Register new providers
 * - Configure OAuth2/OIDC parameters
 * - Enable/Disable providers
 * - Enable/Disable SSO globally
 * - Auto-provision users setting
 * - Admin users can select tenant to manage
 */

import React, { useState, useEffect, useRef } from 'react';
import { cn } from '@/utils';
import { useLanguage } from '@/store';
import { useAdminTenant } from '@/hooks';
import { t } from '@/i18n';
import {
  Card,
  Button,
  Select,
  Loading,
  Error as ErrorDisplay,
  EmptyState,
  Modal,
  TextInput,
  Badge,
  useToast,
} from '@/components/common';
import { useConfirm } from '@/components/common';
import {
  ssoApi,
  systemApi,
  tenantApi,
  type SSOProvider,
  type PredefinedProvider,
  type ProviderType,
  type RegisterProviderRequest,
  type SSOProviderDetail,
  type TestConnectionResult,
  type UpdateProviderRequest,
} from '@/api';
import { getProviderIcon } from '@/constants/ssoFallback';
import type { Language } from '@/types';

const PREDEFINED_PROVIDERS = [
  { value: '', label: 'Custom Provider' },
  { value: 'google', label: 'Google' },
  { value: 'microsoft', label: 'Microsoft' },
  { value: 'github', label: 'GitHub' },
  { value: 'okta', label: 'Okta' },
  { value: 'saml', label: 'SAML 2.0' },
  { value: 'ldap', label: 'LDAP / Active Directory' },
];

const LDAP_TEXT_FIELDS = [
  'server_url',
  'base_dn',
  'bind_dn',
  'username_attr',
  'identity_attr',
  'ca_cert_path',
  'user_base_dn',
  'group_base_dn',
  'group_filter',
  'group_name_attr',
  'group_member_attr',
] as const;

const LDAP_BOOL_FIELDS = [
  'use_ssl',
  'verify_cert',
  'start_tls',
  'allow_plaintext_bind',
  'search_bind_mode',
  'group_mapping_enabled',
  'allow_email_linking',
  'org_sync_enabled',
] as const;

const LDAP_NUMBER_FIELDS = [
  'default_tenant_id',
  'timeout',
  'org_sync_tenant_id',
  'org_sync_interval_minutes',
  'org_sync_max_runtime_seconds',
] as const;

type LdapParams = Record<string, unknown>;

function asBool(value: unknown): boolean {
  return value === true || String(value).toLowerCase() === 'true';
}

function asString(value: unknown): string {
  return value === undefined || value === null ? '' : String(value);
}

function normalizeLdapParams(raw: LdapParams | undefined): LdapParams {
  const source = raw ?? {};
  const out: LdapParams = { ...source };
  for (const field of LDAP_BOOL_FIELDS) out[field] = asBool(source[field]);
  for (const field of LDAP_NUMBER_FIELDS) {
    const value = source[field];
    if (value === undefined || value === null || value === '') continue;
    const parsed = Number(value);
    if (Number.isFinite(parsed)) out[field] = parsed;
  }
  if (!Array.isArray(source.group_mappings)) out.group_mappings = [];
  return out;
}

function groupMappingsText(raw: LdapParams | undefined): string {
  const value = raw?.group_mappings;
  return Array.isArray(value) ? JSON.stringify(value, null, 2) : '[]';
}

function parseLdapParams(
  raw: LdapParams | undefined,
  mappingsText: string
): { params: LdapParams; error?: string } {
  const params = normalizeLdapParams(raw);
  let mappings: unknown[];
  try {
    const parsed = JSON.parse(mappingsText.trim() || '[]');
    if (!Array.isArray(parsed)) throw new Error('not an array');
    mappings = parsed;
  } catch {
    return { params, error: 'ldapGroupMappingsInvalid' };
  }
  for (const item of mappings) {
    if (
      !item ||
      typeof item !== 'object' ||
      !(item as Record<string, unknown>).group_dn ||
      !(item as Record<string, unknown>).target_type ||
      !(item as Record<string, unknown>).target_value
    ) {
      return { params, error: 'ldapGroupMappingsInvalid' };
    }
    const targetType = (item as Record<string, unknown>).target_type;
    if (targetType !== 'role' && targetType !== 'team') {
      return { params, error: 'ldapGroupMappingsInvalid' };
    }
  }
  params.group_mappings = mappings;
  return { params };
}

function defaultLdapName(tenantId: number | null | undefined): string {
  return `ldap-${tenantId ?? 'default'}`;
}

// Issue #3586: when the provider type changes, keep a user-entered custom name
// but reset names that are empty or were inherited from a predefined provider.
function resolveNameForTypeChange(
  currentName: string,
  wasPredefined: boolean | undefined,
  targetType: ProviderType,
  tenantId: number | null | undefined
): string {
  const shouldReset = !currentName || wasPredefined;
  if (!shouldReset) return currentName;
  return targetType === 'ldap' ? defaultLdapName(tenantId) : '';
}

function ldapConnectionOk(result: TestConnectionResult): boolean {
  const checks = result.results.filter(
    (item) => item.check === 'ldap_connection' || item.check === 'base_dn'
  );
  if (checks.length === 0) return false;

  return checks.every((item) => {
    // Issue #3548: skipped status with reachable server is acceptable
    if (item.skipped && (item.details?.reachable as boolean) === true) {
      return true;
    }
    return item.success;
  });
}

const LDAP_LABEL_KEYS: Record<string, string> = {
  server_url: 'ldapServerUrl',
  base_dn: 'ldapBaseDn',
  bind_dn: 'ldapBindDn',
  username_attr: 'ldapUsernameAttr',
  identity_attr: 'ldapIdentityAttr',
  ca_cert_path: 'ldapCaCertPath',
  user_base_dn: 'ldapUserBaseDn',
  group_base_dn: 'ldapGroupBaseDn',
  group_filter: 'ldapGroupFilter',
  group_name_attr: 'ldapGroupNameAttr',
  group_member_attr: 'ldapGroupMemberAttr',
  use_ssl: 'ldapUseSsl',
  verify_cert: 'ldapVerifyCert',
  start_tls: 'ldapStartTls',
  allow_plaintext_bind: 'ldapAllowPlaintextBind',
  search_bind_mode: 'ldapSearchBindMode',
  group_mapping_enabled: 'ldapGroupMappingEnabled',
  allow_email_linking: 'ldapAllowEmailLinking',
  org_sync_enabled: 'ldapOrgSyncEnabled',
  default_tenant_id: 'ldapDefaultTenantId',
  timeout: 'ldapTimeout',
  org_sync_tenant_id: 'ldapOrgSyncTenantId',
  org_sync_interval_minutes: 'ldapOrgSyncIntervalMinutes',
  org_sync_max_runtime_seconds: 'ldapOrgSyncMaxRuntimeSeconds',
};

interface LdapFieldsProps {
  params: LdapParams;
  onChange: (field: string, value: unknown) => void;
  mappingsText: string;
  onMappingsChange: (value: string) => void;
  idPrefix: string;
  language: Language;
  mappingWarning?: string;
}

const LdapFields: React.FC<LdapFieldsProps> = ({
  params,
  onChange,
  mappingsText,
  onMappingsChange,
  idPrefix,
  language,
  mappingWarning,
}) => (
  <>
    <div className="col-12">
      <hr />
      <h6>{t('ldapConfiguration', language)}</h6>
      <small className="text-muted d-block mb-2">{t('ldapConfigurationHint', language)}</small>
    </div>
    {LDAP_TEXT_FIELDS.map((field) => (
      <div className="col-md-6" key={field}>
        <label className="form-label" htmlFor={`${idPrefix}-${field}`}>
          {t(LDAP_LABEL_KEYS[field], language)}
          {(field === 'server_url' || field === 'base_dn') && ' *'}
        </label>
        <TextInput
          id={`${idPrefix}-${field}`}
          name={`ldap_${field}`}
          autoComplete="off"
          value={asString(params[field])}
          onChange={(value: string) => onChange(field, value)}
        />
      </div>
    ))}
    {LDAP_BOOL_FIELDS.map((field) => (
      <div className="col-md-6" key={field}>
        <div className="form-check form-switch">
          <input
            className="form-check-input"
            type="checkbox"
            id={`${idPrefix}-${field}`}
            checked={asBool(params[field])}
            onChange={(e) => onChange(field, e.target.checked)}
          />
          <label className="form-check-label" htmlFor={`${idPrefix}-${field}`}>
            {t(LDAP_LABEL_KEYS[field], language)}
          </label>
        </div>
      </div>
    ))}
    {LDAP_NUMBER_FIELDS.map((field) => (
      <div className="col-md-6" key={field}>
        <label className="form-label" htmlFor={`${idPrefix}-${field}`}>
          {t(LDAP_LABEL_KEYS[field], language)}
        </label>
        <TextInput
          id={`${idPrefix}-${field}`}
          name={`ldap_${field}`}
          type="number"
          autoComplete="off"
          value={asString(params[field])}
          onChange={(value: string) => onChange(field, value)}
        />
      </div>
    ))}
    <div className="col-12">
      <label className="form-label" htmlFor={`${idPrefix}-group-mappings`}>
        {t('ldapGroupMappings', language)}
      </label>
      <textarea
        id={`${idPrefix}-group-mappings`}
        className="form-control font-monospace"
        rows={6}
        value={mappingsText}
        onChange={(e) => onMappingsChange(e.target.value)}
      />
      <small className="text-muted">{t('ldapGroupMappingsHint', language)}</small>
      {mappingWarning && <div className="small text-warning mt-1">{mappingWarning}</div>}
    </div>
  </>
);

export const SSOSettings: React.FC = () => {
  const language = useLanguage();
  const { success, error: toastError } = useToast();

  // Admin tenant selection (Issue #2841)
  const {
    tenants,
    selectedTenantId,
    selectTenant,
    clearSelection,
    effectiveTenantId,
    isLoading: isLoadingTenants,
    error: tenantLoadError,
    retry: retryTenantLoad,
  } = useAdminTenant();

  const [registeredProviders, setRegisteredProviders] = useState<SSOProvider[]>([]);
  const [predefinedProviders, setPredefinedProviders] = useState<PredefinedProvider[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // SSO settings state (sso_enabled is system-level, autoProvision is tenant-level)
  // Use three-state for ssoEnabled: null = loading, true/false = loaded
  const [ssoEnabled, setSsoEnabled] = useState<boolean | null>(null);
  const [ssoLoadError, setSsoLoadError] = useState(false);
  const [autoProvision, setAutoProvision] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const isMountedRef = useRef(true);

  const [showModal, setShowModal] = useState(false);
  const [registerError, setRegisterError] = useState<string | null>(null);
  const [isRegistering, setIsRegistering] = useState(false);
  const [clientSecretConfirm, setClientSecretConfirm] = useState('');
  const [ldapGroupMappings, setLdapGroupMappings] = useState('[]');
  const [testResult, setTestResult] = useState<{
    name: string;
    ok: boolean;
    result: TestConnectionResult;
  } | null>(null);
  const [isTesting, setIsTesting] = useState(false);
  const [formData, setFormData] = useState<RegisterProviderRequest>({
    name: '',
    provider_type: 'oauth2',
    client_id: '',
    client_secret: '',
    redirect_uri: '',
    scope: '',
    predefined: false,
    authorization_url: '',
    token_url: '',
    userinfo_url: '',
    issuer_url: '',
    extra_params: {},
  });

  // Provider detail modal state
  const [showDetailModal, setShowDetailModal] = useState(false);
  const [providerDetail, setProviderDetail] = useState<SSOProviderDetail | null>(null);
  const [isLoadingDetail, setIsLoadingDetail] = useState(false);

  // Provider edit modal state
  const [showEditModal, setShowEditModal] = useState(false);
  const [editError, setEditError] = useState<string | null>(null);
  const [isUpdating, setIsUpdating] = useState(false);
  const [editClientSecretConfirm, setEditClientSecretConfirm] = useState('');
  const [editLdapGroupMappings, setEditLdapGroupMappings] = useState('[]');
  // Issue #3551: Track if provider has existing client_secret for edit validation
  const [editHasClientSecret, setEditHasClientSecret] = useState(false);
  const [editFormData, setEditFormData] = useState<UpdateProviderRequest>({
    client_id: '',
    client_secret: '',
    redirect_uri: '',
    scope: '',
    authorization_url: '',
    token_url: '',
    userinfo_url: '',
    issuer_url: '',
  });

  // Fetch providers and tenant settings
  const fetchProviders = React.useCallback(async () => {
    if (!effectiveTenantId) {
      setIsLoading(false);
      return;
    }

    setIsLoading(true);
    setError(null);
    try {
      const result = await ssoApi.getProviders(effectiveTenantId);
      setRegisteredProviders(result.registered);
      setPredefinedProviders(result.predefined as PredefinedProvider[]);
    } catch (err) {
      const errorMessage =
        err instanceof Error ? (err as Error).message : 'Failed to fetch providers';
      setError(errorMessage);
    } finally {
      setIsLoading(false);
    }
  }, [effectiveTenantId]);

  // Cleanup ref on unmount
  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  // Fetch system-level SSO setting
  useEffect(() => {
    systemApi
      .getSSOEnabled()
      .then(({ sso_enabled }) => {
        if (isMountedRef.current) {
          setSsoEnabled(sso_enabled);
          setSsoLoadError(false);
        }
      })
      .catch((err) => {
        console.error('Failed to fetch system settings:', err);
        if (isMountedRef.current) {
          setSsoLoadError(true);
        }
      });
  }, []);

  // Fetch tenant settings
  useEffect(() => {
    if (!effectiveTenantId) return;

    tenantApi
      .getTenant(effectiveTenantId)
      .then((tenant) => {
        const settings = tenant.settings as Record<string, unknown>;
        setAutoProvision(Boolean(settings?.auto_provision_users ?? false));
      })
      .catch((err) => {
        console.error('Failed to fetch tenant settings:', err);
      });
  }, [effectiveTenantId]);

  useEffect(() => {
    fetchProviders();
  }, [fetchProviders]);

  // Handlers
  const handleOpenCreate = () => {
    setFormData({
      name: '',
      provider_type: 'oauth2',
      client_id: '',
      client_secret: '',
      redirect_uri: '',
      scope: '',
      predefined: false,
      authorization_url: '',
      token_url: '',
      userinfo_url: '',
      issuer_url: '',
      extra_params: {},
    });
    setClientSecretConfirm('');
    setLdapGroupMappings('[]');
    setRegisterError(null);
    setShowModal(true);
  };

  const handleCloseModal = () => {
    setShowModal(false);
    setClientSecretConfirm('');
  };

  const handleSaveSettings = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!effectiveTenantId) {
      toastError(t('tenantIdRequired', language));
      return;
    }

    // Prevent saving if SSO setting is not loaded yet
    if (ssoEnabled === null) {
      toastError(t('ssoSettingNotLoaded', language));
      return;
    }

    setIsSaving(true);
    try {
      // Save system-level SSO setting
      await systemApi.updateSystemSettings({ sso_enabled: ssoEnabled });
      // Save tenant-level auto_provision setting
      await tenantApi.updateSettings(effectiveTenantId, {
        auto_provision_users: autoProvision,
      });

      // Read-after-write verification: verify the saved value matches
      const { sso_enabled: verifiedValue } = await systemApi.getSSOEnabled();
      if (verifiedValue !== ssoEnabled) {
        // Value mismatch - restore server value and show error
        setSsoEnabled(verifiedValue);
        toastError(t('ssoSettingVerificationFailed', language));
        return;
      }

      success(t('settingsSaved', language));
    } catch (err) {
      console.error('Failed to save SSO settings:', err);
      toastError(t('saveFailed', language));

      // On error, re-fetch the current value from server
      try {
        const { sso_enabled: serverValue } = await systemApi.getSSOEnabled();
        setSsoEnabled(serverValue);
      } catch {
        // Ignore re-fetch errors
      }
    } finally {
      setIsSaving(false);
    }
  };

  const handlePredefinedChange = (value: string) => {
    const isPredefined = value !== '' && value !== 'ldap';
    // Reset credential fields when switching providers to prevent stale values
    let providerType: ProviderType = 'oauth2';
    if (value === 'okta' || value === 'google' || value === 'microsoft') {
      providerType = 'oidc';
    } else if (value === 'saml') {
      providerType = 'saml';
    } else if (value === 'ldap') {
      providerType = 'ldap';
    }
    setFormData({
      ...formData,
      name:
        value === 'ldap'
          ? resolveNameForTypeChange(formData.name, formData.predefined, 'ldap', effectiveTenantId)
          : value,
      predefined: isPredefined,
      provider_type: providerType,
      client_id: '',
      client_secret: '',
      extra_params: {},
    });
    setClientSecretConfirm('');
    setLdapGroupMappings('[]');
  };

  // Issue #3586: unify the provider-type dropdown so every switch clears stale
  // predefined/extra_params state and keeps custom names consistently.
  const handleProviderTypeChange = (value: string) => {
    const providerType = value as ProviderType;
    setFormData({
      ...formData,
      provider_type: providerType,
      predefined: false,
      name: resolveNameForTypeChange(
        formData.name,
        formData.predefined,
        providerType,
        effectiveTenantId
      ),
      extra_params: {},
    });
    setLdapGroupMappings('[]');
  };

  const handleSubmit = async (e?: React.FormEvent) => {
    if (e) {
      e.preventDefault();
    }
    setRegisterError(null);

    const isLdap = formData.provider_type === 'ldap';
    const isSaml = formData.provider_type === 'saml';
    let ldapParams: LdapParams | undefined;

    if (isLdap) {
      const raw = (formData.extra_params ?? {}) as LdapParams;
      if (!asString(raw.server_url).trim()) {
        setRegisterError(t('ldapServerUrlRequired', language));
        return;
      }
      if (!asString(raw.base_dn).trim()) {
        setRegisterError(t('ldapBaseDnRequired', language));
        return;
      }
      const parsed = parseLdapParams(raw, ldapGroupMappings);
      if (parsed.error) {
        setRegisterError(t(parsed.error, language));
        return;
      }
      ldapParams = parsed.params;
      const serverUrl = asString(raw.server_url).toLowerCase();
      const useSsl = asBool(raw.use_ssl) || serverUrl.startsWith('ldaps://');
      if (asBool(raw.start_tls) && useSsl) {
        setRegisterError(t('ldapTransportInvalid', language));
        return;
      }
      if (
        serverUrl.startsWith('ldap://') &&
        !useSsl &&
        !asBool(raw.start_tls) &&
        !asBool(raw.allow_plaintext_bind)
      ) {
        setRegisterError(t('ldapTransportInvalid', language));
        return;
      }
      // Issue #3543: Validate bind_dn and password are configured together
      const hasBindDn = asString(raw.bind_dn).trim().length > 0;
      const hasPassword = (formData.client_secret ?? '').trim().length > 0;
      // When search_bind_mode or group_mapping_enabled is explicitly set to true,
      // bind_dn and password are required
      const searchBindEnabled = asBool(raw.search_bind_mode);
      const groupMappingEnabled = asBool(raw.group_mapping_enabled);
      if (searchBindEnabled && !hasBindDn) {
        setRegisterError(t('ldapBindDnRequired', language));
        return;
      }
      if (searchBindEnabled && !hasPassword) {
        setRegisterError(t('ldapBindPasswordRequired', language));
        return;
      }
      if (groupMappingEnabled && !hasBindDn) {
        setRegisterError(t('ldapBindDnRequired', language));
        return;
      }
      if (groupMappingEnabled && !hasPassword) {
        setRegisterError(t('ldapBindPasswordRequired', language));
        return;
      }
      // If bind_dn is set, password must be set and vice versa
      if (hasBindDn && !hasPassword) {
        setRegisterError(t('ldapBindPairRequired', language));
        return;
      }
      if (hasPassword && !hasBindDn) {
        setRegisterError(t('ldapBindPairRequired', language));
        return;
      }
    } else {
      // Validate required fields for OAuth/OIDC/SAML
      if (!formData.client_id?.trim()) {
        setRegisterError(t('clientIdRequired', language));
        return;
      }
    }

    // SAML/ LDAP providers do not require a client secret
    if (!isSaml && !isLdap && !formData.client_secret?.trim()) {
      setRegisterError(t('clientSecretRequired', language));
      return;
    }

    // Validate client_secret confirmation (only when client_secret is provided)
    if (formData.client_secret && formData.client_secret !== clientSecretConfirm) {
      setRegisterError(t('clientSecretMismatch', language));
      return;
    }

    // SAML providers require IdP configuration
    if (isSaml) {
      const extraParams = formData.extra_params as Record<string, unknown> | undefined;
      if (!extraParams?.idp_entity_id) {
        setRegisterError(t('idpEntityIdRequired', language));
        return;
      }
      if (!extraParams?.idp_sso_url) {
        setRegisterError(t('idpSsoUrlRequired', language));
        return;
      }
      if (!extraParams?.idp_certificate) {
        setRegisterError(t('idpCertificateRequired', language));
        return;
      }
    }

    // Custom provider requires name
    if (!formData.predefined && !formData.name.trim()) {
      setRegisterError(t('providerNameRequired', language));
      return;
    }

    setIsRegistering(true);
    try {
      await ssoApi.registerProvider({
        ...formData,
        ...(isLdap
          ? {
              client_id: undefined,
              extra_params: ldapParams,
            }
          : {}),
        tenant_id: effectiveTenantId ?? undefined,
      });
      handleCloseModal();
      fetchProviders();
      success(t('providerRegistered', language));
    } catch (err) {
      console.error('Failed to register provider:', err);
      const errorMsg = err instanceof Error ? err.message : t('registerFailed', language);
      setRegisterError(errorMsg);
    } finally {
      setIsRegistering(false);
    }
  };

  const confirm = useConfirm();
  const handleDisable = async (providerName: string) => {
    if (!(await confirm({ message: t('confirmDisableProvider', language), variant: 'warning' })))
      return;
    try {
      await ssoApi.disableProvider(providerName);
      fetchProviders();
      success(t('providerDisabled', language));
    } catch (err) {
      console.error('Failed to disable provider:', err);
      toastError(t('disableProviderFailed', language));
    }
  };

  const handleEnable = async (providerName: string) => {
    if (!(await confirm({ message: t('confirmEnableProvider', language), variant: 'primary' })))
      return;
    try {
      await ssoApi.enableProvider(providerName);
      fetchProviders();
      success(t('providerEnabled', language));
    } catch (err) {
      console.error('Failed to enable provider:', err);
      toastError(t('enableProviderFailed', language));
    }
  };

  const handleTestConnection = async (providerName: string) => {
    setIsTesting(true);
    setTestResult(null);
    try {
      const result = await ssoApi.testProviderConnection(providerName);
      setTestResult({ name: providerName, ok: ldapConnectionOk(result), result });
    } catch (err) {
      console.error('Failed to test provider connection:', err);
      toastError(t('ldapConnectionFailed', language));
    } finally {
      setIsTesting(false);
    }
  };

  // Show provider detail
  const handleShowDetail = async (providerName: string) => {
    setIsLoadingDetail(true);
    setShowDetailModal(true);
    setProviderDetail(null);

    try {
      const detail = await ssoApi.getProviderDetail(providerName);
      setProviderDetail(detail);
    } catch (err) {
      console.error('Failed to fetch provider detail:', err);
      toastError(t('failedToLoadProviderDetail', language));
      setShowDetailModal(false);
    } finally {
      setIsLoadingDetail(false);
    }
  };

  // Show provider edit modal
  const handleShowEdit = async (providerName: string) => {
    setIsLoadingDetail(true);
    setShowEditModal(true);
    setEditError(null);

    try {
      const detail = await ssoApi.getProviderDetail(providerName);

      // Initialize edit form with current values
      setEditFormData({
        client_id: detail.client_id ?? '',
        client_secret: '',
        redirect_uri: detail.redirect_uri ?? '',
        scope: detail.scope ?? '',
        authorization_url: detail.authorization_url ?? '',
        token_url: detail.token_url ?? '',
        userinfo_url: detail.userinfo_url ?? '',
        issuer_url: detail.issuer_url ?? '',
        extra_params: detail.extra_params ?? {},
        updated_at: detail.updated_at,
      });
      setEditClientSecretConfirm('');
      setEditLdapGroupMappings(groupMappingsText(detail.extra_params));
      // Issue #3551: Store has_client_secret for edit validation
      setEditHasClientSecret(detail.has_client_secret ?? false);
      setProviderDetail(detail);
    } catch (err) {
      console.error('Failed to fetch provider detail for edit:', err);
      toastError(t('failedToLoadProviderDetail', language));
      setShowEditModal(false);
    } finally {
      setIsLoadingDetail(false);
    }
  };

  // Update provider
  const handleUpdateProvider = async (e?: React.FormEvent) => {
    if (e) {
      e.preventDefault();
    }
    setEditError(null);

    if (!providerDetail) {
      setEditError(t('providerNotFound', language));
      return;
    }

    const isLdap = providerDetail.type === 'ldap';
    let ldapParams: LdapParams | undefined;

    if (isLdap) {
      const raw = (editFormData.extra_params ?? {}) as LdapParams;
      if (!asString(raw.server_url).trim()) {
        setEditError(t('ldapServerUrlRequired', language));
        return;
      }
      if (!asString(raw.base_dn).trim()) {
        setEditError(t('ldapBaseDnRequired', language));
        return;
      }
      const parsed = parseLdapParams(raw, editLdapGroupMappings);
      if (parsed.error) {
        setEditError(t(parsed.error, language));
        return;
      }
      // Issue #3543: Validate bind_dn and password are configured together
      const hasBindDn = asString(raw.bind_dn).trim().length > 0;
      const hasPassword = (editFormData.client_secret ?? '').trim().length > 0;
      // When search_bind_mode or group_mapping_enabled is explicitly set to true,
      // bind_dn and password are required
      const searchBindEnabled = asBool(raw.search_bind_mode);
      const groupMappingEnabled = asBool(raw.group_mapping_enabled);
      if (searchBindEnabled && !hasBindDn) {
        setEditError(t('ldapBindDnRequired', language));
        return;
      }
      // Issue #3551: If has existing password and password field is empty, allow keeping old password
      if (searchBindEnabled && !hasPassword && !editHasClientSecret) {
        setEditError(t('ldapBindPasswordRequired', language));
        return;
      }
      if (groupMappingEnabled && !hasBindDn) {
        setEditError(t('ldapBindDnRequired', language));
        return;
      }
      // Issue #3551: If has existing password and password field is empty, allow keeping old password
      if (groupMappingEnabled && !hasPassword && !editHasClientSecret) {
        setEditError(t('ldapBindPasswordRequired', language));
        return;
      }
      // If bind_dn is set, password must be set (new) OR existing password must be available
      // Issue #3551: Allow keeping existing password when editing
      if (hasBindDn && !hasPassword && !editHasClientSecret) {
        setEditError(t('ldapBindPairRequired', language));
        return;
      }
      if (hasPassword && !hasBindDn) {
        setEditError(t('ldapBindPairRequired', language));
        return;
      }
      ldapParams = parsed.params;
    } else if (!editFormData.client_id?.trim()) {
      setEditError(t('clientIdRequired', language));
      return;
    }

    // If client_secret is provided, validate confirmation
    if (editFormData.client_secret && editFormData.client_secret !== editClientSecretConfirm) {
      setEditError(t('clientSecretMismatch', language));
      return;
    }

    setIsUpdating(true);
    try {
      await ssoApi.updateProvider(providerDetail.name, {
        ...editFormData,
        ...(isLdap ? { extra_params: ldapParams } : {}),
      });
      setShowEditModal(false);
      fetchProviders();
      success(t('providerUpdated', language));
    } catch (err) {
      console.error('Failed to update provider:', err);
      const errorMsg = err instanceof Error ? err.message : t('updateFailed', language);
      setEditError(errorMsg);
    } finally {
      setIsUpdating(false);
    }
  };

  // Loading state for tenant list (admin only)
  // Handle tenant loading
  if (isLoadingTenants) {
    return (
      <Loading size="lg" text={t('loadingTenants', language) || 'Loading tenant information...'} />
    );
  }

  // Handle tenant load error
  if (tenantLoadError) {
    return (
      <div className="sso-settings">
        <ErrorDisplay message={tenantLoadError} onRetry={retryTenantLoad} />
      </div>
    );
  }

  // No effective tenant - show appropriate message
  if (!effectiveTenantId) {
    return (
      <div className="sso-settings">
        <h2>{t('ssoSettings', language)}</h2>
        {tenants.length === 0 && (
          <EmptyState
            icon="bi-building"
            title={t('noTenantsAvailable', language)}
            description={t('ssoRequiresTenant', language)}
          />
        )}
        {tenants.length > 0 && (
          <EmptyState
            icon="bi-building"
            title={t('selectTenantFirst', language) || 'Please select a tenant'}
            description={t('ssoRequiresTenant', language)}
          />
        )}
      </div>
    );
  }

  if (isLoading) {
    return <Loading size="lg" text={t('loading', language)} />;
  }

  if (error) {
    return <ErrorDisplay message={error} onRetry={fetchProviders} />;
  }

  return (
    <div className="sso-settings">
      {/* Header */}
      <div className="d-flex justify-content-between align-items-center mb-4">
        <h2>{t('ssoSettings', language)}</h2>
        <div className="d-flex gap-2">
          <Button variant="outline-secondary" size="sm" onClick={fetchProviders}>
            <i className="bi bi-arrow-clockwise me-1" />
            {t('refresh', language)}
          </Button>
          <Button
            variant="primary"
            size="sm"
            onClick={handleOpenCreate}
            disabled={!effectiveTenantId}
            title={
              !effectiveTenantId
                ? t('selectTenantFirst', language) || 'Please select a tenant first'
                : undefined
            }
          >
            <i className="bi bi-plus-lg me-1" />
            {t('addProvider', language)}
          </Button>
        </div>
      </div>

      {/* Tenant Selector - Show when there are tenants to choose from */}
      {tenants.length > 0 && (
        <Card className="mb-3">
          <div className="d-flex align-items-center gap-3">
            <label className="form-label mb-0 fw-semibold">
              <i className="bi bi-building me-2" />
              {t('selectTenant', language)}
            </label>
            <Select
              options={tenants.map((t) => ({
                value: String(t.id),
                label: t.name,
              }))}
              value={String(selectedTenantId ?? '')}
              onChange={(value) => selectTenant(Number(value))}
              className="flex-grow-1"
            />
            {selectedTenantId && (
              <Button
                variant="outline-secondary"
                size="sm"
                onClick={clearSelection}
                title={t('clearSelection', language) || 'Clear Selection'}
              >
                <i className="bi bi-x-lg" />
              </Button>
            )}
            <small className="text-muted ms-2">{t('tenantSelectionHint', language)}</small>
          </div>
        </Card>
      )}

      {/* Global SSO Setting - Issue #2128 */}
      <Card className="mb-4">
        <div className="d-flex align-items-center mb-3">
          <i className="bi bi-globe fs-4 me-2 text-primary" />
          <h5 className="mb-0">{t('enableGlobalSSO', language)}</h5>
        </div>
        <div className="form-check form-switch mb-2">
          <input
            className="form-check-input"
            type="checkbox"
            id="ssoEnabled"
            aria-describedby="globalSSODesc"
            checked={ssoEnabled ?? false}
            disabled={ssoEnabled === null || isSaving}
            onChange={(e) => setSsoEnabled(e.target.checked)}
          />
          <label className="form-check-label" htmlFor="ssoEnabled">
            {t('enableGlobalSSO', language)}
          </label>
          <span id="globalSSODesc" className="visually-hidden">
            {t('globalSSODesc', language)}
          </span>
        </div>
        <small className="text-muted d-block mb-2">
          <i className="bi bi-info-circle me-1" />
          {t('globalSSOHint', language)}
        </small>
        {ssoEnabled && (
          <div className="alert alert-warning py-2 mb-2" role="alert">
            <i className="bi bi-exclamation-triangle me-1" />
            {t('globalSSOWarning', language)}
          </div>
        )}
        {ssoLoadError && (
          <div className="alert alert-warning mt-2 py-1 px-2 small">
            <i className="bi bi-exclamation-triangle me-1" />
            {ssoLoadError}
          </div>
        )}
        <div className="mt-2">
          <Button
            variant="primary"
            size="sm"
            ariaLabel="Save global SSO setting"
            onClick={async () => {
              setIsSaving(true);
              try {
                // ssoEnabled is guaranteed to be boolean when button is enabled (disabled when null)
                await systemApi.updateSystemSettings({ sso_enabled: ssoEnabled! });
                success(t('settingsSaved', language));
              } catch (err) {
                console.error('Failed to save global SSO setting:', err);
                toastError(t('saveFailed', language));
              } finally {
                setIsSaving(false);
              }
            }}
            loading={isSaving}
            disabled={ssoEnabled === null}
          >
            <i className="bi bi-check-lg me-1" />
            {t('save', language)}
          </Button>
        </div>
      </Card>

      {/* SSO Configuration Form */}
      <Card title={t('ssoConfiguration', language)} className="mb-4">
        <form className="sso-form" onSubmit={handleSaveSettings}>
          <div className="row g-3">
            {/* Issue #2128: ssoEnabled moved to global settings card above */}

            <div className="col-md-6">
              <div className="form-check form-switch">
                <input
                  className="form-check-input"
                  type="checkbox"
                  id="autoProvision"
                  aria-describedby="autoProvisionDesc"
                  checked={autoProvision}
                  onChange={(e) => setAutoProvision(e.target.checked)}
                />
                <label className="form-check-label" htmlFor="autoProvision">
                  {t('autoProvisionUsers', language)}
                </label>
                <span id="autoProvisionDesc" className="visually-hidden">
                  {t('autoProvisionDesc', language)}
                </span>
              </div>
              <small className="text-muted d-block mt-1">
                <i className="bi bi-info-circle me-1" />
                {t('autoProvisionHint', language)}
              </small>
            </div>
          </div>
          <div className="mt-3">
            <Button
              variant="primary"
              type="submit"
              ariaLabel="Save tenant SSO settings"
              loading={isSaving}
              disabled={!effectiveTenantId}
            >
              <i className="bi bi-check-lg me-1" />
              {t('save', language)}
            </Button>
          </div>
        </form>
      </Card>

      {/* Registered Providers */}
      <Card title={t('registeredProviders', language)} className="mb-4">
        {testResult && (
          <div
            className={`alert ${testResult.ok ? 'alert-success' : 'alert-danger'} py-2`}
            role="status"
          >
            <i
              className={`bi ${testResult.ok ? 'bi-check-circle' : 'bi-exclamation-circle'} me-2`}
            />
            <strong>{testResult.name}</strong>:{' '}
            {testResult.ok ? t('ldapConnectionOk', language) : t('ldapConnectionFailed', language)}
            <ul className="mb-0 mt-1 small">
              {testResult.result.results
                .filter((item) => !item.skipped)
                .map((item) => (
                  <li key={item.check}>
                    {item.check}: {item.success ? 'OK' : (item.error ?? 'FAILED')}
                  </li>
                ))}
            </ul>
          </div>
        )}
        {registeredProviders.length === 0 ? (
          <EmptyState
            icon="bi-key"
            title={t('noProvidersRegistered', language)}
            description={t('noProvidersHint', language)}
            action={
              <Button variant="primary" size="sm" onClick={handleOpenCreate}>
                <i className="bi bi-plus-lg me-1" />
                {t('addProvider', language)}
              </Button>
            }
          />
        ) : (
          <div className="table-responsive">
            <table className="table table-hover">
              <thead>
                <tr>
                  <th>{t('providerName', language)}</th>
                  <th>{t('type', language)}</th>
                  <th>{t('status', language)}</th>
                  <th>{t('tableActions', language)}</th>
                </tr>
              </thead>
              <tbody>
                {registeredProviders.map((provider) => (
                  <tr key={provider.name}>
                    <td>
                      <strong className="text-capitalize">{provider.name}</strong>
                    </td>
                    <td>
                      <Badge variant="secondary">{provider.type.toUpperCase()}</Badge>
                    </td>
                    <td>
                      <Badge variant={provider.is_enabled ? 'success' : 'danger'}>
                        {provider.is_enabled ? t('enabled', language) : t('disabled', language)}
                      </Badge>
                    </td>
                    <td>
                      <div className="d-flex gap-2">
                        <Button
                          variant="outline-primary"
                          size="sm"
                          onClick={() => handleShowDetail(provider.name)}
                        >
                          <i className="bi bi-eye me-1" />
                          {t('view', language)}
                        </Button>
                        <Button
                          variant="outline-secondary"
                          size="sm"
                          onClick={() => handleShowEdit(provider.name)}
                        >
                          <i className="bi bi-pencil me-1" />
                          {t('edit', language)}
                        </Button>
                        {provider.type === 'ldap' && (
                          <Button
                            variant="outline-info"
                            size="sm"
                            loading={isTesting}
                            onClick={() => handleTestConnection(provider.name)}
                          >
                            <i className="bi bi-plug me-1" />
                            {t('ldapTestConnection', language)}
                          </Button>
                        )}
                        {provider.is_enabled ? (
                          <Button
                            variant="outline-danger"
                            size="sm"
                            onClick={() => handleDisable(provider.name)}
                          >
                            <i className="bi bi-x-lg me-1" />
                            {t('disable', language)}
                          </Button>
                        ) : (
                          <Button
                            variant="outline-success"
                            size="sm"
                            onClick={() => handleEnable(provider.name)}
                          >
                            <i className="bi bi-check-lg me-1" />
                            {t('enable', language)}
                          </Button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>

      {/* Predefined Providers */}
      <Card title={t('availableProviders', language)}>
        <div className="row g-3">
          {predefinedProviders.map((provider) => (
            <div key={provider.name} className="col-md-4">
              <div className="border rounded p-3">
                <div className="d-flex align-items-center">
                  <i className={cn('bi me-2 fs-4', getProviderIcon(provider.name))} />
                  <div>
                    <strong>{provider.display_name}</strong>
                    <small className="d-block text-muted">{provider.type.toUpperCase()}</small>
                  </div>
                </div>
              </div>
            </div>
          ))}
        </div>
      </Card>

      {/* Register Provider Modal */}
      <Modal
        isOpen={showModal}
        onClose={handleCloseModal}
        title={t('registerProvider', language)}
        size="lg"
        footer={
          <>
            <Button variant="secondary" onClick={handleCloseModal}>
              {t('cancel', language)}
            </Button>
            <Button
              variant="primary"
              type="submit"
              form="register-provider-form"
              loading={isRegistering}
            >
              {t('register', language)}
            </Button>
          </>
        }
      >
        <form id="register-provider-form" autoComplete="off" onSubmit={handleSubmit}>
          {/* Error message */}
          {registerError && (
            <div className="alert alert-danger mb-3">
              <i className="bi bi-exclamation-circle me-2" />
              {registerError}
            </div>
          )}
          <div className="row g-3">
            {/* Predefined Provider Selection */}
            <div className="col-12">
              <label className="form-label" htmlFor="register-provider-select">
                {t('selectProvider', language)}
              </label>
              <Select
                options={PREDEFINED_PROVIDERS}
                value={
                  formData.provider_type === 'ldap'
                    ? 'ldap'
                    : formData.predefined
                      ? formData.name
                      : ''
                }
                onChange={handlePredefinedChange}
              />
            </div>

            {/* Custom Provider Name */}
            {!formData.predefined && (
              <div className="col-md-6">
                <label className="form-label" htmlFor="register-provider-name">
                  {t('providerName', language)} *
                </label>
                <TextInput
                  id="register-provider-name"
                  name="oauth_provider_name"
                  autoComplete="off"
                  value={formData.name}
                  onChange={(value: string) => setFormData({ ...formData, name: value })}
                  placeholder={t('enterProviderName', language)}
                />
              </div>
            )}

            {/* Provider Type */}
            <div className="col-md-6">
              <label className="form-label" htmlFor="register-provider-type">
                {t('providerType', language)}
              </label>
              <Select
                options={[
                  { value: 'oauth2', label: 'OAuth 2.0' },
                  { value: 'oidc', label: 'OpenID Connect' },
                  { value: 'saml', label: 'SAML 2.0' },
                  { value: 'ldap', label: 'LDAP / Active Directory' },
                ]}
                value={formData.provider_type ?? 'oauth2'}
                onChange={handleProviderTypeChange}
              />
            </div>

            {/* Client ID / SP Entity ID */}
            {formData.provider_type !== 'ldap' && (
              <div className="col-md-6">
                <label className="form-label" htmlFor="register-client-id">
                  {formData.provider_type === 'saml'
                    ? t('spEntityId', language)
                    : t('clientId', language)}{' '}
                  *
                </label>
                <TextInput
                  id="register-client-id"
                  name="oauth_provider_client_id"
                  autoComplete="off"
                  value={formData.client_id ?? ''}
                  onChange={(value: string) => setFormData({ ...formData, client_id: value })}
                  placeholder={
                    formData.provider_type === 'saml'
                      ? t('enterSpEntityId', language)
                      : t('enterClientId', language)
                  }
                />
              </div>
            )}

            {/* Client Secret - Not required for SAML; LDAP uses it as the bind password */}
            {formData.provider_type !== 'saml' && (
              <>
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-client-secret">
                    {formData.provider_type === 'ldap'
                      ? t('ldapBindPassword', language)
                      : `${t('clientSecret', language)} *`}
                  </label>
                  {formData.provider_type === 'ldap' && (
                    <small className="text-muted d-block mb-1">
                      {t('ldapBindPasswordHint', language)}
                    </small>
                  )}
                  <TextInput
                    id="register-client-secret"
                    name="oauth_provider_client_secret"
                    type="password"
                    autoComplete="new-password"
                    value={formData.client_secret ?? ''}
                    onChange={(value: string) => setFormData({ ...formData, client_secret: value })}
                    placeholder={
                      formData.provider_type === 'ldap'
                        ? t('ldapBindPassword', language)
                        : t('enterClientSecret', language)
                    }
                  />
                </div>

                {/* Client Secret Confirm */}
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-client-secret-confirm">
                    {t('clientSecretConfirm', language)} *
                  </label>
                  <TextInput
                    id="register-client-secret-confirm"
                    name="oauth_provider_client_secret_confirmation"
                    type="password"
                    autoComplete="new-password"
                    value={clientSecretConfirm}
                    onChange={(value: string) => setClientSecretConfirm(value)}
                    placeholder={t('enterClientSecretConfirm', language)}
                  />
                </div>
              </>
            )}

            {/* LDAP Provider Fields */}
            {formData.provider_type === 'ldap' && (
              <LdapFields
                params={(formData.extra_params ?? {}) as LdapParams}
                onChange={(field, value) =>
                  setFormData({
                    ...formData,
                    extra_params: {
                      ...(formData.extra_params as LdapParams),
                      [field]: value,
                    },
                  })
                }
                mappingsText={ldapGroupMappings}
                onMappingsChange={setLdapGroupMappings}
                idPrefix="register"
                language={language}
              />
            )}

            {/* SAML Provider Fields */}
            {formData.provider_type === 'saml' && (
              <>
                <div className="col-12">
                  <hr />
                  <h6>{t('samlIdpConfiguration', language)}</h6>
                  <small className="text-muted d-block mb-2">
                    {t('samlIdpConfigurationHint', language)}
                  </small>
                </div>
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-idp-entity-id">
                    {t('idpEntityId', language)} *
                  </label>
                  <TextInput
                    id="register-idp-entity-id"
                    name="saml_idp_entity_id"
                    autoComplete="off"
                    value={
                      ((formData.extra_params as Record<string, unknown>)
                        ?.idp_entity_id as string) ?? ''
                    }
                    onChange={(value: string) =>
                      setFormData({
                        ...formData,
                        extra_params: {
                          ...(formData.extra_params as Record<string, unknown>),
                          idp_entity_id: value,
                        },
                      })
                    }
                    placeholder={t('enterIdpEntityId', language)}
                  />
                </div>
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-idp-sso-url">
                    {t('idpSsoUrl', language)} *
                  </label>
                  <TextInput
                    id="register-idp-sso-url"
                    name="saml_idp_sso_url"
                    autoComplete="off"
                    value={
                      ((formData.extra_params as Record<string, unknown>)?.idp_sso_url as string) ??
                      ''
                    }
                    onChange={(value: string) =>
                      setFormData({
                        ...formData,
                        extra_params: {
                          ...(formData.extra_params as Record<string, unknown>),
                          idp_sso_url: value,
                        },
                      })
                    }
                    placeholder={t('enterIdpSsoUrl', language)}
                  />
                </div>
                <div className="col-12">
                  <label className="form-label" htmlFor="register-idp-certificate">
                    {t('idpCertificate', language)} *
                  </label>
                  <textarea
                    id="register-idp-certificate"
                    className="form-control font-monospace"
                    rows={6}
                    placeholder={t('enterIdpCertificate', language)}
                    value={
                      ((formData.extra_params as Record<string, unknown>)?.idp_certificate as
                        string | undefined) ?? ''
                    }
                    onChange={(e) =>
                      setFormData({
                        ...formData,
                        extra_params: {
                          ...(formData.extra_params as Record<string, unknown>),
                          idp_certificate: e.target.value,
                        },
                      })
                    }
                  />
                  <small className="text-muted">{t('idpCertificateHint', language)}</small>
                </div>
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-idp-metadata-url">
                    {t('idpMetadataUrl', language)}
                  </label>
                  <TextInput
                    id="register-idp-metadata-url"
                    name="saml_idp_metadata_url"
                    autoComplete="off"
                    value={
                      ((formData.extra_params as Record<string, unknown>)?.idp_metadata_url as
                        string | undefined) ?? ''
                    }
                    onChange={(value: string) =>
                      setFormData({
                        ...formData,
                        extra_params: {
                          ...(formData.extra_params as Record<string, unknown>),
                          idp_metadata_url: value,
                        },
                      })
                    }
                    placeholder={t('enterIdpMetadataUrl', language)}
                  />
                </div>
              </>
            )}

            {/* Redirect URI */}
            {formData.provider_type !== 'ldap' && (
              <>
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-redirect-uri">
                    {t('redirectUri', language)}
                  </label>
                  <TextInput
                    id="register-redirect-uri"
                    name="oauth_provider_redirect_uri"
                    autoComplete="off"
                    value={formData.redirect_uri ?? ''}
                    onChange={(value: string) => setFormData({ ...formData, redirect_uri: value })}
                    placeholder={t('enterRedirectUri', language)}
                  />
                </div>

                {/* Scope */}
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-scope">
                    {t('scope', language)}
                  </label>
                  <TextInput
                    id="register-scope"
                    name="oauth_provider_scope"
                    autoComplete="off"
                    value={formData.scope ?? ''}
                    onChange={(value: string) => setFormData({ ...formData, scope: value })}
                    placeholder="openid profile email"
                  />
                </div>
              </>
            )}
            {/* Custom Provider URLs */}
            {!formData.predefined && formData.provider_type !== 'ldap' && (
              <>
                <div className="col-12">
                  <hr />
                  <h6>{t('customProviderUrls', language)}</h6>
                </div>
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-authorization-url">
                    {t('authorizationUrl', language)}
                  </label>
                  <TextInput
                    id="register-authorization-url"
                    name="oauth_provider_authorization_url"
                    autoComplete="off"
                    value={formData.authorization_url ?? ''}
                    onChange={(value: string) =>
                      setFormData({ ...formData, authorization_url: value })
                    }
                    placeholder="https://provider.com/oauth/authorize"
                  />
                </div>
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-token-url">
                    {t('tokenUrl', language)}
                  </label>
                  <TextInput
                    id="register-token-url"
                    name="oauth_provider_token_url"
                    autoComplete="off"
                    value={formData.token_url ?? ''}
                    onChange={(value: string) => setFormData({ ...formData, token_url: value })}
                    placeholder="https://provider.com/oauth/token"
                  />
                </div>
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-userinfo-url">
                    {t('userinfoUrl', language)}
                  </label>
                  <TextInput
                    id="register-userinfo-url"
                    name="oauth_provider_userinfo_url"
                    autoComplete="off"
                    value={formData.userinfo_url ?? ''}
                    onChange={(value: string) => setFormData({ ...formData, userinfo_url: value })}
                    placeholder="https://provider.com/oauth/userinfo"
                  />
                </div>
                <div className="col-md-6">
                  <label className="form-label" htmlFor="register-issuer-url">
                    {t('issuerUrl', language)}
                  </label>
                  <TextInput
                    id="register-issuer-url"
                    name="oauth_provider_issuer_url"
                    autoComplete="off"
                    value={formData.issuer_url ?? ''}
                    onChange={(value: string) => setFormData({ ...formData, issuer_url: value })}
                    placeholder="https://provider.com"
                  />
                </div>
              </>
            )}
          </div>
        </form>
      </Modal>

      {/* Provider Detail Modal */}
      <Modal
        isOpen={showDetailModal}
        onClose={() => setShowDetailModal(false)}
        title={t('providerDetail', language)}
        size="lg"
        footer={
          <Button variant="secondary" onClick={() => setShowDetailModal(false)}>
            {t('close', language)}
          </Button>
        }
      >
        {isLoadingDetail ? (
          <Loading size="md" text={t('loading', language)} />
        ) : providerDetail ? (
          <div className="provider-detail">
            <div className="row g-3">
              <div className="col-md-6">
                <label className="form-label fw-semibold">{t('providerName', language)}</label>
                <p className="form-control-static text-capitalize">{providerDetail.name}</p>
              </div>
              <div className="col-md-6">
                <label className="form-label fw-semibold">{t('type', language)}</label>
                <p className="form-control-static">
                  <Badge variant="secondary">{providerDetail.type.toUpperCase()}</Badge>
                </p>
              </div>
              <div className="col-md-6">
                <label className="form-label fw-semibold">{t('status', language)}</label>
                <p className="form-control-static">
                  <Badge variant={providerDetail.is_enabled ? 'success' : 'danger'}>
                    {providerDetail.is_enabled ? t('enabled', language) : t('disabled', language)}
                  </Badge>
                </p>
              </div>
              <div className="col-md-6">
                <label className="form-label fw-semibold">{t('predefined', language)}</label>
                <p className="form-control-static">
                  <Badge variant={providerDetail.is_predefined ? 'info' : 'secondary'}>
                    {providerDetail.is_predefined ? t('yes', language) : t('no', language)}
                  </Badge>
                </p>
              </div>
              <div className="col-md-6">
                <label className="form-label fw-semibold">{t('clientId', language)}</label>
                <p className="form-control-static">
                  <code>{providerDetail.client_id ?? '-'}</code>
                </p>
              </div>
              <div className="col-md-6">
                <label className="form-label fw-semibold">{t('redirectUri', language)}</label>
                <p className="form-control-static">
                  <code>{providerDetail.redirect_uri ?? '-'}</code>
                </p>
              </div>
              <div className="col-md-12">
                <label className="form-label fw-semibold">{t('scope', language)}</label>
                <p className="form-control-static">
                  <code>{providerDetail.scope ?? '-'}</code>
                </p>
              </div>
              <div className="col-md-6">
                <label className="form-label fw-semibold">{t('authorizationUrl', language)}</label>
                <p className="form-control-static">
                  <small>{providerDetail.authorization_url ?? '-'}</small>
                </p>
              </div>
              <div className="col-md-6">
                <label className="form-label fw-semibold">{t('tokenUrl', language)}</label>
                <p className="form-control-static">
                  <small>{providerDetail.token_url ?? '-'}</small>
                </p>
              </div>
              <div className="col-md-6">
                <label className="form-label fw-semibold">{t('userinfoUrl', language)}</label>
                <p className="form-control-static">
                  <small>{providerDetail.userinfo_url ?? '-'}</small>
                </p>
              </div>
              <div className="col-md-6">
                <label className="form-label fw-semibold">{t('issuerUrl', language)}</label>
                <p className="form-control-static">
                  <small>{providerDetail.issuer_url ?? '-'}</small>
                </p>
              </div>
              {/* SAML-specific fields */}
              {providerDetail.type === 'saml' && providerDetail.extra_params && (
                <>
                  <div className="col-12">
                    <hr />
                    <h6>{t('samlIdpConfiguration', language)}</h6>
                  </div>
                  <div className="col-md-6">
                    <label className="form-label fw-semibold">{t('idpEntityId', language)}</label>
                    <p className="form-control-static">
                      <small>
                        {((providerDetail.extra_params as Record<string, unknown>)
                          ?.idp_entity_id as string) ?? '-'}
                      </small>
                    </p>
                  </div>
                  <div className="col-md-6">
                    <label className="form-label fw-semibold">{t('idpSsoUrl', language)}</label>
                    <p className="form-control-static">
                      <small>
                        {((providerDetail.extra_params as Record<string, unknown>)
                          ?.idp_sso_url as string) ?? '-'}
                      </small>
                    </p>
                  </div>
                  <div className="col-12">
                    <label className="form-label fw-semibold">
                      {t('idpCertificate', language)}
                    </label>
                    <p className="form-control-static">
                      <code
                        style={{
                          display: 'block',
                          whiteSpace: 'pre-wrap',
                          wordBreak: 'break-all',
                          fontSize: '0.75rem',
                        }}
                      >
                        {(
                          (providerDetail.extra_params as Record<string, unknown>)
                            ?.idp_certificate as string
                        )?.substring(0, 100) ?? '-'}
                        {(
                          (providerDetail.extra_params as Record<string, unknown>)
                            ?.idp_certificate as string
                        )?.length > 100 && '...'}
                      </code>
                    </p>
                  </div>
                  {(providerDetail.extra_params as Record<string, unknown>)?.idp_metadata_url && (
                    <div className="col-md-6">
                      <label className="form-label fw-semibold">
                        {t('idpMetadataUrl', language)}
                      </label>
                      <p className="form-control-static">
                        <small>
                          {
                            (providerDetail.extra_params as Record<string, unknown>)
                              ?.idp_metadata_url as string
                          }
                        </small>
                      </p>
                    </div>
                  )}
                </>
              )}
              {providerDetail.type === 'ldap' && providerDetail.extra_params && (
                <>
                  <div className="col-12">
                    <hr />
                    <h6>{t('ldapConfiguration', language)}</h6>
                  </div>
                  {LDAP_TEXT_FIELDS.map((field) => (
                    <div className="col-md-6" key={field}>
                      <label className="form-label fw-semibold">
                        {t(LDAP_LABEL_KEYS[field], language)}
                      </label>
                      <p className="form-control-static">
                        <small>{asString(providerDetail.extra_params?.[field]) || '-'}</small>
                      </p>
                    </div>
                  ))}
                  {LDAP_BOOL_FIELDS.map((field) => (
                    <div className="col-md-6" key={field}>
                      <label className="form-label fw-semibold">
                        {t(LDAP_LABEL_KEYS[field], language)}
                      </label>
                      <p className="form-control-static">
                        <small>
                          {asBool(providerDetail.extra_params?.[field])
                            ? t('yes', language)
                            : t('no', language)}
                        </small>
                      </p>
                    </div>
                  ))}
                  <div className="col-12">
                    <label className="form-label fw-semibold">
                      {t('ldapGroupMappings', language)}
                    </label>
                    <pre className="form-control-static small">
                      {groupMappingsText(providerDetail.extra_params)}
                    </pre>
                  </div>
                </>
              )}
              {providerDetail.created_at && (
                <div className="col-md-6">
                  <label className="form-label fw-semibold">{t('createdAt', language)}</label>
                  <p className="form-control-static">
                    <small className="text-muted">{providerDetail.created_at}</small>
                  </p>
                </div>
              )}
              {providerDetail.updated_at && (
                <div className="col-md-6">
                  <label className="form-label fw-semibold">{t('updatedAt', language)}</label>
                  <p className="form-control-static">
                    <small className="text-muted">{providerDetail.updated_at}</small>
                  </p>
                </div>
              )}
            </div>
          </div>
        ) : (
          <EmptyState
            icon="bi-exclamation-circle"
            title={t('providerNotFound', language)}
            description={t('failedToLoadProviderDetail', language)}
          />
        )}
      </Modal>

      {/* Provider Edit Modal */}
      <Modal
        isOpen={showEditModal}
        onClose={() => setShowEditModal(false)}
        title={t('editProvider', language)}
        size="lg"
        footer={
          <>
            <Button variant="secondary" onClick={() => setShowEditModal(false)}>
              {t('cancel', language)}
            </Button>
            <Button variant="primary" type="submit" form="edit-provider-form" loading={isUpdating}>
              {t('save', language)}
            </Button>
          </>
        }
      >
        {isLoadingDetail ? (
          <Loading size="md" text={t('loading', language)} />
        ) : providerDetail ? (
          <form id="edit-provider-form" autoComplete="off" onSubmit={handleUpdateProvider}>
            {editError && (
              <div className="alert alert-danger mb-3">
                <i className="bi bi-exclamation-circle me-2" />
                {editError}
              </div>
            )}
            <div className="row g-3">
              <div className="col-md-6">
                <label className="form-label">{t('providerName', language)}</label>
                <p className="form-control-static text-capitalize">{providerDetail.name}</p>
              </div>
              <div className="col-md-6">
                <label className="form-label">{t('type', language)}</label>
                <p className="form-control-static">
                  <Badge variant="secondary">{providerDetail.type.toUpperCase()}</Badge>
                </p>
              </div>

              {providerDetail.type !== 'ldap' && (
                <>
                  {/* Client ID / SP Entity ID */}
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-client-id">
                      {providerDetail.type === 'saml'
                        ? t('spEntityId', language)
                        : t('clientId', language)}{' '}
                      *
                    </label>
                    <TextInput
                      id="edit-client-id"
                      name="oauth_provider_client_id_edit"
                      autoComplete="off"
                      value={editFormData.client_id ?? ''}
                      onChange={(value: string) =>
                        setEditFormData({ ...editFormData, client_id: value })
                      }
                      placeholder={
                        providerDetail.type === 'saml'
                          ? t('enterSpEntityId', language)
                          : t('enterClientId', language)
                      }
                    />
                  </div>

                  {/* Client Secret (optional for edit) */}
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-client-secret">
                      {t('clientSecret', language)}
                    </label>
                    <small className="text-muted d-block mb-1">
                      {t('clientSecretEditHint', language)}
                    </small>
                    <TextInput
                      id="edit-client-secret"
                      name="oauth_provider_client_secret_edit"
                      type="password"
                      autoComplete="new-password"
                      value={editFormData.client_secret ?? ''}
                      onChange={(value: string) =>
                        setEditFormData({ ...editFormData, client_secret: value })
                      }
                      placeholder={t('enterClientSecret', language)}
                    />
                  </div>

                  {/* Client Secret Confirm */}
                  {editFormData.client_secret && (
                    <div className="col-md-6">
                      <label className="form-label" htmlFor="edit-client-secret-confirm">
                        {t('clientSecretConfirm', language)} *
                      </label>
                      <TextInput
                        id="edit-client-secret-confirm"
                        name="oauth_provider_client_secret_confirmation_edit"
                        type="password"
                        autoComplete="new-password"
                        value={editClientSecretConfirm}
                        onChange={(value: string) => setEditClientSecretConfirm(value)}
                        placeholder={t('enterClientSecretConfirm', language)}
                      />
                    </div>
                  )}

                  {/* Redirect URI */}
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-redirect-uri">
                      {t('redirectUri', language)}
                    </label>
                    <TextInput
                      id="edit-redirect-uri"
                      name="oauth_provider_redirect_uri_edit"
                      autoComplete="off"
                      value={editFormData.redirect_uri ?? ''}
                      onChange={(value: string) =>
                        setEditFormData({ ...editFormData, redirect_uri: value })
                      }
                      placeholder={t('enterRedirectUri', language)}
                    />
                  </div>

                  {/* Scope */}
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-scope">
                      {t('scope', language)}
                    </label>
                    <TextInput
                      id="edit-scope"
                      name="oauth_provider_scope_edit"
                      autoComplete="off"
                      value={editFormData.scope ?? ''}
                      onChange={(value: string) =>
                        setEditFormData({ ...editFormData, scope: value })
                      }
                      placeholder="openid profile email"
                    />
                  </div>

                  {/* Provider URLs */}
                  <div className="col-12">
                    <hr />
                    <h6>{t('providerUrls', language)}</h6>
                  </div>
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-authorization-url">
                      {t('authorizationUrl', language)}
                    </label>
                    <TextInput
                      id="edit-authorization-url"
                      name="oauth_provider_authorization_url_edit"
                      autoComplete="off"
                      value={editFormData.authorization_url ?? ''}
                      onChange={(value: string) =>
                        setEditFormData({ ...editFormData, authorization_url: value })
                      }
                      placeholder="https://provider.com/oauth/authorize"
                    />
                  </div>
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-token-url">
                      {t('tokenUrl', language)}
                    </label>
                    <TextInput
                      id="edit-token-url"
                      name="oauth_provider_token_url_edit"
                      autoComplete="off"
                      value={editFormData.token_url ?? ''}
                      onChange={(value: string) =>
                        setEditFormData({ ...editFormData, token_url: value })
                      }
                      placeholder="https://provider.com/oauth/token"
                    />
                  </div>
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-userinfo-url">
                      {t('userinfoUrl', language)}
                    </label>
                    <TextInput
                      id="edit-userinfo-url"
                      name="oauth_provider_userinfo_url_edit"
                      autoComplete="off"
                      value={editFormData.userinfo_url ?? ''}
                      onChange={(value: string) =>
                        setEditFormData({ ...editFormData, userinfo_url: value })
                      }
                      placeholder="https://provider.com/oauth/userinfo"
                    />
                  </div>
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-issuer-url">
                      {t('issuerUrl', language)}
                    </label>
                    <TextInput
                      id="edit-issuer-url"
                      name="oauth_provider_issuer_url_edit"
                      autoComplete="off"
                      value={editFormData.issuer_url ?? ''}
                      onChange={(value: string) =>
                        setEditFormData({ ...editFormData, issuer_url: value })
                      }
                      placeholder="https://provider.com"
                    />
                  </div>
                </>
              )}
              {providerDetail.type === 'ldap' && (
                <>
                  <LdapFields
                    params={(editFormData.extra_params ?? {}) as LdapParams}
                    onChange={(field, value) =>
                      setEditFormData({
                        ...editFormData,
                        extra_params: {
                          ...(editFormData.extra_params as LdapParams),
                          [field]: value,
                        },
                      })
                    }
                    mappingsText={editLdapGroupMappings}
                    onMappingsChange={setEditLdapGroupMappings}
                    idPrefix="edit"
                    language={language}
                    mappingWarning={
                      !Array.isArray((editFormData.extra_params as LdapParams)?.group_mappings)
                        ? t('ldapGroupMappingsInvalid', language)
                        : undefined
                    }
                  />
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-ldap-bind-password">
                      {t('ldapBindPassword', language)}
                    </label>
                    <small className="text-muted d-block mb-1">
                      {t('ldapBindPasswordHint', language)}
                    </small>
                    <TextInput
                      id="edit-ldap-bind-password"
                      name="ldap_bind_password_edit"
                      type="password"
                      autoComplete="new-password"
                      value={editFormData.client_secret ?? ''}
                      onChange={(value: string) =>
                        setEditFormData({ ...editFormData, client_secret: value })
                      }
                    />
                  </div>
                  {editFormData.client_secret && (
                    <div className="col-md-6">
                      <label className="form-label" htmlFor="edit-ldap-bind-password-confirm">
                        {t('clientSecretConfirm', language)} *
                      </label>
                      <TextInput
                        id="edit-ldap-bind-password-confirm"
                        name="ldap_bind_password_confirmation_edit"
                        type="password"
                        autoComplete="new-password"
                        value={editClientSecretConfirm}
                        onChange={(value: string) => setEditClientSecretConfirm(value)}
                      />
                    </div>
                  )}
                </>
              )}
              {/* SAML-specific fields for edit */}
              {providerDetail.type === 'saml' && (
                <>
                  <div className="col-12">
                    <hr />
                    <h6>{t('samlIdpConfiguration', language)}</h6>
                  </div>
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-idp-entity-id">
                      {t('idpEntityId', language)} *
                    </label>
                    <TextInput
                      id="edit-idp-entity-id"
                      name="saml_idp_entity_id_edit"
                      autoComplete="off"
                      value={
                        ((editFormData.extra_params as Record<string, unknown>)?.idp_entity_id as
                          string | undefined) ?? ''
                      }
                      onChange={(value: string) =>
                        setEditFormData({
                          ...editFormData,
                          extra_params: {
                            ...(editFormData.extra_params as Record<string, unknown>),
                            idp_entity_id: value,
                          },
                        })
                      }
                      placeholder={t('enterIdpEntityId', language)}
                    />
                  </div>
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-idp-sso-url">
                      {t('idpSsoUrl', language)} *
                    </label>
                    <TextInput
                      id="edit-idp-sso-url"
                      name="saml_idp_sso_url_edit"
                      autoComplete="off"
                      value={
                        ((editFormData.extra_params as Record<string, unknown>)?.idp_sso_url as
                          string | undefined) ?? ''
                      }
                      onChange={(value: string) =>
                        setEditFormData({
                          ...editFormData,
                          extra_params: {
                            ...(editFormData.extra_params as Record<string, unknown>),
                            idp_sso_url: value,
                          },
                        })
                      }
                      placeholder={t('enterIdpSsoUrl', language)}
                    />
                  </div>
                  <div className="col-12">
                    <label className="form-label" htmlFor="edit-idp-certificate">
                      {t('idpCertificate', language)} *
                    </label>
                    <textarea
                      id="edit-idp-certificate"
                      className="form-control font-monospace"
                      rows={6}
                      placeholder={t('enterIdpCertificate', language)}
                      value={
                        ((editFormData.extra_params as Record<string, unknown>)?.idp_certificate as
                          string | undefined) ?? ''
                      }
                      onChange={(e) =>
                        setEditFormData({
                          ...editFormData,
                          extra_params: {
                            ...(editFormData.extra_params as Record<string, unknown>),
                            idp_certificate: e.target.value,
                          },
                        })
                      }
                    />
                  </div>
                  <div className="col-md-6">
                    <label className="form-label" htmlFor="edit-idp-metadata-url">
                      {t('idpMetadataUrl', language)}
                    </label>
                    <TextInput
                      id="edit-idp-metadata-url"
                      name="saml_idp_metadata_url_edit"
                      autoComplete="off"
                      value={
                        ((editFormData.extra_params as Record<string, unknown>)
                          ?.idp_metadata_url as string | undefined) ?? ''
                      }
                      onChange={(value: string) =>
                        setEditFormData({
                          ...editFormData,
                          extra_params: {
                            ...(editFormData.extra_params as Record<string, unknown>),
                            idp_metadata_url: value,
                          },
                        })
                      }
                      placeholder={t('enterIdpMetadataUrl', language)}
                    />
                  </div>
                </>
              )}
            </div>
          </form>
        ) : (
          <EmptyState
            icon="bi-exclamation-circle"
            title={t('providerNotFound', language)}
            description={t('failedToLoadProviderDetail', language)}
          />
        )}
      </Modal>
    </div>
  );
};
