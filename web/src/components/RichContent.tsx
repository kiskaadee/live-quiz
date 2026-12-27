import { useEffect, useId, useMemo, useState } from "react";
import DOMPurify from "dompurify";
import katex from "katex";
import { Marked } from "marked";
import mermaid from "mermaid";

interface RichContentProps {
  content: string;
  className?: string;
}

type RenderedSegment =
  | { kind: "markdown"; html: string }
  | { kind: "mermaid"; value: string };

const HTML_FORBID_TAGS = ["script", "iframe", "object", "embed", "style"];
const SVG_FORBID_TAGS = [
  "script",
  "iframe",
  "object",
  "embed",
  "style",
  "foreignObject",
];

// Why: initialize Mermaid once with strict security so untrusted diagram directives
// cannot execute scripts or emit active HTML handlers (AC-SEC-06).
let mermaidInitialized = false;
function ensureMermaid(): void {
  if (!mermaidInitialized) {
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: "strict",
      theme: "neutral",
    });
    mermaidInitialized = true;
  }
}

function escapeHtml(raw: string): string {
  return raw
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function splitMermaidSegments(source: string): Array<
  | { kind: "markdown"; value: string }
  | { kind: "mermaid"; value: string }
> {
  const segments: Array<
    | { kind: "markdown"; value: string }
    | { kind: "mermaid"; value: string }
  > = [];
  const pattern = /```mermaid[^\S\r\n]*\r?\n([\s\S]*?)```/g;
  let lastIndex = 0;
  let match: RegExpExecArray | null;

  while ((match = pattern.exec(source)) !== null) {
    if (match.index > lastIndex) {
      segments.push({
        kind: "markdown",
        value: source.slice(lastIndex, match.index),
      });
    }
    segments.push({ kind: "mermaid", value: match[1].trim() });
    lastIndex = match.index + match[0].length;
  }

  if (lastIndex < source.length) {
    segments.push({ kind: "markdown", value: source.slice(lastIndex) });
  }
  return segments;
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function makeUniquePrefix(source: string): string {
  let prefix = "";
  do {
    const suffix = Math.random().toString(36).slice(2).padEnd(8, "0").slice(0, 8);
    prefix = `LQTOKEN${suffix}`;
  } while (source.includes(prefix));
  return prefix;
}

function renderMarkdownWithMath(source: string): string {
  const mathTokens: Array<{ expr: string; displayMode: boolean }> = [];
  const protectedCode: string[] = [];
  const prefix = makeUniquePrefix(source);
  const escapedPrefix = escapeRegExp(prefix);
  const codePattern = new RegExp(`${escapedPrefix}CODE(\\d+)END`, "g");
  const mathPattern = new RegExp(`${escapedPrefix}MATH(\\d+)END`, "g");

  // Preserve fenced code blocks and inline code spans before extracting math delimiters.
  let working = source.replace(/```[\s\S]*?```|`[^`\n]+`/g, (match) => {
    const idx = protectedCode.length;
    protectedCode.push(match);
    return `${prefix}CODE${idx}END`;
  });

  // Extract display math ($$...$$) before inline math ($...$).
  working = working.replace(/\$\$([\s\S]+?)\$\$/g, (_match, expr: string) => {
    const idx = mathTokens.length;
    mathTokens.push({ expr: expr.trim(), displayMode: true });
    return `${prefix}MATH${idx}END`;
  });

  working = working.replace(
    /(^|[^\\$])\$([^\s$](?:[^$\n]*?[^\s$])?)\$(?!\$)/g,
    (_match, leading: string, expr: string) => {
      const idx = mathTokens.length;
      mathTokens.push({ expr: expr.trim(), displayMode: false });
      return `${leading}${prefix}MATH${idx}END`;
    },
  );

  // Restore code segments prior to Markdown parsing.
  working = working.replace(codePattern, (_match, rawIdx: string) => {
    return protectedCode[Number(rawIdx)] ?? "";
  });

  // Why: disable raw HTML emission in marked so untrusted HTML tags are escaped
  // rather than interpreted by the browser (AC-SEC-06).
  const markedInstance = new Marked({
    gfm: true,
    breaks: false,
    renderer: {
      html({ text }) {
        return escapeHtml(text);
      },
    },
  });

  const parsed = markedInstance.parse(working);
  const rawHtml = typeof parsed === "string" ? parsed : "";

  let sanitized = DOMPurify.sanitize(rawHtml, {
    USE_PROFILES: { html: true },
    FORBID_TAGS: HTML_FORBID_TAGS,
  });

  // Why: render KaTeX with trust: false (disabling \href, \url, \htmlClass, etc.)
  // and sanitize the rendered markup before inserting it into the DOM (AC-SEC-06).
  sanitized = sanitized.replace(mathPattern, (_match, rawIdx: string) => {
    const token = mathTokens[Number(rawIdx)];
    if (!token) {
      return "";
    }
    const rendered = katex.renderToString(token.expr, {
      displayMode: token.displayMode,
      throwOnError: false,
      trust: false,
    });
    return DOMPurify.sanitize(rendered, {
      USE_PROFILES: { html: true, mathMl: true },
      FORBID_TAGS: HTML_FORBID_TAGS,
    });
  });

  return sanitized;
}

function MermaidDiagram({ code }: { code: string }) {
  const reactId = useId().replace(/[^a-zA-Z0-9_-]/g, "_");
  const [svgHtml, setSvgHtml] = useState<string>("");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    ensureMermaid();
    const diagramId = `mermaid_${reactId}`;

    mermaid
      .render(diagramId, code)
      .then(({ svg }) => {
        if (!active) return;
        // Why: defense-in-depth SVG sanitization strips any script, foreignObject,
        // event handlers, or javascript: URLs even with Mermaid strict mode (AC-SEC-06).
        const safeSvg = DOMPurify.sanitize(svg, {
          USE_PROFILES: { svg: true, svgFilters: true },
          FORBID_TAGS: SVG_FORBID_TAGS,
        });
        setSvgHtml(safeSvg);
        setError(null);
      })
      .catch((err: unknown) => {
        if (!active) return;
        setSvgHtml("");
        setError(err instanceof Error ? err.message : "Failed to render diagram");
      });

    return () => {
      active = false;
    };
  }, [code, reactId]);

  if (error) {
    return (
      <pre className="mermaid-fallback" role="region" aria-label="Diagram source">
        {code}
      </pre>
    );
  }

  if (!svgHtml) {
    return <div className="mermaid-loading">Rendering diagram...</div>;
  }

  return (
    <div
      className="mermaid-diagram"
      dangerouslySetInnerHTML={{ __html: svgHtml }}
    />
  );
}

export function RichContent({ content, className }: RichContentProps) {
  const segments = useMemo<RenderedSegment[]>(
    () =>
      splitMermaidSegments(content).map((segment) =>
        segment.kind === "mermaid"
          ? segment
          : { kind: "markdown", html: renderMarkdownWithMath(segment.value) },
      ),
    [content],
  );

  return (
    <div
      data-testid="rich-content"
      className={className ? `rich-content ${className}` : "rich-content"}
    >
      {segments.map((segment, index) => {
        if (segment.kind === "mermaid") {
          return <MermaidDiagram key={index} code={segment.value} />;
        }
        return (
          <div
            key={index}
            className="rich-markdown"
            dangerouslySetInnerHTML={{ __html: segment.html }}
          />
        );
      })}
    </div>
  );
}
