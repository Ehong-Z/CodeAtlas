import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { ApiError, errorMessage, isAbort, request } from './api.ts';
import SelectMenu from './SelectMenu.tsx';
import { inferModelProvider, modelKeyPayload, modelSettingsLoadError, normalizeModelList, providerPresets, reasoningEffortOptions, resolveListedModel, sameModelConnection } from './modelSettings.ts';
import type { ListedModel, ModelProtocol, ModelProvider, ModelReasoningEffort, ModelSettings as ModelSettingsData } from './types.ts';

const deepSeekPreset = providerPresets[0];
const protocolOptions = [
  { value: 'openai_chat', label: 'OpenAI Chat Completions', description: 'OpenAI 兼容接口' },
  { value: 'openai_responses', label: 'OpenAI Responses', description: 'OpenAI Responses 格式' },
  { value: 'anthropic_messages', label: 'Anthropic Messages', description: 'Claude 原生格式' },
  { value: 'gemini', label: 'Gemini API', description: 'Google Gemini 原生格式' },
];

interface Props {
  csrfToken: string;
  taskActive: boolean;
  onSavingChange: (saving: boolean) => void;
  onSaved: (settings: ModelSettingsData) => void;
  onClose: () => void;
}

export default function ModelSettings({ csrfToken, taskActive, onSavingChange, onSaved, onClose }: Props) {
  const [settings, setSettings] = useState<ModelSettingsData | null>(null);
  const [provider, setProvider] = useState<ModelProvider>('deepseek');
  const [protocol, setProtocol] = useState<ModelProtocol>('openai_chat');
  const [endpoint, setEndpoint] = useState(deepSeekPreset.endpoint);
  const [modelName, setModelName] = useState(deepSeekPreset.model);
  const [effort, setEffort] = useState<ModelReasoningEffort | ''>('');
  const [apiKey, setApiKey] = useState('');
  const [clearApiKey, setClearApiKey] = useState(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState(false);
  const [revision, setRevision] = useState(0);
  const [models, setModels] = useState<ListedModel[]>([]);
  const [readingModels, setReadingModels] = useState(false);
  const [modelListStatus, setModelListStatus] = useState('');
  const [modelListError, setModelListError] = useState('');
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const mountedRef = useRef(false);
  const savingRef = useRef(false);
  const modelReadControllerRef = useRef<AbortController | null>(null);
  const modelReadGenerationRef = useRef(0);
  const modelEditRevisionRef = useRef(0);
  const sameConnection = sameModelConnection(settings, endpoint, protocol);
  const retainingKey = Boolean(sameConnection && settings?.api_key_configured && !clearApiKey);
  const locked = loading || saving || taskActive || !settings;
  const listedValue = models.some(model => model.id === modelName) ? modelName : '';
  const effortOptions = useMemo(() => reasoningEffortOptions(protocol, effort), [protocol, effort]);
  const listedOptions = useMemo(() => [
    { value: '', label: '选择已读取的模型', description: '也可以在上方手动输入' },
    ...models.map(model => ({ value: model.id, label: model.name || model.id, ...(model.name && model.name !== model.id ? { description: model.id } : {}) })),
  ], [models]);

  const resetModelRead = useCallback(() => {
    modelReadGenerationRef.current += 1;
    modelReadControllerRef.current?.abort();
    modelReadControllerRef.current = null;
    setReadingModels(false);
    setModels([]);
    setModelListStatus('');
    setModelListError('');
  }, []);

  const populate = useCallback((value: ModelSettingsData) => {
    resetModelRead();
    modelEditRevisionRef.current += 1;
    const nextEndpoint = value.model_endpoint || deepSeekPreset.endpoint;
    const nextProtocol = value.model_endpoint ? value.model_protocol || 'openai_chat' : deepSeekPreset.protocol;
    setSettings(value);
    setEndpoint(nextEndpoint);
    setProtocol(nextProtocol);
    setModelName(value.model_endpoint ? value.model_name : deepSeekPreset.model);
    setEffort(value.model_reasoning_effort ?? '');
    setProvider(inferModelProvider(nextEndpoint, nextProtocol));
    setApiKey('');
    setClearApiKey(false);
  }, [resetModelRead]);

  useEffect(() => {
    mountedRef.current = true;
    const dialog = dialogRef.current;
    const previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    dialog?.showModal();
    closeRef.current?.focus();
    return () => {
      mountedRef.current = false;
      modelReadGenerationRef.current += 1;
      modelReadControllerRef.current?.abort();
      modelReadControllerRef.current = null;
      dialog?.close();
      if (previousFocus?.isConnected) previousFocus.focus({ preventScroll: true });
    };
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError('');
    void request<ModelSettingsData>('/model-settings', { signal: controller.signal })
      .then(value => { if (!controller.signal.aborted) populate(value); })
      .catch(failure => { if (!isAbort(failure)) setError(modelSettingsLoadError(failure)); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [populate, revision]);

  useEffect(() => {
    if (taskActive) resetModelRead();
  }, [taskActive, resetModelRead]);

  const dismiss = () => {
    resetModelRead();
    setApiKey('');
    onClose();
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (locked || savingRef.current || !endpoint.trim() || !modelName.trim()) return;
    resetModelRead();
    savingRef.current = true;
    setSaving(true);
    onSavingChange(true);
    setError('');
    setSaved(false);
    try {
      const value = await request<ModelSettingsData>('/model-settings', {
        csrfToken,
        body: {
          model_endpoint: endpoint.trim(),
          model_protocol: protocol,
          model_name: modelName.trim(),
          model_reasoning_effort: effort || null,
          ...(clearApiKey ? { clear_api_key: true } : modelKeyPayload(settings, endpoint, protocol, apiKey, false)),
        },
      });
      onSaved(value);
      if (mountedRef.current) {
        populate(value);
        setSaved(true);
      }
    } catch (failure) {
      if (mountedRef.current) setError(errorMessage(failure));
    } finally {
      savingRef.current = false;
      onSavingChange(false);
      if (mountedRef.current) setSaving(false);
    }
  };

  const edited = () => setSaved(false);

  const changeProvider = (value: string) => {
    const preset = providerPresets.find(item => item.value === value);
    if (!preset) return;
    resetModelRead();
    setProvider(preset.value);
    setEffort('');
    if (preset.value !== 'custom') {
      setEndpoint(preset.endpoint);
      setProtocol(preset.protocol);
      setModelName(preset.model);
      modelEditRevisionRef.current += 1;
    }
    setApiKey('');
    setClearApiKey(false);
    edited();
  };

  const readModels = async () => {
    if (locked || !endpoint.trim()) return;
    if (modelReadControllerRef.current) {
      resetModelRead();
      setModelListStatus('已取消读取，可继续手动输入模型名称。');
      return;
    }
    const controller = new AbortController();
    const generation = ++modelReadGenerationRef.current;
    const editRevision = modelEditRevisionRef.current;
    modelReadControllerRef.current = controller;
    setSaved(false);
    setReadingModels(true);
    setModels([]);
    setModelListError('');
    setModelListStatus('正在读取模型列表，仍可手动输入模型名称。');
    const current = () => mountedRef.current && !controller.signal.aborted && generation === modelReadGenerationRef.current;
    try {
      const response = await request<unknown>('/model-settings/models', {
        csrfToken,
        signal: controller.signal,
        body: {
          model_endpoint: endpoint.trim(),
          model_protocol: protocol,
          ...modelKeyPayload(settings, endpoint, protocol, apiKey, clearApiKey),
        },
      });
      if (!current()) return;
      const result = normalizeModelList(response);
      const editedDuringRead = editRevision !== modelEditRevisionRef.current;
      setModels(result.models);
      setModelName(name => resolveListedModel(name, result.models, editedDuringRead));
      if (result.models.length === 0) setModelListStatus('接口没有返回可用模型，请手动输入模型名称。');
      else if (result.models.length === 1 && !editedDuringRead) setModelListStatus(`已读取 1 个模型并填入名称。${result.truncated ? '列表已截断，也可手动输入其他模型。' : '仍可手动修改。'}`);
      else setModelListStatus(`已读取 ${result.models.length} 个模型，请从列表选择或继续手动输入。${result.truncated ? '当前仅显示部分模型。' : ''}`);
    } catch (failure) {
      if (current() && !isAbort(failure)) {
        setModelListStatus('');
        setModelListError(`${failure instanceof ApiError ? errorMessage(failure) : '无法读取模型列表，请检查接口地址和连接。'} 也可手动输入模型名称。`);
      }
    } finally {
      if (current()) {
        modelReadControllerRef.current = null;
        setReadingModels(false);
      }
    }
  };

  return <dialog ref={dialogRef} className="model-settings-dialog" aria-labelledby="model-settings-title" aria-describedby="model-settings-description" onCancel={event => { event.preventDefault(); dismiss(); }}>
    <div className="model-settings-scroll">
    <div className="model-settings-heading"><div><h2 id="model-settings-title">模型设置</h2><p id="model-settings-description">选择服务商，填写密钥，再读取或输入模型名称。</p></div><button ref={closeRef} type="button" className="icon-button" aria-label="关闭模型设置" title="关闭 · Esc" onClick={dismiss}><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" aria-hidden="true"><path d="m6 6 12 12M6 18 18 6" /></svg></button></div>
    <div className="model-settings-memory"><svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinejoin="round" aria-hidden="true"><path d="m12 3 8 3v6c0 5-8 9-8 9s-8-4-8-9V6l8-3Z" /><path d="m8 12 3 3 5-6" /></svg><p>密钥仅保存在当前服务内存，重启后需重新填写。不会写入配置文件或浏览器存储。</p></div>
    {taskActive && <p className="model-settings-status" role="status">任务正在运行，当前仅可查看。任务结束后可保存模型设置。</p>}
    {loading && <p className="model-settings-status" role="status">正在读取模型设置…</p>}
    {error && <div className="model-settings-error" role="alert"><p>{error}</p>{!settings && <button type="button" onClick={() => setRevision(current => current + 1)} disabled={loading}>重新读取</button>}</div>}
    {saved && <p className="model-settings-success" role="status">设置已保存。选择「真实模型」模式后再发送消息；保存不会请求模型。</p>}
    <form className="model-settings-form" onSubmit={event => void submit(event)} autoComplete="off">
      <fieldset disabled={locked}>
        <legend className="sr-only">模型连接</legend>
        <div className="model-settings-grid">
          <div className="model-settings-field">
            <label id="model-provider-preset-label" htmlFor="model-provider-preset">服务商</label>
            <SelectMenu id="model-provider-preset" value={provider} options={providerPresets} disabled={locked} onChange={changeProvider} />
          </div>
          <div className="model-settings-field">
            <label id="model-api-protocol-label" htmlFor="model-api-protocol">API 协议</label>
            <SelectMenu id="model-api-protocol" value={protocol} options={protocolOptions} disabled={locked} describedBy="model-protocol-help" onChange={value => {
              resetModelRead(); setProtocol(value as ModelProtocol); setApiKey(''); setClearApiKey(false); setEffort(''); edited();
            }} />
          </div>
        </div>
        <p id="model-protocol-help" className="model-settings-help">预设会填入地址和协议，也可按服务要求单独调整。</p>
        <div className="model-settings-key-state"><span>当前 API Key</span><strong>{settings?.api_key_configured ? settings.api_key_source === 'environment' ? '已配置 · 环境变量' : '已配置 · 服务内存' : '未配置'}</strong></div>
        <div className="model-settings-field">
          <label htmlFor="model-api-key">API Key</label>
          <input id="model-api-key" type="password" value={apiKey} autoComplete="off" spellCheck={false} disabled={clearApiKey} aria-describedby="model-api-key-help" placeholder={retainingKey ? '留空保留当前连接的密钥' : '输入服务提供的 API Key'} onChange={event => { resetModelRead(); setApiKey(event.target.value); edited(); }} />
          <p id="model-api-key-help">{retainingKey ? '不会回显已保存的密钥。同一地址与协议下，留空可继续使用。' : settings?.api_key_configured && !sameConnection ? '地址或协议已变更，请填写对应密钥；不会使用原连接的密钥。' : '本地免密服务可以留空；其他服务请填写对应密钥。'}</p>
        </div>
        {settings?.api_key_configured && <label className="model-settings-clear"><input type="checkbox" checked={clearApiKey} onChange={event => { resetModelRead(); setClearApiKey(event.target.checked); setApiKey(''); edited(); }} /><span>保存时清除已配置的 API Key</span></label>}
        <div className="model-settings-field">
          <label htmlFor="model-endpoint">接口地址</label>
          <input id="model-endpoint" type="url" value={endpoint} required autoComplete="off" spellCheck={false} aria-describedby="model-endpoint-help" placeholder="https://api.example.com/v1" onChange={event => {
            resetModelRead(); setEndpoint(event.target.value); setProvider('custom'); setApiKey(''); setClearApiKey(false); edited();
          }} />
          <p id="model-endpoint-help">可填写基础地址或完整接口地址。点击「读取模型」才会连接此地址获取列表。</p>
        </div>
        <div className="model-settings-grid model-settings-model-grid">
          <div className="model-settings-field">
            <label htmlFor="model-name">模型</label>
            <div className="model-settings-model-input">
              <input id="model-name" value={modelName} required autoComplete="off" spellCheck={false} placeholder="读取模型，或手动输入" aria-describedby="model-name-help" onChange={event => { modelEditRevisionRef.current += 1; setModelName(event.target.value); edited(); }} />
              <button type="button" className="model-settings-read-models" disabled={locked || !endpoint.trim()} onClick={() => void readModels()} aria-describedby="model-name-help">{readingModels ? '取消读取' : '读取模型'}</button>
            </div>
            {models.length > 0 && (models.length > 1 || listedValue === '') && <div className="model-settings-candidates">
              <label id="model-listed-model-label" htmlFor="model-listed-model">已读取模型</label>
              <SelectMenu id="model-listed-model" value={listedValue} options={listedOptions} disabled={locked} onChange={value => {
                if (!value) return;
                modelEditRevisionRef.current += 1; setModelName(value); edited();
              }} />
            </div>}
          </div>
          <div className="model-settings-field">
            <label id="model-reasoning-effort-label" htmlFor="model-reasoning-effort">推理强度</label>
            <SelectMenu id="model-reasoning-effort" value={effort} options={effortOptions} disabled={locked} describedBy="model-effort-help" onChange={value => { setEffort(value as ModelReasoningEffort | ''); edited(); }} />
            <p id="model-effort-help">{effortOptions.find(option => option.value === effort)?.description || '按服务支持选择；不确定时保留默认。'}</p>
          </div>
        </div>
        <p id="model-name-help" className="model-settings-help">读取列表不会保存设置或发送生成请求。模型名称始终可以手动输入。</p>
        {modelListStatus && <p className="model-settings-list-status" role="status" aria-live="polite">{modelListStatus}</p>}
        {modelListError && <p className="model-settings-list-error" role="alert">{modelListError}</p>}
      </fieldset>
      <div className="model-settings-actions"><span>仅影响后续模型请求</span><button type="button" onClick={dismiss}>关闭</button><button type="submit" className="primary" disabled={locked || !endpoint.trim() || !modelName.trim()}>{saving ? '正在保存…' : '保存设置'}</button></div>
    </form>
    </div>
  </dialog>;
}
