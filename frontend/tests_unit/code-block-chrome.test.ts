// @vitest-environment node
import { readdir, readFile } from "node:fs/promises";
import path from "node:path";
import { describe, expect, it } from "vitest";

/**
 * One code block in the app (#5742): a chat fence (ChatMarkdown) and a drafted rule
 * (DecisionArtifacts) render `components/ui/code-block.tsx`. A second file declaring the
 * code block's chrome (a `<code>` with 13 px mono text at 1.7 line height kept pre-formatted)
 * would let the two drift apart again; it renders `CodeBlock` instead.
 */

const SRC = path.resolve(__dirname, "../src");
const OWNER = "components/ui/code-block.tsx";

async function sources(dir: string): Promise<string[]> {
  const out: string[] = [];
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...(await sources(full)));
    else if (entry.name.endsWith(".tsx") && !entry.name.includes(".test.")) out.push(full);
  }
  return out;
}

function declaresCodeBlockChrome(source: string): boolean {
  return [...source.matchAll(/className="([^"]*)"/g)].some(([, classes]) => {
    const names = classes.split(/\s+/);
    return names.includes("text-[13px]") && names.includes("leading-[1.7]") && names.includes("whitespace-pre");
  });
}

describe("code block chrome", () => {
  it("is declared by the shared CodeBlock alone", async () => {
    const owners: string[] = [];
    for (const file of await sources(SRC)) {
      if (declaresCodeBlockChrome(await readFile(file, "utf8"))) owners.push(path.relative(SRC, file).split(path.sep).join("/"));
    }
    expect(owners).toEqual([OWNER]);
  });

  it("is what the chat fence and the drafted rule render", async () => {
    for (const file of ["components/chat/ChatMarkdown.tsx", "components/decisions/DecisionArtifacts.tsx"]) {
      const source = await readFile(path.join(SRC, file), "utf8");
      expect(source, file).toContain('import { CodeBlock } from "@/components/ui/code-block";');
      expect(source, file).toMatch(/<CodeBlock\b/);
    }
  });
});
