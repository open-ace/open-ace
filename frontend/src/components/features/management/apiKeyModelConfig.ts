/**
 * API key model picker helpers (Issue #3510)
 *
 * Turns a set of selected upstream models into ready-to-save CLI settings
 * for each supported tool, and produces a redacted read-only projection for
 * display/copy in the edit dialog.
 */

export interface ApiKeyModel {
  id: string;
  name: string;
}

export interface ApiKeyModelsResponse {
  ok: boolean;
  status?: number | null;
  supported?: boolean;
  models?: ApiKeyModel[];
  truncated?: boolean;
  protocol?: string;
  error_type?: string | null;
  message?: string;
}

export type ModelToolKey = 'claude-code' | 'qwen-code' | 'codex-cli' | 'zcode';

export const MAX_CLI_SETTINGS_CHARS = 100_000;
export const MAX_MODELS_PER_TOOL = 500;
export const MAX_FETCHED_MODELS = 500;

const SENSITIVE_ENV_KEYS = new Set([
  'ANTHROPIC_API_KEY',
  'ANTHROPIC_BASE_URL',
  'OPENAI_API_KEY',
  'OPENAI_BASE_URL',
]);

/** Build per-tool settings from selected models. Pure function. */
export function buildToolSettings(
  tool: ModelToolKey,
  models: ApiKeyModel[],
  existingSettings: string
): string {
  const ids = models.map((m) => m.id.trim()).filter(Boolean);
  if (ids.length === 0) return existingSettings;

  if (tool === 'qwen-code') {
    let existing: Record<string, unknown> = {};
    try {
      const parsed = JSON.parse(existingSettings || '{}');
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) existing = parsed;
    } catch {
      /* ignore malformed existing config */
    }
    const providers = (existing.modelProviders as Record<string, unknown[]>) ?? {};
    const providerKey = Object.keys(providers)[0] || 'openai';
    const first = providers[providerKey];
    const envKey =
      first && typeof first[0] === 'object' && first[0] !== null
        ? (first[0] as Record<string, unknown>).envKey
        : undefined;
    const entries = ids.map((id) => {
      const entry: Record<string, unknown> = { id, name: id };
      if (typeof envKey === 'string' && envKey) entry.envKey = envKey;
      return entry;
    });
    return JSON.stringify(
      {
        ...existing,
        modelProviders: { ...providers, [providerKey]: entries },
        model: { name: ids[0] },
      },
      null,
      2
    );
  }

  if (tool === 'claude-code') {
    let existing: Record<string, unknown> = {};
    try {
      const parsed = JSON.parse(existingSettings || '{}');
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) existing = parsed;
    } catch {
      /* ignore malformed existing config */
    }
    const env = (existing.env as Record<string, unknown>) ?? {};
    return JSON.stringify(
      {
        ...existing,
        env: {
          ...env,
          ANTHROPIC_MODEL: ids[0],
          ANTHROPIC_DEFAULT_HAIKU_MODEL: ids[0],
          ANTHROPIC_DEFAULT_SONNET_MODEL: ids[Math.min(1, ids.length - 1)],
        },
      },
      null,
      2
    );
  }

  if (tool === 'codex-cli') {
    const lines = existingSettings
      .split('\n')
      .filter(
        (line) => !/^model\s*=/.test(line.trim()) && !/^model_provider\s*=/.test(line.trim())
      );
    const header = [`model = "${escapeToml(ids[0])}"`, `model_provider = "openace"`];
    return [...header, ...lines].join('\n').trim();
  }

  // zcode
  let existing: Record<string, unknown> = {};
  try {
    const parsed = JSON.parse(existingSettings || '{}');
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) existing = parsed;
  } catch {
    /* ignore malformed existing config */
  }
  const model = (existing.model as Record<string, unknown>) ?? {};
  const prefix = firstZcodePrefix(existing, model);
  return JSON.stringify(
    {
      ...existing,
      model: {
        ...model,
        main: `${prefix}${ids[0]}`,
        lite: `${prefix}${ids[Math.min(1, ids.length - 1)]}`,
      },
    },
    null,
    2
  );
}

function escapeToml(value: string): string {
  return value.replace(/\\/g, '\\\\').replace(/"/g, '\\"');
}

function firstZcodePrefix(
  existing: Record<string, unknown>,
  model: Record<string, unknown>
): string {
  for (const value of Object.values(model)) {
    if (typeof value === 'string' && value.includes('/')) return `${value.split('/')[0]}/`;
  }
  const providers = existing.provider as Record<string, unknown> | undefined;
  if (providers) {
    const first = Object.keys(providers)[0];
    if (first) return `${first}/`;
  }
  return '';
}

/** Extract model ids from stored settings for one tool (used to preselect checkboxes). */
export function selectedModelsFromSettings(tool: ModelToolKey, settings: string): ApiKeyModel[] {
  if (!settings.trim()) return [];
  try {
    if (tool === 'codex-cli') {
      const ids = new Set<string>();
      const model = settings.match(/^\s*model\s*=\s*"([^"]+)"/m);
      if (model) ids.add(model[1]);
      const providerModels = settings.match(/^\s*(?:id|model)\s*=\s*"([^"]+)"/gm);
      providerModels?.forEach((line) => {
        const match = line.match(/"([^"]+)"/);
        if (match) ids.add(match[1]);
      });
      return [...ids].map((id) => ({ id, name: id }));
    }
    const parsed = JSON.parse(settings);
    if (tool === 'qwen-code') {
      const ids: string[] = [];
      for (const list of Object.values(parsed.modelProviders ?? {})) {
        if (!Array.isArray(list)) continue;
        for (const entry of list) {
          if (entry && typeof entry.id === 'string' && entry.id) ids.push(entry.id);
        }
      }
      return uniqueModels(ids);
    }
    if (tool === 'claude-code') {
      const env = parsed.env ?? {};
      return uniqueModels(
        [
          env.ANTHROPIC_MODEL,
          env.ANTHROPIC_DEFAULT_SONNET_MODEL,
          env.ANTHROPIC_DEFAULT_HAIKU_MODEL,
        ].filter((id): id is string => typeof id === 'string' && Boolean(id))
      );
    }
    const values = Object.values(parsed.model ?? {});
    return uniqueModels(
      values
        .filter((v): v is string => typeof v === 'string')
        .map((v) => (v.includes('/') ? v.split('/')[1] : v))
    );
  } catch {
    return [];
  }
}

function uniqueModels(ids: string[]): ApiKeyModel[] {
  const seen = new Set<string>();
  const result: ApiKeyModel[] = [];
  for (const id of ids) {
    if (!id || seen.has(id)) continue;
    seen.add(id);
    result.push({ id, name: id });
  }
  return result;
}

/**
 * Build a redacted, whitelist-only projection of CLI settings for the
 * read-only preview and the copy button. Never use this for saving: the
 * submit path uses buildCliSettingsJson() so the exact stored shape is kept.
 */
export function buildRedactedCliSettingsJson(
  toolSettings: Record<ModelToolKey, string>,
  enabledTools: ModelToolKey[]
): string {
  const output: Record<string, unknown> = {};
  for (const tool of enabledTools) {
    const raw = toolSettings[tool];
    if (!raw?.trim()) continue;
    if (tool === 'codex-cli') {
      const allowed = raw
        .split('\n')
        .filter((line) => {
          const trimmed = line.trim();
          return (
            /^(model|model_provider|name|wire_api)\s*=/.test(trimmed) ||
            /^\[model_providers\./.test(trimmed)
          );
        })
        .join('\n');
      output[tool] = allowed;
      continue;
    }
    try {
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) continue;
      const cleaned: Record<string, unknown> = {};
      for (const [key, value] of Object.entries(parsed)) {
        if (value !== null && typeof value === 'object' && !Array.isArray(value)) {
          const nested = { ...(value as Record<string, unknown>) };
          for (const secret of SENSITIVE_ENV_KEYS) delete nested[secret];
          cleaned[key] = nested;
        } else {
          cleaned[key] = value;
        }
      }
      // Dynamic envKey values may be credential names — drop every envKey.
      if (cleaned.modelProviders && typeof cleaned.modelProviders === 'object') {
        const providers: Record<string, unknown> = {};
        for (const [provider, list] of Object.entries(
          cleaned.modelProviders as Record<string, unknown>
        )) {
          if (!Array.isArray(list)) continue;
          providers[provider] = list.map((entry) => {
            if (!entry || typeof entry !== 'object') return entry;
            const copy = { ...(entry as Record<string, unknown>) };
            delete copy.envKey;
            delete copy.baseUrl;
            return copy;
          });
        }
        cleaned.modelProviders = providers;
      }
      output[tool] = cleaned;
    } catch {
      /* skip invalid JSON in preview */
    }
  }
  return JSON.stringify(output, null, 2);
}
