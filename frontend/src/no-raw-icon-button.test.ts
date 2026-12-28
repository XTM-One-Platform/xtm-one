/**
 * An icon-only button is the design system's `IconButton` - `yarn test`.
 *
 * A raw `<button>` around a lone glyph draws its own hit area, hover and focus
 * ring; the notification bell's "Mark as read" was 16 px wide where the small
 * `IconButton` is 24 px (#6658). The raw ones already in the tree are counted
 * per file in PENDING, which only shrinks: moving one to `IconButton` lowers
 * its count, and a new one is refused.
 */
import { expect, test } from "vitest";
import { readdirSync, readFileSync } from "node:fs";
import { join, sep } from "node:path";
import { parseSync } from "oxc-parser";

// vitest runs from frontend/ (CI and `yarn test`), as shadow-overlay-floating.test.ts.
const SRC = join(process.cwd(), "src") + sep;

const PENDING: Record<string, number> = {
  "components/arcade/ArcadeOverlay.tsx": 4,
  "components/chat/ChatMarkdown.tsx": 2,
  "components/chat/ImageLightbox.tsx": 1,
  "components/companion/PinPad.tsx": 1,
  "components/custom-dashboard/platform-fields.tsx": 1,
  "components/dashboard-grid/DashboardGrid.tsx": 2,
  "components/evaluation/PlaceboConfigFields.tsx": 1,
  "components/evaluation/evaluation-model-picker-card.tsx": 1,
  "components/evaluation/run-detail/entry-output.tsx": 1,
  "components/evaluation/run-detail/run-tags-panel.tsx": 1,
  "components/groups/AssignedItemsSection.tsx": 1,
  "components/health/HealthCompanion.tsx": 1,
  "components/layout/Sidebar.tsx": 2,
  "components/presentation/TemplateGeneratorDialog.tsx": 1,
  "components/ui/agent-flow.tsx": 5,
  "components/ui/annotation-buttons.tsx": 2,
  "components/ui/channel-picker.tsx": 1,
  "components/ui/data-table.tsx": 1,
  "components/ui/favorite-star.tsx": 1,
  "components/ui/operations-list.tsx": 1,
  "components/ui/principal-sharing-card.tsx": 2,
  "components/ui/prompt-generator.tsx": 3,
  "components/ui/property-filter.tsx": 1,
  "components/ui/run-card.tsx": 3,
  "components/ui/tag-input.tsx": 1,
  "components/ui/tool-test-dialog.tsx": 1,
  "components/ui/view-toggle.tsx": 1,
  "components/work-items/WorkItemGraphView.tsx": 3,
  "pages/Agents.tsx": 1,
  "pages/DatasetDetail.tsx": 2,
  "pages/EvaluationDetail.tsx": 6,
  "pages/Evaluations.tsx": 1,
  "pages/Files.tsx": 1,
  "pages/Intents.tsx": 5,
  "pages/KnowledgeDocuments.tsx": 1,
  "pages/NewEvaluation.tsx": 4,
  "pages/UserDetail.tsx": 2,
  "pages/Variables.tsx": 1,
  "pages/agent-detail/config/ChannelsSection.tsx": 1,
  "pages/agent-detail/config/IntentsSection.tsx": 2,
  "pages/agent-detail/config/RunnerSelectorCard.tsx": 1,
  "pages/agent-detail/config/SkillsCard.tsx": 2,
  "pages/assignment-detail/TriggerCard.tsx": 2,
  "pages/chat/BackgroundTasksBanner.tsx": 1,
  "pages/chat/ConversationFilesPanel.tsx": 3,
  "pages/flow-builder/NodeConfigPanel.tsx": 1,
  "pages/flow-builder/NodeLibraryPanel.tsx": 1,
  "pages/flow-builder/RunDialogs.tsx": 1,
  "pages/flow-builder/SpeechMicButton.tsx": 1,
  "pages/integration-detail/WebhooksCard.tsx": 1,
  "pages/integration-detail/lmstudio/LMStudioModelsTab.tsx": 1,
  "pages/new-agent-wizard/NewKnowledgeBaseInline.tsx": 1,
  "pages/profile/agent-accounts/AgentAccountDecisionsTab.tsx": 1,
  "pages/profile/agent-accounts/AgentAccountRules.tsx": 1,
  "pages/relay-group-detail/RelaysTab.tsx": 1,
  "pages/settings/ChannelManagement.tsx": 1,
  "pages/settings/GeneralAssistantSection.tsx": 1,
  "pages/settings/ModelAnnouncements.tsx": 1,
  "pages/settings/SecurityAuditSection.tsx": 1,
  "pages/xtm-one/CtemCommandCenter.tsx": 1,
  "pages/xtm-one/ctem/CtemStageCard.tsx": 1,
};

function sourceFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return entry.name === "node_modules" ? [] : sourceFiles(path);
    return entry.name.endsWith(".tsx") && !entry.name.endsWith(".test.tsx") ? [path] : [];
  });
}

type AstNode = { type: string; [key: string]: unknown };

const isNode = (value: unknown): value is AstNode => typeof (value as AstNode | null)?.type === "string";

/** White space between tags, or a comment. */
const isBlank = (child: AstNode) =>
  (child.type === "JSXText" && !String(child.value).trim()) ||
  (child.type === "JSXExpressionContainer" && (child.expression as AstNode).type === "JSXEmptyExpression");

/** The names under which a file draws an icon: the design system's `Icon`, whatever its alias, and lucide's glyphs. */
function glyphNames(program: AstNode): Set<string> {
  const names = new Set<string>();
  for (const statement of program.body as AstNode[]) {
    if (statement.type !== "ImportDeclaration") continue;
    const from = String((statement.source as AstNode).value);
    for (const specifier of statement.specifiers as AstNode[]) {
      const imported = (specifier.imported as AstNode | undefined)?.name;
      if (from === "lucide-react" || (from === "@filigran/design-system" && imported === "Icon")) {
        names.add(String((specifier.local as AstNode).name));
      }
    }
  }
  return names;
}

/** Raw `<button>` elements whose only child is an icon. */
function rawIconButtons(source: string): number {
  if (!source.includes("<button")) return 0;
  const program = parseSync("source.tsx", source, { lang: "tsx" }).program as unknown as AstNode;
  const glyphs = glyphNames(program);
  const tagName = (element: AstNode) => ((element.openingElement as AstNode).name as AstNode).name;
  let count = 0;
  const visit = (value: unknown): void => {
    if (Array.isArray(value)) return value.forEach(visit);
    if (!isNode(value)) return;
    if (value.type === "JSXElement" && tagName(value) === "button") {
      const children = (value.children as AstNode[]).filter((child) => !isBlank(child));
      if (children.length === 1 && children[0].type === "JSXElement" && glyphs.has(String(tagName(children[0])))) count += 1;
    }
    Object.values(value).forEach(visit);
  };
  visit(program);
  return count;
}

test("no new raw button is drawn around a lone icon", () => {
  const found = Object.fromEntries(
    sourceFiles(SRC)
      .map((path) => [path.slice(SRC.length).split(sep).join("/"), rawIconButtons(readFileSync(path, "utf8"))] as const)
      .filter(([, count]) => count > 0),
  );
  expect(found, "use IconButton from @filigran/design-system; lower PENDING when one is moved").toEqual(PENDING);
}, 60_000);

test("the scan counts a lone glyph and nothing else", () => {
  const count = (jsx: string) =>
    rawIconButtons(`import { Icon as DsIcon, IconButton } from "@filigran/design-system";\nimport { X } from "lucide-react";\nconst a = <div>${jsx}</div>;`);
  expect(count('<button onClick={() => go()}>\n  {/* why */}\n  <DsIcon name="check" />\n</button>')).toBe(1);
  expect(count('<button aria-label="Close"><X /></button>')).toBe(1);
  expect(count('<button><DsIcon name="check" /> Save</button>')).toBe(0);
  expect(count("<button><X /><span>Close</span></button>")).toBe(0);
  expect(count("<button><ValueBand band={band} /></button>")).toBe(0);
  expect(count("<IconButton icon={<X />} /><button />")).toBe(0);
});
