import { ApiError, errorMessage } from './api.ts';
import type { ListedModel, ModelList, ModelProtocol, ModelProvider, ModelReasoningEffort, ModelSettings } from './types.ts';

export function modelSettingsLoadError(error: unknown): string {
  if (error instanceof ApiError && error.code === 'not_found') {
    return '当前后端未提供模型设置接口，请重启 CodeAtlas 服务后刷新页面。';
  }
  return errorMessage(error);
}

type SavedConnection = Pick<ModelSettings, 'model_endpoint' | 'model_protocol'>;
type SavedCredential = SavedConnection & Pick<ModelSettings, 'api_key_configured'>;

const allReasoningEfforts: readonly ModelReasoningEffort[] = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'];
const protocolReasoningEfforts: Record<ModelProtocol, readonly ModelReasoningEffort[]> = {
  openai_chat: allReasoningEfforts,
  openai_responses: allReasoningEfforts,
  anthropic_messages: ['none', 'low', 'medium', 'high', 'xhigh', 'max'],
  gemini: ['none', 'minimal', 'low', 'medium', 'high'],
};

export function reasoningEffortOptions(protocol: ModelProtocol, current: ModelReasoningEffort | ''): { value: string; label: string; description?: string }[] {
  const supported = protocolReasoningEfforts[protocol];
  const options = [{ value: '', label: '默认', description: '不发送此参数，由服务决定' }, ...supported.map(value => ({ value, label: value }))];
  if (current && !supported.includes(current)) {
    options.push({ value: current, label: `${current} · 当前值（服务可能不支持）`, description: '当前协议通常不接受此值，建议改为默认或其他受支持的强度。' });
  }
  return options;
}

export const providerPresets: readonly { value: ModelProvider; label: string; description: string; endpoint: string; protocol: ModelProtocol; model: string }[] = [
  { value: 'deepseek', label: 'DeepSeek', description: '官方服务', endpoint: 'https://api.deepseek.com', protocol: 'openai_chat', model: 'deepseek-flash' },
  { value: 'openai', label: 'OpenAI', description: '官方服务', endpoint: 'https://api.openai.com/v1', protocol: 'openai_responses', model: '' },
  { value: 'anthropic', label: 'Anthropic', description: '官方服务 · Claude', endpoint: 'https://api.anthropic.com/v1', protocol: 'anthropic_messages', model: '' },
  { value: 'gemini', label: 'Google Gemini', description: '官方服务', endpoint: 'https://generativelanguage.googleapis.com/v1beta', protocol: 'gemini', model: '' },
  { value: 'ollama', label: 'Ollama', description: '本地服务', endpoint: 'http://localhost:11434/v1', protocol: 'openai_chat', model: '' },
  { value: 'custom', label: '自定义服务', description: '聚合平台、代理或自建接口', endpoint: '', protocol: 'openai_chat', model: '' },
];

const protocolRoutes: Record<ModelProtocol, string> = {
  openai_chat: '/chat/completions', openai_responses: '/responses', anthropic_messages: '/messages', gemini: '',
};

export function normalizeModelEndpoint(endpoint: string, protocol: ModelProtocol): string | null {
  const value = endpoint.trim();
  if (!value || /[\\%\s?#]/.test(value) || /^[^:]+:\/\/[^/]*@/.test(value) || /\/(?:\.|\.\.)(?:\/|$)/.test(value)) return null;
  try {
    const address = new URL(value);
    if (!['http:', 'https:'].includes(address.protocol) || address.username || address.password || address.search || address.hash) return null;
    let path = address.pathname.replace(/\/+$/, '');
    if (path.includes('//')) return null;
    path = path.replace(/\/models\/[^/]+:(?:streamGenerateContent|generateContent)$/, '')
      .replace(/\/(?:chat\/completions|responses|messages)$/, '');
    return address.origin + path + protocolRoutes[protocol];
  } catch {
    return null;
  }
}

export function sameModelConnection(saved: SavedConnection | null, endpoint: string, protocol: ModelProtocol): boolean {
  if (!saved?.model_endpoint || saved.model_protocol !== protocol) return false;
  const normalized = normalizeModelEndpoint(endpoint, protocol);
  return normalized !== null && normalized === normalizeModelEndpoint(saved.model_endpoint, saved.model_protocol);
}

export function inferModelProvider(endpoint: string, protocol: ModelProtocol): ModelProvider {
  const normalized = normalizeModelEndpoint(endpoint, protocol);
  if (!normalized) return 'custom';
  return providerPresets.find(preset => preset.value !== 'custom' && normalizeModelEndpoint(preset.endpoint, protocol) === normalized)?.value ?? 'custom';
}

export function modelKeyPayload(saved: SavedCredential | null, endpoint: string, protocol: ModelProtocol, key: string, clear: boolean): { api_key?: string } {
  if (clear) return { api_key: '' };
  if (key.trim()) return { api_key: key.trim() };
  return saved?.api_key_configured && sameModelConnection(saved, endpoint, protocol) ? {} : { api_key: '' };
}

export function normalizeModelList(payload: unknown): ModelList {
  if (!payload || typeof payload !== 'object' || !('models' in payload) || !Array.isArray(payload.models)) throw new Error('invalid_model_list');
  const models: ListedModel[] = [];
  const seen = new Set<string>();
  for (const item of payload.models) {
    if (!item || typeof item !== 'object' || typeof item.id !== 'string') continue;
    const id = item.id.trim();
    if (!id || seen.has(id)) continue;
    const name = typeof item.name === 'string' ? item.name.trim() : '';
    models.push({ id, ...(name ? { name } : {}) });
    seen.add(id);
  }
  return { models, truncated: 'truncated' in payload && payload.truncated === true };
}

export function resolveListedModel(current: string, models: readonly ListedModel[], editedDuringRead: boolean): string {
  return models.length === 1 && !editedDuringRead ? models[0].id : current;
}
