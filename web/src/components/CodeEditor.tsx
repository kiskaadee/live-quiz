import { useEffect, useRef } from "react";
import { EditorState, type Extension } from "@codemirror/state";
import { EditorView } from "@codemirror/view";
import { basicSetup } from "codemirror";
import { python } from "@codemirror/lang-python";
import { javascript } from "@codemirror/lang-javascript";
import { sql } from "@codemirror/lang-sql";
import { json } from "@codemirror/lang-json";

interface CodeEditorProps {
  language: string;
  readOnlyPreamble: string | null;
  value: string;
  onChange: (nextValue: string) => void;
  disabled?: boolean;
  ariaLabel?: string;
}

function getLanguageExtension(language: string): Extension | null {
  const normalized = language.trim().toLowerCase();
  if (normalized === "python" || normalized === "py") {
    return python();
  }
  if (normalized === "javascript" || normalized === "js") {
    return javascript();
  }
  if (normalized === "typescript" || normalized === "ts") {
    return javascript({ typescript: true });
  }
  if (normalized === "jsx") {
    return javascript({ jsx: true });
  }
  if (normalized === "tsx") {
    return javascript({ typescript: true, jsx: true });
  }
  if (normalized === "sql") {
    return sql();
  }
  if (normalized === "json") {
    return json();
  }
  return null;
}

// Why: static code editor primitive only — zero execution, eval, or Run button (AC-SEC-07).
export function CodeEditor({
  language,
  readOnlyPreamble,
  value,
  onChange,
  disabled = false,
  ariaLabel,
}: CodeEditorProps) {
  const preambleHostRef = useRef<HTMLDivElement | null>(null);
  const editorHostRef = useRef<HTMLDivElement | null>(null);
  const viewRef = useRef<EditorView | null>(null);
  const onChangeRef = useRef(onChange);

  useEffect(() => {
    onChangeRef.current = onChange;
  }, [onChange]);

  useEffect(() => {
    if (!preambleHostRef.current || !readOnlyPreamble) {
      return;
    }
    const extensions: Extension[] = [
      basicSetup,
      EditorState.readOnly.of(true),
      EditorView.editable.of(false),
    ];
    const langExt = getLanguageExtension(language);
    if (langExt) {
      extensions.push(langExt);
    }

    const view = new EditorView({
      state: EditorState.create({
        doc: readOnlyPreamble,
        extensions,
      }),
      parent: preambleHostRef.current,
    });

    return () => {
      view.destroy();
    };
  }, [language, readOnlyPreamble]);

  useEffect(() => {
    if (!editorHostRef.current) {
      return;
    }
    const extensions: Extension[] = [
      basicSetup,
      EditorState.readOnly.of(disabled),
      EditorView.editable.of(!disabled),
      EditorView.contentAttributes.of({
        "aria-label": ariaLabel ?? `${language} code editor`,
      }),
      EditorView.updateListener.of((update) => {
        if (update.docChanged) {
          onChangeRef.current(update.state.doc.toString());
        }
      }),
    ];
    const langExt = getLanguageExtension(language);
    if (langExt) {
      extensions.push(langExt);
    }

    const view = new EditorView({
      state: EditorState.create({
        doc: value,
        extensions,
      }),
      parent: editorHostRef.current,
    });
    viewRef.current = view;

    return () => {
      view.destroy();
      viewRef.current = null;
    };
    // Intentionally recreate editor only when language or disabled toggles.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [language, disabled, ariaLabel]);

  useEffect(() => {
    const view = viewRef.current;
    if (!view) {
      return;
    }
    const current = view.state.doc.toString();
    if (current !== value) {
      view.dispatch({
        changes: { from: 0, to: current.length, insert: value },
      });
    }
  }, [value]);

  return (
    <div className="code-editor-wrapper" data-language={language}>
      {readOnlyPreamble && (
        <div className="code-preamble-block">
          <div className="code-block-label">Read-only preamble ({language})</div>
          <div ref={preambleHostRef} className="cm-host cm-readonly" />
        </div>
      )}
      <div className="code-input-block">
        <div className="code-block-label">Your solution ({language})</div>
        <div ref={editorHostRef} className="cm-host" />
      </div>
    </div>
  );
}
