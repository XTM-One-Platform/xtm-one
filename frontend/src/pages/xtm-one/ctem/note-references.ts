// SPDX-License-Identifier: Apache-2.0

/**
 * The trailing `References:` line of a case note (`ctem_case_audit.readable_note`), read for a person
 * (UX round 1 on #4375, B2; #4437): each entry becomes a run, a work item, a decision, a case, a gate
 * or a tool by its keyword; the words written before the keyword name who wrote it; an entry no rule
 * reads keeps its own text, so a note never loses its provenance on display.
 */

/** One entry of a note's References line. */
export interface NoteReference {
  /** The marker the prose carries (`[1]`), null on a line written before the markers. */
  marker: string | null;
  kind: "run" | "work_item" | "decision" | "case" | "gate" | "tool" | "other";
  /** The raw id or key: a tooltip or a link target; an entry the reader cannot classify keeps it as its text. */
  id: string;
  /** The words written before the keyword (`Loop Orchestrator run <id>`: the agent's name), shown beside the label. */
  by: string | null;
}

export const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
/** The 8-character prefix the Loop writes for an id: shown as text, the only handle the entry carries. */
export const SHORT_ID = /^[0-9a-f]{8}$/i;
const REFERENCES_LINE = /\n*^References:[ \t]*(.+?)\s*$/im;
// The last `<keyword> <id>` pair of an entry; the words before it name who wrote it (#4437).
const NAMED = /^(?:(.*?)\s+)??(?:the\s+)?(decision item|work item|item|task|run|gate|key|tool|via|decision|case)\s+(\S+)$/i;

function kindOfId(id: string): NoteReference["kind"] | null {
  if (/^ctem(\.[a-z0-9_]+)+$/i.test(id)) return "gate";
  if (/^[a-z][a-z0-9]*(_[a-z0-9]+)+$/.test(id)) return "tool";
  if (/^[a-z][a-z0-9_-]*:\S+$/i.test(id)) return "work_item";
  return null;
}

function namedReference(text: string, marker: string | null): NoteReference | null {
  const named = NAMED.exec(text);
  if (!named) return null;
  const by = (named[1] ?? "").replace(/\s+the$/i, "").trim() || null;
  const lower = named[2].toLowerCase();
  // A legacy entry may still read "via <tool>": "via" names a tool.
  const word = lower === "via" ? "tool" : lower;
  const id = named[3];
  if (word === "run" || word === "task") return { marker, kind: "run", id, by };
  if (word === "case") return { marker, kind: "case", id, by };
  if (word === "decision") return { marker, kind: "decision", id, by };
  if (word.endsWith("item")) return { marker, kind: "work_item", id, by };
  if (word === "gate") return { marker, kind: "gate", id, by };
  if (word === "tool") return { marker, kind: "tool", id, by };
  // "key <id>": the id itself says what it is.
  const kind = kindOfId(id);
  return kind ? { marker, kind, id, by } : null;
}

function referencesOf(entry: string): NoteReference[] {
  const marked = /^\[(\d+)\]\s*(.*)$/.exec(entry.trim());
  const marker = marked ? `[${marked[1]}]` : null;
  const rest = (marked ? marked[2] : entry).trim().replace(/\.$/, "").trim();
  if (!rest) return [];
  // A compound entry (`case <id>, decision <id>`) is one reference per part when each part names one (#4437).
  const parts = rest.split(/,\s*/);
  if (parts.length > 1) {
    const each = parts.map((part) => namedReference(part.trim(), marker));
    if (each.every((r): r is NoteReference => r !== null)) return each;
  }
  const named = namedReference(rest, marker);
  if (named) return [named];
  const kind = kindOfId(rest);
  if (kind) return [{ marker, kind, id: rest, by: null }];
  // Never an empty label: an entry the reader cannot classify keeps its own text (#4437).
  return [{ marker, kind: "other", id: rest, by: null }];
}

/**
 * A note split into its prose and its trailing `References:` line: the dialog draws the references
 * as a section, by name, the raw ids kept for a tooltip (B2).
 */
export function splitNoteReferences(note: string): { prose: string; references: NoteReference[] } {
  const match = REFERENCES_LINE.exec(note);
  if (!match) return { prose: note, references: [] };
  const references = match[1].split(/;\s*/).flatMap(referencesOf);
  if (references.length === 0) return { prose: note, references: [] };
  return { prose: (note.slice(0, match.index) + note.slice(match.index + match[0].length)).trim(), references };
}
