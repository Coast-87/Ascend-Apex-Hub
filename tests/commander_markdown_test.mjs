import assert from 'node:assert/strict';
import { parseDialogueMarkdown } from '../app/web/assets/commander.js';
import { parseInlineMarkdown, parseMarkdownBlocks, renderMarkdown } from '../app/web/assets/markdown.js';

const parts = parseDialogueMarkdown('当前均分为 **69.46**，最高题目是 **08-quantupdatescatter**。');
assert.deepEqual(parts, [
  { text: '当前均分为 ', strong: false },
  { text: '69.46', strong: true },
  { text: '，最高题目是 ', strong: false },
  { text: '08-quantupdatescatter', strong: true },
  { text: '。', strong: false },
]);
assert.equal(parseDialogueMarkdown('普通文本').every((part) => !part.strong), true);
assert.equal(parseDialogueMarkdown('孤立 ** 标记').map((part) => part.text).join(''), '孤立 ** 标记');
const unsafe = '<img src=x onerror=alert(1)> **安全**\n下一行';
assert.deepEqual(parseDialogueMarkdown(unsafe), [
  { text: '<img src=x onerror=alert(1)> ', strong: false },
  { text: '安全', strong: true },
  { text: '\n下一行', strong: false },
]);

// Council screenshot format: bullet list + bold + inline code
const councilText = [
  '建议采用双目标策略：',
  '',
  '- **排名优先**：先聚焦 `06-padv3grad`（第16名），其次是 `03-ctclossv2`（第18名）。',
  '- **分数优先**：重点关注 `08-quantupdatescatter`（77.03）。',
].join('\n');
const blocks = parseMarkdownBlocks(councilText);
assert.equal(blocks.length, 2);
assert.equal(blocks[0].type, 'paragraph');
assert.equal(blocks[1].type, 'ul');
assert.equal(blocks[1].items.length, 2);
assert.deepEqual(blocks[1].items[0], [
  { type: 'strong', children: [{ type: 'text', text: '排名优先' }], text: '排名优先' },
  { type: 'text', text: '：先聚焦 ' },
  { type: 'code', text: '06-padv3grad' },
  { type: 'text', text: '（第16名），其次是 ' },
  { type: 'code', text: '03-ctclossv2' },
  { type: 'text', text: '（第18名）。' },
]);

// Nested code inside bold, italic, arithmetic preservation, and XSS safety
assert.deepEqual(parseInlineMarkdown('聚焦 **`06-padv3grad`** 与 *重点* 2 * 3 * 4'), [
  { type: 'text', text: '聚焦 ' },
  { type: 'strong', children: [{ type: 'code', text: '06-padv3grad' }], text: '`06-padv3grad`' },
  { type: 'text', text: ' 与 ' },
  { type: 'em', children: [{ type: 'text', text: '重点' }], text: '重点' },
  { type: 'text', text: ' 2 * 3 * 4' },
]);
const xssBlocks = parseMarkdownBlocks('<script>alert(1)</script>\n\n1. 第一项\n2. 第二项\n\n> 引用\n\n### 小标题\n\n```c\nint x = 1;\n```');
assert.deepEqual(
  xssBlocks.map((b) => b.type),
  ['paragraph', 'ol', 'blockquote', 'heading', 'codeblock'],
);
assert.equal(xssBlocks[0].lines[0][0].text, '<script>alert(1)</script>');
assert.equal(xssBlocks[4].code, 'int x = 1;');

// Edge cases from independent review: bold+italic, C# heading, inline triple-backtick, hr, CRLF, O(n) perf
assert.deepEqual(parseInlineMarkdown('***重点***'), [
  {
    type: 'strong',
    children: [{ type: 'em', children: [{ type: 'text', text: '重点' }], text: '重点' }],
    text: '重点',
  },
]);
const edgeBlocks = parseMarkdownBlocks('## 学习 C#\r\n\r\n---\r\n\r\n```code```\r\n下一行正常文字');
assert.deepEqual(
  edgeBlocks.map((b) => b.type),
  ['heading', 'hr', 'paragraph'],
);
assert.equal(edgeBlocks[0].inlines[0].text, '学习 C#');
assert.equal(edgeBlocks[2].lines.length, 2);

const t0 = Date.now();
parseInlineMarkdown('*a '.repeat(20000));
assert.equal(Date.now() - t0 < 500, true, 'unclosed italic scan should stay linear');

const t1 = Date.now();
const longHeading = parseMarkdownBlocks(`# ${' '.repeat(12000)}#${' '.repeat(12000)}x`);
assert.equal(Date.now() - t1 < 500, true, 'heading scan should stay linear');
assert.equal(longHeading[0].type, 'heading');
assert.equal(parseMarkdownBlocks('#    ')[0].type, 'paragraph');
assert.equal(parseMarkdownBlocks('## 小标题 ##')[0].inlines[0].text, '小标题');

// Unclosed code fence & backtick
const unclosed = parseMarkdownBlocks('`未闭合\n\n```py\nprint(1)');
assert.equal(unclosed[0].type, 'paragraph');
assert.equal(unclosed[1].type, 'codeblock');
assert.equal(unclosed[1].code, 'print(1)');

// Minimal DOM stub smoke for renderMarkdown
const prevDoc = globalThis.document;
globalThis.document = {
  createElement: (tag) => ({
    tag,
    className: '',
    textContent: '',
    dataset: {},
    children: [],
    appendChild(child) {
      this.children.push(child);
    },
  }),
  createTextNode: (textContent) => ({ tag: '#text', textContent }),
};
try {
  const rendered = renderMarkdown('- **排名优先**：先聚焦 `06-padv3grad`\n\n<img src=x onerror=alert(1)>');
  assert.equal(rendered.children[0].tag, 'ul');
  assert.equal(rendered.children[0].children[0].children[0].tag, 'strong');
  assert.equal(rendered.children[0].children[0].children[2].tag, 'code');
  assert.equal(rendered.children[1].tag, 'p');
  assert.equal(rendered.children[1].children[0].tag, '#text');
} finally {
  globalThis.document = prevDoc;
}

console.log('commander markdown regression: ok');
