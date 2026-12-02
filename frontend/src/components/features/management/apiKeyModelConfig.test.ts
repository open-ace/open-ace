import { describe, expect, it } from 'vitest';
import {
  buildRedactedCliSettingsJson,
  buildToolSettings,
  selectedModelsFromSettings,
} from './apiKeyModelConfig';

const models = [
  { id: 'gpt-4o', name: 'GPT-4o' },
  { id: 'gpt-4o-mini', name: 'GPT-4o mini' },
];

describe('buildToolSettings', () => {
  it('builds qwen modelProviders and active model', () => {
    const result = JSON.parse(buildToolSettings('qwen-code', models, '{}'));
    expect(result.modelProviders.openai.map((m: { id: string }) => m.id)).toEqual([
      'gpt-4o',
      'gpt-4o-mini',
    ]);
    expect(result.model.name).toBe('gpt-4o');
  });

  it('preserves envKey from existing qwen settings', () => {
    const existing = JSON.stringify({
      modelProviders: { openai: [{ id: 'old', envKey: 'CUSTOM_KEY' }] },
    });
    const result = JSON.parse(buildToolSettings('qwen-code', [models[0]], existing));
    expect(result.modelProviders.openai[0].envKey).toBe('CUSTOM_KEY');
  });

  it('builds claude env model slots', () => {
    const result = JSON.parse(buildToolSettings('claude-code', models, '{}'));
    expect(result.env.ANTHROPIC_MODEL).toBe('gpt-4o');
    expect(result.env.ANTHROPIC_DEFAULT_SONNET_MODEL).toBe('gpt-4o-mini');
  });

  it('builds codex TOML with escaped model ids', () => {
    const result = buildToolSettings(
      'codex-cli',
      [{ id: 'a"b', name: 'a"b' }],
      'wire_api = "responses"'
    );
    expect(result).toContain('model = "a\\"b"');
    expect(result).toContain('wire_api = "responses"');
  });

  it('builds zcode main/lite with provider prefix', () => {
    const result = JSON.parse(
      buildToolSettings('zcode', models, JSON.stringify({ model: { main: 'zai/old' } }))
    );
    expect(result.model.main).toBe('zai/gpt-4o');
    expect(result.model.lite).toBe('zai/gpt-4o-mini');
  });
});

describe('selectedModelsFromSettings', () => {
  it('reads qwen ids', () => {
    const settings = JSON.stringify({ modelProviders: { openai: [{ id: 'm1' }, { id: 'm2' }] } });
    expect(selectedModelsFromSettings('qwen-code', settings).map((m) => m.id)).toEqual([
      'm1',
      'm2',
    ]);
  });

  it('reads zcode ids and strips provider prefix', () => {
    const settings = JSON.stringify({ model: { main: 'zai/m1', lite: 'zai/m2' } });
    expect(selectedModelsFromSettings('zcode', settings).map((m) => m.id)).toEqual(['m1', 'm2']);
  });

  it('reads codex model id from TOML', () => {
    expect(selectedModelsFromSettings('codex-cli', 'model = "m1"\nwire_api = "responses"')).toEqual(
      [{ id: 'm1', name: 'm1' }]
    );
  });
});

describe('buildRedactedCliSettingsJson', () => {
  it('drops credentials, dynamic envKeys and baseUrl from preview', () => {
    const qwen = JSON.stringify({
      modelProviders: {
        openai: [{ id: 'm1', envKey: 'SECRET_KEY', baseUrl: 'https://internal.example' }],
      },
      env: { OPENAI_API_KEY: 'secret', ANTHROPIC_BASE_URL: 'https://internal.example' },
    });
    const preview = buildRedactedCliSettingsJson({ 'qwen-code': qwen } as never, ['qwen-code']);
    expect(preview).not.toContain('secret');
    expect(preview).not.toContain('SECRET_KEY');
    expect(preview).not.toContain('baseUrl');
    expect(preview).toContain('m1');
  });

  it('whitelists codex TOML lines only', () => {
    const preview = buildRedactedCliSettingsJson(
      { 'codex-cli': 'model = "m1"\napi_key = "secret"\nwire_api = "responses"' } as never,
      ['codex-cli']
    );
    const parsed = JSON.parse(preview);
    expect(parsed['codex-cli']).toContain('model = "m1"');
    expect(parsed['codex-cli']).not.toContain('api_key');
  });
});
