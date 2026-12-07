import { useCallback, useEffect, useRef, useState } from 'react';
import type { AcceptedMessage, ChatIntent, PendingTask, Conversation, DocumentMutation, ToolExecutionStatus, ToolResultData } from '@/shared/api';
import { ApiError, errorMessage } from '@/shared/api';
import i18n from '@/shared/i18n';
import { uid } from '@/shared/lib/format';
import { loadUiPreferences, updateUiPreferences, type ReplyLanguagePreference } from '@/shared/lib/preferences';
import { useToast } from '@/shared/ui/Toast';
import { aiApi } from '../api/aiApi';
import { clearApiKeys, loadApiKey, removeApiKey, saveApiKey } from './apiKeyStorage';
import type { ChatEntry, MessageEntry, ToolEntry } from './types';

const MUTATING_TOOL_NAMES = new Set(['write_file', 'edit_file', 'create_file', 'create_folder', 'delete_item', 'move_item']);
const DEFAULT_ALLOW_WRITE_TOOLS = false;

function safeArgs(value: string): Record<string, unknown> {
  try { const parsed = JSON.parse(value) as unknown; return typeof parsed === 'object' && parsed !== null && !Array.isArray(parsed) ? parsed as Record<string, unknown> : {}; }
  catch { return {}; }
}

function displayUserContent(value: string, attachments?: string[] | null): string {
  if (!attachments?.length) return value;
  const suffix = `\n\n[Attachments: ${attachments.join(', ')}]`;
  return value.endsWith(suffix) ? value.slice(0, -suffix.length) : value;
}

function documentMutation(value: unknown): DocumentMutation | undefined {
  if (typeof value !== 'object' || value === null) return undefined;
  const info = value as { type?: unknown; path?: unknown; target?: unknown };
  if (typeof info.type !== 'string' || typeof info.path !== 'string') return undefined;
  return {
    type: info.type,
    path: info.path,
    ...(typeof info.target === 'string' ? { target: info.target } : {}),
  };
}

function executionStatus(status?: ToolExecutionStatus): ToolEntry['status'] {
  switch (status) {
    case 'waiting_input': return 'waiting-input';
    case 'waiting_approval': return 'waiting-approval';
    case 'recovery_required': return 'recovery-required';
    case 'rolled_back': return 'rolled-back';
    case 'failed':
    case 'denied':
    case 'cancelled': return status;
    default: return 'done';
  }
}

function applyToolReceipt(entry: ToolEntry, receipt: ToolResultData): ToolEntry {
  return {
    ...entry,
    callId: receipt.call_id,
    args: receipt.args,
    result: receipt.result,
    status: executionStatus(receipt.status),
    code: receipt.code,
    backupInfo: receipt.backup_info,
    backupGroupId: receipt.backup_group_id,
    approval: receipt.approval ?? entry.approval,
  };
}

function committedMutation(receipt: ToolResultData): DocumentMutation | undefined {
  if (!MUTATING_TOOL_NAMES.has(receipt.name)
    || (receipt.status && receipt.status !== 'succeeded')
    || receipt.backup_info?.recovery_required) return undefined;
  return documentMutation(receipt.backup_info);
}

function conversationEntries(conversation: Conversation): ChatEntry[] {
  const entries: ChatEntry[] = [];
  const calls = new Map<string, string>();
  const approvals = new Map<string, string>();
  let ordinal = 0;
  for (const message of conversation.messages) {
    if (message.role === 'user') {
      entries.push({ kind: 'message', id: message.message_id ?? uid('user'), role: 'user', content: displayUserContent(message.content, message.attachments),
        messageId: message.message_id ?? undefined, messageKind: message.message_kind ?? undefined,
        ordinal, scope: message.scope, attachments: message.attachments });
      ordinal += 1;
    } else if (message.role === 'assistant') {
      if (message.content) entries.push({ kind: 'message', id: uid('assistant'), role: 'assistant', content: message.content, reasoning: message.reasoning });
      for (const call of message.tool_calls ?? []) {
        const id = uid('tool');
        calls.set(call.id, id);
        entries.push({ kind: 'tool', id, callId: call.id, name: call.function.name, args: safeArgs(call.function.arguments), result: '', status: 'running' });
      }
    } else if (message.role === 'tool' && message.tool_meta) {
      const meta = message.tool_meta;
      const approvalId = meta.approval?.id ?? meta.resolved_approval_id;
      const placeholderId = calls.get(meta.call_id);
      const logicalId = (approvalId ? approvals.get(approvalId) : undefined) ?? placeholderId ?? uid('tool');
      if (approvalId) approvals.set(approvalId, logicalId);
      calls.set(meta.call_id, logicalId);
      // A decision may also appear as an independent historical tool call.
      // Keep one card at the original proposal, with its latest durable receipt.
      if (placeholderId && placeholderId !== logicalId) {
        const duplicate = entries.findIndex((entry) => entry.id === placeholderId);
        if (duplicate >= 0) entries.splice(duplicate, 1);
      }
      const index = entries.findIndex((entry) => entry.id === logicalId);
      const existing = entries[index];
      const previous = existing?.kind === 'tool' ? existing : undefined;
      const receipt: ToolEntry = {
        kind: 'tool',
        id: logicalId,
        callId: meta.call_id,
        name: meta.name,
        args: meta.args ?? previous?.args ?? {},
        result: message.content || previous?.result || '',
        status: executionStatus(meta.status),
        code: meta.code,
        backupInfo: meta.backup_info ?? previous?.backupInfo,
        backupGroupId: meta.backup_group_id ?? previous?.backupGroupId,
        approval: meta.approval ?? previous?.approval,
      };
      if (index < 0) entries.push(receipt);
      else entries[index] = receipt;
    }
  }
  return entries.map((entry) => entry.kind === 'tool' && entry.status === 'running'
    ? { ...entry, status: 'cancelled' } : entry);
}

function rollbackErrorMessage(error: unknown): string {
  if (!(error instanceof ApiError)
    || !['conversation_truncate_not_committed', 'rollback_failed'].includes(error.code)) {
    return errorMessage(error);
  }
  const results = error.payload?.rollbackResults;
  const resultMessages = Array.isArray(results)
    ? results.flatMap((item) => (
      typeof item === 'object' && item !== null && typeof (item as { message?: unknown }).message === 'string'
        ? [(item as { message: string }).message]
        : []
    ))
    : [];
  const reason = [error.message, ...resultMessages].join(' ').toLowerCase();
  if (reason.includes('changed after the ai operation') || reason.includes('live state')) {
    return i18n.t('rollbackConflict');
  }
  if (reason.includes('snapshot is unavailable') || reason.includes('older backup cannot verify')
    || reason.includes('backup does not exist') || reason.includes('备份不存在')) {
    return i18n.t('rollbackUnavailable');
  }
  return i18n.t('rollbackNotCompleted');
}

export type PrepareChatContext = (contextFile: string, attachments: string[]) => Promise<boolean | { contextVersion: string }>;

interface Options {
  contextFile: string;
  language: string;
  serverKeyConfigured: boolean;
  onFilesChanged: (source: 'ai' | 'rollback', mutations?: DocumentMutation[]) => void;
  beforeSend?: PrepareChatContext;
}

export function useAiChat({ contextFile, language, serverKeyConfigured, onFilesChanged, beforeSend }: Options) {
  const toast = useToast();
  const [initialPreferences] = useState(loadUiPreferences);
  const [tasks, setTasks] = useState<PendingTask[]>([]);
  const [taskNotice, setTaskNotice] = useState('');
  const [intent, setIntent] = useState<ChatIntent>('auto');
  const [entries, setEntries] = useState<ChatEntry[]>([]);
  const [conversationId, setConversationId] = useState('');
  const [conversationTitle, setConversationTitle] = useState('');
  const [provider, setProviderState] = useState(initialPreferences.aiProvider);
  const [model, setModelState] = useState(initialPreferences.aiModel);
  const [replyLanguage, setReplyLanguageState] = useState(initialPreferences.aiReplyLanguage);
  const setReplyLanguage = useCallback((value: ReplyLanguagePreference) => {
    setReplyLanguageState(value);
    updateUiPreferences({ aiReplyLanguage: value });
  }, []);
  const [apiKey, setApiKeyState] = useState(() => loadApiKey(initialPreferences.aiProvider));
  const [allowWriteTools, setAllowWriteTools] = useState(DEFAULT_ALLOW_WRITE_TOOLS);
  const [attachments, setAttachmentPaths] = useState<string[]>([]);
  const [editableFiles, setEditableFiles] = useState<string[]>([]);
  const [writableDirectories, setWritableDirectories] = useState<string[]>([]);
  const [freshContext, setFreshContext] = useState(false);
  const setAttachments = useCallback((paths: string[]) => {
    setAttachmentPaths(paths);
    setEditableFiles((current) => current.filter((file) => paths.includes(file)));
  }, []);
  const toggleAttachmentRole = useCallback((file: string) => {
    setEditableFiles((current) => current.includes(file) ? current.filter((path) => path !== file) : [...current, file]);
  }, []);
  const [streaming, setStreaming] = useState(false);
  const [rollbackPending, setRollbackPending] = useState(false);
  const abortController = useRef<AbortController | null>(null);
  const conversationLoadSequence = useRef(0);
  const conversationViewEpoch = useRef(0);
  const conversationRevision = useRef<number | undefined>(undefined);
  const authoritativeHistory = useRef(false);
  const tasksSequence = useRef(0);
  const refreshTasks = useCallback(async (id: string, epoch: number) => {
    const sequence = ++tasksSequence.current;
    try {
      const list = await aiApi.tasks(id);
      if (epoch === conversationViewEpoch.current && sequence === tasksSequence.current) setTasks(list);
    } catch {
      if (epoch === conversationViewEpoch.current && sequence === tasksSequence.current) setTaskNotice(current => current === 'refresh_history' ? current : 'refresh_tasks');
    }
  }, []);
  const reloadAuthority = useCallback(async (id: string, epoch: number): Promise<boolean> => {
    const sequence = ++conversationLoadSequence.current;
    try {
      const { conversation } = await aiApi.conversation(id);
      if (epoch !== conversationViewEpoch.current || sequence !== conversationLoadSequence.current) return false;
      conversationRevision.current = conversation.revision;
      authoritativeHistory.current = conversation.revision !== undefined || conversation.messages.some(message => Boolean(message.message_id));
      setEntries(conversationEntries(conversation));
      setTasks(conversation.tasks ?? []);
      setConversationTitle(conversation.title);
      setTaskNotice('');
      return true;
    } catch {
      if (epoch === conversationViewEpoch.current && sequence === conversationLoadSequence.current) {
        conversationRevision.current = undefined;
        setTaskNotice('refresh_history');
      }
      return false;
    }
  }, []);
  const rollbackInFlight = useRef(false);
  const approvalInFlight = useRef<Set<string>>(new Set());
  const approvalCheckInFlight = useRef<Set<string>>(new Set());
  const streamInFlight = useRef(false);
  const apiKeyRef = useRef(apiKey);
  const pendingTokens = useRef<Map<string, string>>(new Map());
  const scheduledTokenFlush = useRef<number | null>(null);
  const tokenFlushUsesAnimationFrame = useRef(false);
  const cancelScheduledTokenFlush = useCallback(() => {
    const scheduled = scheduledTokenFlush.current;
    if (scheduled === null) return;
    if (tokenFlushUsesAnimationFrame.current) window.cancelAnimationFrame(scheduled);
    else window.clearTimeout(scheduled);
    scheduledTokenFlush.current = null;
  }, []);
  const commitTokenBuffer = useCallback(() => {
    if (!pendingTokens.current.size) return;
    const buffered = pendingTokens.current;
    pendingTokens.current = new Map();
    setEntries((current) => current.map((entry) => {
      if (entry.kind !== 'message') return entry;
      const content = buffered.get(entry.id);
      return content ? { ...entry, content: entry.content + content } : entry;
    }));
  }, []);
  const flushTokenBuffer = useCallback(() => {
    cancelScheduledTokenFlush();
    commitTokenBuffer();
  }, [cancelScheduledTokenFlush, commitTokenBuffer]);
  const clearTokenBuffer = useCallback(() => {
    cancelScheduledTokenFlush();
    pendingTokens.current.clear();
  }, [cancelScheduledTokenFlush]);
  const queueToken = useCallback((assistantId: string, content: string) => {
    pendingTokens.current.set(assistantId, `${pendingTokens.current.get(assistantId) ?? ''}${content}`);
    if (scheduledTokenFlush.current !== null) return;
    const commit = () => {
      scheduledTokenFlush.current = null;
      commitTokenBuffer();
    };
    if (typeof window.requestAnimationFrame === 'function') {
      tokenFlushUsesAnimationFrame.current = true;
      scheduledTokenFlush.current = window.requestAnimationFrame(commit);
    } else {
      tokenFlushUsesAnimationFrame.current = false;
      scheduledTokenFlush.current = window.setTimeout(commit, 16);
    }
  }, [commitTokenBuffer]);
  const clearApiKey = useCallback(() => {
    apiKeyRef.current = '';
    setApiKeyState('');
    removeApiKey(provider);
  }, [provider]);
  const setApiKey = useCallback((value: string) => {
    apiKeyRef.current = value;
    setApiKeyState(value);
    saveApiKey(provider, value);
  }, [provider]);
  const setProvider = useCallback((value: string) => {
    const storedKey = loadApiKey(value);
    apiKeyRef.current = storedKey;
    setApiKeyState(storedKey);
    setProviderState(value);
    updateUiPreferences({ aiProvider: value });
  }, []);
  const setModel = useCallback((value: string) => {
    setModelState(value);
    updateUiPreferences({ aiModel: value });
  }, []);
  useEffect(() => {
    const pageHide = () => {
      clearApiKeys();
      apiKeyRef.current = '';
      setApiKeyState('');
      abortController.current?.abort();
    };
    window.addEventListener('pagehide', pageHide);
    return () => {
      window.removeEventListener('pagehide', pageHide);
      apiKeyRef.current = '';
      abortController.current?.abort();
      clearTokenBuffer();
    };
  }, [clearTokenBuffer]);
  const newChat = useCallback(() => {
    conversationLoadSequence.current += 1;
    conversationViewEpoch.current += 1;
    conversationRevision.current = undefined;
    authoritativeHistory.current = false;
    setTasks([]); setTaskNotice(''); setIntent('auto');
    abortController.current?.abort(); clearTokenBuffer(); setEntries([]); setConversationId(''); setConversationTitle(''); setAttachments([]); setWritableDirectories([]); setFreshContext(false); setAllowWriteTools(DEFAULT_ALLOW_WRITE_TOOLS); setStreaming(false);
  }, [clearTokenBuffer, setAttachments]);

  const loadConversation = useCallback(async (id: string) => {
    if (streaming || streamInFlight.current) return false;
    const sequence = ++conversationLoadSequence.current;
    try {
      const { conversation } = await aiApi.conversation(id);
      if (sequence !== conversationLoadSequence.current || streamInFlight.current) return false;
      conversationViewEpoch.current += 1;
      clearTokenBuffer();
      const loadedEntries = conversationEntries(conversation);
      conversationRevision.current = conversation.revision;
      authoritativeHistory.current = conversation.revision !== undefined || conversation.messages.some(message => Boolean(message.message_id));
      setTasks(conversation.tasks ?? []); setTaskNotice(''); setIntent('auto');
      setConversationId(id); setConversationTitle(conversation.title); setEntries(loadedEntries); setAttachments([]); setWritableDirectories([]); setFreshContext(false); setAllowWriteTools(DEFAULT_ALLOW_WRITE_TOOLS);
      // Resolve receipts from durable state after a reload. A late response
      // must not overwrite a decision submitted while this query was pending.
      for (const entry of loadedEntries) {
        if (entry.kind !== 'tool' || !entry.approval || !['pending', 'processing'].includes(entry.approval.status)) continue;
        const previous = entry.approval;
        void aiApi.approval(id, previous.id).then((receipt) => {
          if (sequence !== conversationLoadSequence.current || receipt.approval?.id !== previous.id) return;
          setEntries((current) => current.map((candidate) => candidate.kind === 'tool'
            && candidate.approval?.id === previous.id && candidate.approval.status === previous.status
            ? applyToolReceipt(candidate, receipt) : candidate));
        }).catch(() => { /* The visible proposal can still be checked explicitly. */ });
      }
      return true;
    } catch (caught) {
      if (sequence === conversationLoadSequence.current) toast(errorMessage(caught), 'error');
      return false;
    }
  }, [clearTokenBuffer, setAttachments, streaming, toast]);

  const cancelHistoryLoad = useCallback(() => { conversationLoadSequence.current += 1; }, []);

  const continuation = useCallback((text: string) =>
    intent === 'auto' && /^(?:继续(?:此任务|修改|执行)?|同意|确认|continue|resume|proceed|yes|continuer|reprendre|続けて|再開)[。.!！ ]*$/iu.test(text.trim()) && tasks.length === 1
      ? tasks[0] : undefined, [intent, tasks]);
  const canContinueLocally = (text: string) => continuation(text)?.reason === 'review_proposal';
  const runRequest = useCallback(async ({
    message,
    files,
    approval,
    action,
  }: {
    message: string;
    files: string[];
    action?: { task: PendingTask; kind: 'resume' | 'cancel'; target?: string; grant?: boolean };
    approval?: { id: string; decision: 'approve' | 'deny'; target: string };
  }): Promise<{ started: boolean; completed: boolean; approvalResolved: boolean; state?: 'completed' | 'waiting_approval' | 'waiting_input'; cancelled?: boolean }> => {
    const requestApiKey = apiKeyRef.current;
    if (!message || streamInFlight.current || rollbackInFlight.current
      || (!approval && conversationId && authoritativeHistory.current && conversationRevision.current === undefined)
      || (!approval && action?.kind !== 'cancel' && action?.task.reason !== 'review_proposal' && ((!requestApiKey && !serverKeyConfigured) || !provider || !model))) {
      return { started: false, completed: false, approvalResolved: false };
    }
    streamInFlight.current = true;
    const viewEpoch = conversationViewEpoch.current;
    const controller = new AbortController();
    abortController.current = controller;
    let prepared: boolean | { contextVersion: string } = true;
    try {
      if (!approval && action?.kind !== 'cancel' && action?.task.reason !== 'review_proposal' && beforeSend) {
        prepared = action ? await beforeSend('', action.task.targets) : await beforeSend(contextFile, files);
      }
    } catch (caught) {
      toast(errorMessage(caught), 'error');
      prepared = false;
    }
    if (conversationViewEpoch.current !== viewEpoch || controller.signal.aborted) {
      streamInFlight.current = false;
      abortController.current = null;
      return { started: false, completed: false, approvalResolved: false, cancelled: conversationViewEpoch.current !== viewEpoch };
    }
    if (!prepared) {
      streamInFlight.current = false;
      abortController.current = null;
      toast(i18n.t('chatContextUnavailable'), 'error');
      return { started: false, completed: false, approvalResolved: false };
    }
    if (!approval && !action) {
      setAttachments([]);
      setWritableDirectories([]);
      setFreshContext(false);
    }
    conversationLoadSequence.current += 1;
    const userOrdinal = entries.filter((entry) => entry.kind === 'message' && entry.role === 'user').length;
    const user: MessageEntry = {
      kind: 'message',
      id: uid('user'),
      role: 'user',
      content: message,
      ordinal: userOrdinal,
      attachments: files,
      awaitingAcceptance: true,
    };
    let scopeHydrationNeeded = false;
    const reconcileAccepted = (data: AcceptedMessage) => {
      if (data.revision != null) {
        authoritativeHistory.current = true;
        conversationRevision.current = data.revision;
      }
      if (data.message_id) authoritativeHistory.current = true;
      if (data.message_id) scopeHydrationNeeded = !data.scope || data.revision == null;
      // The server also emits identity for the persisted approval decision.
      // Display it once, with the same identity and scope as history.
      if (approval && (!data.message_id || data.message_kind !== 'approval_decision')) return;
      setEntries((current) => {
        const index = current.findIndex(entry => entry.id === user.id || (entry.kind === 'message' && data.message_id && entry.messageId === data.message_id));
        const found = current[index];
        const previous = found?.kind === 'message' ? found : user;
        const accepted = {
          ...previous,
          messageId: data.message_id ?? previous.messageId,
          messageKind: data.message_kind ?? previous.messageKind,
          scope: data.scope ?? previous.scope,
          awaitingAcceptance: false,
        };
        if (index >= 0) return current.map((entry, i) => i === index ? accepted : entry);
        if (!approval) return current;
        return [...current, accepted];
      });
    };
    let assistantId = uid('assistant');
    if (!approval) setEntries((current) => [...current, user, { kind: 'message', id: assistantId, role: 'assistant', content: '' }]);
    setStreaming(true);
    let completed = false;
    let approvalResolved = false;
    let acceptedId = conversationId;
    let tasksChanged = false;
    let state: 'completed' | 'waiting_input' | 'waiting_approval' | undefined;
    setTaskNotice('');
    let serverAccepted = false;
    let contextRejected = false;
    try {
      for await (const event of aiApi.chat({
        message,
        conversation_id: conversationId,
        run_id: crypto.randomUUID(),
        provider,
        model,
        api_key: requestApiKey,
        context_file: approval || action ? '' : contextFile,
        attached_files: approval ? [] : files,
        editable_files: approval ? [] : files.filter((file) => editableFiles.includes(file)),
        context_version: typeof prepared === 'object' ? prepared.contextVersion : null,
        writable_directories: !approval && !action && allowWriteTools ? writableDirectories : [],
        fresh_context: !approval && !action && freshContext,
        language: language as 'zh-CN' | 'en' | 'fr' | 'ja',
        reply_language: replyLanguage,
        allow_write_tools: allowWriteTools,
        ...(action?.grant ? { task_write_grant: true } : {}),
        ...(intent === 'auto' || action || approval ? {} : { intent }),
        ...(action ? { task_id: action.task.id, task_revision: action.task.revision, task_action: action.kind, selected_target: action.target } : {}),
        ...(approval ? { approval_id: approval.id, approval_decision: approval.decision } : {}),
      }, controller.signal)) {
        if (conversationViewEpoch.current !== viewEpoch) {
          // A commit may have reached the server immediately before the
          // user changed conversations. Reconcile the file, but never apply
          // late chat events to the new conversation.
          if (event.type === 'tool_result') {
            const mutation = committedMutation(event.data);
            if (mutation) onFilesChanged('ai', [mutation]);
          }
          continue;
        }
        if (event.type === 'conversation_id') {
          serverAccepted = true;
          acceptedId = event.data.id;
          setConversationId(event.data.id);
          reconcileAccepted(event.data);
        }
        else if (event.type === 'token') {
          serverAccepted = true;
          queueToken(assistantId, event.data.content);
        } else if (event.type === 'tool_call') {
          serverAccepted = true;
          flushTokenBuffer();
          setEntries((current) => {
            const withoutEmpty = current.filter((entry) => !(entry.id === assistantId && entry.kind === 'message' && !entry.content));
            return [...withoutEmpty, { kind: 'tool', id: uid('tool'), callId: event.data.call_id, name: event.data.name, args: event.data.args ?? {}, result: '', status: 'running' }];
          });
          assistantId = uid('assistant');
          setEntries((current) => [...current, { kind: 'message', id: assistantId, role: 'assistant', content: '' }]);
        } else if (event.type === 'tool_result') {
          serverAccepted = true;
          const mutation = committedMutation(event.data);
          if (mutation) {
            // The event is emitted only after the file operation is persisted.
            // Reconcile against the workspace currently visible at delivery.
            onFilesChanged('ai', [mutation]);
          }
          if (approval && event.data.resolved_approval_id === approval.id && event.data.approval?.status !== 'pending') approvalResolved = true;
          setEntries((current) => {
            const canonical = event.data.resolved_approval_id
              ? current.find((entry): entry is ToolEntry => entry.kind === 'tool' && entry.approval?.id === event.data.resolved_approval_id)
              : undefined;
            if (canonical) {
              return current.filter((entry) => entry.kind !== 'tool' || entry.id === canonical.id || entry.callId !== event.data.call_id)
                .map((entry) => entry.id === canonical.id ? applyToolReceipt(canonical, event.data) : entry);
            }
            return current.map((entry) => entry.kind === 'tool' && entry.callId === event.data.call_id ? applyToolReceipt(entry, event.data) : entry);
          });
        } else if (event.type === 'title_generated') setConversationTitle(event.data.title);
        else if (event.type === 'error') {
          contextRejected = !approval && !serverAccepted && event.data.code === 'document_version_conflict';
          if (contextRejected) {
            toast(event.data.message, 'error');
            continue;
          }
          flushTokenBuffer();
          setEntries((current) => current.map((entry) => entry.id === assistantId && entry.kind === 'message' ? {
            ...entry,
            content: entry.content || event.data.message,
            error: true,
            ...(entry.content ? { errorMessage: event.data.message } : {}),
          } : entry));
        } else if (event.type === 'done') {
          flushTokenBuffer();
          acceptedId = event.data.conversation_id;
          setConversationId(acceptedId);
          reconcileAccepted(event.data);
          completed = true;
          state = event.data.state ?? 'completed';
          tasksChanged = Boolean(event.data.workflow_changed || state !== 'completed' || action || approval);
          if (state === 'waiting_input' && !event.data.workflow_changed) setTaskNotice('proposal_required');
          if (event.data.reason === 'choose_task' || event.data.reason === 'no_pending_task') setTaskNotice(event.data.reason);
        }
      }
      flushTokenBuffer();
      if (completed) setEntries((current) => current.filter((entry) => !(entry.kind === 'message' && entry.role === 'assistant' && !entry.content)));
    } catch (caught) {
      completed = false;
      flushTokenBuffer();
      if (conversationViewEpoch.current !== viewEpoch) return { started: true, completed: false, approvalResolved: false, cancelled: true };
      if (!approval && !serverAccepted && caught instanceof ApiError && caught.code === 'document_version_conflict') {
        contextRejected = true;
        toast(errorMessage(caught), 'error');
      }
      if (caught instanceof ApiError && caught.status === 429) {
        if (!approval && !serverAccepted) contextRejected = true;
        toast(i18n.t('chatRateLimited', { detail: errorMessage(caught) }), 'error');
      }
      if (caught instanceof DOMException && caught.name === 'AbortError') {
        setEntries((current) => current.map((entry) => entry.id === assistantId && entry.kind === 'message' ? { ...entry, stopped: true } : entry));
      } else {
        const messageText = caught instanceof ApiError && caught.status === 429 ? i18n.t('chatRateLimited', { detail: errorMessage(caught) }) : errorMessage(caught);
        setEntries((current) => current.map((entry) => entry.id === assistantId && entry.kind === 'message' ? {
          ...entry,
          content: entry.content || messageText,
          error: true,
          ...(entry.content ? { errorMessage: messageText } : {}),
        } : entry));
      }
    } finally {
      flushTokenBuffer();
      if (!completed && serverAccepted && conversationViewEpoch.current === viewEpoch && authoritativeHistory.current) {
        // The accepted message may have been committed before disconnect.
        // Its acceptance revision is no longer a safe truncation baseline.
        conversationRevision.current = undefined;
        setTaskNotice('refresh_history');
      }
      if (acceptedId && (tasksChanged || (action && !completed) || (serverAccepted && !completed)) && conversationViewEpoch.current === viewEpoch) {
        await refreshTasks(acceptedId, viewEpoch);
      }
      if (completed && scopeHydrationNeeded && acceptedId && conversationViewEpoch.current === viewEpoch) {
        // Oversized scopes can be omitted from the SSE envelope. Hydrate
        // from the authoritative history once instead of presenting a guess.
        await reloadAuthority(acceptedId, viewEpoch);
      }
      setStreaming(false);
      streamInFlight.current = false;
      abortController.current = null;
      if (conversationViewEpoch.current === viewEpoch) {
        setEntries((current) => current.map((entry) => entry.kind === 'tool' && entry.status === 'running' ? { ...entry, status: 'cancelled' } : entry));
      }
    }
    if (conversationViewEpoch.current !== viewEpoch) return { started: true, completed: false, approvalResolved: false, cancelled: true };
    if (contextRejected) {
      setEntries((current) => current.filter((entry) => entry.id !== user.id && entry.id !== assistantId));
      setAttachmentPaths((current) => [...new Set([...files, ...current])]);
      setEditableFiles((current) => [...new Set([...editableFiles, ...current])]);
      setWritableDirectories((current) => [...new Set([...writableDirectories, ...current])]);
      if (freshContext) setFreshContext(true);
      return { started: false, completed: false, approvalResolved: false };
    }
    return { started: true, completed, approvalResolved, state };
  }, [allowWriteTools, beforeSend, contextFile, conversationId, editableFiles, entries, flushTokenBuffer, freshContext, intent, refreshTasks, reloadAuthority, language, replyLanguage, model, onFilesChanged, provider, queueToken, serverKeyConfigured, setAttachments, toast, writableDirectories]);

  const send = useCallback(async (
    text: string,
  ): Promise<{ started: boolean; completed: boolean; cancelled?: boolean }> => {
    const message = text.trim();
    const files = attachments.filter((file) => file !== contextFile);
    const task = continuation(message);
    const outcome = task ? await runRequest({ message, files: [], action: { task, kind: 'resume' } }) : await runRequest({ message, files });
    return { started: outcome.started, completed: outcome.completed, cancelled: outcome.cancelled };
  }, [attachments, contextFile, continuation, runRequest]);

  const actOnTask = (task: PendingTask, kind: 'resume' | 'cancel', target?: string) =>
    runRequest({ message: i18n.t(kind === 'resume' ? 'resumeTask' : 'cancelTask'), files: [], action: { task, kind, target, grant: kind === 'resume' && !target && task.mode !== 'review' && !allowWriteTools } });

  const checkApproval = useCallback(async (entry: ToolEntry): Promise<boolean> => {
    const approval = entry.approval;
    if (!conversationId || !approval || approvalCheckInFlight.current.has(approval.id)) return false;
    approvalCheckInFlight.current.add(approval.id);
    const viewEpoch = conversationViewEpoch.current;
    try {
      const receipt = await aiApi.approval(conversationId, approval.id);
      if (conversationViewEpoch.current !== viewEpoch || receipt.approval?.id !== approval.id) return false;
      setEntries((current) => current.map((candidate) =>
        candidate.kind === 'tool' && candidate.approval?.id === approval.id
          ? applyToolReceipt(candidate, receipt) : candidate));
      const mutation = committedMutation(receipt);
      if (mutation) onFilesChanged('ai', [mutation]);
      if (tasks.some((task) => task.approval_ids.includes(approval.id))) await refreshTasks(conversationId, viewEpoch);
      return true;
    } catch {
      if (conversationViewEpoch.current === viewEpoch) {
        setEntries((current) => current.map((candidate) => candidate.kind === 'tool' && candidate.approval?.id === approval.id
          ? { ...candidate, approval: { ...candidate.approval, status: 'checking' } } : candidate));
      }
      return false;
    } finally {
      approvalCheckInFlight.current.delete(approval.id);
    }
  }, [conversationId, onFilesChanged, refreshTasks, tasks]);

  const resolveApproval = useCallback(async (
    entry: ToolEntry,
    decision: 'approve' | 'deny',
  ): Promise<boolean> => {
    const approval = entry.approval;
    if (!approval || approval.status !== 'pending'
      || approvalInFlight.current.has(approval.id)) return false;
    const viewEpoch = conversationViewEpoch.current;
    approvalInFlight.current.add(approval.id);
    setEntries((current) => current.map((candidate) => candidate.kind === 'tool' && candidate.approval?.id === approval.id
      ? { ...candidate, approval: { ...candidate.approval, status: 'submitting' } }
      : candidate));
    const message = decision === 'approve'
      ? i18n.t('toolApprovalUserApproved', { path: approval.target })
      : i18n.t('toolApprovalUserDenied', { path: approval.target });
    try {
      const outcome = await runRequest({
        message,
        files: [],
        approval: { id: approval.id, decision, target: approval.target },
      });
      if (outcome.approvalResolved) return true;
      if (conversationViewEpoch.current !== viewEpoch) return false;
      await checkApproval(entry);
      return false;
    } finally {
      approvalInFlight.current.delete(approval.id);
    }
  }, [checkApproval, runRequest]);

  const truncate = useCallback(async (entry: MessageEntry, edit: boolean): Promise<string | undefined> => {
    if (streaming || streamInFlight.current || rollbackInFlight.current || entry.messageKind === 'approval_decision') return undefined;
    rollbackInFlight.current = true;
    setRollbackPending(true);
    const viewEpoch = conversationViewEpoch.current;
    try {
      if (conversationId) {
        const revision = conversationRevision.current;
        if (authoritativeHistory.current && (!entry.messageId || revision === undefined)) {
          await reloadAuthority(conversationId, viewEpoch);
          toast(i18n.t('historyChangedRetry'), 'error');
          return undefined;
        }
        const target = entry.messageId && revision !== undefined
          ? { message_id: entry.messageId, expected_revision: revision } : entry.ordinal;
        if (target === undefined) return undefined;
        const outcome = await aiApi.truncate(conversationId, target, edit);
        if (!outcome.committed) {
          toast(outcome.message, 'error');
          return undefined;
        }
        if (conversationViewEpoch.current === viewEpoch) conversationRevision.current = outcome.revision ?? undefined;
      }
      const sameConversationView = conversationViewEpoch.current === viewEpoch;
      if (sameConversationView && conversationId && authoritativeHistory.current) {
        await reloadAuthority(conversationId, viewEpoch);
      } else if (sameConversationView) {
        setEntries((current) => {
          const index = current.findIndex((candidate) => candidate.id === entry.id);
          if (index < 0) return current;
          return current.slice(0, edit ? index : index + 1);
        });
      }
      if (sameConversationView && conversationId && !authoritativeHistory.current) await refreshTasks(conversationId, viewEpoch);
      onFilesChanged('rollback');
      return conversationViewEpoch.current === viewEpoch && edit ? entry.content : undefined;
    } catch (caught) {
      if (caught instanceof ApiError && caught.code === 'conversation_revision_conflict' && conversationId && conversationViewEpoch.current === viewEpoch) {
        await reloadAuthority(conversationId, viewEpoch);
        toast(i18n.t('historyChangedRetry'), 'error');
        return undefined;
      }
      toast(rollbackErrorMessage(caught), 'error');
      return undefined;
    } finally {
      rollbackInFlight.current = false;
      setRollbackPending(false);
    }
  }, [conversationId, onFilesChanged, refreshTasks, reloadAuthority, streaming, toast]);

  const rollbackTool = useCallback(async (entry: ToolEntry): Promise<boolean> => {
    const operationIndex = entry.backupInfo?.operation_index;
    if (streamInFlight.current || rollbackInFlight.current || !entry.backupGroupId || typeof operationIndex !== 'number'
      || !Number.isSafeInteger(operationIndex) || operationIndex < 0) return false;
    rollbackInFlight.current = true;
    setRollbackPending(true);
    const viewEpoch = conversationViewEpoch.current;
    try {
      await aiApi.rollback(entry.backupGroupId, operationIndex);
      if (conversationViewEpoch.current === viewEpoch) {
        setEntries((current) => current.map((candidate) => candidate.id === entry.id && candidate.kind === 'tool' ? { ...candidate, status: 'rolled-back' } : candidate));
        if (conversationId && authoritativeHistory.current) await reloadAuthority(conversationId, viewEpoch);
      }
      onFilesChanged('rollback');
      return true;
    } catch (caught) {
      toast(rollbackErrorMessage(caught), 'error');
      return false;
    } finally {
      rollbackInFlight.current = false;
      setRollbackPending(false);
    }
  }, [conversationId, onFilesChanged, reloadAuthority, toast]);
  const stop = useCallback(() => abortController.current?.abort(), []);

  return {
    entries, conversationId, conversationTitle, provider, setProvider, model, setModel, apiKey, setApiKey, clearApiKey, replyLanguage, setReplyLanguage,
    allowWriteTools, setAllowWriteTools, attachments, setAttachments, editableFiles, toggleAttachmentRole, writableDirectories, setWritableDirectories, freshContext, setFreshContext, streaming, rollbackPending, send, stop,
    tasks, intent, setIntent, taskNotice, actOnTask, canContinueLocally,
    retryTasks: () => { setTaskNotice(''); return refreshTasks(conversationId, conversationViewEpoch.current); },
    retryHistory: () => reloadAuthority(conversationId, conversationViewEpoch.current),
    newChat, loadConversation, cancelHistoryLoad, truncate, rollbackTool, resolveApproval, checkApproval,
  };
}
