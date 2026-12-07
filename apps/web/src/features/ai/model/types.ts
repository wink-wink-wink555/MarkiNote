import type { MessageKind, ToolApproval, ToolMeta, TurnScope } from '@/shared/api';

export interface MessageEntry {
  kind: 'message';
  id: string;
  role: 'user' | 'assistant';
  content: string;
  ordinal?: number;
  messageId?: string;
  messageKind?: MessageKind;
  awaitingAcceptance?: boolean;
  scope?: TurnScope | null;
  attachments?: string[];
  reasoning?: string;
  error?: boolean;
  errorMessage?: string;
  stopped?: boolean;
}

export interface ToolEntry {
  kind: 'tool';
  id: string;
  callId: string;
  name: string;
  args: Record<string, unknown>;
  result: string;
  status: 'running' | 'done' | 'rolled-back' | 'failed' | 'waiting-input' | 'waiting-approval' | 'denied' | 'recovery-required' | 'cancelled';
  code?: string | null;
  backupInfo?: ToolMeta['backup_info'];
  backupGroupId?: string | null;
  approval?: Omit<ToolApproval, 'status'> & { status: ToolApproval['status'] | 'submitting' | 'checking' };
}

export type ChatEntry = MessageEntry | ToolEntry;
