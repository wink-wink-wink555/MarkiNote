import DOMPurify from 'dompurify';
import { marked } from 'marked';
import { memo, useLayoutEffect, useMemo, useRef } from 'react';
import { useTranslation } from 'react-i18next';

function enhanceChatMarkdown(html: string): string {
  const template = document.createElement('template');
  template.innerHTML = html;

  for (const table of template.content.querySelectorAll('table')) {
    if (table.parentElement?.classList.contains('chat-table-scroll')) continue;
    const wrapper = document.createElement('div');
    wrapper.className = 'chat-table-scroll';
    table.before(wrapper);
    wrapper.append(table);
  }

  for (const image of template.content.querySelectorAll('img')) {
    image.setAttribute('loading', 'lazy');
    image.setAttribute('decoding', 'async');
  }

  for (const code of template.content.querySelectorAll<HTMLElement>('pre > code')) {
    const languageClass = [...code.classList].find((className) => className.startsWith('language-'));
    const language = (languageClass?.slice('language-'.length) || 'text')
      .replace(/[^a-z0-9_+#.-]/gi, '')
      .slice(0, 24);
    const pre = code.parentElement;
    if (!pre) continue;
    pre.classList.add('chat-code-block');
    pre.dataset.language = language || 'text';
  }

  return template.innerHTML;
}

export const ChatMarkdown = memo(function ChatMarkdown({ content }: { content: string }) {
  const { t } = useTranslation();
  const root = useRef<HTMLDivElement>(null);
  const html = useMemo(() => enhanceChatMarkdown(
    DOMPurify.sanitize(marked.parse(content, { async: false, breaks: true })),
  ), [content]);
  useLayoutEffect(() => {
    const container = root.current;
    if (!container) return;
    const regions = container.querySelectorAll<HTMLElement>('pre.chat-code-block, .chat-table-scroll');
    if (!regions.length) return;
    const update = () => regions.forEach(region => {
      if (region.clientWidth && (region.scrollWidth > region.clientWidth + 1 || region.scrollHeight > region.clientHeight + 1)) {
        region.tabIndex = 0;
        region.setAttribute('role', 'region');
        region.setAttribute('aria-label', t(region.tagName === 'PRE' ? 'scrollCode' : 'scrollTable'));
      } else {
        region.removeAttribute('tabindex');
        region.removeAttribute('role');
        region.removeAttribute('aria-label');
      }
    });
    update();
    const observer = typeof ResizeObserver === 'undefined' ? undefined : new ResizeObserver(update);
    regions.forEach(region => observer?.observe(region));
    return () => observer?.disconnect();
  }, [html, t]);
  return <div ref={root} className="chat-markdown" dangerouslySetInnerHTML={{ __html: html }} />;
});
