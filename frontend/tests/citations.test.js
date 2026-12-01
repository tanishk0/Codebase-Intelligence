import test from 'node:test';
import assert from 'node:assert/strict';
import { citationPreview, findCitations, githubSourceUrl, remarkCitations } from '../src/lib/citations.js';
import { highlightCode } from '../src/lib/highlight.js';

const chunks = [{ id: 7, file_path: 'src/session.py', start_line: 10, end_line: 13, node_type: 'function', content: '# File: src/session.py\n# Calls: verify\ndef login(user):\n    verify(user)\n    return True\n# done' }];
const source = { path: 'src/session.py', start: 11, end: 12 };

test('file citations and numbered chunk references resolve to source paths', () => {
  const refs = findCitations('[src/session.py:L11-L12] and src/session.py:L10 and [Chunk 1:L11-L12] and [1]', chunks);
  assert.equal(refs.length, 4);
  assert.deepEqual(refs.map(r => [r.path, r.start, r.end]), [
    ['src/session.py', 11, 12], ['src/session.py', 10, 10], ['src/session.py', 11, 12], ['src/session.py', 10, 13],
  ]);
  assert.equal(findCitations('[src/session.py:L20-L10] [0] [99]', chunks).length, 0);
  const restored = [{ id: 6, unavailable: true }, ...chunks];
  const refsAfterReindex = findCitations('[1] [2]', restored);
  assert.equal(refsAfterReindex.length, 1);
  assert.equal(refsAfterReindex[0].text, '[2]');
  assert.equal(refsAfterReindex[0].path, 'src/session.py');
});

test('preview strips only synthetic headers and keeps source line numbers', () => {
  assert.deepEqual(citationPreview(source, chunks), { code: '    verify(user)\n    return True', start: 11, end: 12, truncated: false });
  assert.equal(citationPreview({ ...source, end: 20 }, chunks), null);
  assert.equal(citationPreview(source, [{ ...chunks[0], node_type: 'file_summary' }]), null);
  assert.equal(citationPreview(source, []), null);
});

test('GitHub links preserve selected branch, encode paths and anchor real lines', () => {
  const repo = { repo_url: 'https://github.com/org/project.git', branch: 'feature/auth' };
  assert.equal(githubSourceUrl(repo, source), 'https://github.com/org/project/blob/feature%2Fauth/src/session.py#L11-L12');
  assert.match(githubSourceUrl({ ...repo, branch: null }, { ...source, path: 'docs/a b.md' }), /blob\/HEAD\/docs\/a%20b.md#L11-L12$/);
  for (const repo_url of ['local', 'https://evil.test/org/repo', 'javascript:alert(1)', 'https://github.com/org/repo/tree/main']) {
    assert.equal(githubSourceUrl({ repo_url }, source), null);
  }
  assert.equal(githubSourceUrl(repo, { ...source, path: '../secret.py' }), null);
});

test('Markdown transform supports plain and inline citations without altering fenced code or links', () => {
  const node = (type, value) => ({ type, value });
  const tree = { type: 'root', children: [{ type: 'paragraph', children: [node('text', 'See [src/session.py:L11-L12].'), node('inlineCode', '[src/session.py:L10]')] }, node('code', '[1]'), { type: 'link', url: 'https://example.com', children: [node('text', '[1]')] }] };
  const sources = new Map();
  remarkCitations(chunks, sources)()(tree);
  assert.equal(sources.size, 2);
  assert.equal(tree.children[0].children.filter(n => n.type === 'link').length, 2);
  assert.equal(tree.children[1].type, 'code');
  assert.equal(tree.children[2].children[0].type, 'text');
});

test('previews cap long spans and highlighting escapes untrusted source', () => {
  const long = { ...chunks[0], start_line: 1, end_line: 100, content: Array.from({ length: 100 }, (_, i) => `line${i}`).join('\n') };
  const preview = citationPreview({ path: long.file_path, start: 1, end: 100 }, [long]);
  assert.equal(preview.end, 80);
  assert.equal(preview.truncated, true);
  assert.match(highlightCode('def login():\n    return True', 'py'), /hljs-keyword/);
  for (const hint of ['html', 'unknown', 'constructor', '__proto__']) {
    const html = highlightCode('<img src=x onerror=alert(1)>', hint);
    assert.ok(!html.includes('<img'));
    assert.match(html, /&lt;/);
  }
});
