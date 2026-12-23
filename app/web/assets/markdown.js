/* Safe zero-dependency Markdown parser & DOM renderer (no innerHTML). */

function parseInlineTokens(input, allowBold = true) {
  const text = String(input ?? '');
  const tokens = [];
  let i = 0;
  let buf = '';
  let italicExhausted = false;
  let boldExhausted = false;
  let tripleExhausted = false;

  const flush = () => {
    if (buf) {
      tokens.push({ type: 'text', text: buf });
      buf = '';
    }
  };

  while (i < text.length) {
    const ch = text[i];

    if (ch === '\n') {
      italicExhausted = false;
      boldExhausted = false;
      tripleExhausted = false;
      buf += ch;
      i += 1;
      continue;
    }

    // Inline code: `...`
    if (ch === '`') {
      const end = text.indexOf('`', i + 1);
      if (end > i + 1 && !text.slice(i + 1, end).includes('\n')) {
        flush();
        tokens.push({ type: 'code', text: text.slice(i + 1, end) });
        i = end + 1;
        continue;
      }
      buf += ch;
      i += 1;
      continue;
    }

    // Bold + italic: ***...***
    if (allowBold && !tripleExhausted && ch === '*' && text[i + 1] === '*' && text[i + 2] === '*') {
      const end = text.indexOf('***', i + 3);
      if (end === -1) {
        tripleExhausted = true;
      } else if (end > i + 3) {
        const inner = text.slice(i + 3, end);
        if (!inner.includes('\n') && inner.trim() === inner && inner.length > 0) {
          flush();
          tokens.push({
            type: 'strong',
            children: [
              {
                type: 'em',
                children: parseInlineTokens(inner, false),
                text: inner,
              },
            ],
            text: inner,
          });
          i = end + 3;
          continue;
        }
      }
      buf += '***';
      i += 3;
      continue;
    }

    // Bold: **...**
    if (allowBold && !boldExhausted && ch === '*' && text[i + 1] === '*') {
      const end = text.indexOf('**', i + 2);
      if (end === -1) {
        boldExhausted = true;
      } else if (end > i + 2) {
        const inner = text.slice(i + 2, end);
        if (!inner.includes('\n') && inner.trim() === inner && inner.length > 0) {
          flush();
          tokens.push({
            type: 'strong',
            children: parseInlineTokens(inner, false),
            text: inner,
          });
          i = end + 2;
          continue;
        }
      }
      buf += '**';
      i += 2;
      continue;
    }

    // Italic: *...* (avoid eating isolated '*' or arithmetic like '2 * 3'; O(n) with italicExhausted)
    if (!italicExhausted && ch === '*' && text[i + 1] !== '*' && text[i + 1] && !/\s/.test(text[i + 1])) {
      let end = -1;
      let j = i + 1;
      while (j < text.length) {
        if (text[j] === '\n') break;
        if (text[j] === '`') {
          const codeEnd = text.indexOf('`', j + 1);
          if (codeEnd > j && !text.slice(j + 1, codeEnd).includes('\n')) {
            j = codeEnd + 1;
            continue;
          }
        }
        if (text[j] === '*' && text[j + 1] !== '*' && text[j - 1] !== '*' && !/\s/.test(text[j - 1])) {
          end = j;
          break;
        }
        j += 1;
      }
      if (end === -1) {
        italicExhausted = true;
      } else if (end > i + 1) {
        const inner = text.slice(i + 1, end);
        flush();
        tokens.push({
          type: 'em',
          children: parseInlineTokens(inner, allowBold),
          text: inner,
        });
        i = end + 1;
        continue;
      }
    }

    buf += ch;
    i += 1;
  }

  flush();
  if (tokens.length === 0) tokens.push({ type: 'text', text: '' });
  return tokens;
}

export function parseInlineMarkdown(value) {
  return parseInlineTokens(value, true);
}

/**
 * Backward-compatible bold-only splitter used by commander_markdown_test.mjs.
 */
export function parseDialogueMarkdown(value) {
  const text = String(value ?? '');
  const parts = [];
  const bold = /\*\*([^*\n]+)\*\*/g;
  let cursor = 0;
  let match;
  while ((match = bold.exec(text))) {
    if (match.index > cursor) parts.push({ text: text.slice(cursor, match.index), strong: false });
    parts.push({ text: match[1], strong: true });
    cursor = bold.lastIndex;
  }
  if (cursor < text.length || parts.length === 0) {
    parts.push({ text: text.slice(cursor), strong: false });
  }
  return parts;
}

export function parseMarkdownBlocks(value) {
  const normalized = String(value ?? '').replace(/\r\n?/g, '\n');
  const lines = normalized.split('\n');
  const blocks = [];
  let i = 0;

  const isBlank = (line) => line.trim() === '';
  const isOpenFence = (line) => /^\s*`{3,}[^`]*$/.test(line);
  const isCloseFence = (line) => /^\s*`{3,}\s*$/.test(line);
  const isHeading = (line) => {
    const m = /^\s{0,3}(#{1,4})[ \t]+(.*)$/.exec(line);
    if (!m) return null;
    let body = m[2].trimEnd();
    let end = body.length;
    while (end > 0 && body[end - 1] === '#') end -= 1;
    if (end < body.length && end > 0 && /\s/.test(body[end - 1])) {
      body = body.slice(0, end).trimEnd();
    }
    return body ? { level: m[1].length, text: body } : null;
  };
  const isHr = (line) => /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line);
  const isQuote = (line) => /^\s{0,3}>\s?/.test(line);
  const isUl = (line) => /^\s*[-*•]\s+(.+)$/.exec(line);
  const isOl = (line) => /^\s*\d+[.)]\s+(.+)$/.exec(line);

  while (i < lines.length) {
    const line = lines[i];

    if (isBlank(line)) {
      i += 1;
      continue;
    }

    // Fenced code block
    if (isOpenFence(line)) {
      const lang = line.trim().replace(/^`+/, '').trim();
      const codeLines = [];
      i += 1;
      while (i < lines.length && !isCloseFence(lines[i])) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length && isCloseFence(lines[i])) i += 1;
      blocks.push({ type: 'codeblock', lang, code: codeLines.join('\n') });
      continue;
    }

    // Heading
    const heading = isHeading(line);
    if (heading) {
      blocks.push({
        type: 'heading',
        level: heading.level,
        inlines: parseInlineMarkdown(heading.text),
      });
      i += 1;
      continue;
    }

    // Horizontal rule
    if (isHr(line)) {
      blocks.push({ type: 'hr' });
      i += 1;
      continue;
    }

    // Blockquote
    if (isQuote(line)) {
      const qLines = [];
      while (i < lines.length && isQuote(lines[i])) {
        qLines.push(lines[i].replace(/^\s{0,3}>\s?/, ''));
        i += 1;
      }
      blocks.push({ type: 'blockquote', lines: qLines.map((l) => parseInlineMarkdown(l)) });
      continue;
    }

    // Unordered list
    if (isUl(line)) {
      const items = [];
      while (i < lines.length) {
        const m = isUl(lines[i]);
        if (!m) break;
        items.push(parseInlineMarkdown(m[1]));
        i += 1;
      }
      blocks.push({ type: 'ul', items });
      continue;
    }

    // Ordered list
    if (isOl(line)) {
      const items = [];
      while (i < lines.length) {
        const m = isOl(lines[i]);
        if (!m) break;
        items.push(parseInlineMarkdown(m[1]));
        i += 1;
      }
      blocks.push({ type: 'ol', items });
      continue;
    }

    // Paragraph (join consecutive plain lines with soft breaks)
    const pLines = [];
    while (
      i < lines.length &&
      !isBlank(lines[i]) &&
      !isOpenFence(lines[i]) &&
      !isHeading(lines[i]) &&
      !isHr(lines[i]) &&
      !isQuote(lines[i]) &&
      !isUl(lines[i]) &&
      !isOl(lines[i])
    ) {
      pLines.push(parseInlineMarkdown(lines[i]));
      i += 1;
    }
    blocks.push({ type: 'paragraph', lines: pLines });
  }

  return blocks;
}

function appendInlineNodes(parent, tokens) {
  for (const tok of tokens) {
    if (tok.type === 'code') {
      const code = document.createElement('code');
      code.className = 'md-inline-code';
      code.textContent = tok.text;
      parent.appendChild(code);
    } else if (tok.type === 'strong') {
      const strong = document.createElement('strong');
      appendInlineNodes(strong, tok.children || [{ type: 'text', text: tok.text }]);
      parent.appendChild(strong);
    } else if (tok.type === 'em') {
      const em = document.createElement('em');
      appendInlineNodes(em, tok.children || [{ type: 'text', text: tok.text }]);
      parent.appendChild(em);
    } else {
      parent.appendChild(document.createTextNode(tok.text));
    }
  }
}

function appendMultilineInlines(parent, lines) {
  lines.forEach((tokens, idx) => {
    if (idx > 0) parent.appendChild(document.createElement('br'));
    appendInlineNodes(parent, tokens);
  });
}

export function renderMarkdown(value, options = {}) {
  const { className = 'md-rich', tag = 'div', inlineOnly = false } = options;
  const root = document.createElement(tag);
  if (className) root.className = className;

  if (inlineOnly) {
    const lines = String(value ?? '').replace(/\r\n?/g, '\n').split('\n');
    appendMultilineInlines(root, lines.map((l) => parseInlineMarkdown(l)));
    return root;
  }

  for (const block of parseMarkdownBlocks(value)) {
    if (block.type === 'paragraph') {
      const p = document.createElement('p');
      p.className = 'md-p';
      appendMultilineInlines(p, block.lines);
      root.appendChild(p);
    } else if (block.type === 'heading') {
      const h = document.createElement('h4');
      h.className = `md-heading md-h${block.level}`;
      appendInlineNodes(h, block.inlines);
      root.appendChild(h);
    } else if (block.type === 'ul' || block.type === 'ol') {
      const list = document.createElement(block.type);
      list.className = 'md-list';
      for (const itemTokens of block.items) {
        const li = document.createElement('li');
        appendInlineNodes(li, itemTokens);
        list.appendChild(li);
      }
      root.appendChild(list);
    } else if (block.type === 'blockquote') {
      const bq = document.createElement('blockquote');
      bq.className = 'md-quote';
      appendMultilineInlines(bq, block.lines);
      root.appendChild(bq);
    } else if (block.type === 'codeblock') {
      const pre = document.createElement('pre');
      pre.className = 'md-codeblock';
      const code = document.createElement('code');
      if (block.lang) code.dataset.lang = block.lang;
      code.textContent = block.code;
      pre.appendChild(code);
      root.appendChild(pre);
    } else if (block.type === 'hr') {
      const hr = document.createElement('hr');
      hr.className = 'md-hr';
      root.appendChild(hr);
    }
  }

  return root;
}
