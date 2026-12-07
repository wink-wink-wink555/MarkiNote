import { expect, test, type Page } from '@playwright/test';
import { createHash } from 'node:crypto';

// The isolated container runner supplies a real API and an in-network
// deterministic provider. Ordinary mocked browser tests do not run this case.
test.skip(process.env.MARKINOTE_REAL_WORKFLOW !== '1', 'requires isolated real API and provider fixture');
test.setTimeout(90_000);

async function read(page: Page, path: string) {
  const response = await page.request.get('/api/v1/documents/content', { params: { path } });
  expect(response.ok()).toBeTruthy();
  return response.json() as Promise<{ content: string; version: string }>;
}

async function setLocale(page: Page, language: 'en' | 'zh-CN' = 'en') {
  await page.goto('/');
  await page.evaluate(locale => localStorage.setItem('markinote.preferences.v2', JSON.stringify({
    version: 2, readingGeometryVersion: 2, theme: 'light', language: locale,
    sidebarOpen: true, aiOpen: false, sidebarWidth: 310, aiWidth: 390,
  })), language);
  await page.reload();
}

async function openSource(page: Page, path: string) {
  await page.getByText(path, { exact: true }).click();
  await page.getByRole('button', { name: 'Source', exact: true }).click();
  await expect(page.locator('.cm-content')).toBeVisible();
}

test('real gateway preserves concurrent editor drafts and executes a reviewed Agent proposal', async ({ page, browser }) => {
  const suffix = Date.now().toString(36);
  const current = `fixture-editor-${suffix}.md`;
  const outside = `fixture-approval-${suffix}.md`;
  const third = `fixture-other-${suffix}.md`;
  for (const path of [current, outside, third]) {
    const response = await page.request.post('/api/v1/documents/files', {
      data: { path: '', name: path, content: path === current ? 'original draft\n' + 'line text\n'.repeat(160) : 'original draft' },
    });
    expect(response.ok()).toBeTruthy();
  }
  const representation = await page.request.get('/api/v1/documents/content', {
    params: { path: current }, headers: { 'Accept-Encoding': 'gzip' },
  });
  expect(representation.ok()).toBeTruthy();
  const tag = representation.headers()['etag'];
  expect(tag).toBe(`"${createHash('sha256').update(await representation.body()).digest('hex')}"`);
  expect(representation.headers()['content-encoding']).toBeUndefined();
  const unchanged = await page.request.get('/api/v1/documents/content', {
    params: { path: current }, headers: { 'If-None-Match': tag },
  });
  expect(unchanged.status()).toBe(304);
  const unconditional = await page.request.put('/api/v1/documents/content', {
    params: { path: current }, data: { content: 'unconditional write' },
  });
  expect(unconditional.status()).toBe(428);
  const secondContext = await browser.newContext({ baseURL: process.env.MARKINOTE_E2E_BASE_URL });
  try {
    const other = await secondContext.newPage();
    await Promise.all([setLocale(page), setLocale(other)]);
    await Promise.all([openSource(page, current), openSource(other, current)]);
    await expect(other.locator('.cm-content')).toContainText('original draft');
    const baseline = await read(page, current);
    await other.locator('.cm-content').click();
    await other.keyboard.press('ControlOrMeta+A');
    await other.keyboard.insertText('local draft');
    // Submit the other editor's version before the debounced local save.
    const saved = await page.request.put('/api/v1/documents/content', {
      params: { path: current }, data: { content: 'disk draft', expectedVersion: baseline.version },
    });
    expect(saved.ok()).toBeTruthy();
    await expect(other.getByText('Compare versions and merge', { exact: true })).toBeVisible();
    expect((await read(page, current)).content).toBe('disk draft');
    const compare = other.getByText('Compare versions and merge', { exact: true });
    await compare.click();
    const merge = other.getByRole('textbox', { name: 'Local draft / merged version' });
    // The details element may already be open. Ensure the editor is visible.
    if (!await merge.isVisible()) await compare.click();
    await expect(merge).toHaveValue('local draft');
    await merge.fill('merged draft');
    await other.getByRole('button', { name: 'Save reviewed draft' }).click();
    await expect.poll(async () => (await read(page, current)).content).toBe('merged draft');
    await expect(page.locator('.cm-content')).toContainText('merged draft', { timeout: 15_000 });

    await page.getByRole('button', { name: 'AI assistant', exact: true }).click();
    await page.getByPlaceholder(/Ask about docs/).fill(`Fixture proposal: ${outside} — edit this file.`);
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(page.getByText('This task needs write permission')).toBeVisible();
    const priorCurrent = await read(page, current);
    const priorThird = await read(page, third);
    await page.locator('.file-row-main').filter({ hasText: third }).click();
    await page.getByRole('button', { name: 'Enable writing for this task and review' }).click();
    const approval = page.getByRole('region', { name: 'Confirm editing scope' });
    await expect(approval).toContainText(outside);
    expect((await read(page, outside)).content).toBe('original draft');
    await expect(page.locator('.composer-permission')).toHaveText('Read-only chat');
    const id = await approval.getAttribute('id');
    await page.getByPlaceholder(/Ask about docs/).fill('Continue');
    await page.getByRole('button', { name: 'Send', exact: true }).click();
    await expect(page.getByRole('button', { name: 'Allow and edit' })).toBeEnabled();
    await expect(approval).toHaveCount(1);
    expect(await approval.getAttribute('id')).toBe(id);
    await approval.getByRole('button', { name: 'Allow and edit' }).click();
    await expect.poll(async () => (await read(page, outside)).content).toBe('reviewed fixture edit');
    // Reopen history as soon as the actual commit is visible, without
    // depending on delivery of the stream's final frame.
    await page.reload();
    const toggle = page.getByRole('button', { name: 'AI assistant', exact: true });
    if (await toggle.getAttribute('aria-expanded') !== 'true') await toggle.click();
    await page.getByRole('button', { name: 'More AI actions' }).click();
    await page.getByRole('menuitem', { name: 'History' }).click();
    await page.getByRole('button', { name: /Fixture proposal:/ }).click();
    const restored = page.locator('.tool-approval-panel.approval-approved');
    await expect(restored).toHaveCount(1);
    await expect(restored).toContainText(outside);
    await expect(restored.getByRole('button', { name: 'Allow and edit' })).toHaveCount(0);
    expect((await read(page, outside)).content).toBe('reviewed fixture edit');
    expect(await read(page, current)).toEqual(priorCurrent);
    expect(await read(page, third)).toEqual(priorThird);
    const committedCard = page.locator('.tool-card').filter({ has: restored });
    const rollback = committedCard.getByRole('button', { name: 'Roll back operation' });
    if (!await rollback.isVisible()) await committedCard.locator('.tool-card-header').click();
    page.once('dialog', (dialog) => void dialog.accept());
    await rollback.click();
    await expect.poll(async () => (await read(page, outside)).content).toBe('original draft');
    await expect(page.locator('.tool-approval-panel.approval-rolled-back')).toContainText('Rolled back');
    await page.reload();
    if (await toggle.getAttribute('aria-expanded') !== 'true') await toggle.click();
    await page.getByRole('button', { name: 'More AI actions' }).click();
    await page.getByRole('menuitem', { name: 'History' }).click();
    await page.getByRole('button', { name: /Fixture proposal:/ }).click();
    const rolledBack = page.locator('.tool-approval-panel.approval-rolled-back');
    await expect(rolledBack).toContainText('Rolled back');
    await expect(rolledBack.getByRole('button', { name: 'Allow and edit' })).toHaveCount(0);
  } finally {
    await secondContext.close();
  }
});

for (const language of ['en', 'zh-CN'] as const) {
  test(`real gateway keeps review-only authorization and message identity consistent (${language})`, async ({ page }) => {
    const zh = language === 'zh-CN';
    const path = `fixture-bilingual-${Date.now().toString(36)}.md`;
    const create = await page.request.post('/api/v1/documents/files', {
      data: { path: '', name: path, content: 'original draft' },
    });
    expect(create.ok()).toBeTruthy();
    await setLocale(page, language);
    await page.getByText(path, { exact: true }).click();
    await page.getByRole('button', { name: zh ? 'AI 助手' : 'AI assistant', exact: true }).click();
    const mode = page.getByRole('combobox', { name: zh ? '对话模式' : 'Conversation mode' });
    const composer = page.locator('#ai-composer-input');
    const send = page.getByRole('button', { name: zh ? '发送' : 'Send', exact: true });
    // The real gateway allows 12 Agent requests per minute per source. Pace
    // the serial scenarios so they exercise ordinary requests within that
    // configured limit, including requests from the preceding browser test.
    const waitForGatewayCadence = () => page.waitForTimeout(5_200);
    const submit = async (content: string) => {
      await waitForGatewayCadence();
      await composer.fill(content);
      await send.click();
    };
    const original = `Fixture review: ${path} — ${zh ? '请将文档内容修改为 reviewed fixture edit，先供我审阅。' : 'Please change the document to reviewed fixture edit, for my review.'}`;
    await mode.selectOption('review');
    await submit(original);
    const approval = page.getByRole('region', { name: zh ? '需要确认编辑范围' : 'Confirm editing scope' });
    await expect(approval).toContainText(path);
    const approvalId = await approval.getAttribute('id');
    const initial = await read(page, path);
    expect(initial.content).toBe('original draft');

    await mode.selectOption('ask');
    await submit(zh ? '继续' : 'Continue');
    await expect(page.getByText(zh ? '读取说明已完成。' : 'Read-only explanation complete.', { exact: true })).toBeVisible();
    await expect(approval).toHaveCount(1);
    expect(await approval.getAttribute('id')).toBe(approvalId);
    expect(await read(page, path)).toEqual(initial);
    await waitForGatewayCadence();
    await approval.getByRole('button', { name: zh ? '允许并编辑' : 'Allow and edit' }).click();
    await expect.poll(async () => (await read(page, path)).content).toBe('reviewed fixture edit');
    await expect(page.getByRole('button', { name: zh ? '发送' : 'Send', exact: true })).toBeVisible();

    const ordinaryQuestion = `Fixture question: ${zh ? '中文，请解释修改结果。' : 'Explain the result.'}`;
    await submit(ordinaryQuestion);
    await expect(page.getByText(zh ? '读取说明已完成。' : 'Read-only explanation complete.', { exact: true })).toHaveCount(2);
    await expect(send).toBeVisible();
    const conversations = await page.request.get('/api/v1/conversations');
    const { items } = await conversations.json() as { items: { id: string }[] };
    const cid = items[0].id;
    const history = async () => {
      const response = await page.request.get(`/api/v1/conversations/${cid}`);
      expect(response.ok()).toBeTruthy();
      const { conversation } = await response.json() as { conversation: { messages: { content: string; role: string; message_id?: string; message_kind?: string }[] } };
      return conversation.messages;
    };
    const beforeEdit = await history();
    const originalMessage = beforeEdit.find(message => message.content === original);
    const questionMessage = beforeEdit.find(message => message.content === ordinaryQuestion);
    expect(originalMessage?.message_id).toBeTruthy();
    expect(questionMessage?.message_id).toBeTruthy();
    expect(beforeEdit.some(message => message.message_kind === 'approval_decision')).toBeTruthy();
    const question = page.locator('.chat-message.user').filter({ hasText: ordinaryQuestion });
    page.once('dialog', dialog => void dialog.accept());
    await question.getByRole('button', { name: zh ? '编辑并重新发送' : 'Edit and resend' }).click();
    await expect(composer).toHaveValue(ordinaryQuestion);
    await expect.poll(async () => (await history()).some(message => message.message_id === questionMessage?.message_id)).toBe(false);
    expect(await read(page, path)).toMatchObject({ content: 'reviewed fixture edit' });
    expect((await history()).some(message => message.message_id === originalMessage?.message_id)).toBe(true);

    const originalEntry = page.locator('.chat-message.user').filter({ hasText: original });
    page.once('dialog', dialog => void dialog.accept());
    await originalEntry.getByRole('button', { name: zh ? '回滚到此消息' : 'Roll back to this message' }).click();
    await expect.poll(async () => (await read(page, path)).content).toBe('original draft');
    expect((await history()).some(message => message.message_id === originalMessage?.message_id)).toBe(true);
  });
}
