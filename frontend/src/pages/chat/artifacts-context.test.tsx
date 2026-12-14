// A close of the artifact panel holds for its own turn only: the next turn's
// `download_file` opens the panel again and streams in it (#5260). The chat
// page wires `useArtifactsTurnStart` on the turn's running flag.

import { describe, expect, it } from "vitest";
import { act, renderHook } from "@testing-library/react";

import { ARTIFACT_PROGRESS_EVENT, activeArtifact } from "@/pages/chat/artifacts";
import { useArtifactsTurnStart, useChatArtifacts } from "@/pages/chat/artifacts-context";

function setup() {
  const hook = renderHook(
    ({ working }) => {
      const artifacts = useChatArtifacts("c-1");
      useArtifactsTurnStart(working, artifacts.dispatch);
      return artifacts;
    },
    { initialProps: { working: false } },
  );
  const frame = (toolCallId: string, filename: string, append: string) =>
    act(() =>
      hook.result.current.onProgress({
        event: ARTIFACT_PROGRESS_EVENT,
        tool: "generate_file",
        tool_call_id: toolCallId,
        filename,
        file_tag: "download_file",
        offset: 0,
        append,
        done: false,
      }),
    );
  return { hook, frame };
}

describe("useArtifactsTurnStart", () => {
  it("opens the panel on a later turn's download_file after the reader closed it", () => {
    const { hook, frame } = setup();
    hook.rerender({ working: true });
    frame("t1", "guide.md", "# One");
    expect(activeArtifact(hook.result.current.state)?.artifact.filename).toBe("guide.md");

    act(() => hook.result.current.dispatch({ type: "close" }));
    expect(activeArtifact(hook.result.current.state)).toBeNull();
    hook.rerender({ working: false });

    hook.rerender({ working: true });
    frame("t2", "backup-guide.md", "# Two");
    const shown = activeArtifact(hook.result.current.state);
    expect(shown?.artifact.filename).toBe("backup-guide.md");
    expect(shown?.version.content).toBe("# Two");
  });

  it("keeps the panel closed for the rest of the turn it was closed in", () => {
    const { hook, frame } = setup();
    hook.rerender({ working: true });
    frame("t1", "guide.md", "# One");
    act(() => hook.result.current.dispatch({ type: "close" }));
    frame("t2", "other.md", "# Other");
    expect(activeArtifact(hook.result.current.state)).toBeNull();
  });
});
