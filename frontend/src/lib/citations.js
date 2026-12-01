// Parse citations in Markdown nodes, never inside fenced code or existing links.
const REFERENCE = /\[(?!chunk\s+\d+)([^\]\n]+):L(\d+)(?:-L?(\d+))?\]|(?<![\w/])([\w@./-]+\.[\w]+):L(\d+)(?:-L?(\d+))?|\[chunk\s+(\d+)(?:[,\s:]+(?:lines?\s*|L)?(\d+)(?:\s*[-–]\s*L?(\d+))?)?\]|\[(\d+)\]/gi;
const HEADER = /^# (?:File|Class|Function|Imports|Imported by|Inherits from|Calls|Called by):/;

export function citationKey(source) {
  return `${source.path}:${source.start}:${source.end}`;
}

export function findCitations(text, chunks = []) {
  const references = [];
  for (const match of String(text).matchAll(new RegExp(REFERENCE))) {
    const ordinal = Number(match[7] || match[10]);
    const chunk = ordinal ? chunks[ordinal - 1] : null;
    if (ordinal && !chunk?.file_path) continue;
    const path = chunk?.file_path || match[1] || match[4];
    const start = Number(match[8] || (chunk ? chunk.start_line : match[2] || match[5]));
    const end = Number(match[9] || (match[8] ? start : chunk ? chunk.end_line : match[3] || match[6] || start));
    if (!path || !Number.isSafeInteger(start) || !Number.isSafeInteger(end) || start < 1 || end < start) continue;
    const source = { path, start, end };
    references.push({ ...source, key: citationKey(source), index: match.index, text: match[0] });
  }
  return references;
}

export function sourceHref(source) {
  return `#source-${encodeURIComponent(citationKey(source))}`;
}

export function remarkCitations(chunks, sources) {
  return () => (tree) => {
    function visit(node) {
      if (!node.children || ['link', 'linkReference', 'code', 'html'].includes(node.type)) return;
      node.children = node.children.flatMap((child) => {
        if (child.type !== 'text' && child.type !== 'inlineCode') {
          visit(child);
          return [child];
        }
        const matches = findCitations(child.value, chunks);
        if (!matches.length) return [child];
        // Do not reinterpret examples embedded inside ordinary inline code.
        if (child.type === 'inlineCode' && (matches.length !== 1 || matches[0].text !== child.value)) return [child];
        const result = [];
        let offset = 0;
        for (const ref of matches) {
          if (ref.index > offset) result.push({ type: 'text', value: child.value.slice(offset, ref.index) });
          sources.set(sourceHref(ref), ref);
          result.push({ type: 'link', url: sourceHref(ref), children: [{ type: 'text', value: `${ref.path}:L${ref.start}-L${ref.end}` }] });
          offset = ref.index + ref.text.length;
        }
        if (offset < child.value.length) result.push({ type: 'text', value: child.value.slice(offset) });
        return result;
      });
    }
    visit(tree);
  };
}

export function githubSourceUrl(repo, source) {
  try {
    const url = new URL(repo?.repo_url);
    if (url.protocol !== 'https:' || !['github.com', 'www.github.com'].includes(url.hostname) || url.username || url.password) return null;
    const parts = url.pathname.replace(/\/+$/, '').replace(/\.git$/, '').split('/').filter(Boolean);
    if (parts.length !== 2 || !parts.every((part) => /^[\w.-]+$/.test(part))) return null;
    const path = source.path.split('/');
    if (path.some((part) => !part || part === '.' || part === '..' || part.includes('\\'))) return null;
    const branch = repo.branch && !['default', 'head'].includes(repo.branch.toLowerCase()) ? repo.branch : 'HEAD';
    return `https://github.com/${parts.join('/')}/blob/${encodeURIComponent(branch)}/${path.map(encodeURIComponent).join('/')}#L${source.start}${source.end !== source.start ? `-L${source.end}` : ''}`;
  } catch {
    return null;
  }
}

export function citationPreview(source, chunks = []) {
  const matches = chunks.filter((chunk) => chunk.file_path === source.path && chunk.node_type !== 'file_summary'
    && Number(chunk.start_line) <= source.start && Number(chunk.end_line) >= source.end);
  matches.sort((a, b) => (a.end_line - a.start_line) - (b.end_line - b.start_line));
  const chunk = matches[0];
  if (!chunk?.content) return null;
  const lines = chunk.content.split('\n');
  while (lines.length && HEADER.test(lines[0])) lines.shift();
  const from = source.start - Number(chunk.start_line);
  const wanted = source.end - source.start + 1;
  // Never label synthetic summaries or unavailable source as actual code.
  if (lines.length < from + wanted) return null;
  const visible = lines.slice(from, from + Math.min(wanted, 80));
  return { code: visible.join('\n'), start: source.start, end: source.start + visible.length - 1, truncated: wanted > 80 };
}
