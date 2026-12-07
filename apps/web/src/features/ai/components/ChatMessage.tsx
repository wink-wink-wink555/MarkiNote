import { Bot, Pencil, RotateCcw } from 'lucide-react';
import { memo, type CSSProperties } from 'react';
import { useTranslation } from 'react-i18next';
import { basename } from '@/shared/lib/format';
import type { MessageEntry } from '../model/types';
import { ChatMarkdown } from './ChatMarkdown';
import { languages } from '@/shared/i18n';

const offscreenMessageStyle: CSSProperties = {
  contentVisibility: 'auto',
  containIntrinsicSize: 'auto 160px',
};

interface Props {
  entry: MessageEntry;
  showTyping: boolean;
  rollbackDisabled?: boolean;
  onEdit: (entry: MessageEntry) => void;
  onRollback: (entry: MessageEntry) => void;
}

export const ChatMessage = memo(function ChatMessage({ entry, showTyping, rollbackDisabled = false, onEdit, onRollback }: Props) {
  const { t } = useTranslation();
  const scope = entry.scope;
  const approvalDecision = entry.messageKind === 'approval_decision';
  const decisionContent = approvalDecision && scope?.approval_decision && scope.targets?.length
    ? t(scope.approval_decision === 'approve' ? 'toolApprovalUserApproved' : 'toolApprovalUserDenied', { path: scope.targets.join(' · ') })
    : entry.content;
  const policy = scope?.write_policy ?? (scope?.intent === 'ask' ? 'read_only' : scope?.intent === 'review' ? 'review_only' : scope?.write_enabled ? 'authorized' : 'read_only');
  const policyLabel = policy === 'approval_decision' ? 'turnSingleApproval' : policy === 'review_only' ? 'turnReviewOnly' : policy === 'authorized' ? 'turnScopedWrites' : 'turnReadOnly';
  return <article
    className={`chat-message ai-message-item ${entry.role} ${entry.error ? 'error' : ''}`}
    style={offscreenMessageStyle}
    aria-busy={showTyping || undefined}
  >
    {entry.role === 'assistant' && <span className="message-avatar" aria-hidden="true"><Bot size={14} /></span>}
    <div className="message-content">
      {decisionContent ? <ChatMarkdown content={decisionContent} /> : showTyping && <div className="typing" aria-hidden="true">
        <span /><span /><span />
      </div>}
      {entry.errorMessage && <small className="message-error" role="alert">{entry.errorMessage}</small>}
      {entry.attachments?.length ? <div className="message-attachments">
        {entry.attachments.map((file) => <span key={file}>{basename(file)}</span>)}
      </div> : null}
      {entry.role === 'user' && <details className="turn-scope">
        <summary><span>{t('turnScope')}</span>{scope ? ` · ${t(`intent_${scope.intent}`, { defaultValue: t('intent_auto') })} · ${t(policyLabel)}` : entry.awaitingAcceptance ? ` · ${t('scopePending')}` : ''}</summary>
        {scope ? <div>
          {scope.requested_intent && <p>{t('scopeRequested')} · {t(`intent_${scope.requested_intent}`)}</p>}
          <p>{t('scopeEffective')} · {t(`intent_${scope.intent}`, { defaultValue: t('intent_auto') })}</p>
          <p>{t('scopeWritePolicy')} · {t(policyLabel)}</p>
          <p>{t('scopeWriteSwitch')} · {t(scope.write_enabled ? 'scopeWriteOn' : 'scopeWriteOff')}</p>
          {scope.one_time_authorization && <p>{t('scopeOneTime')}</p>}
          {scope.intent_reason && <p>{t('scopeReason')} · {t(`intentReason.${scope.intent_reason}`, { defaultValue: scope.intent_reason })}</p>}
          {scope.reply_language && <p>{t('scopeReplyLanguage')} · {languages.find(item => item.id === scope.reply_language)?.label ?? scope.reply_language}</p>}
          {scope.language && scope.language !== scope.reply_language && <p>{t('scopeInterfaceLanguage')} · {languages.find(item => item.id === scope.language)?.label ?? scope.language}</p>}
          {scope.targets?.length ? <p>{t('toolApprovalTarget')} · {scope.targets.join(' · ')}</p> : null}
          {scope.editable_files.length > 0 && <p>{t('attachmentEditable')} · {scope.editable_files.join(' · ')}</p>}
          {scope.writable_directories.length > 0 && <p>{t('writableDirectories')} · {scope.writable_directories.map(path => `/${path}`).join(' · ')}</p>}
          {scope.fresh_context && <p>{t('freshContext')}</p>}
        </div> : <small>{t(entry.awaitingAcceptance ? 'scopePending' : 'scopeUnknown')}</small>}
      </details>}
      {entry.reasoning && <details><summary>{t('details')}</summary><pre>{entry.reasoning}</pre></details>}
      {entry.stopped && <small className="stopped-label">{t('stopped')}</small>}
      {approvalDecision && <small>{t('approvalDecision')}</small>}
      {entry.role === 'user' && !approvalDecision && !entry.awaitingAcceptance && <div className="modal-actions ai-message-actions">
        <button type="button" className="icon-button ai-message-action-button" disabled={rollbackDisabled} aria-busy={rollbackDisabled || undefined} aria-label={t('editMessage')} title={t('editMessage')} onClick={() => onEdit(entry)}><Pencil size={14} aria-hidden="true" /></button>
        <button type="button" className="icon-button ai-message-action-button ai-message-rollback-button" disabled={rollbackDisabled} aria-busy={rollbackDisabled || undefined} aria-label={t('rollbackMessage')} title={t('rollbackMessage')} onClick={() => {
          if (window.confirm(t('rollbackConfirm'))) onRollback(entry);
        }}><RotateCcw size={14} aria-hidden="true" /></button>
      </div>}
    </div>
  </article>;
});
