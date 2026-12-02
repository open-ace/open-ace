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

/** Only these env slots are ever shown in the read-only preview. */
const ALLOWED_ANTHROPIC_MODEL_KEYS = new Set([
  'ANTHROPIC_MODEL',
  'ANTHROPIC_DEFAULT_HAIKU_MODEL',
  'ANTHROPIC_DEFAULT_SONNET_MODEL',
  'ANTHROPIC_DEFAULT_OPUS_MODEL',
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
    // Only drop top-level assignments; leave same-named keys inside
    // [model_providers.*] tables untouched so advanced TOML survives.
    const lines = stripTopLevelTomlAssignments(existingSettings, ['model', 'model_provider']);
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
  const escaped = value
    .replace(/\\/g, '\\\\')
    .replace(/"/g, '\\"')
    .replace(/\n/g, '\\n')
    .replace(/\r/g, '\\r')
    .replace(/\t/g, '\\t');
  return Array.from(escaped)
    .map((ch) => {
      const code = ch.charCodeAt(0);
      return code < 0x20 || code === 0x7f ? `\\u${code.toString(16).padStart(4, '0')}` : ch;
    })
    .join('');
}

/** Remove only top-level TOML assignments; keep table-scoped keys intact. */
function stripTopLevelTomlAssignments(raw: string, keys: string[]): string[] {
  const removed = new Set(keys);
  const result: string[] = [];
  let inTable = false;
  for (const line of raw.split('\n')) {
    const trimmed = line.trim();
    if (/^\[/.test(trimmed)) {
      inTable = true;
      result.push(line);
      continue;
    }
    if (!inTable) {
      const match = trimmed.match(/^([A-Za-z0-9_-]+)\s*=/);
      if (match && removed.has(match[1])) continue;
    }
    result.push(line);
  }
  return result;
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
 * Build a strict whitelist projection of CLI settings for the read-only
 * preview and the copy button. Unknown keys (including api_key/baseUrl at any
 * level and any env entry not in ALLOWED_ANTHROPIC_MODEL_KEYS) are dropped.
 * Never use this for saving: the submit path uses buildCliSettingsJson() so
 * the exact stored shape is kept.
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
      output[tool] = projectCodexToml(raw);
      continue;
    }
    try {
      const parsed = JSON.parse(raw);
      if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) continue;
      output[tool] = projectJsonTool(tool, parsed as Record<string, unknown>);
    } catch {
      /* skip invalid JSON in preview */
    }
  }
  return JSON.stringify(output, null, 2);
}

/** TOML preview: table-scoped whitelist, never emits values from other tables. */
function projectCodexToml(raw: string): string {
  const lines: string[] = [];
  let section = '';
  for (const line of raw.split('\n')) {
    const trimmed = line.trim();
    const header = trimmed.match(/^\[([^\]]+)\]$/);
    if (header) {
      section = header[1];
      if (/^model_providers\./.test(section)) lines.push(trimmed);
      continue;
    }
    if (!trimmed || trimmed.startsWith('#')) continue;
    const assignment = trimmed.match(/^([A-Za-z0-9_-]+)\s*=/);
    if (!assignment) continue;
    const key = assignment[1];
    if (
      section === '' &&
      (key === 'model' || key === 'model_provider' || key === 'wire_api' || key === 'name')
    ) {
      lines.push(trimmed);
    } else if (
      /^model_providers\./.test(section) &&
      (key === 'name' || key === 'wire_api' || key === 'id' || key === 'model')
    ) {
      lines.push(trimmed);
    }
  }
  return lines.join('\n');
}

/** JSON preview: rebuild the object from allowed fields only. */
function projectJsonTool(
  tool: ModelToolKey,
  parsed: Record<string, unknown>
): Record<string, unknown> {
  const result: Record<string, unknown> = {};

  if (tool === 'qwen-code') {
    const providers = parsed.modelProviders;
    if (providers && typeof providers === 'object' && !Array.isArray(providers)) {
      const projected: Record<string, unknown[]> = {};
      for (const [provider, list] of Object.entries(providers as Record<string, unknown>)) {
        if (!Array.isArray(list)) continue;
        projected[provider] = list.map((entry) => {
          const item: Record<string, unknown> = {};
          if (entry && typeof entry === 'object' && !Array.isArray(entry)) {
            const source = entry as Record<string, unknown>;
            if (typeof source.id === 'string') item.id = source.id;
            if (typeof source.name === 'string') item.name = source.name;
          }
          return item;
        });
      }
      result.modelProviders = projected;
    }
    const model = parsed.model;
    if (typeof model === 'string') {
      result.model = model;
    } else if (model && typeof model === 'object' && !Array.isArray(model)) {
      const source = model as Record<string, unknown>;
      result.model = typeof source.name === 'string' ? { name: source.name } : {};
    }
    return result;
  }

  if (tool === 'claude-code') {
    const env = parsed.env;
    if (env && typeof env === 'object' && !Array.isArray(env)) {
      const source = env as Record<string, unknown>;
      const projected: Record<string, string> = {};
      for (const key of ALLOWED_ANTHROPIC_MODEL_KEYS) {
        if (typeof source[key] === 'string') projected[key] = source[key] as string;
      }
      result.env = projected;
    }
    if (typeof parsed.model === 'string') result.model = parsed.model;
    return result;
  }

  // zcode: model slot strings plus non-secret provider metadata.
  const model = parsed.model;
  if (model && typeof model === 'object' && !Array.isArray(model)) {
    const projected: Record<string, string> = {};
    for (const [key, value] of Object.entries(model as Record<string, unknown>)) {
      if (typeof value === 'string') projected[key] = value;
    }
    result.model = projected;
  }
  const providers = parsed.provider;
  if (providers && typeof providers === 'object' && !Array.isArray(providers)) {
    const projected: Record<string, unknown> = {};
    for (const [name, definition] of Object.entries(providers as Record<string, unknown>)) {
      if (!definition || typeof definition !== 'object' || Array.isArray(definition)) continue;
      const source = definition as Record<string, unknown>;
      const item: Record<string, unknown> = {};
      for (const key of ['id', 'kind', 'name']) {
        if (typeof source[key] === 'string') item[key] = source[key];
      }
      projected[name] = item;
    }
    result.provider = projected;
  }
  return result;
}
