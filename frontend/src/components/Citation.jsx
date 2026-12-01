import React, { useMemo, useState } from 'react';
import { FileText, ArrowUpRight } from 'lucide-react';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { citationPreview, githubSourceUrl } from '@/lib/citations';
import { highlightCode } from '@/lib/highlight';

export default function Citation({ source, chunks, repo, expanded = false }) {
  const [open, setOpen] = useState(false);
  const href = githubSourceUrl(repo, source);
  const preview = useMemo(() => citationPreview(source, chunks), [source, chunks]);
  const language = source.path.split('.').pop();
  const highlighted = useMemo(() => preview ? highlightCode(preview.code, language) : '', [preview, language]);
  const lines = `L${source.start}${source.end !== source.start ? `–L${source.end}` : ''}`;
  const label = `${source.path}:${lines}`;
  const style = `citation-trigger ${expanded ? 'citation-source-card' : 'citation-inline'}`;
  const contents = <><FileText className="h-3.5 w-3.5 shrink-0" aria-hidden="true" /><span className="min-w-0 truncate">{source.path}</span><span className="shrink-0 text-[#a3a3a3]">{lines}</span>{href && <ArrowUpRight className="h-3 w-3 shrink-0" aria-hidden="true" />}</>;

  return (
    <Tooltip open={open} onOpenChange={setOpen}>
      <TooltipTrigger asChild>
        {href ? (
          <a className={style} href={href} target="_blank" rel="noopener noreferrer" aria-label={`Open ${label} on GitHub (new tab)`}>{contents}</a>
        ) : (
          <button type="button" className={style} onClick={() => setOpen((value) => !value)} aria-label={`Preview ${label}`}>{contents}</button>
        )}
      </TooltipTrigger>
      <TooltipContent side="top" align="start" sideOffset={8} collisionPadding={12} className="citation-preview">
        <div className="citation-preview-heading"><FileText className="h-4 w-4 shrink-0" aria-hidden="true" /><span className="min-w-0 break-all">{source.path}</span><span className="ml-auto shrink-0 text-[#a3a3a3]">{lines}</span></div>
        {preview ? (
          <div className="citation-code-scroll">
            <pre className="citation-line-numbers" aria-hidden="true">{Array.from({ length: preview.end - preview.start + 1 }, (_, i) => preview.start + i).join('\n')}</pre>
            <pre className="citation-code"><code className="hljs" dangerouslySetInnerHTML={{ __html: highlighted }} /></pre>
          </div>
        ) : <p className="px-4 py-5 text-sm text-[#a3a3a3]">Code preview is unavailable for this citation in the current index.</p>}
        <div className="citation-preview-footer">{preview?.truncated ? `Showing lines ${preview.start}–${preview.end}. ` : ''}{href ? 'Click citation to open these lines on GitHub.' : 'Local source · GitHub link unavailable.'}</div>
      </TooltipContent>
    </Tooltip>
  );
}
