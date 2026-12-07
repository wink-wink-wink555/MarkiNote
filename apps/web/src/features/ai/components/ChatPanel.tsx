import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowLeft, Bot, Check, ChevronDown, History, KeyRound, MessageSquarePlus, MoreHorizontal, Paperclip, Send, Settings2, ShieldCheck, Square, X } from 'lucide-react';
import { type FormEvent, type KeyboardEvent as ReactKeyboardEvent, type RefObject, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { errorMessage, type DocumentMutation } from '@/shared/api';
import { basename } from '@/shared/lib/format';
import { DropdownMenu } from '@/shared/ui/DropdownMenu';
import { aiApi } from '../api/aiApi';
import { useAiChat, type PrepareChatContext } from '../model/useAiChat';
import { languages } from '@/shared/i18n';
import type { ChatEntry, MessageEntry, ToolEntry } from '../model/types';
import { AttachmentPicker } from './AttachmentPicker';
import { ChatMessage } from './ChatMessage';
import { HistoryPanel } from './HistoryPanel';
import { PendingTasks } from './PendingTasks';
import { ToolCard } from './ToolCard';
import { WritableDirectoryPicker } from './WritableDirectoryPicker';

interface Props {
  open: boolean;
  onActivityChange?: (active: boolean) => void;
  active?: boolean;
  onClose: () => void;
  contextFile: string;
  language: string;
  onFilesChanged: (source: 'ai' | 'rollback', mutations?: DocumentMutation[]) => void;
  beforeSend?: PrepareChatContext;
}

function groupReads(entries: ChatEntry[]): (ChatEntry | ToolEntry[])[] {
  const groups: (ChatEntry | ToolEntry[])[] = [];
  let reads: ToolEntry[] = [];
  const flush = () => {
    if (reads.length) groups.push(reads.length === 1 ? reads[0]! : reads);
    reads = [];
  };
  for (const entry of entries) {
    if (entry.kind === 'tool' && entry.name === 'read_file' && entry.status === 'done' && !entry.approval) reads.push(entry);
    else { flush(); groups.push(entry); }
  }
  flush();
  return groups;
}

const BOTTOM_FOLLOW_THRESHOLD = 96;
const COMPOSER_FALLBACK_MAX_HEIGHT = 136;

type KeyStatus = {
  kind: 'success' | 'error';
  message: string;
} | null;

function focusSoon(ref: RefObject<HTMLElement | null>): void {
  window.setTimeout(() => ref.current?.focus(), 0);
}

export function ChatPanel({ open, onActivityChange, active = open, onClose, contextFile, language, onFilesChanged, beforeSend }: Props) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const providers = useQuery({
    queryKey: ['ai-providers'],
    queryFn: aiApi.providers,
    enabled: active,
    staleTime: 60 * 60_000,
  });
  const serverKeyConfigured = providers.data?.serverKeyConfigured ?? false;
  const [dismissedContextFile, setDismissedContextFile] = useState('');
  const requestContextFile = contextFile && dismissedContextFile !== contextFile ? contextFile : '';
  const chat = useAiChat({ contextFile: requestContextFile, language, serverKeyConfigured, onFilesChanged, beforeSend });
  const {
    allowWriteTools,
    clearApiKey,
    loadConversation,
    cancelHistoryLoad,
    model: selectedModel,
    provider: selectedProviderId,
    rollbackPending,
    rollbackTool,
    setAllowWriteTools,
    setModel,
    setProvider,
    truncate,
  } = chat;
  const [input, setInput] = useState('');
  const [view, setView] = useState<'chat' | 'settings' | 'history'>('chat');
  const historyOpen = view === 'history';
  const settingsOpen = view === 'settings';
  const directoryTrigger = useRef<HTMLButtonElement>(null);
  const backButton = useRef<HTMLButtonElement>(null);
  const returnTo = useRef<HTMLElement | null>(null);
  const historySelection = useRef(0);
  const [loadingHistory, setLoadingHistory] = useState(false);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [directoryPickerOpen, setDirectoryPickerOpen] = useState(false);
  const [keyStatus, setKeyStatus] = useState<KeyStatus>(null);
  const [validating, setValidating] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const messages = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const moreTrigger = useRef<HTMLButtonElement>(null);
  const pickerTrigger = useRef<HTMLButtonElement | null>(null);
  const composing = useRef(false);
  const followLatest = useRef(true);

  const maxAttachments = providers.data?.limits.max_attachment_files ?? 5;
  const maxMessageChars = providers.data?.limits.max_message_chars;
  const providerEntries = Object.entries(providers.data?.providers ?? {});
  const selectedProvider = providers.data?.providers[chat.provider];
  const keyAvailable = Boolean(chat.apiKey || serverKeyConfigured);
  const messageTooLong = maxMessageChars !== undefined && Array.from(input.trim()).length > maxMessageChars;
  const canSubmit = Boolean(active && input.trim() && !messageTooLong && chat.provider && chat.model && !providers.isPending && !providers.isError && !rollbackPending && !submitting && chat.taskNotice !== 'refresh_history');

  useEffect(() => {
    if (!providers.data) return;
    const first = Object.keys(providers.data.providers)[0];
    if (!first) return;
    const provider = providers.data.providers[selectedProviderId] ? selectedProviderId : first;
    const models = providers.data.providers[provider]?.models ?? [];
    const model = models.some((candidate) => candidate.id === selectedModel) ? selectedModel : models[0]?.id ?? '';
    if (provider !== selectedProviderId) setProvider(provider);
    if (model !== selectedModel) setModel(model);
  }, [providers.data, selectedModel, selectedProviderId, setModel, setProvider]);

  useEffect(() => { onActivityChange?.(chat.streaming); }, [chat.streaming, onActivityChange]);
  useEffect(() => {
    if (active) return;
    setPickerOpen(false);
    setDirectoryPickerOpen(false);
  }, [active]);

  useLayoutEffect(() => {
    const field = composer.current;
    if (!field) return;
    field.style.height = 'auto';
    const configuredMaxHeight = Number.parseFloat(window.getComputedStyle(field).maxHeight);
    const maxHeight = Number.isFinite(configuredMaxHeight) && configuredMaxHeight > 0
      ? configuredMaxHeight
      : COMPOSER_FALLBACK_MAX_HEIGHT;
    if (field.scrollHeight <= 0) return;
    field.style.height = `${Math.min(field.scrollHeight, maxHeight)}px`;
    field.style.overflowY = field.scrollHeight > maxHeight ? 'auto' : 'hidden';
  }, [active, view, input]);

  useEffect(() => {
    if (!active || view !== 'chat' || !followLatest.current) return undefined;
    const frame = window.requestAnimationFrame(() => {
      const container = messages.current;
      if (container) container.scrollTop = container.scrollHeight;
    });
    return () => window.cancelAnimationFrame(frame);
  }, [active, view, chat.entries, chat.streaming]);

  const focusComposer = useCallback(() => focusSoon(composer), []);
  const openPicker = useCallback((trigger: HTMLButtonElement) => {
    pickerTrigger.current = trigger;
    setPickerOpen(true);
  }, []);
  const closePicker = useCallback(() => {
    setPickerOpen(false);
    focusSoon(pickerTrigger);
  }, []);
  const backToChat = useCallback(() => {
    historySelection.current += 1;
    cancelHistoryLoad();
    setLoadingHistory(false);
    setView('chat');
    window.setTimeout(() => (returnTo.current?.isConnected ? returnTo.current : moreTrigger.current)?.focus(), 0);
  }, [cancelHistoryLoad]);
  const closePanel = useCallback(() => {
    onClose();
    window.setTimeout(() => document.querySelector<HTMLElement>('[aria-controls="ai-panel"]')?.focus(), 0);
  }, [onClose]);
  const openView = useCallback((next: 'settings' | 'history', trigger?: HTMLElement) => {
    const focused = document.activeElement;
    returnTo.current = trigger ?? (focused instanceof HTMLElement && focused !== document.body ? focused : moreTrigger.current);
    setView(next);
    focusSoon(backButton);
  }, []);
  const showSettings = useCallback((trigger?: HTMLElement) => openView('settings', trigger), [openView]);
  useEffect(() => {
    if (!active || view === 'chat') return;
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.defaultPrevented || document.querySelector('.modal-backdrop, .menu-popover-portal')) return;
      if (!document.getElementById('ai-panel')?.contains(document.activeElement)) return;
      event.preventDefault();
      event.stopPropagation();
      backToChat();
    };
    document.addEventListener('keydown', escape, true);
    return () => document.removeEventListener('keydown', escape, true);
  }, [active, backToChat, view]);
  const editMessage = useCallback(async (entry: MessageEntry) => {
    if (!window.confirm(t('editConfirm'))) return;
    const text = await truncate(entry, true);
    if (text !== undefined) {
      setInput(text);
      focusComposer();
    }
  }, [focusComposer, t, truncate]);
  const rollbackMessage = useCallback((entry: MessageEntry) => {
    void truncate(entry, false);
  }, [truncate]);

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!active || chat.streaming || submitting) return;
    if (!keyAvailable && !chat.canContinueLocally(input)) {
      showSettings();
      window.setTimeout(() => document.querySelector<HTMLInputElement>('#ai-api-key')?.focus(), 0);
      return;
    }
    if (!canSubmit) return;
    const text = input.trim();
    followLatest.current = true;
    // Release the composer as soon as this request is accepted locally so the
    // user can prepare their next message while the stream is still active.
    setInput('');
    setSubmitting(true);
    try {
      const outcome = await chat.send(text);
      if (!outcome.started && !outcome.cancelled) {
        setInput((current) => current || text);
      } else if (outcome.completed) {
        await queryClient.invalidateQueries({ queryKey: ['ai-conversations'] });
      }
    } finally {
      setSubmitting(false);
    }
  };
  const handleComposerKeyDown = (event: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== 'Enter' || event.shiftKey) return;
    if (composing.current || event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
    if (chat.streaming) return;
    event.preventDefault();
    event.currentTarget.form?.requestSubmit();
  };
  const validate = async () => {
    if (!chat.apiKey || !chat.provider) return;
    setValidating(true);
    setKeyStatus(null);
    try {
      const result = await aiApi.validateKey(chat.provider, chat.apiKey);
      setKeyStatus({ kind: result.success ? 'success' : 'error', message: result.message });
    } catch (error) {
      setKeyStatus({ kind: 'error', message: errorMessage(error) });
    } finally {
      setValidating(false);
    }
  };

  if (!open) return null;
  return <aside id="ai-panel" className="ai-panel" aria-label={t('ai')} aria-busy={providers.isPending}>
    <header className="ai-header">
      {view === 'chat' ? <>
      <div className="ai-title">
        <span className="ai-logo" aria-hidden="true"><Bot size={18} /></span>
        <div>
          <h2>{t('ai')}</h2>
          {(chat.streaming || chat.conversationTitle) && <small
            role={chat.streaming ? 'status' : undefined}
            aria-live={chat.streaming ? 'polite' : undefined}
            aria-atomic={chat.streaming || undefined}
          >{chat.streaming ? t('thinking') : chat.conversationTitle}</small>}
        </div>
      </div>
      <div className="ai-header-actions">
        <button className="icon-button" disabled={chat.streaming || rollbackPending} onClick={() => {
          chat.newChat();
          setDismissedContextFile('');
          setView('chat');
          followLatest.current = true;
          focusComposer();
        }} aria-label={t('newChat')} title={t('newChat')}><MessageSquarePlus size={17} aria-hidden="true" /></button>
        <DropdownMenu
          align="end"
          label={t('aiMoreActions')}
          buttonRef={moreTrigger}
          trigger={<MoreHorizontal size={18} aria-hidden="true" />}
          triggerClassName={`icon-button ${historyOpen || settingsOpen ? 'active' : ''}`}
          items={[
            {
              id: 'history',
              label: t('history'),
              icon: <History size={16} />,
              onSelect: () => openView('history'),
            },
            {
              id: 'settings',
              label: t('aiSettings'),
              icon: <Settings2 size={16} />,
              onSelect: showSettings,
            },
          ]}
        />
        <button className="icon-button" onClick={closePanel} aria-label={t('collapseAi')} title={t('collapseAi')}><X size={18} aria-hidden="true" /></button>
      </div></> : <>
        <div className="ai-subtitle"><button ref={backButton} className="icon-button" onClick={backToChat} aria-label={t('back')}><ArrowLeft size={17} /></button>
          <h2>{t(settingsOpen ? 'aiSettings' : 'history')}</h2></div>
        <button className="icon-button" onClick={backToChat} aria-label={`${t('close')}: ${t(settingsOpen ? 'aiSettings' : 'history')}`}><X size={18} /></button>
      </>}
    </header>
    {providers.isPending && <div className="ai-panel-loading" role="status">{t('loading')}</div>}
    {providers.isError && <div className="ai-panel-loading error" role="alert">
      <span>{errorMessage(providers.error)}</span>
      <button type="button" className="button button-small" onClick={() => void providers.refetch()}>{t('retry')}</button>
    </div>}

    {historyOpen && <HistoryPanel
      busy={chat.streaming}
      loadingSelection={loadingHistory}
      onLoad={async (id) => {
        const selection = ++historySelection.current;
        setLoadingHistory(true);
        const loaded = await loadConversation(id);
        if (selection !== historySelection.current) return;
        setLoadingHistory(false);
        if (!loaded) return;
        setView('chat');
        followLatest.current = true;
        focusComposer();
      }}
      activeId={chat.conversationId}
      onDeletedActive={chat.newChat}
    />}
      {settingsOpen && <section id="ai-settings-panel" className="ai-settings-panel" aria-label={t('aiSettings')}>
        <div className="settings-grid">
          <label>{t('provider')}<select name="markinote-ai-provider" value={chat.provider} onChange={(event) => {
            const id = event.target.value;
            chat.setProvider(id);
            chat.setModel(providers.data?.providers[id]?.models[0]?.id ?? '');
            setKeyStatus(null);
          }}>{providerEntries.map(([id, provider]) => <option value={id} key={id}>{provider.name}</option>)}</select></label>
          <label>{t('model')}<select name="markinote-ai-model" value={chat.model} onChange={(event) => chat.setModel(event.target.value)}>
            {selectedProvider?.models.map((model) => <option value={model.id} key={model.id}>{model.name}</option>)}
          </select></label>
          <label>{t('replyLanguage')}<select name="markinote-ai-reply-language" aria-label={t('replyLanguage')} value={chat.replyLanguage} onChange={event => chat.setReplyLanguage(event.target.value as typeof chat.replyLanguage)} aria-describedby="ai-reply-language-help">
            <option value="auto">{t('replyLanguageAuto')}</option>
            <option value="interface">{t('replyLanguageInterface')}</option>
            {languages.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
          </select><small id="ai-reply-language-help">{t('replyLanguageHint')}</small></label>
        </div>
        <div className="api-key-setting">
          <label htmlFor="ai-api-key">{t('apiKey')}</label>
          <div className="key-input">
            <KeyRound size={15} aria-hidden="true" />
            <input id="ai-api-key" name="markinote-ai-api-key" type="password" autoComplete="off" autoCapitalize="none" spellCheck={false} value={chat.apiKey} aria-invalid={keyStatus?.kind === 'error' || undefined} aria-describedby={`ai-api-key-help${keyStatus ? ' ai-api-key-status' : ''}`} onChange={(event) => {
              chat.setApiKey(event.target.value);
              setKeyStatus(null);
            }} placeholder="sk-…" />
            <button type="button" className="icon-button" disabled={!chat.apiKey} aria-label={t('clearApiKey')} title={t('clearApiKey')} onClick={() => {
              clearApiKey();
              setKeyStatus(null);
            }}><X size={15} aria-hidden="true" /></button>
            <button type="button" className="button button-small" disabled={!chat.apiKey || validating} onClick={() => void validate()}>
              {validating ? t('validating') : t('validate')}
            </button>
          </div>
          <small id="ai-api-key-help">{chat.apiKey ? t('apiKeyMemory') : serverKeyConfigured ? t('serverApiKey') : t('apiKeyMemory')}</small>
        </div>
        {keyStatus && <div id="ai-api-key-status" className={`key-status ${keyStatus.kind === 'error' ? 'danger' : ''}`} role={keyStatus.kind === 'error' ? 'alert' : 'status'} aria-live={keyStatus.kind === 'error' ? 'assertive' : 'polite'} aria-atomic="true">{keyStatus.message}</div>}
        <label className="toggle-row"><input name="markinote-ai-write-tools" type="checkbox" checked={allowWriteTools} onChange={(event) => setAllowWriteTools(event.target.checked)} /><span><strong>{t('writeTools')}</strong><small>{t('writeToolsHint')}</small></span></label>
        {allowWriteTools && <button type="button" className="button" ref={directoryTrigger} onClick={() => setDirectoryPickerOpen(true)}>{t('chooseWritableDirectories')}</button>}
      </section>}

    <div className="ai-chat-page" hidden={view !== 'chat'}>
      {chat.taskNotice && <div className="workflow-notice" role="status">{t(`wf_${chat.taskNotice}`)}
        {chat.taskNotice === 'refresh_tasks' && <button className="button button-small" onClick={() => void chat.retryTasks()}>{t('retry')}</button>}
        {chat.taskNotice === 'refresh_history' && <button className="button button-small" disabled={chat.streaming || rollbackPending} onClick={() => void chat.retryHistory()}>{t('retry')}</button>}
      </div>}
      <PendingTasks tasks={chat.tasks ?? []} writeEnabled={allowWriteTools} reload={() => loadConversation(chat.conversationId)} disabled={chat.streaming || rollbackPending || chat.taskNotice === 'refresh_history'} onAct={(task, kind, target) => {
        if (kind === 'resume' && !keyAvailable) {
          showSettings();
          window.setTimeout(() => document.querySelector<HTMLInputElement>('#ai-api-key')?.focus(), 0);
          return;
        }
        void chat.actOnTask(task, kind, target).then(() => queryClient.invalidateQueries({ queryKey: ['ai-conversations'] }));
      }} />
      <div
        id="ai-message-log"
        ref={messages}
        className="ai-messages"
        role="log"
        aria-label={t('ai')}
        aria-live="polite"
        aria-relevant="additions text"
        aria-busy={chat.streaming}
        onScroll={(event) => {
          const container = event.currentTarget;
          followLatest.current = container.scrollHeight - container.scrollTop - container.clientHeight <= BOTTOM_FOLLOW_THRESHOLD;
        }}
      >
        {chat.entries.length === 0 && <div className="ai-welcome ai-welcome-compact">
          <div className="ai-welcome-copy">
            <span className="ai-logo" aria-hidden="true"><Bot size={18} /></span>
            <div><h3>{t('aiWelcomeTitle')}</h3><p>{t('aiWelcomeBody')}</p></div>
          </div>
          <div className="ai-welcome-actions">
            <button type="button" className="button" onClick={(event) => openPicker(event.currentTarget)} aria-haspopup="dialog" aria-expanded={pickerOpen}><Paperclip size={15} />{t('attach')}</button>
          </div>
        </div>}
        {groupReads(chat.entries).map((entry) => Array.isArray(entry)
          ? <details className="read-activity" key={entry[0]!.id}>
              <summary>{t('readGroup', { count: entry.length })}</summary>
              {entry.map(read => <ToolCard key={read.id} entry={read} onRollback={rollbackTool} />)}
            </details>
          : entry.kind === 'tool' ? <ToolCard
              key={entry.id}
              entry={entry}
              conversationId={chat.conversationId}
              onRollback={rollbackTool}
              rollbackDisabled={rollbackPending || chat.streaming}
              onResolveApproval={chat.resolveApproval}
              onCheckApproval={chat.checkApproval}
              onClarify={(code) => {
                if (code === 'write_permission_required') showSettings();
                else setPickerOpen(true);
              }}
              approvalDisabled={rollbackPending || chat.streaming}
            />
          : <ChatMessage
              key={entry.id}
              entry={entry}
              showTyping={chat.streaming && entry.role === 'assistant' && !entry.content}
              rollbackDisabled={rollbackPending || chat.streaming}
              onEdit={editMessage}
              onRollback={rollbackMessage}
            />)}
      </div>

      <div className="ai-composer">
        {allowWriteTools && chat.writableDirectories.length > 0 && <div className="attachment-chips" aria-label={t('writableDirectories')}>{chat.writableDirectories.map((path) => <span key={path} className="attachment-chip context" title={path}>{`/${path || t('root')}`}<button type="button" aria-label={`${t('remove')}: /${path || t('root')}`} onClick={() => chat.setWritableDirectories((current) => current.filter((value) => value !== path))}><X size={13} aria-hidden="true" /></button></span>)}</div>}
        <div className="composer-controls">
          <select className="intent-select" aria-label={t('chatIntent')} aria-describedby="ai-mode-hint" value={chat.intent} onChange={e => chat.setIntent(e.target.value as typeof chat.intent)}>
            {(['auto','ask','edit','review'] as const).map(value => <option key={value} value={value}>{t(`intent_${value}`)}</option>)}
          </select>
          {chat.conversationId && <DropdownMenu align="end" label={t('chatContext')} triggerClassName={`button button-small context-trigger ${chat.freshContext ? 'active' : ''}`}
            trigger={<>{t(chat.freshContext ? 'freshContext' : 'chatContext')}<ChevronDown size={13} /></>}
            items={[{ id: 'fresh', checked: chat.freshContext, label: t('freshContext'), icon: chat.freshContext ? <Check size={15} aria-hidden="true" /> : undefined, onSelect: () => chat.setFreshContext(!chat.freshContext) }]} />}
          <button type="button" className="button button-small composer-permission" title={t('writeToolsHint')} onClick={event => showSettings(event.currentTarget)}><ShieldCheck size={13} aria-hidden="true" />{t(chat.intent === 'ask' ? 'turnReadOnly' : chat.intent === 'review' ? 'turnReviewOnly' : allowWriteTools ? 'turnScopedWrites' : chat.intent === 'edit' ? 'turnPermissionRequired' : 'chatReadOnly')}</button>
        </div>
        <p className="ai-mode-hint" id="ai-mode-hint">{t(`modeHint_${chat.intent}`)} <span className="mode-persistence-hint">{t('modeHintPersistent')}</span></p>
        {requestContextFile || chat.attachments.length ? <div className="attachment-chips">
          {requestContextFile && <span className="attachment-chip context">
            {t('currentContext', { name: basename(requestContextFile) })}
            <button type="button" aria-label={`${t('remove')}: ${basename(requestContextFile)}`} onClick={() => setDismissedContextFile(requestContextFile)}><X size={13} aria-hidden="true" /></button>
          </span>}
          {chat.attachments.map((file) => <span className="attachment-chip attachment-role-chip" key={file} title={file}>{basename(file)}<button type="button" className="attachment-role-toggle" aria-label={`${t('attachmentEditable')}: ${file}`} aria-pressed={chat.editableFiles.includes(file)} onClick={() => chat.toggleAttachmentRole(file)}>{t(chat.editableFiles.includes(file) ? 'attachmentEditable' : 'attachmentReference')}</button><button type="button" aria-label={`${t('remove')}: ${basename(file)}`} onClick={() => chat.setAttachments(chat.attachments.filter((item) => item !== file))}><X size={13} aria-hidden="true" /></button></span>)}
        </div> : null}
        <form onSubmit={submit} aria-label={t('messageLabel')}>
          <button
            type="button"
            className="icon-button"
            onClick={(event) => openPicker(event.currentTarget)}
            aria-label={t('attach')}
            aria-haspopup="dialog"
            aria-expanded={pickerOpen}
          ><Paperclip size={18} aria-hidden="true" /></button>
          <textarea
            ref={composer}
            id="ai-composer-input"
            className="ai-composer-field"
            name="markinote-ai-message"
            rows={1}
            value={input}
            onChange={(event) => setInput(event.target.value)}
            onCompositionStart={() => { composing.current = true; }}
            onCompositionEnd={() => { composing.current = false; }}
            onKeyDown={handleComposerKeyDown}
            placeholder={t('messagePlaceholder')}
            aria-label={t('messageLabel')}
            aria-describedby="ai-composer-meta"
          />
          <button
            type={chat.streaming ? 'button' : 'submit'}
            onClick={chat.streaming ? chat.stop : undefined}
            className="send-button"
            disabled={!chat.streaming && !canSubmit}
            aria-busy={submitting || undefined}
            aria-label={chat.streaming ? t('stop') : t('send')}
            aria-controls="ai-message-log"
          >{chat.streaming ? <Square size={15} fill="currentColor" aria-hidden="true" /> : <Send size={17} aria-hidden="true" />}</button>
        </form>
        <div id="ai-composer-meta" className="composer-meta">
          {messageTooLong && <span role="alert">{t('chatMessageTooLong', { count: maxMessageChars })}</span>}
        </div>
      </div>
    </div>
      {pickerOpen && <AttachmentPicker
        open
        selected={chat.attachments}
        reserved={requestContextFile ? [requestContextFile] : []}
        limit={maxAttachments}
        onChange={chat.setAttachments}
        onClose={closePicker}
      />}
      {directoryPickerOpen && <WritableDirectoryPicker selected={chat.writableDirectories} onChange={chat.setWritableDirectories} onClose={() => { setDirectoryPickerOpen(false); focusSoon(directoryTrigger); }} />}
  </aside>;
}
