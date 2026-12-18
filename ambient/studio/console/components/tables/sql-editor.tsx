"use client";

import { PostgreSQL, sql } from "@codemirror/lang-sql";
import { HighlightStyle, syntaxHighlighting } from "@codemirror/language";
import { Compartment, EditorState, Prec } from "@codemirror/state";
import { EditorView, keymap, placeholder } from "@codemirror/view";
import { tags } from "@lezer/highlight";
import { basicSetup } from "codemirror";
import { useEffect, useImperativeHandle, useRef } from "react";
import { cn } from "@/lib/utils";

export interface SqlEditorHandle {
  focus: () => void;
  // Puts text where the cursor is (a column or table name from the list).
  insert: (text: string) => void;
  // The selected text when there is a selection, else everything.
  runnable: () => string;
}

// Colours come from the design tokens, so the editor follows the theme with
// no second stylesheet.
const look = EditorView.theme({
  ".cm-activeLine": { backgroundColor: "transparent" },
  ".cm-activeLineGutter": {
    backgroundColor: "transparent",
    color: "var(--foreground)",
  },
  ".cm-content": {
    caretColor: "var(--foreground)",
    fontFamily: "var(--ds-font-mono)",
    padding: "7px 0",
  },
  ".cm-cursor": { borderLeftColor: "var(--foreground)" },
  // No line numbers: most queries here are a line or two.
  ".cm-gutters": { display: "none" },
  ".cm-placeholder": { color: "var(--ds-color-text-faint)" },
  ".cm-scroller": { lineHeight: "1.6", overflow: "auto" },
  ".cm-selectionBackground, &.cm-focused .cm-selectionBackground, ::selection":
    { backgroundColor: "var(--ds-color-accent-soft) !important" },
  ".cm-tooltip": {
    backgroundColor: "var(--popover)",
    border: "1px solid var(--ds-color-line-strong)",
    borderRadius: "6px",
    color: "var(--popover-foreground)",
    fontFamily: "var(--ds-font-mono)",
    fontSize: "12px",
  },
  ".cm-tooltip-autocomplete ul li[aria-selected]": {
    backgroundColor: "var(--ds-color-wash)",
    color: "var(--foreground)",
  },
  "&": {
    backgroundColor: "transparent",
    color: "var(--foreground)",
    fontSize: "13px",
  },
  "&.cm-focused": { outline: "none" },
});

const colours = HighlightStyle.define([
  { color: "var(--ds-color-accent-text)", tag: tags.keyword },
  {
    color: "var(--ds-color-good)",
    tag: [tags.string, tags.special(tags.string)],
  },
  { color: "var(--muted-foreground)", fontStyle: "italic", tag: tags.comment },
  {
    color: "var(--ds-color-text-secondary)",
    tag: [tags.number, tags.bool, tags.null],
  },
  { color: "var(--muted-foreground)", tag: [tags.operator, tags.punctuation] },
]);

// A SQL editor: highlighting, completion that knows the collection's tables
// and columns, and Cmd/Ctrl+Enter to run.
export function SqlEditor({
  value,
  onChange,
  onRun,
  schema,
  className,
  ref,
}: {
  value: string;
  onChange: (value: string) => void;
  onRun: () => void;
  // Table name to its column names, for completion.
  schema: Record<string, string[]>;
  className?: string;
  ref?: React.Ref<SqlEditorHandle>;
}) {
  const host = useRef<HTMLDivElement>(null);
  const view = useRef<EditorView | null>(null);
  const language = useRef(new Compartment());
  // The newest callbacks, so the editor is built once and never goes stale.
  const latest = useRef({ onChange, onRun });
  latest.current = { onChange, onRun };

  // biome-ignore lint/correctness/useExhaustiveDependencies: built once; later values arrive through the effects below
  useEffect(() => {
    if (!host.current) {
      return;
    }
    const v = new EditorView({
      parent: host.current,
      state: EditorState.create({
        doc: value,
        extensions: [
          Prec.highest(
            keymap.of([
              {
                key: "Mod-Enter",
                run: () => {
                  latest.current.onRun();
                  return true;
                },
              },
            ])
          ),
          basicSetup,
          language.current.of(
            sql({ dialect: PostgreSQL, schema, upperCaseKeywords: true })
          ),
          syntaxHighlighting(colours),
          look,
          placeholder("SELECT * FROM videos LIMIT 100"),
          EditorView.lineWrapping,
          EditorView.contentAttributes.of({ "aria-label": "SQL query" }),
          EditorView.updateListener.of((u) => {
            if (u.docChanged) {
              latest.current.onChange(u.state.doc.toString());
            }
          }),
        ],
      }),
    });
    view.current = v;
    return () => {
      v.destroy();
      view.current = null;
    };
  }, []);

  // A value set from outside (an example, the history) replaces the text.
  useEffect(() => {
    const v = view.current;
    if (v && v.state.doc.toString() !== value) {
      v.dispatch({
        changes: { from: 0, insert: value, to: v.state.doc.length },
      });
    }
  }, [value]);

  useEffect(() => {
    view.current?.dispatch({
      effects: language.current.reconfigure(
        sql({ dialect: PostgreSQL, schema, upperCaseKeywords: true })
      ),
    });
  }, [schema]);

  useImperativeHandle(ref, () => ({
    focus: () => view.current?.focus(),
    insert: (text) => {
      const v = view.current;
      if (!v) {
        return;
      }
      v.dispatch(v.state.replaceSelection(text));
      v.focus();
    },
    runnable: () => {
      const v = view.current;
      if (!v) {
        return value;
      }
      const { from, to } = v.state.selection.main;
      return from === to ? v.state.doc.toString() : v.state.sliceDoc(from, to);
    },
  }));

  return <div className={cn("max-h-64 overflow-auto", className)} ref={host} />;
}
