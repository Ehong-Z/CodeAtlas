import assert from 'node:assert/strict';
import test from 'node:test';
import { ApiError, errorMessage } from './api.ts';
import { inferModelProvider, modelKeyPayload, modelSettingsLoadError, normalizeModelEndpoint, normalizeModelList, reasoningEffortOptions, resolveListedModel, sameModelConnection } from './modelSettings.ts';

test('a missing model settings endpoint explains how to restart the old backend', () => {
  assert.equal(modelSettingsLoadError(new ApiError('not_found', '接口不存在。')), '当前后端未提供模型设置接口，请重启 CodeAtlas 服务后刷新页面。');
});

test('other model settings load failures keep the existing error mapping', () => {
  for (const failure of [new ApiError('invalid_origin', '请求来源不受支持。'), new ApiError('http_503', '服务暂不可用。'), new Error('connection failed'), { code: 'not_found' }]) {
    assert.equal(modelSettingsLoadError(failure), errorMessage(failure));
  }
});

test('reasoning options follow the protocol and keep default available', () => {
  const values = (protocol: Parameters<typeof reasoningEffortOptions>[0]) => reasoningEffortOptions(protocol, '').map(option => option.value);
  const all = ['', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'];
  assert.deepEqual(values('openai_chat'), all);
  assert.deepEqual(values('openai_responses'), all);
  assert.deepEqual(values('anthropic_messages'), ['', 'none', 'low', 'medium', 'high', 'xhigh', 'max']);
  assert.deepEqual(values('gemini'), ['', 'none', 'minimal', 'low', 'medium', 'high']);
});

test('unsupported saved reasoning remains visible without changing its value', () => {
  for (const [protocol, current] of [['anthropic_messages', 'ultra'], ['anthropic_messages', 'minimal'], ['gemini', 'max']] as const) {
    const selected = reasoningEffortOptions(protocol, current).filter(option => option.value === current);
    assert.equal(selected.length, 1);
    assert.match(selected[0].label, /当前值（服务可能不支持）/);
    assert.match(selected[0].description ?? '', /默认/);
  }
  const options = reasoningEffortOptions('gemini', 'high');
  assert.equal(options.filter(option => option.value === 'high').length, 1);
  assert.equal(options.find(option => option.value === 'high')?.label, 'high');
  assert.equal(reasoningEffortOptions('gemini', '').some(option => option.value === 'max'), false);
});

test('base addresses and complete routes identify the same connection for each protocol', () => {
  const cases = [
    ['openai_chat', 'https://api.example.com/v1/', 'https://api.example.com/v1/chat/completions'],
    ['openai_responses', 'https://api.example.com/v1', 'https://api.example.com/v1/responses/'],
    ['anthropic_messages', 'https://api.example.com/v1', 'https://api.example.com/v1/messages'],
    ['gemini', 'https://api.example.com/v1beta', 'https://api.example.com/v1beta/models/example:generateContent'],
  ] as const;
  for (const [protocol, base, route] of cases) {
    assert.equal(normalizeModelEndpoint(base, protocol), normalizeModelEndpoint(route, protocol));
    assert.equal(sameModelConnection({ model_endpoint: route, model_protocol: protocol }, base, protocol), true);
  }
  assert.equal(normalizeModelEndpoint('https://API.EXAMPLE.COM/v1/messages', 'openai_chat'), 'https://api.example.com/v1/chat/completions');
});

test('credentials are retained only for the same normalized address and protocol', () => {
  const saved = { model_endpoint: 'https://api.example.com/v1/chat/completions', model_protocol: 'openai_chat' as const, api_key_configured: true };
  assert.deepEqual(modelKeyPayload(saved, 'https://api.example.com/v1/', 'openai_chat', '', false), {});
  assert.deepEqual(modelKeyPayload(saved, 'https://other.example.com/v1', 'openai_chat', '', false), { api_key: '' });
  assert.deepEqual(modelKeyPayload(saved, 'https://api.example.com/v1', 'openai_responses', '', false), { api_key: '' });
  assert.deepEqual(modelKeyPayload(saved, 'https://api.example.com/v1', 'openai_chat', 'synthetic-entered-key', false), { api_key: 'synthetic-entered-key' });
  assert.deepEqual(modelKeyPayload(saved, 'https://api.example.com/v1', 'openai_chat', 'synthetic-entered-key', true), { api_key: '' });
  assert.equal(sameModelConnection(saved, 'https://api.example.com/v1?key=synthetic', 'openai_chat'), false);
  assert.equal(sameModelConnection(saved, 'https://api.example.com/v1?', 'openai_chat'), false);
  assert.equal(sameModelConnection(saved, 'https://api.example.com/v1#', 'openai_chat'), false);
  assert.equal(sameModelConnection(saved, 'https://@api.example.com/v1', 'openai_chat'), false);
  assert.equal(sameModelConnection(saved, 'https://user:synthetic@api.example.com/v1', 'openai_chat'), false);
});

test('provider inference recognizes a preset independently of the chosen protocol', () => {
  assert.equal(inferModelProvider('https://api.openai.com/v1/chat/completions', 'openai_chat'), 'openai');
  assert.equal(inferModelProvider('https://api.anthropic.com/v1/messages', 'anthropic_messages'), 'anthropic');
  assert.equal(inferModelProvider('https://generativelanguage.googleapis.com/v1beta/models/example:streamGenerateContent', 'gemini'), 'gemini');
  assert.equal(inferModelProvider('http://localhost:11434/v1/chat/completions', 'openai_chat'), 'ollama');
  assert.equal(inferModelProvider('https://gateway.example.com/v1', 'openai_chat'), 'custom');
});

test('model lists keep usable unique identifiers and reject invalid response shapes', () => {
  assert.deepEqual(normalizeModelList({ models: [{ id: 'first', name: 'First model' }, { id: 'first' }, { id: '' }, { id: 'second' }, null], truncated: true }), {
    models: [{ id: 'first', name: 'First model' }, { id: 'second' }], truncated: true,
  });
  assert.deepEqual(normalizeModelList({ models: [] }), { models: [], truncated: false });
  assert.throws(() => normalizeModelList({ data: [] }));
});

test('a single listed model fills the input while multiple results and in-flight edits preserve user choice', () => {
  assert.equal(resolveListedModel('', [{ id: 'only' }], false), 'only');
  assert.equal(resolveListedModel('current', [{ id: 'other' }, { id: 'current' }], false), 'current');
  assert.equal(resolveListedModel('', [{ id: 'first' }, { id: 'second' }], false), '');
  assert.equal(resolveListedModel('manual-edit', [{ id: 'only' }], true), 'manual-edit');
});
