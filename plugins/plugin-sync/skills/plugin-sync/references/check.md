# Check Flow（检查流程）

本检查对选定市场的所有请求插件使用同一流程，包括附带独立命令工具的插件；不按插件名称排除。

This flow is read-only（只读）. It must not refresh（刷新）, update（更新）, install（安装）, enable（启用）, remove（移除）, or delete（删除） anything.

## Inputs（输入）

- marketplace（插件市场） name, default `my-agent-skills-marketplace`.
- Plugin（插件） names, default all installed plugins from that marketplace（插件市场）.
- Optional repository path if remote marketplace（远端市场） comparison is needed.

## Client Target（客户端目标）

按主 Skill（技能）的 Client Target（客户端目标）规则定位 Codex（代码代理）和 Claude（代码代理）。同一客户端的所有检查复用该目标；输出程序路径、来源及客户端返回的市场目录或安装路径。

下文的 `<codex-target>`（Codex 目标）和 `<claude-target>`（Claude 目标）表示已解析的客户端调用，不得重新从当前会话定位。

## Codex（代码代理） Checks（检查）

1. Check marketplace subscription（市场订阅）:

```powershell
<codex-target> plugin marketplace list --json
```

2. Check installed and available Plugin（插件） state for the marketplace（插件市场）:

```powershell
<codex-target> plugin list --marketplace <marketplace> --available --json
```

3. If the marketplace root（市场目录） is reported, inspect snapshot metadata（快照元数据） only if the file exists:

```text
<marketplace-root>/.codex-marketplace-install.json
```

4. If needed, inspect local snapshot manifest（本地快照清单） versions:

```text
<marketplace-root>/plugins/<plugin>/.codex-plugin/plugin.json
```

## Claude（代码代理） Checks（检查）

1. Check marketplace subscription（市场订阅）:

```powershell
<claude-target> plugin marketplace list
```

2. Check installed Plugin（已安装插件） state:

```powershell
<claude-target> plugin list --json
```

3. Use `--available --json` only when installed state is not enough; the output can be large:

```powershell
<claude-target> plugin list --available --json
```

4. If needed, inspect local snapshot manifest（本地快照清单） versions:

```text
<marketplace-root>/plugins/<plugin>/.claude-plugin/plugin.json
```

## Skill Root（技能根目录） Checks（检查）

Junction（目录联接）形态的 Plugin（插件）不出现于市场命令的输出，必须单独列技能根目录核对。对每个客户端运行一次：

```powershell
Get-ChildItem "$env:USERPROFILE\.agents\skills" -Force | Select-Object Name, LinkType, @{n='Target';e={$_.Target -join ';'}}
Get-ChildItem "$env:USERPROFILE\.claude\skills" -Force | Select-Object Name, LinkType, @{n='Target';e={$_.Target -join ';'}}
```

判定每条：

- `LinkType` 为空的是第三方真实目录，不属于本仓库，跳过。
- `Target` 等于 `<repo>/plugins/<plugin>/skills/<skill>` → `skill_link_current`。
- `Target` 落在另一个技能根目录下 → `skill_link_chained`，报出中间那一跳。
- 条目只在一个客户端出现 → `skill_link_missing`，报出缺失端。
- 对每条 `skill_link_current`，确认 `<root>/<name>/SKILL.md` 可读，确认联接没有指向已被删除的目标。

`realpath`（真实路径）会一路解析到仓库，看不出层级；只有客户端的链接视图（`LinkType` 与 `Target`）能给出真实跳数。

## Remote（远端） Check（检查）

If a repository path is available and remote comparison is useful, prefer no-write remote checks:

```powershell
git -C <repo> ls-remote origin refs/heads/marketplace
```

Do not fetch（拉取远端引用） unless the user authorizes a local Git（版本管理） metadata update or the repository already has the needed ref.

## 第三端首次接入前检查与只读复查

仅适用 Antigravity（第三端）。从已安装技能目录使用随包脚本，原同步记录必须使用同一份可信的绝对路径。先核对主人批准的对象、来源和操作。不要把原记录、账号回执或本机配置发到外部。

```text
python -B <技能目录>/scripts/plugin_sync.py skills --client antigravity --state <原同步记录绝对路径> --bundle <dot-release-packages.tar绝对路径> --evidence <批准证据绝对路径>
```

- 默认只读。首次固定九个自有开发包与获批的 Matt（第三方作者）正式适配整包。可重复传 `--select <插件名>=dev`（开发版）和 `--select mattpocock-skills-private=release`（正式版），首次显式选择时须给齐上述整批。后续选源、更新与中断恢复见同目录的 `switch-source.md`（来源切换）。开发流程只登记，不调用。
- 开发来源按 `D:\My Project\my-agent-skills` 主仓开发市场清单、发布登记和实际内容核对。七项使用完整源码包，两项命令工具核对主仓生成的完整开发包及证明。主仓须可访问且相关输入干净，不猜当前工作目录，不自动构建或下载。
- 证据中 `release`（正式发布信息）沿用账号交付的仓库、标签、提交、发布时间和非草稿非预发布字段。另给 `expectedSha256`（独立核准的私包压缩文件完整摘要）。须有本地正式标签，核对标签私有来源清单与当前批准内容一致。禁止仅凭待验归档自行批准。先核实全部来源和用户目录冲突，展示逐包目录、版本和技能差异。
- 只读检查成功时退出码为 0，返回 `planned`（待应用，列出拟增目录）或 `checked`（已登记且检查通过）。核对私包长期目录 `~/.gemini/plugin-sync/packages/<插件名>/<压缩包完整摘要>` 和 `~/.gemini/config/skills.json`（全局技能配置）中各技能根。遇到缺件、同名、用户接管或无法证明写入归属时，按报告中的路径和差异停查，不删锁、不手改记录。
- 中断复查返回非零，状态为 `pending`（待续办）。查看 `phase`（阶段）和 `reason`（原因）。阶段为 `pending`（尚未写配置）时，`add`（尚缺的目录）列出待增条目。阶段为 `written`（配置已写，待核验并完成记录）时，目录已齐，无需重写配置。
- 换进程沿用原记录复查，可省略归档和证据。返回非零代表未完成，包括 `pending`（中断待核实）。本流程不写入。另获授权的首次应用按技能正文办理。真实新会话另验原生发现及来源，项目经理只实际调用获批的需求澄清、规格、拆票、复盘及依赖，遵守角色职责和目标仓库规则，只交对话候选。

## Result（结果）

Classify each Plugin（插件） with `status-taxonomy.md`. If update is needed, report the exact command as a suggested next step, but do not run it without authorization.
