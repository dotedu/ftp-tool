import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const srcDir = path.join(root, 'src');

function walk(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walk(full));
    else if (/\.(css|ts|tsx)$/.test(entry.name)) out.push(full);
  }
  return out;
}

const files = walk(srcDir);
const violations = [];
const add = (file, line, message) => {
  const rel = path.relative(root, file).replaceAll('\\', '/');
  violations.push(`${rel}:${line} ${message}`);
};

const stylesPath = path.join(srcDir, 'styles.css');
const stylesText = fs.readFileSync(stylesPath, 'utf8');
const definedTokens = new Set();
for (const match of stylesText.matchAll(/^\s*(--gs-[a-z0-9-]+)\s*:/gm)) {
  definedTokens.add(match[1]);
}

const LEGACY_VAR = /--(?:chassis|rack|signal|ink)-[a-z0-9-]+/i;
const HEX_COLOR = /#[0-9a-fA-F]{3,8}\b/;
const EMOJI_RE = /[\u{1F000}-\u{1FAFF}\u{2600}-\u{27BF}\u{FE0F}]/u;
const CONCRETE_LITERALS = new Set([
  'direct',
  'socks5',
  'socks5h',
  'http',
  'sftp',
  'ftp',
  'ftps',
  'wecom_webhook',
  'feishu_webhook',
  'dingtalk_webhook',
  'bark',
  'pushplus',
  'generic_webhook',
]);
const HARDCODED_EVENT_IDS = [
  'job.new_files_synced',
  'job.failed',
  'job.recovered',
  'security.host_key_mismatch',
  'storage.low_disk',
];
const HARDCODED_MASK = '••••••••';
const TOKEN_DECL_LINE = /^\s*--gs-[a-z0-9-]+\s*:/;

for (const file of files) {
  const text = fs.readFileSync(file, 'utf8');
  const lines = text.split(/\r?\n/);
  const isCss = file.endsWith('.css');
  const isTsx = file.endsWith('.tsx');
  const isTs = file.endsWith('.ts');

  // Rule 1: hex colors / legacy vars / undefined --gs-* references
  lines.forEach((line, idx) => {
    const lineNo = idx + 1;
    const isTokenDecl = file === stylesPath && TOKEN_DECL_LINE.test(line);
    if (!isTokenDecl) {
      const hex = line.match(HEX_COLOR);
      if (hex && isCss) add(file, lineNo, `non-token raw hex color ${hex[0]}`);
      if (HEX_COLOR.test(line) && !isCss) add(file, lineNo, `raw hex color ${HEX_COLOR.exec(line)[0]}`);
      if (LEGACY_VAR.test(line)) add(file, lineNo, `legacy token variable ${LEGACY_VAR.exec(line)[0]}`);
    }
    for (const m of line.matchAll(/var\(\s*(--gs-[a-z0-9-]+)/g)) {
      if (!definedTokens.has(m[1])) add(file, lineNo, `undefined token ${m[1]}`);
    }
  });

  if (isCss) {
    // Rule 2: CSS typography must consume tokens; z-index must consume tokens
    for (const m of text.matchAll(/([^{};]+)\{([^}]*)\}/g)) {
      const selector = m[1].trim().split('\n').pop() || '';
      const body = m[2];
      const startLine = text.slice(0, m.index).split(/\r?\n/).length;
      for (const decl of body.split(';')) {
        const clean = decl.trim();
        if (!clean || clean.startsWith('--gs-')) continue;
        const [propRaw, ...valueParts] = clean.split(':');
        const prop = propRaw.trim().toLowerCase();
        const value = valueParts.join(':').trim();
        if (prop === 'font-size' && !/^var\(--gs-font-size-[a-z0-9-]+\)$/.test(value)) {
          add(file, startLine, `bare font-size value "${value}"`);
        }
        if (prop === 'font-weight' && !/^var\(--gs-font-weight-[a-z0-9-]+\)$/.test(value)) {
          add(file, startLine, `bare font-weight value "${value}"`);
        }
        if (prop === 'line-height' && !/^var\(--gs-line-height-[a-z0-9-]+\)$/.test(value)) {
          add(file, startLine, `bare line-height value "${value}"`);
        }
        if (prop === 'z-index' && !/^var\(--gs-z-[a-z0-9-]+\)$/.test(value)) {
          add(file, startLine, `bare z-index value "${value}"`);
        }
        if (value.includes('!important') && /font/.test(prop)) {
          add(file, startLine, `!important font override on ${prop}`);
        }
      }
      // Rule 7: buttons / segmented cannot be pill-shaped
      if (/\.gs-btn|\.gs-segmented/.test(selector)) {
        if (/border-radius\s*:\s*(?:9999px|var\(--gs-radius-pill\))/.test(body)) {
          add(file, startLine, `pill radius on button/segmented selector ${selector}`);
        }
      }
      // Rule 5: KPI grid must not use gray gap trick
      if (/\.gs-kpi-grid\b/.test(selector)) {
        if (/gap\s*:\s*1px\b/.test(body) || /background\s*:\s*var\(--gs-border-hairline\)/.test(body)) {
          add(file, startLine, 'kpi grid uses forbidden gray slot method');
        }
      }
    }
    // Rule 4: tr height auto prohibited
    for (const m of text.matchAll(/([^{}]*\btr\b[^{}]*)\{([^}]*)\}/g)) {
      if (/height\s*:\s*auto\b/.test(m[2])) {
        const line = text.slice(0, m.index).split(/\r?\n/).length;
        add(file, line, 'tr height: auto is prohibited');
      }
    }
    // Rule 8: emoji
    lines.forEach((line, idx) => {
      if (EMOJI_RE.test(line)) add(file, idx + 1, 'emoji character prohibited');
    });
  }

  if (isTs || isTsx) {
    // Rule 2 inline style font/z-index
    for (const m of text.matchAll(/style\s*=\s*\{\{([\s\S]*?)\}\}/g)) {
      const line = text.slice(0, m.index).split(/\r?\n/).length;
      if (/fontSize|fontWeight|lineHeight|font-size|font-weight|line-height|!important/.test(m[1])) {
        add(file, line, 'inline style must not set typography');
      }
      if (/zIndex\s*:\s*\d/.test(m[1])) add(file, line, 'inline style must not set numeric z-index');
    }
    // Rule 8 emoji
    lines.forEach((line, idx) => {
      if (EMOJI_RE.test(line)) add(file, idx + 1, 'emoji character prohibited');
    });
    // Rule 9 native dialogs
    if (/window\.(confirm|alert)\s*\(/.test(text)) add(file, 1, 'window.confirm/window.alert prohibited');
    // Rule 12: hardcoded concrete dialer/protocol/channel IDs, mask, and event IDs
    for (const m of text.matchAll(/(['"])([^'"\r\n]+)\1/g)) {
      if (CONCRETE_LITERALS.has(m[2])) {
        const line = text.slice(0, m.index).split(/\r?\n/).length;
        add(file, line, `hardcoded concrete id literal ${m[2]}`);
      }
    }
    for (const id of HARDCODED_EVENT_IDS) {
      const idx = text.indexOf(id);
      if (idx >= 0) {
        add(file, text.slice(0, idx).split(/\r?\n/).length, `hardcoded event id ${id}`);
      }
    }
    if (text.includes(HARDCODED_MASK)) {
      add(file, 1, 'hardcoded masked secret literal');
    }
    if (/(?:protocol|conn\.protocol|payload\.protocol|p\.protocol)\s*===?\s*['"]sftp['"]|['"]sftp['"]\s*===?\s*protocol/.test(text)) {
      add(file, 1, 'protocol name hardcoded branch');
    }
  }

  if (isTsx) {
    // Rule 13 sidebar navigation allows at most 6 entries, each with a lucide icon
    if (path.basename(file) === 'App.tsx') {
      const navBlock = text.match(/const NAV_ITEMS[^=]*=\s*\[([\s\S]*?)\];/);
      if (navBlock) {
        const items = [...navBlock[1].matchAll(/\{\s*key:\s*'[^']+'\s*,\s*label:\s*'[^']+'\s*,\s*icon:\s*[A-Za-z0-9_]+\s*\}/g)];
        const rawItems = navBlock[1].match(/\{\s*key:/g) || [];
        if (rawItems.length > 6) add(file, 1, `sidebar nav entries ${rawItems.length} > 6`);
        if (items.length !== rawItems.length) add(file, 1, 'sidebar nav entry must declare key, label and lucide icon');
      }
    }
    // Rule 4 every table wrapped in .table-wrap
    for (const m of text.matchAll(/<table\b/g)) {
      const before = text.slice(Math.max(0, m.index - 240), m.index);
      if (!/className="table-wrap"[\s\S]*<div[^>]*>?\s*$/.test(before) && !/<div className="table-wrap">\s*$/.test(before)) {
        const line = text.slice(0, m.index).split(/\r?\n/).length;
        add(file, line, '<table> must be directly wrapped by .table-wrap');
      }
    }
    // Rule 6 kv grid dt/dd must be inside div
    for (const m of text.matchAll(/<dl className="gs-kv-grid">([\s\S]*?)<\/dl>/g)) {
      const body = m[1];
      let depth = 0;
      const tokenRe = /<(\/?)div\b|<(\/?)(dt|dd)\b/g;
      for (const t of body.matchAll(tokenRe)) {
        if (t[2] !== undefined) continue;
        const closing = t[1] === '/';
        if (t[0].startsWith('<div')) {
          depth += closing ? -1 : 1;
        } else {
          const tag = t[3];
          const absLine = text.slice(0, m.index + m[0].indexOf(body) + t.index).split(/\r?\n/).length;
          if (depth <= 0) add(file, absLine, `<${tag}> inside .gs-kv-grid must be wrapped by <div>`);
        }
      }
    }
    // Rule 10 checkbox flattening
    const checkboxCount = (text.match(/type\s*=\s*["']checkbox["']/g) || []).length;
    if (checkboxCount >= 4) {
      add(file, 1, `>=4 flattened checkboxes found (${checkboxCount})`);
    }
    // Rule 11 label text limits
    for (const m of text.matchAll(/<label\b[^>]*>([\s\S]*?)<\/label>/g)) {
      const inner = m[1].replace(/\{[^{}]*\}/g, (expr) => {
        const strings = [...expr.matchAll(/['"]([^'"]+)['"]/g)].map((s) => s[1]);
        return strings.join('');
      });
      const textOnly = inner.replace(/<[^>]+>/g, '').trim();
      const chinese = (textOnly.match(/[\u4e00-\u9fff]/g) || []).length;
      const line = text.slice(0, m.index).split(/\r?\n/).length;
      if (chinese > 8) add(file, line, `label text exceeds 8 Chinese characters: ${textOnly}`);
      for (const p of textOnly.matchAll(/[（(]([^）)]*)[）)]/g)) {
        const inside = (p[1].match(/[\u4e00-\u9fff]/g) || []).length;
        if (inside >= 4) add(file, line, `label contains explanatory parentheses: ${textOnly}`);
      }
    }
  }
}

// Rule 3 reduced motion
if (!/@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)/.test(stylesText)) {
  add(stylesPath, 1, 'missing @media (prefers-reduced-motion: reduce)');
}

if (violations.length > 0) {
  console.error(`UI style violations: ${violations.length}`);
  for (const v of violations) console.error(`  ${v}`);
  process.exit(1);
}
console.log(`UI style check passed: ${files.length} files, 0 violations`);
