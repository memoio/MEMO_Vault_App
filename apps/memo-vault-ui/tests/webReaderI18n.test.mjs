import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { createRequire } from 'node:module';
import ts from 'typescript';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const baseRequire = createRequire(import.meta.url);

let i18nModule;
function loadTsModule(relativePath) {
  const filename = path.join(root, relativePath);
  const source = fs.readFileSync(filename, 'utf8');
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX,
      esModuleInterop: true,
    },
    fileName: filename,
  });
  const module = { exports: {} };
  const localRequire = (specifier) => {
    if (specifier === './i18n') return i18nModule;
    return baseRequire(specifier);
  };
  const fn = new Function('require', 'module', 'exports', '__filename', '__dirname', outputText);
  fn(localRequire, module, module.exports, filename, path.dirname(filename));
  return module.exports;
}

i18nModule = loadTsModule('src/i18n.tsx');
const { buildWebReaderHtml } = loadTsModule('src/webReaderTemplate.ts');
const {
  localizeCaptureScope,
  localizeKnownTemplateText,
  localizeProjectLabel,
} = i18nModule;

test('localizeCaptureScope translates web page scope without leaving Chinese in en', () => {
  const zhScope =
    '当前页已加载内容：10 段落 · 27 张卡片 · 3 张图片；不包含未加载的分页或滚动内容，加载更多后可重新采集';
  const expectedEn =
    'Loaded on current page: 10 paragraphs · 27 cards · 3 images; unloaded pagination or scrolled content is excluded — load more and recapture';
  const enScope = localizeCaptureScope(zhScope, 'en');
  assert.equal(enScope, expectedEn);
  assert.equal(/[\u4e00-\u9fff]/.test(enScope), false);
  assert.equal(localizeCaptureScope(enScope, 'zh'), zhScope);
});

test('localizeCaptureScope handles selection, counts, truncation and raw fallback', () => {
  assert.equal(
    localizeCaptureScope('用户选区：1 个列表（3 项） · 1 个表格（2 行）；内容过多已截断', 'en'),
    'User selection: 1 list (3 items) · 1 table (2 rows); truncated due to length',
  );
  assert.equal(
    localizeCaptureScope('当前页已加载内容：未能识别结构，已保留页面原文', 'en'),
    'Loaded on current page: Structure not recognized; kept raw page text',
  );
  assert.equal(
    localizeCaptureScope('Loaded on current page: 2 headings · 1 image', 'zh'),
    '当前页已加载内容：2 个标题 · 1 张图片',
  );
});

test('localizeCaptureScope handles conversation capture templates', () => {
  assert.equal(
    localizeCaptureScope('本次读取 2 条已渲染消息，不保证包含完整历史', 'en'),
    'Read 2 rendered messages; full history is not guaranteed',
  );
  assert.equal(
    localizeCaptureScope('已自动遍历当前可加载范围，共 12 条；不保证完整服务器历史', 'en'),
    'Auto-traversed loaded range (12 messages); full server history is not guaranteed',
  );
  assert.equal(
    localizeCaptureScope('部分采集 3 条：用户已停止', 'en'),
    'Partially captured 3 messages: Stopped by user',
  );
  assert.equal(
    localizeCaptureScope('Partially captured 3 messages: Stopped by user', 'zh'),
    '部分采集 3 条：用户已停止',
  );
});

test('project labels and known templates localize without touching custom text', () => {
  assert.equal(localizeProjectLabel('/个人空间/研发中心', 'en'), '/Personal Space/研发中心');
  assert.equal(localizeProjectLabel('/Personal Space/研发中心', 'zh'), '/个人空间/研发中心');
  assert.equal(localizeProjectLabel('个人空间 / AI Research', 'en'), 'Personal Space / AI Research');
  assert.equal(localizeKnownTemplateText('总结这个网页的核心观点。', 'en'), 'Summarize the key ideas on this web page.');
  assert.equal(localizeKnownTemplateText('我的自定义中文标题', 'en'), '我的自定义中文标题');
});

test('buildWebReaderHtml renders localized scope and project badge in en and zh', () => {
  const record = {
    record_id: 'rec_1',
    project_id: 'personal',
    project_name: '个人空间',
    project_path: '/个人空间/研发中心',
    title: 'Test Page',
    source_url: 'https://example.com/page',
    domain: 'example.com',
    capture_mode: 'page',
    capture_scope:
      '当前页已加载内容：10 段落 · 27 张卡片 · 3 张图片；不包含未加载的分页或滚动内容，加载更多后可重新采集',
    unit_count: 40,
    html_bytes: 128,
    html_sha256: 'abc',
    html_available: true,
    captured_at: '2026-01-02T03:04:05Z',
    created_at: '2026-01-02T03:04:05Z',
  };
  const rawHtml = '<html><body><main><p>Hello</p></main></body></html>';

  const enHtml = buildWebReaderHtml(rawHtml, record, 'en');
  assert.match(enHtml, /<html lang="en">/);
  assert.match(enHtml, /Project: \/Personal Space\/研发中心/);
  assert.match(enHtml, /Full-Page Capture/);
  const enScope = enHtml.match(/Scope: ([^<\r\n]*)/);
  assert.ok(enScope);
  assert.equal(
    enScope[1],
    'Loaded on current page: 10 paragraphs · 27 cards · 3 images; unloaded pagination or scrolled content is excluded — load more and recapture',
  );
  assert.equal(/[\u4e00-\u9fff]/.test(enScope[1]), false);

  const zhHtml = buildWebReaderHtml(rawHtml, record, 'zh');
  assert.match(zhHtml, /<html lang="zh-CN">/);
  assert.match(zhHtml, /项目：\/个人空间\/研发中心/);
  assert.match(zhHtml, /整页采集/);
  assert.match(zhHtml, /采集范围：当前页已加载内容：10 段落 · 27 张卡片 · 3 张图片；不包含未加载的分页或滚动内容，加载更多后可重新采集/);
});

test('custom titles and nested project names keep their original text', () => {
  assert.equal(localizeKnownTemplateText('个人空间 / 笔记', 'en'), '个人空间 / 笔记');
  assert.equal(localizeProjectLabel('个人空间研究', 'en'), '个人空间研究');
  assert.equal(localizeProjectLabel('/Personal Vault/Personal Space', 'zh'), '/个人空间/Personal Space');
});
