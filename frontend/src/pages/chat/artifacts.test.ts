import { describe, expect, it } from "vitest";
import {
  ARTIFACT_EDIT_ENDED_EVENT,
  ARTIFACT_PROGRESS_EVENT,
  EMPTY_ARTIFACTS,
  activeArtifact,
  artifactEditable,
  artifactLanguage,
  artifactsReducer,
  exportFilename,
  parseCsv,
  prettyJson,
  tokenizeLine,
  type ArtifactsState,
} from "./artifacts";

function progress(state: ArtifactsState, frame: Record<string, unknown>): ArtifactsState {
  return artifactsReducer(state, {
    type: "progress",
    frame: { event: ARTIFACT_PROGRESS_EVENT, tool: "generate_file", tool_call_id: "t1", filename: "rule.sigma", file_tag: "download_file", ...frame },
  });
}

// UX round 2, B1: a read-only share of an artifact never offers Edit.
describe("artifactEditable", () => {
  it("offers Edit only when the artifact's sharing says can_edit", () => {
    expect(artifactEditable({ conversationWritable: true, fileId: "f1", canEdit: true })).toBe(true);
    expect(artifactEditable({ conversationWritable: true, fileId: "f1", canEdit: false })).toBe(false);
  });

  it("offers nothing while the sharing is unknown, on a read-only conversation or an unstored version", () => {
    expect(artifactEditable({ conversationWritable: true, fileId: "f1", canEdit: undefined })).toBe(false);
    expect(artifactEditable({ conversationWritable: false, fileId: "f1", canEdit: true })).toBe(false);
    expect(artifactEditable({ conversationWritable: true, fileId: null, canEdit: true })).toBe(false);
  });
});

describe("artifactLanguage", () => {
  it("names the text formats and leaves the others to their preview", () => {
    expect(artifactLanguage("notes.md")).toBe("markdown");
    expect(artifactLanguage("hunt.KQL")).toBe("kql");
    expect(artifactLanguage("detect.yar")).toBe("yara");
    expect(artifactLanguage("et.rules")).toBe("suricata");
    expect(artifactLanguage("deck.pdf")).toBeNull();
    expect(artifactLanguage("chart.png")).toBeNull();
    expect(artifactLanguage("README")).toBeNull();
    expect(artifactLanguage(null)).toBeNull();
  });
});

describe("artifactsReducer", () => {
  it("opens the panel on the first frame and appends at the offset", () => {
    let s = progress(EMPTY_ARTIFACTS, { offset: 0, append: "title: x\n", done: false });
    s = progress(s, { offset: 9, append: "level: high\n", done: false });
    const shown = activeArtifact(s);
    expect(shown?.artifact.language).toBe("sigma");
    expect(shown?.version.content).toBe("title: x\nlevel: high\n");
    expect(shown?.version.complete).toBe(false);
    s = progress(s, { offset: 21, append: "", done: true });
    expect(activeArtifact(s)?.version.complete).toBe(true);
  });

  it("never duplicates text when a frame is replayed", () => {
    let s = progress(EMPTY_ARTIFACTS, { offset: 0, append: "abc" });
    s = progress(s, { offset: 0, append: "abc" });
    s = progress(s, { offset: 3, append: "def" });
    expect(activeArtifact(s)?.version.content).toBe("abcdef");
  });

  it("does not reopen a panel the reader closed during the turn, until the next turn", () => {
    let s = progress(EMPTY_ARTIFACTS, { offset: 0, append: "a" });
    s = artifactsReducer(s, { type: "close" });
    s = progress(s, { offset: 1, append: "b" });
    expect(activeArtifact(s)).toBeNull();
    expect(s.artifacts[0].versions[0].content).toBe("ab");
    s = artifactsReducer(s, { type: "turn-start" });
    s = progress(s, { tool_call_id: "t2", offset: 0, append: "c" });
    expect(activeArtifact(s)?.version.content).toBe("c");
  });

  it("makes a second call on the same file a new version and keeps the old one", () => {
    let s = progress(EMPTY_ARTIFACTS, { offset: 0, append: "v1", done: true });
    s = progress(s, { tool_call_id: "t2", offset: 0, append: "v2", done: true });
    const shown = activeArtifact(s);
    expect(shown?.artifact.versions.map((v) => v.content)).toEqual(["v1", "v2"]);
    expect(shown?.index).toBe(1);
    s = artifactsReducer(s, { type: "select-version", index: 0 });
    expect(activeArtifact(s)?.version.content).toBe("v1");
  });

  it("gives a streamed version its file id once the stored file loads", () => {
    let s = progress(EMPTY_ARTIFACTS, { offset: 0, append: "body", done: true });
    s = artifactsReducer(s, { type: "loaded", fileId: "ABC", filename: "rule.sigma", content: "body", open: true });
    expect(s.artifacts[0].versions).toHaveLength(1);
    expect(s.artifacts[0].versions[0].fileId).toBe("abc");
  });

  // UX round 1, B2: a versioned panel is tested with three same-name files.
  it("offers every same-name file of the conversation as a version, whichever is opened", () => {
    const files = [
      { fileId: "F1", content: "v1" },
      { fileId: "F2", content: "v2" },
      { fileId: "F3", content: "v3" },
    ];
    const s = artifactsReducer(EMPTY_ARTIFACTS, { type: "loaded-all", filename: "notes.md", files, openFileId: "F1" });
    const shown = activeArtifact(s);
    expect(shown?.artifact.versions.map((v) => v.content)).toEqual(["v1", "v2", "v3"]);
    expect(shown?.index).toBe(0);
    expect(shown?.version.content).toBe("v1");
    const again = artifactsReducer(s, { type: "loaded-all", filename: "notes.md", files, openFileId: "F3" });
    expect(again.artifacts[0].versions).toHaveLength(3);
    expect(activeArtifact(again)?.index).toBe(2);
  });

  it("keeps a streamed version once and its order when the stored files load", () => {
    let s = progress(EMPTY_ARTIFACTS, { filename: "notes.md", offset: 0, append: "v2", done: true });
    s = artifactsReducer(s, {
      type: "loaded-all",
      filename: "notes.md",
      files: [
        { fileId: "F1", content: "v1" },
        { fileId: "F2", content: "v2" },
      ],
      openFileId: "F2",
    });
    expect(s.artifacts[0].versions.map((v) => v.fileId)).toEqual(["f1", "f2"]);
    expect(activeArtifact(s)?.index).toBe(1);
  });

  it("marks a stored version past the cap as too large", () => {
    const s = artifactsReducer(EMPTY_ARTIFACTS, {
      type: "loaded-all",
      filename: "notes.md",
      files: [
        { fileId: "F1", content: null },
        { fileId: "F2", content: "v2" },
      ],
      openFileId: "F1",
    });
    expect(activeArtifact(s)?.version.tooLarge).toBe(true);
  });

  it("marks a too large artifact without its text", () => {
    const s = progress(EMPTY_ARTIFACTS, { too_large: true, done: true });
    expect(activeArtifact(s)?.version.tooLarge).toBe(true);
  });

  it("ignores other events and non-artifact files", () => {
    expect(progress(EMPTY_ARTIFACTS, { event: "page_action_required" })).toBe(EMPTY_ARTIFACTS);
    expect(progress(EMPTY_ARTIFACTS, { filename: "x.pdf", append: "x" })).toBe(EMPTY_ARTIFACTS);
  });
});

// #5260: only a file handed to the user opens the panel; internal files stay cards.
describe("artifactsReducer, user file versus internal file", () => {
  it("never opens the panel for a code_interpreter call", () => {
    const s = progress(EMPTY_ARTIFACTS, { tool: "code_interpreter", tool_call_id: "c1", kind: "working", filename: null, file_tag: undefined, offset: 0, append: "import csv\n" });
    expect(s).toBe(EMPTY_ARTIFACTS);
    expect(activeArtifact(s)).toBeNull();
  });

  it("never opens the panel for a working file, with or without its tag", () => {
    expect(progress(EMPTY_ARTIFACTS, { filename: "notes.md", file_tag: "working_file", offset: 0, append: "x" })).toBe(EMPTY_ARTIFACTS);
    expect(progress(EMPTY_ARTIFACTS, { filename: "notes.md", file_tag: undefined, offset: 0, append: "x" })).toBe(EMPTY_ARTIFACTS);
  });

  it("opens the panel and builds a download file live", () => {
    let s = progress(EMPTY_ARTIFACTS, { filename: "plan.md", offset: 0, append: "# Plan\n" });
    s = progress(s, { filename: "plan.md", offset: 7, append: "step 1", done: true });
    const shown = activeArtifact(s);
    expect(shown?.artifact.id).toBe("plan.md");
    expect(shown?.version.content).toBe("# Plan\nstep 1");
  });

  it("keeps a stored file a card unless its artifact is on screen", () => {
    const closed = artifactsReducer(EMPTY_ARTIFACTS, { type: "saved", fileId: "F1", filename: "out.csv", content: "a,b" });
    expect(closed).toBe(EMPTY_ARTIFACTS);
    let s = progress(EMPTY_ARTIFACTS, { filename: "notes.md", offset: 0, append: "v1", done: true });
    const other = artifactsReducer(s, { type: "saved", fileId: "F9", filename: "out.csv", content: "a,b" });
    expect(other).toBe(s);
    s = artifactsReducer(s, { type: "saved", fileId: "F2", filename: "notes.md", content: "v2" });
    expect(activeArtifact(s)?.version.content).toBe("v2");
  });
});

// #5248: the edit a tool runs on the artifact on screen shows as it happens.
describe("artifactsReducer, edit tools", () => {
  it("marks the open artifact updating during an edit, and the stored revision opens and clears it", () => {
    let s = progress(EMPTY_ARTIFACTS, { filename: "notes.md", offset: 0, append: "v1", done: true });
    s = artifactsReducer(s, { type: "loaded", fileId: "F1", filename: "notes.md", content: "v1", open: true });
    s = progress(s, { tool: "edit_file_content", tool_call_id: "e1", kind: "updating", file: "f1", done: false });
    expect(activeArtifact(s)?.artifact.updating).toBe(true);
    s = artifactsReducer(s, { type: "loaded", fileId: "F2", filename: "notes.md", content: "v2", open: true });
    const shown = activeArtifact(s);
    expect(shown?.artifact.updating).toBe(false);
    expect(shown?.version.content).toBe("v2");
    expect(shown?.artifact.versions).toHaveLength(2);
  });

  it("clears updating when the edit returns without a new version, the shown version kept", () => {
    let s = progress(EMPTY_ARTIFACTS, { filename: "notes.md", offset: 0, append: "v1", done: true });
    s = artifactsReducer(s, { type: "loaded", fileId: "F1", filename: "notes.md", content: "v1", open: true });
    s = progress(s, { tool: "edit_file_content", tool_call_id: "e1", kind: "updating", file: "f1", done: false });
    s = progress(s, { tool: "edit_file_content", tool_call_id: "e1", kind: "updating", file: "f1", done: true });
    expect(activeArtifact(s)?.artifact.updating).toBe(true);
    s = progress(s, { event: ARTIFACT_EDIT_ENDED_EVENT, tool: "edit_file_content", file: "f1" });
    const shown = activeArtifact(s);
    expect(shown?.artifact.updating).toBe(false);
    expect(shown?.version.content).toBe("v1");
    expect(shown?.artifact.versions).toHaveLength(1);
  });

  it("ignores an edit of a file the panel does not hold", () => {
    const s = progress(EMPTY_ARTIFACTS, { tool: "edit_file_content", kind: "updating", file: "other.md" });
    expect(s).toBe(EMPTY_ARTIFACTS);
  });

  it("never reopens or switches the panel for an edit of an artifact not on screen", () => {
    let s = artifactsReducer(EMPTY_ARTIFACTS, { type: "loaded", fileId: "F1", filename: "notes.md", content: "v1", open: true });
    s = artifactsReducer(s, { type: "close" });
    const after = progress(s, { tool: "edit_file_content", tool_call_id: "e1", kind: "updating", file: "f1", done: false });
    expect(after).toBe(s);
    expect(activeArtifact(after)).toBeNull();
  });

  it("stores the revision of an edit whose artifact left the screen, Updating cleared, the panel kept closed", () => {
    let s = artifactsReducer(EMPTY_ARTIFACTS, { type: "loaded", fileId: "F1", filename: "notes.md", content: "v1", open: true });
    s = progress(s, { tool: "edit_file_content", tool_call_id: "e1", kind: "updating", file: "f1", done: false });
    s = artifactsReducer(s, { type: "close" });
    s = artifactsReducer(s, { type: "saved", fileId: "F2", filename: "notes.md", content: "v2" });
    expect(activeArtifact(s)).toBeNull();
    s = artifactsReducer(s, { type: "open", id: "notes.md" });
    const shown = activeArtifact(s);
    expect(shown?.artifact.updating).toBe(false);
    expect(shown?.version.content).toBe("v2");
    expect(shown?.artifact.versions).toHaveLength(2);
  });
});

describe("renderers", () => {
  it("parses quoted CSV fields and TSV", () => {
    expect(parseCsv('a,b\n"x, y","say ""hi"""\n')).toEqual([
      ["a", "b"],
      ["x, y", 'say "hi"'],
    ]);
    expect(parseCsv("a\tb\n1\t2")).toEqual([
      ["a", "b"],
      ["1", "2"],
    ]);
  });

  it("pretty prints JSON and leaves a partial text alone", () => {
    expect(prettyJson('{"a":1}')).toBe('{\n  "a": 1\n}');
    expect(prettyJson('{"a":')).toBe('{"a":');
  });

  it("highlights keys, comments and keywords", () => {
    const sigma = tokenizeLine("  Image|endswith: '\\cmd.exe' # shell", "sigma");
    expect(sigma.find((t) => t.kind === "key")?.text).toBe("Image|endswith");
    expect(sigma.find((t) => t.kind === "comment")?.text).toBe("# shell");
    const kql = tokenizeLine('SigninLogs | where ResultType != "0" // failures', "kql");
    expect(kql.some((t) => t.kind === "keyword" && t.text === "where")).toBe(true);
    expect(kql.some((t) => t.kind === "string" && t.text === '"0"')).toBe(true);
    expect(kql.map((t) => t.text).join("")).toBe('SigninLogs | where ResultType != "0" // failures');
    const yara = tokenizeLine("rule Evil { condition: any of them }", "yara");
    expect(yara.filter((t) => t.kind === "keyword").map((t) => t.text)).toEqual(["rule", "condition", "any", "of", "them"]);
  });

  it("keeps an unclosed string to its line", () => {
    const tokens = tokenizeLine('msg:"unterminated', "suricata");
    expect(tokens.map((t) => t.text).join("")).toBe('msg:"unterminated');
  });

  it("names an export after the source file", () => {
    expect(exportFilename("report.md", "html")).toBe("report.html");
    expect(exportFilename("notes", "pdf")).toBe("notes.pdf");
  });
});
