/*
Copyright (c) 2025-2026 Filigran SAS

This file is part of the XTM One Enterprise Edition ("EE") and is
licensed under the XTM One Enterprise Edition License (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
*/

/**
 * Chat artifacts: the text files an agent writes, shown in a live panel.
 *
 * The file tools are the declaration: `generate_file` of a text format is an
 * artifact, a later file of the same name is its next version. Only a file
 * handed to the user (`file_tag: download_file`) opens the panel by itself:
 * while the model writes it, the backend relays `artifact_progress` frames
 * (offset + append) and the panel fills as they arrive. A working file, the
 * code `code_interpreter` runs and the files it writes are internal: a card in
 * the message, the panel opening on the reader's click (#5260).
 *
 * Pure functions and a reducer, no React and no `@/` import, so they are
 * tested without a DOM.
 */

/** The `tool_progress` event of an artifact being written (`artifact_stream.py`). */
export const ARTIFACT_PROGRESS_EVENT = "artifact_progress";

/** The `tool_progress` event of a text file a tool stored (`ARTIFACT_SAVED_EVENT`): the artifact on screen shows it at once. */
export const ARTIFACT_SAVED_EVENT = "artifact_saved";

/** The `tool_progress` event of an edit that returned without a new version (`ARTIFACT_EDIT_ENDED_EVENT`): it ends Updating. */
export const ARTIFACT_EDIT_ENDED_EVENT = "artifact_edit_ended";

/** The `file_tag` of a file handed to the user: the only file that opens the panel by itself (#5260). */
const USER_FILE_TAG = "download_file";

/** The largest artifact the panel renders (characters), as the backend caps it. */
export const ARTIFACT_MAX_CHARS = 400_000;

/** The panel language of each artifact extension; the backend's list (`ARTIFACT_LANGUAGES`). */
const ARTIFACT_LANGUAGES: Record<string, ArtifactLanguage> = {
  md: "markdown",
  markdown: "markdown",
  html: "html",
  htm: "html",
  txt: "text",
  log: "log",
  csv: "csv",
  tsv: "csv",
  json: "json",
  jsonl: "json",
  yaml: "yaml",
  yml: "yaml",
  xml: "xml",
  py: "python",
  js: "javascript",
  ts: "typescript",
  sh: "shell",
  sql: "sql",
  sigma: "sigma",
  kql: "kql",
  spl: "spl",
  yar: "yara",
  yara: "yara",
  rules: "suricata",
  suricata: "suricata",
  snort: "suricata",
  eql: "eql",
};

export type ArtifactLanguage =
  | "markdown"
  | "html"
  | "text"
  | "log"
  | "csv"
  | "json"
  | "yaml"
  | "xml"
  | "python"
  | "javascript"
  | "typescript"
  | "shell"
  | "sql"
  | "sigma"
  | "kql"
  | "spl"
  | "yara"
  | "suricata"
  | "eql";

/** The artifact language of a file name, `null` when the file keeps its own preview. */
export function artifactLanguage(filename: string | null | undefined): ArtifactLanguage | null {
  if (!filename) return null;
  const name = filename.trim();
  const dot = name.lastIndexOf(".");
  if (dot < 0 || dot === name.length - 1) return null;
  return ARTIFACT_LANGUAGES[name.slice(dot + 1).toLowerCase()] ?? null;
}

/** A language with a rendered view beside its source. */
export function hasPreview(language: ArtifactLanguage): boolean {
  return language === "markdown" || language === "html" || language === "csv";
}

export interface ArtifactVersion {
  /** The stored file, once known (a version still streaming has none). */
  fileId: string | null;
  /** The tool call that wrote it, while it streams. */
  toolCallId: string | null;
  content: string;
  /** False while the model is still writing it. */
  complete: boolean;
  /** The text passed the cap: only the file card's download remains. */
  tooLarge: boolean;
}

export interface Artifact {
  /** The file name: a later file of the same name is a new version. */
  id: string;
  filename: string;
  language: ArtifactLanguage;
  versions: ArtifactVersion[];
  /** A tool is editing it: the new version opens when the tool returns. */
  updating?: boolean;
}

export interface ArtifactsState {
  artifacts: Artifact[];
  /** The artifact on screen, `null` when the panel is closed. */
  activeId: string | null;
  /** The version on screen of the active artifact (index), `null`: the newest. */
  versionIndex: number | null;
  /** Closed by the reader during this turn: a new progress frame does not reopen it. */
  dismissed: boolean;
}

export const EMPTY_ARTIFACTS: ArtifactsState = { artifacts: [], activeId: null, versionIndex: null, dismissed: false };

/** A frame as the stream delivers it: the fields are read defensively. */
export type ArtifactProgressFrame = Record<string, unknown>;

export type ArtifactsAction =
  | { type: "progress"; frame: ArtifactProgressFrame }
  | { type: "loaded"; fileId: string; filename: string; content: string; open: boolean }
  | { type: "saved"; fileId: string; filename: string; content: string }
  | { type: "loaded-all"; filename: string; files: Array<{ fileId: string; content: string | null }>; openFileId: string }
  | { type: "open"; id: string; versionIndex?: number | null }
  | { type: "select-version"; index: number }
  | { type: "close" }
  | { type: "turn-start" }
  | { type: "reset" };

function str(value: unknown): string | null {
  return typeof value === "string" ? value : null;
}

function upsertArtifact(artifacts: Artifact[], next: Artifact): Artifact[] {
  const at = artifacts.findIndex((a) => a.id === next.id);
  if (at < 0) return [...artifacts, next];
  const copy = artifacts.slice();
  copy[at] = next;
  return copy;
}

/** The artifact an edit frame names (`file`: its id or a version's file id), if the panel holds it. */
function editedArtifact(state: ArtifactsState, frame: ArtifactProgressFrame): Artifact | undefined {
  const file = str(frame.file)?.trim();
  if (!file) return undefined;
  const key = file.toLowerCase();
  return state.artifacts.find((a) => a.id === file || a.versions.some((v) => v.fileId === key));
}

/** An edit that returned without storing a version (an error, "No change"): Updating ends, the shown version stays. */
function applyEditEnded(state: ArtifactsState, frame: ArtifactProgressFrame): ArtifactsState {
  const target = editedArtifact(state, frame);
  if (!target?.updating) return state;
  return { ...state, artifacts: upsertArtifact(state.artifacts, { ...target, updating: false }) };
}

/** An edit running on the artifact on screen (`kind: "updating"`): it shows Updating until the new version lands. */
function applyUpdating(state: ArtifactsState, frame: ArtifactProgressFrame): ArtifactsState {
  const target = editedArtifact(state, frame);
  // An edit of a file the panel does not show never opens or switches it (#5260).
  if (!target || target.id !== state.activeId) return state;
  // The tool's call closed; the version itself lands with `artifact_saved`, which clears the flag.
  if (frame.done === true && !target.updating) return state;
  return {
    ...state,
    artifacts: upsertArtifact(state.artifacts, { ...target, updating: true }),
    versionIndex: null,
  };
}

function applyProgress(state: ArtifactsState, frame: ArtifactProgressFrame): ArtifactsState {
  if (frame.event === ARTIFACT_EDIT_ENDED_EVENT) return applyEditEnded(state, frame);
  if (frame.event !== ARTIFACT_PROGRESS_EVENT) return state;
  if (frame.kind === "updating") return applyUpdating(state, frame);
  // A working file is internal: a card in the message, never the panel (#5260).
  if (frame.file_tag !== USER_FILE_TAG) return state;
  const filename = str(frame.filename);
  const toolCallId = str(frame.tool_call_id);
  const language = artifactLanguage(filename);
  if (!filename || !toolCallId || !language) return state;
  const id = filename.trim();
  const existing = state.artifacts.find((a) => a.id === id);
  const versions = existing ? existing.versions.slice() : [];
  let at = versions.findIndex((v) => v.toolCallId === toolCallId);
  if (at < 0) {
    versions.push({ fileId: null, toolCallId, content: "", complete: false, tooLarge: false });
    at = versions.length - 1;
  }
  const version = { ...versions[at] };
  if (frame.too_large === true) {
    version.tooLarge = true;
    version.content = "";
  } else {
    const offset = typeof frame.offset === "number" ? frame.offset : version.content.length;
    const append = str(frame.append) ?? "";
    // A replayed or late frame never duplicates text: it lands at its offset.
    version.content = version.content.slice(0, offset) + append;
  }
  if (frame.done === true) version.complete = true;
  versions[at] = version;
  const artifact: Artifact = { id, filename: id, language, versions };
  const open = !state.dismissed;
  return {
    ...state,
    artifacts: upsertArtifact(state.artifacts, artifact),
    // The panel follows the artifact being written unless the reader closed it.
    activeId: open ? id : state.activeId,
    versionIndex: open ? null : state.versionIndex,
  };
}

function applyLoaded(
  state: ArtifactsState,
  { fileId, filename, content, open }: { fileId: string; filename: string; content: string; open: boolean },
): ArtifactsState {
  const language = artifactLanguage(filename);
  if (!language) return state;
  const id = filename.trim();
  const existing = state.artifacts.find((a) => a.id === id);
  const versions = existing ? existing.versions.slice() : [];
  const key = fileId.toLowerCase();
  let at = versions.findIndex((v) => v.fileId === key);
  if (at < 0) {
    // The stored copy of a version that streamed: same text, it takes the file id.
    at = versions.findIndex((v) => v.fileId === null && v.complete && v.content === content);
    if (at >= 0) versions[at] = { ...versions[at], fileId: key };
  }
  if (at < 0) {
    versions.push({
      fileId: key,
      toolCallId: null,
      content,
      complete: true,
      tooLarge: content.length > ARTIFACT_MAX_CHARS,
    });
    at = versions.length - 1;
  }
  // A stored version ends the edit that was running on the artifact.
  const artifact: Artifact = { id, filename: id, language, versions, updating: false };
  return {
    ...state,
    artifacts: upsertArtifact(state.artifacts, artifact),
    activeId: open ? id : state.activeId,
    versionIndex: open ? at : state.versionIndex,
    dismissed: open ? false : state.dismissed,
  };
}

/**
 * Every stored file of one name in the conversation, oldest first, as the
 * artifact's versions (one file opened from its card brings its siblings):
 * the stored versions take the conversation's order, a version still
 * streaming stays after them, and the opened file is the one on screen. A
 * file past the cap (`content` null) stays a version the panel says is too
 * large.
 */
function applyLoadedAll(
  state: ArtifactsState,
  { filename, files, openFileId }: { filename: string; files: Array<{ fileId: string; content: string | null }>; openFileId: string },
): ArtifactsState {
  const language = artifactLanguage(filename);
  if (!language || files.length === 0) return state;
  const id = filename.trim();
  const existing = state.artifacts.find((a) => a.id === id)?.versions ?? [];
  const pending = existing.slice();
  const stored: ArtifactVersion[] = files.map(({ fileId, content }) => {
    const key = fileId.toLowerCase();
    let at = pending.findIndex((v) => v.fileId === key);
    // The stored copy of a version that streamed: same text, it takes the file id.
    if (at < 0 && content !== null) at = pending.findIndex((v) => v.fileId === null && v.complete && v.content === content);
    const previous = at >= 0 ? pending.splice(at, 1)[0] : null;
    const text = content ?? previous?.content ?? "";
    return {
      fileId: key,
      toolCallId: previous?.toolCallId ?? null,
      content: content === null ? "" : text,
      complete: true,
      tooLarge: content === null || text.length > ARTIFACT_MAX_CHARS,
    };
  });
  // What the conversation does not list yet: a version still streaming, or saved this session.
  const versions = [...stored, ...pending];
  const openKey = openFileId.toLowerCase();
  const at = versions.findIndex((v) => v.fileId === openKey);
  const artifact: Artifact = { id, filename: id, language, versions };
  return {
    ...state,
    artifacts: upsertArtifact(state.artifacts, artifact),
    activeId: id,
    versionIndex: at >= 0 ? at : null,
    dismissed: false,
  };
}

export function artifactsReducer(state: ArtifactsState, action: ArtifactsAction): ArtifactsState {
  switch (action.type) {
    case "progress":
      return applyProgress(state, action.frame);
    case "loaded":
      return applyLoaded(state, action);
    case "saved":
      // A file a tool stored shows only as the next version of the artifact on screen (#5260);
      // an artifact the panel holds but does not show takes it closed, so its Updating clears.
      if (state.activeId === action.filename.trim()) return applyLoaded(state, { ...action, open: true });
      if (!state.artifacts.some((a) => a.id === action.filename.trim())) return state;
      return applyLoaded(state, { ...action, open: false });
    case "loaded-all":
      return applyLoadedAll(state, action);
    case "open":
      if (!state.artifacts.some((a) => a.id === action.id)) return state;
      return { ...state, activeId: action.id, versionIndex: action.versionIndex ?? null, dismissed: false };
    case "select-version":
      return { ...state, versionIndex: action.index };
    case "close":
      return { ...state, activeId: null, versionIndex: null, dismissed: true };
    case "turn-start":
      return { ...state, dismissed: false };
    case "reset":
      return EMPTY_ARTIFACTS;
    default:
      return state;
  }
}

/** The artifact and version on screen, `null` when the panel is closed. */
export function activeArtifact(
  state: ArtifactsState,
): { artifact: Artifact; version: ArtifactVersion; index: number } | null {
  const artifact = state.artifacts.find((a) => a.id === state.activeId);
  if (!artifact || artifact.versions.length === 0) return null;
  const last = artifact.versions.length - 1;
  const index = state.versionIndex === null ? last : Math.min(Math.max(state.versionIndex, 0), last);
  return { artifact, version: artifact.versions[index], index };
}

/* ---------- CSV ---------- */

/** Rows of a CSV (or TSV) text: quoted fields, doubled quotes, CRLF. Capped at `maxRows`. */
export function parseCsv(text: string, maxRows = 500): string[][] {
  const firstLine = text.slice(0, text.indexOf("\n") < 0 ? text.length : text.indexOf("\n"));
  const sep = firstLine.includes("\t") && !firstLine.includes(",") ? "\t" : ",";
  const rows: string[][] = [];
  let row: string[] = [];
  let field = "";
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quoted) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i += 1;
        } else {
          quoted = false;
        }
      } else {
        field += ch;
      }
    } else if (ch === '"' && field === "") {
      quoted = true;
    } else if (ch === sep) {
      row.push(field);
      field = "";
    } else if (ch === "\n" || ch === "\r") {
      if (ch === "\r" && text[i + 1] === "\n") i += 1;
      row.push(field);
      rows.push(row);
      row = [];
      field = "";
      if (rows.length >= maxRows) return rows;
    } else {
      field += ch;
    }
  }
  if (field !== "" || row.length > 0) {
    row.push(field);
    rows.push(row);
  }
  return rows;
}

/** JSON or JSON Lines pretty-printed; the text unchanged when it does not parse (yet). */
export function prettyJson(text: string): string {
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return text;
  }
}

/* ---------- Syntax highlighting ---------- */

export type TokenKind = "plain" | "comment" | "string" | "number" | "keyword" | "key" | "operator";

export interface Token {
  kind: TokenKind;
  text: string;
}

const KEYWORDS: Partial<Record<ArtifactLanguage, readonly string[]>> = {
  kql: [
    "where", "project", "extend", "summarize", "by", "join", "on", "kind", "let", "take", "limit", "top",
    "order", "sort", "asc", "desc", "and", "or", "not", "has", "has_any", "has_all", "contains", "startswith",
    "endswith", "in", "between", "ago", "count", "dcount", "make_set", "bin", "union", "distinct", "parse",
    "mv-expand", "render", "invoke", "datatable", "materialize", "true", "false",
  ],
  spl: [
    "search", "index", "sourcetype", "source", "host", "stats", "eval", "where", "table", "fields", "rename",
    "sort", "dedup", "rex", "lookup", "inputlookup", "join", "append", "timechart", "chart", "by", "as", "and",
    "or", "not", "count", "dc", "values", "earliest", "latest", "head", "tail", "tstats", "from", "datamodel",
  ],
  yara: [
    "rule", "meta", "strings", "condition", "import", "include", "private", "global", "and", "or", "not", "all",
    "any", "of", "them", "for", "in", "at", "filesize", "entrypoint", "wide", "ascii", "nocase", "fullword",
    "xor", "base64", "true", "false", "uint8", "uint16", "uint32",
  ],
  suricata: [
    "alert", "drop", "reject", "pass", "log", "tcp", "udp", "icmp", "ip", "http", "dns", "tls", "smb", "any",
    "msg", "content", "sid", "rev", "classtype", "flow", "established", "to_server", "to_client", "nocase",
    "pcre", "metadata", "reference", "depth", "offset", "distance", "within", "threshold",
  ],
  eql: [
    "where", "and", "or", "not", "sequence", "by", "with", "maxspan", "until", "sample", "any", "process",
    "file", "network", "registry", "library", "true", "false", "null", "in", "like", "regex",
  ],
  sql: [
    "select", "from", "where", "and", "or", "not", "join", "left", "right", "inner", "outer", "on", "group",
    "by", "order", "having", "limit", "insert", "into", "values", "update", "set", "delete", "create", "table",
    "as", "distinct", "count", "null", "is", "in", "like", "union", "with",
  ],
  python: [
    "def", "class", "return", "if", "elif", "else", "for", "while", "in", "import", "from", "as", "with",
    "try", "except", "finally", "raise", "lambda", "yield", "async", "await", "None", "True", "False", "and",
    "or", "not", "is", "pass", "break", "continue",
  ],
  javascript: [
    "const", "let", "var", "function", "return", "if", "else", "for", "while", "import", "from", "export",
    "class", "new", "async", "await", "try", "catch", "throw", "null", "undefined", "true", "false", "typeof",
  ],
  shell: ["if", "then", "else", "fi", "for", "do", "done", "while", "case", "esac", "function", "export", "echo"],
};
KEYWORDS.typescript = [...(KEYWORDS.javascript ?? []), "type", "interface", "enum", "implements", "readonly"];

/** Where a line comment starts in each language. */
const LINE_COMMENT: Partial<Record<ArtifactLanguage, string>> = {
  kql: "//",
  spl: "```",
  yara: "//",
  suricata: "#",
  eql: "//",
  yaml: "#",
  sigma: "#",
  python: "#",
  shell: "#",
  sql: "--",
  javascript: "//",
  typescript: "//",
};

const KEYWORD_SETS = new Map<ArtifactLanguage, Set<string>>();

function keywordSet(language: ArtifactLanguage): Set<string> | null {
  const words = KEYWORDS[language];
  if (!words) return null;
  let set = KEYWORD_SETS.get(language);
  if (!set) {
    set = new Set(words.map((w) => w.toLowerCase()));
    KEYWORD_SETS.set(language, set);
  }
  return set;
}

function push(tokens: Token[], kind: TokenKind, text: string) {
  if (!text) return;
  const last = tokens[tokens.length - 1];
  if (last && last.kind === kind) last.text += text;
  else tokens.push({ kind, text });
}

/**
 * The tokens of one line for the highlighter: comments, strings, numbers,
 * keywords and (YAML, Sigma, JSON) keys. Line by line on purpose: a text still
 * streaming re-tokenises only its last line, and an unclosed string never
 * paints the rest of the file.
 */
export function tokenizeLine(line: string, language: ArtifactLanguage): Token[] {
  const tokens: Token[] = [];
  const comment = LINE_COMMENT[language];
  const yamlLike = language === "yaml" || language === "sigma";
  const keywords = keywordSet(language);
  if (yamlLike) {
    const m = /^(\s*-?\s*)([^\s:#'"][^:#]*?)(:)(\s|$)/.exec(line);
    if (m) {
      push(tokens, "plain", m[1]);
      push(tokens, "key", m[2]);
      push(tokens, "operator", m[3]);
      line = line.slice(m[1].length + m[2].length + m[3].length);
    }
  }
  let i = 0;
  while (i < line.length) {
    const rest = line.slice(i);
    if (comment && rest.startsWith(comment)) {
      push(tokens, "comment", rest);
      break;
    }
    const ch = line[i];
    if (ch === '"' || ch === "'") {
      let j = i + 1;
      while (j < line.length && line[j] !== ch) j += line[j] === "\\" ? 2 : 1;
      const text = line.slice(i, Math.min(j + 1, line.length));
      const isKey = language === "json" && /^\s*:/.test(line.slice(j + 1));
      push(tokens, isKey ? "key" : "string", text);
      i += text.length;
      continue;
    }
    const num = /^-?\d+(\.\d+)?\b/.exec(rest);
    if (num && (i === 0 || !/[\w$]/.test(line[i - 1]))) {
      push(tokens, "number", num[0]);
      i += num[0].length;
      continue;
    }
    const word = /^[A-Za-z_][\w-]*/.exec(rest);
    if (word) {
      const w = word[0];
      push(tokens, keywords?.has(w.toLowerCase()) ? "keyword" : "plain", w);
      i += w.length;
      continue;
    }
    push(tokens, /[|=<>!~&]/.test(ch) ? "operator" : "plain", ch);
    i += 1;
  }
  return tokens;
}

/**
 * Whether the reader is offered Edit on a version: a conversation they may
 * write in, a stored version, and the artifact's sharing saying `can_edit`
 * (UX round 2, B1: a read-only share never shows an Edit that saves to a 403).
 * Unknown sharing (still loading, or refused) offers nothing.
 */
export function artifactEditable(opts: {
  conversationWritable: boolean;
  fileId: string | null | undefined;
  canEdit: boolean | undefined;
}): boolean {
  return opts.conversationWritable && !!opts.fileId && opts.canEdit === true;
}

/** The file extension an export of the source keeps. */
export function sourceExtension(filename: string): string {
  const dot = filename.lastIndexOf(".");
  return dot < 0 ? "txt" : filename.slice(dot + 1);
}

/** The file name of an export in another format: the base name with the new extension. */
export function exportFilename(filename: string, extension: string): string {
  const dot = filename.lastIndexOf(".");
  const base = dot < 0 ? filename : filename.slice(0, dot);
  return `${base}.${extension}`;
}
