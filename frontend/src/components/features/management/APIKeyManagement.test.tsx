/**
 * APIKeyManagement model-picker interaction tests (Issue #3510)
 */
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import '@testing-library/jest-dom';
import { vi, describe, it, expect, beforeEach } from 'vitest';

const mutateAsync = vi.fn();
const refetch = vi.fn();
let fetchModelsMutate: ReturnType<typeof vi.fn>;

vi.mock('@/store', () => ({ useLanguage: () => 'en' }));
vi.mock('@/i18n', () => ({
  t: (key: string, _language?: string, params?: Record<string, string | number>) => {
    const strings: Record<string, string> = {
      editApiKey: 'Edit API Key',
      cancel: 'Cancel',
      save: 'Save',
      provider: 'Provider',
      keyName: 'Key name',
      apiKey: 'API Key',
      baseUrl: 'Base URL',
      scope: 'Scope',
      scopeShared: 'Shared',
      scopeHelp: 'Scope help',
      advancedSettings: 'Advanced',
      cliTools: 'CLI Tools',
      deleteApiKey: 'Delete API Key',
      deleteApiKeyConfirm: 'Delete?',
      delete: 'Delete',
      edit: 'Edit',
      error: 'Error',
      enterKeyName: 'Enter name',
      enterApiKeyOptional: 'Optional',
      enterBaseUrl: 'Enter URL',
      priority: 'Priority',
      weight: 'Weight',
      providerCannotChange: 'Cannot change',
      providerIsProtocol: 'Protocol',
      providerWhyNoRealProviders: 'Providers',
      providerChangeHint: 'Hint',
      availableModels: 'Available models',
      fetchModels: 'Fetch models',
      modelPickerHint: 'Pick models',
      generatedConfig: 'Generated config',
      copyConfig: 'Copy',
      selectedModelsCount: 'Selected: {count}',
      selectAllModels: 'Select all',
      clearModels: 'Clear',
      modelsTruncatedHint: 'Truncated',
      modelsUnsupportedHint: 'Unsupported',
      modelsFetchFailed: 'Failed: {message}',
      showRawConfig: 'Edit config manually',
      enterApiKey: 'Enter key',
      addApiKey: 'Add API Key',
      noApiKeys: 'No keys',
      noApiKeysDescription: 'Add keys',
      keyStatus: 'Status',
      cliToolsDescription: 'Tools',
      claudeCodeSettings: 'Claude settings',
      claudeCodeSettingsHint: 'Claude hint',
      qwenCodeSettings: 'Qwen settings',
      qwenCodeSettingsHint: 'Qwen hint',
      codexSettings: 'Codex settings',
      codexSettingsHint: 'Codex hint',
      zcodeSettings: 'ZCode settings',
      zcodeSettingsHint: 'ZCode hint',
      claudeSettingsInvalid: 'Bad Claude settings',
      qwenSettingsInvalid: 'Bad Qwen settings',
      zcodeSettingsInvalid: 'Bad ZCode settings',
      jsonValid: 'Valid',
      jsonInvalid: 'Invalid',
      cliSettingsTooLarge: 'Too large',
    };
    const value = strings[key] ?? key;
    return params
      ? value.replace(/\{(\w+)\}/g, (_, name: string) => String(params[name] ?? ''))
      : value;
  },
}));

vi.mock('@/components/common', () => ({
  Button: ({
    children,
    onClick,
    loading,
    ...rest
  }: {
    children: React.ReactNode;
    onClick?: () => void;
    loading?: boolean;
    [key: string]: unknown;
  }) => (
    <button onClick={onClick} disabled={loading} {...rest}>
      {children}
    </button>
  ),
  Modal: ({
    isOpen,
    children,
    title,
    footer,
  }: {
    isOpen: boolean;
    children: React.ReactNode;
    title: string;
    footer?: React.ReactNode;
  }) =>
    isOpen ? (
      <div role="dialog">
        <h2>{title}</h2>
        {children}
        {footer}
      </div>
    ) : null,
  TextInput: ({ value, onChange }: { value: string; onChange: (v: string) => void }) => (
    <input value={value} onChange={(e) => onChange(e.target.value)} />
  ),
  Select: ({
    options,
    value,
    onChange,
  }: {
    options: { value: string; label: string }[];
    value: string;
    onChange: (v: string) => void;
  }) => (
    <select value={value} onChange={(e) => onChange(e.target.value)}>
      {options.map((o) => (
        <option key={o.value} value={o.value}>
          {o.label}
        </option>
      ))}
    </select>
  ),
  Loading: () => <div>Loading</div>,
  Error: () => null,
  EmptyState: () => null,
  Badge: ({ children }: { children: React.ReactNode }) => <span>{children}</span>,
  PageRefreshControl: () => null,
}));

vi.mock('@/hooks', () => ({
  useApiKeys: () => ({
    data: { keys: [mockKey] },
    isLoading: false,
    isError: false,
    error: null,
    refetch,
  }),
  useStoreApiKey: () => ({ mutateAsync, isPending: false }),
  useUpdateApiKey: () => ({ mutateAsync, isPending: false }),
  useDeleteApiKey: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useFetchApiKeyModels: () => ({
    mutateAsync: fetchModelsMutate,
    isPending: false,
  }),
  usePageRefresh: () => ({}),
  useAdminTenant: () => ({
    tenants: [{ id: 1, name: 'Tenant 1' }],
    selectedTenantId: 1,
    selectTenant: vi.fn(),
    clearSelection: vi.fn(),
    effectiveTenantId: 1,
    isLoading: false,
    error: null,
    retry: vi.fn(),
  }),
}));

const mockKey = {
  id: 5,
  provider: 'openai',
  key_name: 'test-key',
  base_url: 'https://example.com/v1',
  is_active: true,
  created_at: '2026-01-01',
  updated_at: '2026-01-01',
  cli_tools: JSON.stringify(['qwen-code', 'codex-cli']),
  cli_settings: JSON.stringify({
    'qwen-code': { modelProviders: { openai: [{ id: 'm1' }] } },
    'codex-cli': 'model = "m1"\nmodel_provider = "openace"',
  }),
  scope: 'shared',
  priority: 0,
  weight: 100,
};

import { APIKeyManagement } from './APIKeyManagement';

describe('APIKeyManagement model picker', () => {
  beforeEach(() => {
    mutateAsync.mockReset();
    fetchModelsMutate = vi.fn().mockResolvedValue({
      data: {
        ok: true,
        models: [
          { id: 'm1', name: 'Model 1' },
          { id: 'm2', name: 'Model 2' },
        ],
      },
    });
    vi.stubGlobal('navigator', { clipboard: { writeText: vi.fn() } });
  });

  it('fetches models, preselects configured ones and shows generated config', async () => {
    render(<APIKeyManagement />);
    const editButtons = screen.getAllByTitle('Edit');
    fireEvent.click(editButtons[0]);

    expect(screen.getByTestId('model-picker')).toBeInTheDocument();
    fireEvent.click(screen.getByTestId('fetch-models'));

    await waitFor(() => expect(screen.getByText('Model 1')).toBeInTheDocument());
    expect(screen.getByText('Selected: 1')).toBeInTheDocument();
    expect((screen.getByTestId('config-preview') as HTMLTextAreaElement).value).toContain('m1');

    fireEvent.click(screen.getByLabelText('Model 2'));
    expect(screen.getByText('Selected: 2')).toBeInTheDocument();
  });

  it('applies the model selection to every enabled CLI tool', async () => {
    render(<APIKeyManagement />);
    const editButtons = screen.getAllByTitle('Edit');
    fireEvent.click(editButtons[0]);
    fireEvent.click(screen.getByTestId('fetch-models'));

    await waitFor(() => expect(screen.getByText('Model 1')).toBeInTheDocument());
    fireEvent.click(screen.getByText('Clear'));
    fireEvent.click(screen.getByLabelText('Model 2'));

    await waitFor(() => {
      const preview = JSON.parse(
        (screen.getByTestId('config-preview') as HTMLTextAreaElement).value
      );
      const qwenIds = preview['qwen-code'].modelProviders.openai.map((m: { id: string }) => m.id);
      expect(qwenIds).toContain('m2');
      expect(preview['codex-cli']).toContain('model = "m2"');
    });
  });

  it('keeps raw config editor collapsed independently of the advanced section', () => {
    render(<APIKeyManagement />);
    const editButtons = screen.getAllByTitle('Edit');
    fireEvent.click(editButtons[0]);
    expect(screen.queryByTestId('raw-config-section')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('toggle-raw-config'));
    expect(screen.getByTestId('raw-config-section')).toBeInTheDocument();
  });

  // Issue #3533: unsaved form values are sent inline, before saving.
  it('sends the form key/base_url/provider inline from the edit dialog', async () => {
    render(<APIKeyManagement />);
    fireEvent.click(screen.getAllByTitle('Edit')[0]);
    fireEvent.click(screen.getByTestId('fetch-models'));

    await waitFor(() => expect(fetchModelsMutate).toHaveBeenCalledTimes(1));
    expect(fetchModelsMutate.mock.calls[0][0]).toMatchObject({
      keyId: 5,
      tenantId: 1,
      inline: { apiKey: '', baseUrl: 'https://example.com/v1', provider: 'openai' },
    });
  });

  it('shows the model picker in the add dialog and fetches with a null keyId', async () => {
    render(<APIKeyManagement />);
    fireEvent.click(screen.getByText('Add API Key'));

    // Enable an OpenAI-compatible tool so the picker becomes active.
    // cliToolOptions order: claude-code, qwen-code, codex-cli, zcode.
    fireEvent.click(screen.getAllByRole('checkbox')[1]);
    expect(screen.getByTestId('model-picker')).toBeInTheDocument();

    // Without an inline key there is no saved key to fall back to.
    fireEvent.click(screen.getByTestId('fetch-models'));
    expect(fetchModelsMutate).not.toHaveBeenCalled();
    expect(screen.getByText('Enter key')).toBeInTheDocument();

    // Fill the key (first text input in the add dialog) and fetch inline.
    fireEvent.change(screen.getAllByRole('textbox')[1], {
      target: { value: 'unsaved-secret' },
    });
    fireEvent.click(screen.getByTestId('fetch-models'));

    await waitFor(() => expect(fetchModelsMutate).toHaveBeenCalledTimes(1));
    expect(fetchModelsMutate.mock.calls[0][0]).toMatchObject({
      keyId: null,
      inline: { apiKey: 'unsaved-secret' },
    });
  });

  // Issue #3533: a stale edit target must not leak into the add dialog.
  it('clears the edit target when switching from edit to add', async () => {
    render(<APIKeyManagement />);
    fireEvent.click(screen.getAllByTitle('Edit')[0]);
    fireEvent.click(screen.getAllByText('Cancel')[0]);

    fireEvent.click(screen.getByText('Add API Key'));
    fireEvent.click(screen.getAllByRole('checkbox')[1]);
    fireEvent.click(screen.getByTestId('fetch-models'));

    expect(fetchModelsMutate).not.toHaveBeenCalled();
    expect(screen.getByText('Enter key')).toBeInTheDocument();
  });
});
