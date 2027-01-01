import assert from "node:assert/strict";
import { access, readFile, readdir } from "node:fs/promises";
import { dirname, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const packages = [
  {
    name: "plugin-sync",
    skills: ["plugin-sync"],
    root: resolve(repoRoot, "plugins", "plugin-sync"),
    files: [
      "check.md",
      "cloud-account.md",
      "status-taxonomy.md",
      "switch-source.md",
      "update-build-and-verify-runtime.md",
      "update-claude.md",
      "update-codex.md",
    ],
    references: ["cloud-account.md", "check.md", "status-taxonomy.md", "update-claude.md", "update-codex.md", "switch-source.md", "update-build-and-verify-runtime.md"],
    description: /检查、安装、更新和切换本机插件市场来源/,
    scripts: ["plugin_sync.py"],
  },
  {
    name: "retro-to-issues",
    skills: ["retro-to-issues", "severity-triage"],
    root: resolve(repoRoot, "plugins", "retro-to-issues"),
    files: [],
    references: [],
    description: /总结会话或工作流问题/,
  },
];

function disclosedReferences(text) {
  return [...text.matchAll(/`references\/([^`]+)`/g)].map((match) => match[1]);
}

test("repository-owned Skill packages keep their portable contracts", async () => {
  for (const expected of packages) {
    const frontmatter = (await readFile(resolve(expected.root, "skills", expected.name, "SKILL.md"), "utf8")).split("---")[1];
    assert.match(frontmatter, new RegExp(`^name: ${expected.name}$`, "m"));
    assert.doesNotMatch(frontmatter, /^disable-model-invocation: true$/m);
    assert.match(frontmatter, expected.description);
    assert.deepEqual((await readdir(expected.root)).sort(), [".claude-plugin", ".codex-plugin", "skills"]);
    assert.deepEqual((await readdir(resolve(expected.root, "skills"))).sort(), expected.skills);

    const skillRoot = resolve(expected.root, "skills", expected.name);
    const entries = expected.references.length ? ["SKILL.md", "references"] : ["SKILL.md"];
    if (expected.scripts?.length) entries.push("scripts");
    assert.deepEqual((await readdir(skillRoot)).sort(), entries.sort());
    if (expected.files.length) {
      assert.deepEqual(
        (await readdir(resolve(skillRoot, "references"))).sort(),
        expected.files.sort(),
      );
    }
    const content = await readFile(resolve(skillRoot, "SKILL.md"), "utf8");
    assert.deepEqual(disclosedReferences(content).sort(), expected.references.sort());
    for (const reference of expected.references) {
      await access(resolve(skillRoot, "references", reference));
      assert.match(content, new RegExp(`references/${reference.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
    }
    for (const script of expected.scripts || []) {
      await access(resolve(skillRoot, "scripts", script));
    }
  }
});

test("Severity Triage is discoverable and read-only", async () => {
  const root = resolve(repoRoot, "plugins", "retro-to-issues", "skills");
  const content = await readFile(resolve(root, "severity-triage", "SKILL.md"), "utf8");
  const frontmatter = content.split("---")[1];
  assert.match(frontmatter, /^name: severity-triage$/m);
  assert.match(frontmatter, /^description: .*架构复核.*质量或安全验收.*仓库巡查.*开发反馈.*分级/m);
  assert.doesNotMatch(frontmatter, /^disable-model-invocation:\s*true\s*$/m);
  assert.match(content, /只读.*只给建议/);
  assert.match(content, /不扫描 GitHub.*不建单.*不修复/);
  assert.match(content, /必验.*缺.*不得判.*通过/);
  const retro = await readFile(resolve(root, "retro-to-issues", "SKILL.md"), "utf8");
  assert.match(retro, /7\. 动态优先级评估。\s+- .*\.\.\/severity-triage\/SKILL\.md/);
});

test("Retro To Issues keeps the review confirmation boundary", async () => {
  const content = await readFile(
    resolve(repoRoot, "plugins", "retro-to-issues", "skills", "retro-to-issues", "SKILL.md"),
    "utf8",
  );
  assert.match(content, /只在用户审阅后写入/);
  assert.match(content, /此步骤只读。不要创建、评论、重新打开、关闭、编辑或打标签。/);
  const priority = content.match(/7\. 动态优先级评估。([\s\S]*?)8\. 给用户审阅/)?.[1];
  assert.match(priority, /降低 1 级.*\s+- 调整后最终为 P3 的问题.*仅在本次报告中列为观察项.*不建单.*不写入/);
  assert.match(priority, /从 P3 升级的问题.*按最终等级.*审阅.*确认/);
  assert.match(content, /用户确认前，不写入 GitHub。/);
  assert.ok(
    content.indexOf("用户确认前，不写入 GitHub。") < content.indexOf("9. 写入已确认记录"),
  );
});
