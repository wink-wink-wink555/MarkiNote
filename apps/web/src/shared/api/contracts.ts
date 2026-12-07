import type { components } from '@markinote/api-client';

export type ItemKind = 'file' | 'folder';
export type GeneratedDocumentItem = components['schemas']['DocumentItem'];

export interface LibraryItem {
  name: string;
  path: string;
  type: ItemKind;
  size?: number;
  modified?: string;
}

export type FolderOption = components['schemas']['FolderItem'];

export interface PreviewDocument {
  html: string;
  raw_markdown: string;
  filename: string;
  version: string;
}

export type ProviderModel = components['schemas']['ProviderModel'];

export type ProviderDescriptor = components['schemas']['ProviderInfo'];

export type ProvidersResponse = components['schemas']['ProvidersResponse'];

export type PendingTask = components['schemas']['PendingTask'];
export type ChatIntent = NonNullable<ChatRequest['intent']>;

export interface ConversationSummary {
  pending_count?: number;
  id: string;
  title: string;
  created_at?: string | null;
  updated_at?: string | null;
  message_count: number;
}

export interface ToolCall {
  id: string;
  type: 'function';
  function: { name: string; arguments: string };
}

export type ToolApproval = components['schemas']['ToolApprovalData'];
export type ToolApprovalReason = ToolApproval['reason'];
export type ToolApprovalStatus = ToolApproval['status'];
export type ToolExecutionStatus = NonNullable<components['schemas']['ToolResultEventData']['status']>;

export interface ToolMeta {
  call_id: string;
  name: string;
  args: Record<string, unknown>;
  backup_info?: { type?: string; path?: string; target?: string; operation_index?: number; recovery_required?: boolean } | null;
  backup_group_id?: string | null;
  approval?: ToolApproval | null;
  resolved_approval_id?: string | null;
  status?: ToolExecutionStatus;
  code?: string | null;
}

export interface ToolResultData extends ToolMeta { result: string }

export type TurnScope = components['schemas']['TurnScope'];
export type MessageKind = 'message' | 'approval_decision';
export type ReplyLanguage = 'auto' | 'interface' | 'zh-CN' | 'en' | 'fr' | 'ja';

export interface AcceptedMessage {
  message_id?: string | null;
  message_kind?: MessageKind | null;
  scope?: TurnScope | null;
  revision?: number | null;
}

export interface StoredMessage {
  message_id?: string | null;
  message_kind?: MessageKind | null;
  scope?: TurnScope | null;
  role: 'user' | 'assistant' | 'tool';
  content: string;
  tool_calls?: ToolCall[];
  tool_call_id?: string;
  tool_meta?: ToolMeta;
  reasoning?: string;
  attachments?: string[];
  context_file?: string | null;
}

export interface DocumentMutation {
  type: string;
  path: string;
  target?: string;
}

export interface Conversation {
  id: string;
  title: string;
  revision?: number;
  messages: StoredMessage[];
  tasks?: PendingTask[];
}

type GeneratedEvent = components['schemas']['AgentEvent'];
type GeneratedToolResultEvent = Extract<GeneratedEvent, { type: 'tool_result' }>;
type GeneratedDoneEvent = Extract<GeneratedEvent, { type: 'done' }>;
type GeneratedConversationEvent = Extract<GeneratedEvent, { type: 'conversation_id' }>;
export type ChatSseEvent = Exclude<GeneratedEvent, { type: 'tool_result' | 'done' | 'conversation_id' }>
  | (Omit<GeneratedToolResultEvent, 'data'> & { data: ToolResultData })
  | (Omit<GeneratedConversationEvent, 'data'> & { data: { id: string } & AcceptedMessage })
  | (Omit<GeneratedDoneEvent, 'data'> & { data: { conversation_id: string; reason?: string | null; workflow_changed?: boolean; state?: GeneratedDoneEvent['data']['state'] } & AcceptedMessage });

type GeneratedChatRequest = components['schemas']['ChatRequest'];
export type ChatRequest = Omit<GeneratedChatRequest, 'intent' | 'reply_language' | 'task_write_grant'> & { intent?: GeneratedChatRequest['intent']; reply_language?: ReplyLanguage; task_write_grant?: boolean };

export interface OperationResult {
  success: true;
  message?: string;
  new_path?: string;
  new_name?: string;
  filename?: string;
  path?: string;
}
