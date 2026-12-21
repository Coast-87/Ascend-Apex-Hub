import assert from 'node:assert/strict';
import { parseDialogueMarkdown } from '../app/web/assets/commander.js';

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
console.log('commander markdown regression: ok');
