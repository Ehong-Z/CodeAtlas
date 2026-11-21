export type JsonRecord = Record<string, unknown>;
export type Mode = 'demo' | 'model' | 'tool';

export interface ToolSchema {
  name: string;
  description?: string;
  parameters?: JsonRecord;
}

export interface Bootstrap {
  workspace: string;
  model_configured: boolean;
  csrf_token: string;
  tools: (ToolSchema | string)[];
}

export type ModelReasoningEffort = 'none' | 'minimal' | 'low' | 'medium' | 'high' | 'xhigh' | 'max' | 'ultra';
export type ModelProtocol = 'openai_chat' | 'openai_responses' | 'anthropic_messages' | 'gemini';
export type ModelProvider = 'deepseek' | 'openai' | 'anthropic' | 'gemini' | 'ollama' | 'custom';

export interface ListedModel {
  id: string;
  name?: string;
}

export interface ModelList {
  models: ListedModel[];
  truncated?: boolean;
}

export interface ModelSettings {
  model_endpoint: string | null;
  model_protocol: ModelProtocol;
  model_name: string;
  model_reasoning_effort: ModelReasoningEffort | null;
  api_key_configured: boolean;
  api_key_source: 'memory' | 'environment' | 'none';
  credential_storage: 'memory';
  model_configured: boolean;
}

export interface AtlasEvent extends JsonRecord {
  type: string;
  sequence: number;
  event_id: string | number;
  text?: string;
  answer?: string;
  status?: string;
  tool_name?: string;
  timestamp?: string;
}

export interface Message extends JsonRecord {
  role: string;
  content?: string | null;
  tool_calls?: JsonRecord[];
}

export interface TaskSummary {
  task_id: string;
  session_id: string;
  title: string;
  mode: Mode;
  status: string;
  report_status: string | null;
  approval_status: string | null;
  run_id: string | null;
  updated_at: string | number;
  workspace: string;
  active: boolean;
  error_code: string | null;
}

export interface TaskDetail extends TaskSummary {
  messages: Message[];
  events: AtlasEvent[];
  pending_approval: JsonRecord | null;
  completion_report: JsonRecord | null;
}

export interface SessionSummary extends JsonRecord {
  session_id: string;
  task?: string;
  status?: string;
  updated_at?: string | number;
}
