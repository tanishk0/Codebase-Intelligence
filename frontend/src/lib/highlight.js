import hljs from 'highlight.js/lib/core';
import python from 'highlight.js/lib/languages/python';
import javascript from 'highlight.js/lib/languages/javascript';
import typescript from 'highlight.js/lib/languages/typescript';
import json from 'highlight.js/lib/languages/json';
import yaml from 'highlight.js/lib/languages/yaml';
import bash from 'highlight.js/lib/languages/bash';
import css from 'highlight.js/lib/languages/css';
import xml from 'highlight.js/lib/languages/xml';
import sql from 'highlight.js/lib/languages/sql';
import markdown from 'highlight.js/lib/languages/markdown';
import go from 'highlight.js/lib/languages/go';
import rust from 'highlight.js/lib/languages/rust';
import java from 'highlight.js/lib/languages/java';
import cpp from 'highlight.js/lib/languages/cpp';

for (const [name, grammar] of Object.entries({ python, javascript, typescript, json, yaml, bash, css, xml, sql, markdown, go, rust, java, cpp })) {
  hljs.registerLanguage(name, grammar);
}

const aliases = { py: 'python', js: 'javascript', jsx: 'javascript', mjs: 'javascript', cjs: 'javascript', ts: 'typescript', tsx: 'typescript', mts: 'typescript', cts: 'typescript', yml: 'yaml', sh: 'bash', zsh: 'bash', html: 'xml', svg: 'xml', md: 'markdown', rs: 'rust', c: 'cpp', h: 'cpp', hpp: 'cpp' };

export function highlightCode(code, hint = '') {
  const language = hint.toLowerCase();
  const resolved = Object.hasOwn(aliases, language) ? aliases[language] : language;
  if (hljs.getLanguage(resolved) && code.length <= 100_000) {
    return hljs.highlight(code, { language: resolved, ignoreIllegals: true }).value;
  }
  return code.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
