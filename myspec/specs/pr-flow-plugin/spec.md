# pr-flow-plugin Specification

## Purpose

Define the reusable PR Flow（拉取请求流程）Plugin（插件） for personal repositories, including repository configuration, diagnose stop states, complete lifecycle handling, cleanup, hotfix, tweak, and configurable review gate behavior.

## Requirements

### Requirement: PR Flow Plugin package
系统 MUST 提供 `pr-flow` Plugin（插件），用于个人仓库复用 PR Flow（拉取请求流程）。

#### Scenario: Skill entrypoints expose source repository commands
- **WHEN** maintainer（维护者）reads a PR Flow Skill（拉取请求流程技能）inside the source repository（源码仓库）
- **THEN** command examples for diagnose、complete、cleanup、hotfix and tweak（诊断、收尾、清理、热修复和小改） MUST point to `plugins/pr-flow/skills/pr-flow/scripts/pr_flow.py`
- **THEN** command examples MUST NOT point to a missing root-level `scripts/pr_flow.py`
- **THEN** command examples MUST NOT point to an installed-skill relative `../pr-flow/scripts/pr_flow.py` path when documenting source repository（源码仓库） usage（用法）
### Requirement: Repository PR Flow configuration
系统 MUST 使用 `.pr-flow/config.yaml` 保存仓库共享 PR Flow 配置，并将该文件纳入 Git（版本管理）。

#### Scenario: Agent-driven init prepares confirmed configuration
- **WHEN** 用户通过 `pr-flow-init` Skill（初始化技能）启用 PR Flow（拉取请求流程）
- **THEN** agent（代理）MUST 通过对话收集运行配置和 GitHub（代码托管平台）配置意图
- **THEN** agent（代理）MUST 展示 `.pr-flow/config.yaml` 草案、校验结果和配置建议
- **THEN** agent（代理）MUST 在用户明确确认后才写入本地文件

#### Scenario: Init creates local configuration from confirmed input
- **WHEN** 用户确认 repo init（仓库初始化）配置
- **THEN** 系统 MUST 创建 `.pr-flow/config.yaml`
- **THEN** 系统 MUST 创建 PR body template（拉取请求正文模板）
- **THEN** 系统 MUST 创建 `.pr-flow/.gitignore`，忽略本地运行记录和最后状态
- **THEN** init（初始化）脚本 MAY 写入已确认的本地配置文件
- **THEN** init（初始化）脚本 MUST NOT 进行终端交互式问答
- **THEN** init（初始化）脚本 MUST 在任何本地写入前要求已确认配置输入
- **THEN** init（初始化）脚本 MUST NOT silently write generated defaults when only `--base-branch`（目标分支参数） or no config input is provided

#### Scenario: Init does not write GitHub settings
- **WHEN** 用户运行 repo init（仓库初始化）
- **THEN** 系统 MUST 输出 GitHub Rulesets（GitHub 规则集）建议配置
- **THEN** 系统 MUST NOT 调用 `gh api` 或其他 GitHub API（接口）写入远端仓库设置
- **THEN** 系统 MUST NOT 声称已回读验证 GitHub Rulesets（GitHub 规则集）

#### Scenario: Defaults and branch overrides
- **WHEN** `.pr-flow/config.yaml` 声明配置
- **THEN** 配置 MUST 支持 `defaults` 默认规则
- **THEN** 配置 MUST 支持 `branches` 分支覆盖
- **THEN** 分支覆盖 MUST 只覆盖该目标分支需要改变的字段

#### Scenario: Setup suggestions are not runtime commands
- **WHEN** `.pr-flow/config.yaml` 包含 `setup.github`（GitHub 配置建议）
- **THEN** complete、cleanup、hotfix、tweak 和 diagnose（收尾、清理、热修复、小改、诊断）命令 MUST NOT 把 `setup.github` 作为运行配置消费
- **THEN** `setup.github` MUST 只作为 agent（代理）继续人工配置 GitHub（代码托管平台）的建议输入
### Requirement: Diagnose stop states
系统 MUST 提供 diagnose（诊断）入口，用于解释当前 PR Flow 卡点，并输出固定 stop state（停机状态）。

#### Scenario: Feature branch has no PR yet
- **WHEN** diagnose（诊断）runs on a non-base branch（非目标分支）
- **AND** the branch already has upstream（上游分支）
- **AND** `gh pr view`（查看拉取请求） reports no PR（拉取请求）
- **THEN** diagnose（诊断） MUST output `DISPATCH_REQUIRED`（需要外部进展）
- **THEN** diagnose（诊断） MUST use `pr_missing` as reason（原因）
- **THEN** diagnose（诊断） MUST provide `complete`（收尾） as the next command（下一步命令）

#### Scenario: Feature branch has no upstream yet
- **WHEN** diagnose（诊断）runs on a non-base branch（非目标分支）
- **AND** the branch has no upstream（上游分支）
- **AND** `complete`（收尾） can own safe auto-push（自动推送） handling
- **THEN** diagnose（诊断） MUST output `DISPATCH_REQUIRED`（需要外部进展）
- **THEN** diagnose（诊断） MUST use `missing_upstream` as reason（原因）
- **THEN** diagnose（诊断） MUST preserve the missing upstream（缺少上游分支） fact in stop-state details（停止状态详情）
- **THEN** stop-state details（停止状态详情） MUST include `branch`（分支） and `baseBranch`（目标分支）
- **THEN** diagnose（诊断） MUST provide `complete`（收尾） as the next command（下一步命令） using the existing PR body（拉取请求正文） next-command format with `--summary` and `--scope`
- **THEN** diagnose（诊断） MUST NOT present manual `git push`（推送） as the only next step
### Requirement: Complete PR lifecycle
系统 MUST 提供 complete（完整流程），从当前分支创建或同步活动 PR（拉取请求）到合并后清理。仅 `OPEN`（未合并）状态的同名 PR（拉取请求）可作为当前活动 PR（拉取请求）。

#### Scenario: Recoverable PR view failure after creation
- **WHEN** `complete`（收尾）成功创建 PR（拉取请求）
- **AND** 随后的 `gh pr view`（查看拉取请求）暂时无法读取同一个 PR（拉取请求）
- **THEN** complete（收尾） MUST NOT output `EXCEPTION_REQUIRED`（需要异常处理）
- **THEN** complete（收尾） MUST output `DISPATCH_REQUIRED`（需要外部进展）
- **THEN** stop-state details（停止状态详情） MUST use `gh_pr_view_transient_failed` as reason（原因）
- **THEN** stop-state details（停止状态详情） MUST include `transientCategory: post_create_view`（创建后查看分类）
- **THEN** stop-state details（停止状态详情） MUST include a command（命令） to retry the same `complete`（收尾） operation

#### Scenario: Terminal same-name PR starts a new batch
- **WHEN** `complete`（收尾）在当前分支查询到状态为 `MERGED`（已合并）或 `CLOSED`（已关闭）的同名 PR（拉取请求）
- **THEN** 系统 MUST NOT 使用该 PR（拉取请求）的 `headRefOid`（源提交）进行基线校验
- **THEN** 系统 MUST 使用当前 `HEAD`（当前提交）校验最新远端目标分支
- **THEN** 系统 MUST 推送当前批次并创建新的 PR（拉取请求）
### Requirement: Review gate modes
系统 MUST 只支持 GitHub（代码托管平台）和 skip（跳过）两种 review gate（审查门禁）模式。

#### Scenario: GitHub review gate
- **WHEN** `reviewGate.mode` 为 `github`
- **THEN** 系统 MUST 读取 PR（拉取请求）的 `reviewDecision`（审查结论）
- **THEN** 系统 MUST 在 `CHANGES_REQUESTED`（要求修改）或 `REVIEW_REQUIRED`（需要审查）时阻止合并

#### Scenario: Skipped review gate
- **WHEN** `reviewGate.mode` 为 `skip`
- **THEN** 系统 MUST 跳过 review gate（审查门禁）
- **THEN** 系统 MUST NOT 读取本地 review evidence（审查证据）

#### Scenario: Unsupported review gate modes
- **WHEN** `reviewGate.mode` 为 `local`、`dual` 或其他非支持值
- **THEN** validate（校验） MUST 报告 unsupported review gate mode（不支持的审查门禁模式）
- **THEN** complete（收尾） MUST NOT treat that mode as local review evidence（本地审查证据）

#### Scenario: Deprecated evidence path is reported
- **WHEN** `.pr-flow/config.yaml`（配置文件） contains `defaults.reviewGate.evidencePath`（审查证据路径）
- **THEN** validate（校验） MUST report a warning（警告） that the field is deprecated（已废弃） and not read
- **THEN** complete（收尾） MUST NOT treat `evidencePath`（审查证据路径） as local review evidence（本地审查证据）
### Requirement: Cleanup merged PR
系统 MUST 提供 cleanup（清理）入口，安全清理已合并 PR（拉取请求）的本地和远端源分支，将本地目标分支同步到最新远端目标提交；当该分支未被其他工作树占用时，当前工作树 MUST 切回该分支，否则 MUST 保持安全的 detached HEAD（分离头）并记录原因。

#### Scenario: Cleanup merged PR
- **WHEN** PR（拉取请求）已合并、工作区干净、源分支未被其他工作树占用、本地目标分支可以安全快进，且没有其他工作树检出该目标分支
- **THEN** 系统 MUST fetch（拉取）并解析最新远端目标提交
- **THEN** 系统 MUST 将本地目标分支安全快进到同一提交
- **THEN** 系统 MUST 在删除任一源分支前切换当前工作树至该目标分支
- **THEN** 系统 MUST 删除已合并 PR（拉取请求）的远端源分支和本地源分支
- **THEN** 系统 MUST 回读并仅在当前 `HEAD`、本地目标分支和最新远端目标提交一致后输出清理完成状态和目标提交
- **THEN** 完成状态 MUST 记录 `currentBranch` 为目标分支，并记录 `baseCheckout.status` 为 `checked_out`

#### Scenario: Cleanup creates a missing local base branch
- **WHEN** PR（拉取请求）已合并且本地目标分支不存在
- **THEN** cleanup（清理） MUST 在最新远端目标提交创建本地目标分支
- **THEN** 当前工作树 MUST 切换至该目标分支
- **THEN** cleanup（清理） MUST 在删除任一源分支前回读并确认当前 `HEAD`、本地目标分支和最新远端目标提交一致

#### Scenario: Cleanup retries from a synchronized base branch
- **WHEN** 先前的 cleanup（清理）已将当前工作树切换至本地目标分支，但远端或本地源分支删除尚未完成
- **AND** 当前 `HEAD`、本地目标分支和最新远端目标提交一致
- **THEN** cleanup（清理） MUST accept the current target branch as a retry starting point（接受当前目标分支作为重试起点）
- **THEN** cleanup（清理） MUST retry only the remaining safe source-branch deletion steps（仅重试剩余的安全源分支删除步骤）
- **WHEN** 当前 `HEAD` 或本地目标分支不等于最新远端目标提交
- **THEN** cleanup（清理） MUST stop before changing the current target branch or deleting either source branch（在修改当前目标分支或删除任一源分支前停止）

#### Scenario: Cleanup refuses unsafe state
- **WHEN** PR（拉取请求）未合并、工作区不干净、源分支等于目标分支、源分支不匹配当前 PR（拉取请求）、远端目标提交不可用，或本地目标分支无法安全快进
- **THEN** cleanup（清理） MUST refuse execution（拒绝执行）
- **THEN** cleanup（清理） MUST output `EXCEPTION_REQUIRED`（需要异常处理） or a more specific stop state（更具体停止状态）
- **THEN** cleanup（清理） MUST NOT overwrite local-only target commits（覆盖本地独有的目标分支提交）

#### Scenario: Cleanup refuses a source branch occupied by another worktree
- **WHEN** 任何其他工作树仍检出待删除的本地源分支
- **THEN** cleanup（清理） MUST stop before deleting either the remote or local source branch（删除远端或本地源分支）
- **THEN** stop-state details（停止状态详情） MUST identify the occupying worktree（占用工作树）

#### Scenario: Cleanup handles a base branch occupied by another worktree
- **WHEN** 任何其他工作树检出本地目标分支
- **AND** 该分支已等于最新远端目标提交
- **THEN** cleanup（清理） MUST continue without updating or checking out that target branch
- **THEN** 当前工作树 MUST remain at the latest remote target commit in detached HEAD（最新远端目标提交的分离头）
- **THEN** cleanup（清理） MUST 删除已合并 PR（拉取请求）的远端源分支和本地源分支
- **THEN** 完成状态 MUST record `baseCheckout.status: skipped`、`baseCheckout.reason: base_branch_occupied` and the occupying worktree（记录跳过状态、原因和占用工作树）
- **WHEN** 被占用的目标分支落后于最新远端目标提交
- **AND** 占用工作树仍检出该目标分支、工作区和暂存区干净、无进行中的 Git（版本管理）操作、当前提交仍等于预检提交，且可以安全快进
- **THEN** cleanup（清理） MUST 在占用工作树中使用 `git merge --ff-only`（仅快进合并）同步目标分支
- **THEN** cleanup（清理） MUST 刷新本地 remote-tracking branch（远端跟踪分支）副本
- **THEN** cleanup（清理） MUST 在删除源分支前确认远端跟踪分支、本地目标分支和当前提交均等于本轮最新远端目标提交
- **THEN** 当前工作树 MUST remain at the latest remote target commit in detached HEAD（最新远端目标提交的分离头）并完成源分支清理
- **WHEN** 任一安全条件不满足或仅快进失败
- **THEN** cleanup（清理） MUST fail closed（安全关闭）并在删除任一源分支前停止
- **THEN** stop-state details（停止状态详情） MUST identify the occupying worktree（占用工作树）

#### Scenario: Cleanup handles a base branch occupied during checkout
- **WHEN** cleanup（清理）在预检时没有发现其他工作树检出本地目标分支
- **AND** cleanup（清理）在删除任一源分支前尝试检出该目标分支时失败
- **THEN** 系统 MUST reread the worktree list（重新读取工作树清单）而非解析 Git（版本管理）错误文本
- **WHEN** 刷新后的工作树清单显示其他工作树检出目标分支，且该分支已等于最新远端目标提交
- **THEN** cleanup（清理） MUST remain at the latest remote target commit in detached HEAD（保持在最新远端目标提交的分离头）并完成源分支清理
- **THEN** 完成状态 MUST record `baseCheckout.status: skipped`、`baseCheckout.reason: base_branch_occupied` and the occupying worktree（记录跳过状态、原因和占用工作树）
- **WHEN** 刷新后的工作树清单未显示占用，或被占用分支不等于最新远端目标提交
- **THEN** cleanup（清理） MUST stop before deleting either source branch（在删除任一源分支前停止）
- **THEN** stop-state details（停止状态详情） MUST preserve checkout failure diagnostics（保留目标分支检出失败的诊断信息）

#### Scenario: Cleanup serializes competing base branch checkouts
- **WHEN** 两个不同工作树的 cleanup（清理）同时处理同一个本地目标分支
- **THEN** 系统 MUST only serialize the target-branch occupancy check、local target update、checkout decision and commit readback（仅串行化目标分支占用检查、本地目标更新、检出决定和提交回读）
- **THEN** 系统 MUST NOT serialize PR（拉取请求）查询、检查等待、合并或源分支删除
- **THEN** 第一个完成该临界区的 cleanup（清理） MAY 检出未被占用的目标分支
- **THEN** 后续 cleanup（清理） MUST 重新读取工作树清单，并在目标分支已同步时保持 detached HEAD（分离头）完成其源分支清理
- **THEN** 系统 MUST NOT leave more than one worktree checked out on the same local target branch（使多个工作树同时检出同一本地目标分支）

#### Scenario: Cleanup branch protection scope
- **WHEN** cleanup（清理）处理已合并 PR（拉取请求）
- **THEN** 系统 MUST NOT 删除本地或远端目标分支
- **THEN** 系统 MUST NOT 查询或自动配置 GitHub Branch Protection（GitHub 分支保护）或 Rulesets（规则集）

#### Scenario: Cleanup does not invent authorization
- **WHEN** cleanup（清理）按配置和当前状态可安全执行
- **THEN** 系统 MUST NOT 因 authorization phrase（授权短语）功能额外要求确认
### Requirement: Hotfix direct push path
系统 MUST 提供 hotfix（热修复）路径，用于紧急直推显式允许的目标分支。

#### Scenario: Hotfix allowed branch
- **WHEN** 用户运行 hotfix
- **THEN** 目标分支 MUST 在配置中显式 `allowHotfixPush: true`
- **THEN** 用户 MUST 显式指定目标分支

#### Scenario: Hotfix base matches target
- **WHEN** 用户运行 hotfix
- **THEN** 系统 MUST fetch（拉取）目标远端分支
- **THEN** 当前提交 MUST 基于目标分支最新 head commit
- **THEN** 系统 MUST 拒绝旧 base（基线）或错误 base 的 hotfix

#### Scenario: Hotfix verification and confirmation
- **WHEN** 用户运行 hotfix
- **THEN** 系统 MUST 先确认 authorization phrase 配置存在且算法受支持
- **THEN** 系统 MUST 运行 `hotfix.verifyCommand`
- **THEN** `hotfix.verifyCommand` MAY 使用 build-and-verify（构建与验证）`--full`（完整）模式
- **THEN** 验证通过后系统 MUST 校验 authorization phrase
- **THEN** 确认通过后系统 MAY push 到受保护分支

#### Scenario: Hotfix remote verification
- **WHEN** hotfix push 完成
- **THEN** 系统 MUST 回读远端目标分支
- **THEN** 远端目标分支 MUST 等于预期 head commit
- **THEN** 系统 MUST 写入最小本地审计记录
### Requirement: Tweak PR path
系统 MUST 提供 tweak（非 bug 小改动）路径，用于跳过 review gate（审查门禁）但保留 PR（拉取请求）流程。

#### Scenario: Tweak requires PR
- **WHEN** 用户运行 tweak
- **THEN** 系统 MUST 创建或同步活动 PR
- **THEN** 系统 MUST 等待 checks、合并 PR 并执行 cleanup
- **THEN** 系统 MUST 跳过 review gate

#### Scenario: Tweak reuses safe auto-push
- **WHEN** 用户在功能分支运行 tweak（小改）
- **AND** 本地工作区干净
- **AND** 当前分支不是 `defaults.baseBranch`（默认目标分支）
- **AND** GitHub（代码托管平台）远端确认当前分支没有 active rules（有效规则）
- **AND** 当前分支没有 upstream（上游分支）或本地提交尚未推送
- **THEN** tweak（小改） MUST reuse the same safe auto-push（安全自动推送） behavior as complete（收尾）
- **THEN** 推送成功后 MUST continue to create or sync PR（拉取请求）

#### Scenario: Tweak reason
- **WHEN** 用户运行 tweak
- **THEN** 用户 MUST 提供 reason（原因）
- **THEN** reason（原因） MUST only justify using the tweak（小改） path
- **THEN** 系统 MUST NOT 在 PR body（拉取请求正文）中写入独立的 tweak path（小改路径）正文或 reason（原因）
- **THEN** PR body（拉取请求正文） MUST use the same `Summary`、`Scope` and `Closing References` sections as `complete`（收尾）

#### Scenario: Terminal same-name PR starts a new batch
- **WHEN** `tweak`（小改）在当前分支查询到状态为 `MERGED`（已合并）或 `CLOSED`（已关闭）的同名 PR（拉取请求）
- **THEN** 系统 MUST NOT 使用该 PR（拉取请求）的 `headRefOid`（源提交）进行基线校验
- **THEN** 系统 MUST 使用当前 `HEAD`（当前提交）校验最新远端目标分支
- **THEN** 系统 MUST 推送当前批次并创建新的 PR（拉取请求）
### Requirement: Authorization phrase confirmation
系统 MUST 支持仓库共用 authorization phrase，用于替代用户说“我确认”。

#### Scenario: Authorization phrase source boundary
- **WHEN** PR Flow hotfix（拉取请求流程热修复） requires authorization phrase（授权短语）
- **THEN** the Skill（技能） MUST require manual input from the current conversation
- **THEN** the Skill（技能） MUST prohibit reading or reusing authorization phrase（授权短语） from memory（记忆）、history summaries（历史摘要）、logs（日志）、Issue（问题单） or reports（报告）
### Requirement: PR Flow init validates confirmed configuration
系统 MUST 提供只读配置校验能力，用于校验 `pr-flow-init` Skill（初始化技能）生成的配置草案。

#### Scenario: Validate reports CodeQL default setup task
- **WHEN** validate（校验） reads a config（配置） that declares CodeQL code scanning（代码扫描） guidance
- **THEN** validate（校验） MUST output a remote task（远端待办） to enable CodeQL Default setup（CodeQL 默认配置）
- **THEN** validate（校验） MUST output a remote task（远端待办） to configure GitHub Rulesets（GitHub 规则集） CodeQL code scanning（CodeQL 代码扫描）
- **THEN** validate（校验） MUST NOT call GitHub API（GitHub 接口） or `gh` CLI（GitHub 命令行工具） to inspect remote CodeQL Default setup（CodeQL 默认配置）
- **THEN** validate（校验） MUST NOT report remote CodeQL Default setup（CodeQL 默认配置） as confirmed
- **WHEN** the project（项目） has a local workflow（工作流） using `codeql-action`
- **THEN** validate（校验） MUST still output the CodeQL Default setup（CodeQL 默认配置） remote task（远端待办）
### Requirement: PR Flow init uses scenario-oriented progressive-disclosure guidance
系统 MUST 让 PR Flow init（拉取请求流程初始化）的 Plugin（插件）和 Skill（技能）内容使用用户场景组织和 progressive disclosure（渐进式披露），并用固定问答模板约束 agent（代理）初始化流程。

#### Scenario: Questionnaire separates CodeQL security from status checks
- **WHEN** agent（代理）执行 `pr-flow-init` Skill（初始化技能）
- **THEN** questionnaire（问答模板）MUST ask CodeQL security check（CodeQL 安全检查） before PR status checks（拉取请求状态检查）
- **THEN** if the user does not enable CodeQL security check（CodeQL 安全检查）, the later PR status checks（拉取请求状态检查） question MUST NOT offer `Analyze Python`, `Analyze (python)`, `Analyze (actions)` or `CodeQL` CodeQL-related checks（CodeQL 相关检查）
- **THEN** if the user enables CodeQL security check（CodeQL 安全检查）, the later PR status checks（拉取请求状态检查） question MUST default to non-security-scan checks（非安全扫描检查） and MUST NOT present CodeQL-related checks（CodeQL 相关检查） as status check（状态检查） options
- **THEN** questionnaire（问答模板）MUST treat `Require code scanning results`（要求代码扫描结果） as the primary CodeQL security gate（CodeQL 安全门禁）
### Requirement: PR Flow init presents executable GitHub setup guidance
PR Flow init（拉取请求流程初始化）MUST separate local config writes（本地配置写入） from GitHub setup guidance（GitHub 配置建议） and present GitHub guidance as executable manual tasks.

#### Scenario: Remote governance changes require current confirmation
- **WHEN** PR Flow init（拉取请求流程初始化）mentions GitHub Rulesets（GitHub 规则集）、branch protection（分支保护）、workflow variables（工作流变量） or repository settings（仓库设置）
- **THEN** Skill（技能） guidance MUST prohibit modifying those remote settings without explicit confirmation in the current conversation
- **THEN** without confirmation, the Skill（技能） MUST only output remote tasks（远端待办）
### Requirement: PR Flow init derives review gate mode from branch protection choice
系统 MUST 由 `pr-flow-init`（初始化）branch protection（分支保护）选择派生 review gate（审查门禁）模式，不新增单独 review gate mode（审查门禁模式）问题。

#### Scenario: Protected branches derive GitHub review gate
- **WHEN** 用户在 branch protection（分支保护）步骤选择一个或多个 protected branch（受保护分支）
- **THEN** init（初始化）草案 MUST 写入 `defaults.reviewGate.mode: github`
- **THEN** init（初始化）草案 MUST NOT require local review evidence（本地审查证据）

#### Scenario: No protected branches derive skipped review gate
- **WHEN** 用户在 branch protection（分支保护）步骤选择暂不配置远端保护
- **THEN** init（初始化）草案 MUST 写入 `defaults.reviewGate.mode: skip`
- **THEN** init（初始化）草案 MUST NOT keep or infer `defaults.reviewGate.mode: github`
### Requirement: PR body template and closing references
系统 MUST 让 PR Flow（拉取请求流程）在 `complete`（收尾）和 `tweak`（小改）路径中生成、校验并保留可审计的 PR body（拉取请求正文）。

#### Scenario: Init creates three-section PR body template
- **WHEN** `init`（初始化）写入 `.pr-flow/pr-template.md`（拉取请求正文模板）
- **THEN** 模板 MUST 包含 `Summary`、`Scope` 和 `Closing References` 三个章节
- **THEN** 模板 MUST 为每个章节提供注释形式的说明和填写指南
- **THEN** 默认配置 `defaults.pr.requiredSections` MUST 只包含 `Summary`、`Scope` 和 `Closing References`

#### Scenario: Complete requires explicit PR body inputs
- **WHEN** 用户运行 `complete`（收尾）
- **AND** `--summary` 或 `--scope` 缺失或为空
- **THEN** `complete`（收尾） MUST NOT 自动推送、创建、同步或合并 PR（拉取请求）
- **THEN** `complete`（收尾） MUST output `EXCEPTION_REQUIRED`（需要人工处理）
- **THEN** stop state（停止状态） details（详情） MUST include `reason: pr_body_required`、缺失参数和可执行 `nextCommand`（下一步命令）

#### Scenario: Tweak uses same PR body inputs
- **WHEN** 用户运行 `tweak`（小改）
- **AND** `--summary` 或 `--scope` 缺失或为空
- **THEN** `tweak`（小改） MUST NOT 创建、同步或合并 PR（拉取请求）
- **THEN** `tweak`（小改） MUST output `EXCEPTION_REQUIRED`（需要人工处理）
- **THEN** stop state（停止状态） details（详情） MUST include `reason: pr_body_required`、缺失参数和可执行 `nextCommand`（下一步命令）

#### Scenario: Closing references are rendered from explicit issue numbers
- **WHEN** `complete`（收尾）或 `tweak`（小改）收到一个或多个 `--fixes <number>` 参数
- **THEN** PR body（拉取请求正文） MUST 在 `Closing References`（关闭引用）章节写入 GitHub（代码托管平台）支持的 `Fixes #<number>` 引用
- **THEN** 系统 MUST NOT 从分支名、提交信息、历史 issue（问题单）或 PR（拉取请求）状态自动推测 issue（问题单）编号

#### Scenario: No closing references are explicit
- **WHEN** `complete`（收尾）或 `tweak`（小改）没有收到 `--fixes` 参数
- **THEN** PR body（拉取请求正文） MUST 在 `Closing References`（关闭引用）章节写入 `None`

#### Scenario: New PR uses generated body
- **WHEN** `complete`（收尾）或 `tweak`（小改）创建新的 PR（拉取请求）
- **THEN** 新建 PR（拉取请求） MUST 使用统一生成的 PR body（拉取请求正文）
- **THEN** 系统 MUST NOT 保留 `gh pr create --fill`（自动填充）生成的正文来替代统一正文
- **THEN** "不覆盖已有人工正文"规则 MUST only apply to PR（拉取请求）在当前命令开始前已经存在且正文非空的情况

#### Scenario: Empty or invalid template is rejected
- **WHEN** 配置要求 PR body template（拉取请求正文模板）或 requiredSections（必需章节）
- **AND** 模板缺失、模板为空或缺少 requiredSections（必需章节）
- **THEN** `complete`（收尾）和 `tweak`（小改） MUST output `EXCEPTION_REQUIRED`（需要人工处理）
- **THEN** stop state（停止状态） details（详情） MUST include `reason: pr_body_required`、`templatePath`、`missingSections` 和可执行修复提示
- **THEN** 流程 MUST NOT 创建、同步、合并或清理 PR（拉取请求）

#### Scenario: Existing human-authored body is not overwritten
- **WHEN** `complete`（收尾）或 `tweak`（小改）同步到已有 PR（拉取请求）
- **AND** PR body（拉取请求正文）在忽略空白和 HTML comment（HTML 注释）后非空
- **THEN** 系统 MUST NOT overwrite（覆盖）现有正文
- **AND** 如果调用方提供了 `--fixes`
- **THEN** 系统 MUST preserve（保留）已有正文并 only append（仅追加） missing closing references（缺失关闭引用）
- **THEN** 系统 MUST continue（继续） if all requested closing references（关闭引用） already exist
- **THEN** missing closing references（缺失关闭引用） MUST be appended under an existing `Closing References`（关闭引用） section, or in a minimal appended `Closing References`（关闭引用） section if none exists

#### Scenario: Existing empty PR body is filled before checks and merge
- **WHEN** `complete`（收尾）或 `tweak`（小改）同步到已有 PR（拉取请求）
- **AND** PR body（拉取请求正文）在忽略空白和 HTML comment（HTML 注释）后为空
- **THEN** 系统 MUST 在等待 checks（检查）和 merge（合并）前写入统一生成的 PR body（拉取请求正文）

#### Scenario: Diagnose reports body-aware next commands
- **WHEN** `diagnose`（诊断）在功能分支上发现缺少 PR（拉取请求）
- **THEN** stop state（停止状态） details（详情） MUST include 带 `--summary`、`--scope` 和可选 `--fixes` 的 `nextCommand`（下一步命令）
- **WHEN** `diagnose`（诊断）发现已有 PR（拉取请求）正文为空
- **THEN** `diagnose`（诊断） MUST output `EXCEPTION_REQUIRED`（需要人工处理）
- **THEN** stop state（停止状态） details（详情） MUST include `reason: pr_body_required` 和可执行 `nextCommand`（下一步命令）
### Requirement: Invalid fixes input is reported directly
系统 MUST 在 `complete`（收尾）和 `tweak`（小改）路径中把无效 `--fixes`（修复问题编号）参数作为独立输入错误报告，不得让用户误以为只是缺少 PR body（拉取请求正文）。

#### Scenario: Invalid fixes value is rejected with a copyable example
- **WHEN** 用户运行 `complete`（收尾）或 `tweak`（小改）
- **AND** `--fixes`（修复问题编号）包含逗号分隔值、带 `#` 前缀的值、非数字值或小于等于 0 的值
- **THEN** 系统 MUST stop（停止） before auto-push（自动推送）、PR create（创建拉取请求）、sync（同步） or merge（合并）
- **THEN** stop output（停止输出） MUST identify invalid `--fixes`（修复问题编号） input directly
- **THEN** stop state（停止状态） details（详情） MUST include `invalidFixes`
- **THEN** output（输出） MUST include a copyable example using repeated arguments, such as `--fixes 41 --fixes 43 --fixes 44`

#### Scenario: Valid repeated fixes values continue
- **WHEN** 用户运行 `complete`（收尾）或 `tweak`（小改）
- **AND** 每个 `--fixes`（修复问题编号）值都是大于 0 的数字
- **THEN** 系统 MUST accept repeated `--fixes`（修复问题编号） arguments
- **THEN** PR body（拉取请求正文） MUST render each value as a `Fixes #<number>` closing reference（关闭引用）
### Requirement: Post-create PR sync uses transient PR view retry
系统 MUST 让创建 PR（拉取请求）后的同步查看路径复用 bounded retry（有界重试）行为。

#### Scenario: Post-create sync retries EOF and succeeds
- **WHEN** `complete`（收尾） creates a PR（拉取请求）
- **AND** the immediate post-create `gh pr view`（查看拉取请求） sync fails once with EOF（连接提前结束）
- **AND** a retry succeeds
- **THEN** PR Flow（拉取请求流程） MUST continue the lifecycle without printing an intermediate stop state（停止状态）
### Requirement: PR Flow isolates linked worktree runs
PR Flow（拉取请求流程）MUST 为每个 worktree（工作树）解析独立流程上下文和运行状态，并只互斥同一目标工作树与当前分支上的修改命令。

#### Scenario: Different worktrees run independently
- **WHEN** 同一 Git repository（Git 仓库）的两个 linked worktree（关联工作树）分别在不同源分支运行 complete（完整流程）或 tweak（小改）
- **THEN** 每个流程状态 MUST 记录 common Git dir（共享 Git 目录）、规范化工作树路径、源分支、目标分支、流程类型、PR（拉取请求，可为空）和当前源/目标提交
- **THEN** 两个流程 MUST 使用不同的运行状态和锁
- **THEN** 任一流程的等待、失败或恢复 MUST NOT 阻止另一个工作树继续

#### Scenario: Same worktree mutation is already active
- **WHEN** 同一目标工作树与当前分支已有修改命令持有运行锁
- **AND** 另一个 complete（完整流程）、tweak（小改）、cleanup（清理）或 hotfix（热修复）开始运行
- **THEN** 后启动的命令 MUST NOT 等待或修改本地与远端状态
- **THEN** 后启动的命令 MUST output `DISPATCH_REQUIRED`（需要外部进展） with `reason: flow_locked`
- **THEN** stop-state details（停止状态详情） MUST include the active flow（活动流程）、actor（执行者） and retry command（重试命令）

#### Scenario: Diagnose reports an active mutation without overwriting it
- **WHEN** diagnose（诊断）发现同一目标工作树与当前分支已有修改命令持锁
- **THEN** diagnose（诊断） MUST remain read-only（只读） and output `flow_locked`
- **THEN** diagnose（诊断） MUST NOT overwrite the active run state（活动运行状态） or `.pr-flow/last-status.json`

#### Scenario: Single-worktree use remains compatible
- **WHEN** PR Flow（拉取请求流程）在普通单工作树仓库运行
- **THEN** 现有命令参数和 `.pr-flow/last-status.json` MUST remain available
- **THEN** 运行状态 MUST use the same isolated run contract（隔离运行契约） without requiring new configuration（新配置）
### Requirement: PR Flow validates the latest remote base before dispatch
PR Flow（拉取请求流程）MUST 在 diagnose（诊断）、complete（完整流程）和 tweak（小改）进入 PR（拉取请求）生命周期前读取并验证最新远端目标提交。

#### Scenario: Source branch contains the latest remote base
- **WHEN** 最新远端目标提交是当前源提交的祖先
- **THEN** PR Flow（拉取请求流程） MUST record both commits（两个提交） and MAY continue

#### Scenario: Source branch does not contain the latest remote base
- **WHEN** 最新远端目标提交不是当前源提交的祖先，无论后续同步是否会产生冲突
- **THEN** PR Flow（拉取请求流程） MUST 在自动推送源分支或创建、同步、合并 PR（拉取请求）前停止
- **THEN** PR Flow（拉取请求流程） MUST output `EXCEPTION_REQUIRED`（需要异常处理） with `reason: base_outdated`
- **THEN** stop-state details（停止状态详情） MUST identify the source commit（源提交） and latest remote base commit（最新远端目标提交）
- **THEN** stop-state details（停止状态详情） MUST provide a recovery command（恢复命令）
- **THEN** PR Flow（拉取请求流程） MUST NOT automatically rebase（变基）、merge（合并） or resolve conflicts（解决冲突）
- **THEN** 一个工作树的冲突 MUST NOT modify or block another worktree（工作树）
### Requirement: Hotfix revalidates the remote target before push
hotfix（热修复）MUST 使用独立工作树运行状态，并在验证与授权后、推送前复核远端目标提交。

#### Scenario: Remote target remains unchanged
- **WHEN** hotfix（热修复）完成配置的完整验证和当前会话授权
- **AND** 再次 fetch（拉取）得到的远端目标提交等于验证前记录的提交
- **THEN** hotfix（热修复） MAY push（推送）当前提交
- **THEN** hotfix（热修复） MUST NOT enter PR checks or review gates（拉取请求检查或审查门禁）

#### Scenario: Remote target advances during verification
- **WHEN** hotfix（热修复）验证后读取的远端目标提交不同于验证前记录
- **THEN** hotfix（热修复） MUST NOT push（推送）
- **THEN** stop-state details（停止状态详情） MUST require sync（同步） and full re-verification（重新完整验证）
### Requirement: PR Flow explicitly removes safe linked worktrees
PR Flow（拉取请求流程）MUST 默认保留工作树，并只在用户显式传入 `--remove-worktree`（删除工作树参数）且安全条件全部满足时删除关联非主工作树。工作树身份 MUST 来自 Git（版本管理）工作树登记，而不是固定分支名、路径名或宿主；主工作树 MUST 永不被删除，并在安全收尾完成后检出实际目标分支的最新提交。目标由 Orca（工作区管理器）登记时，PR Flow（拉取请求流程）MUST 优先使用 Orca（工作区管理器）删除；未登记或 Orca（工作区管理器）不可用时，PR Flow（拉取请求流程）MUST 使用非强制 Git（版本管理）删除。

#### Scenario: Cleanup keeps the linked worktree by default
- **WHEN** cleanup（清理）、complete（完整流程）或 tweak（小改）完成且未传入 `--remove-worktree`
- **THEN** 当前工作树 MUST remain at the latest remote base detached HEAD（最新远端目标提交的分离头）

#### Scenario: Primary worktree remains on the actual target branch
- **WHEN** cleanup（清理）目标是 Git（版本管理）工作树登记中的主工作树
- **AND** 安全收尾可以完成
- **THEN** PR Flow（拉取请求流程） MUST NOT remove the primary worktree（不得删除主工作树）
- **THEN** 主工作树 MUST check out the actual PR target branch at its latest remote commit（检出实际拉取请求目标分支的最新远端提交）
- **THEN** 工作树身份判定 MUST NOT depend on `main`（主分支名）、路径名或宿主

#### Scenario: Primary worktree target branch is occupied
- **WHEN** cleanup（清理）目标是主工作树
- **AND** 实际目标分支被其他已登记工作树检出
- **THEN** PR Flow（拉取请求流程） MUST stop before changing Git refs, HEAD, branches, or commits（在改变引用、当前提交、分支或提交前停止）
- **THEN** stop-state details（停止状态详情） MUST identify `base_branch_checked_out` and the occupying worktree（标明基础分支已检出及占用工作树）
- **THEN** 此行为 MUST be independent of `--remove-worktree`（不依赖删除工作树参数）

#### Scenario: External caller removes a safe linked worktree
- **WHEN** 调用方从其他工作树通过 `--project`（项目路径参数）指定已完成流程的关联工作树
- **AND** 传入 `--remove-worktree`
- **AND** 目标是 `git worktree list`（工作树清单）中登记的关联非主工作树且工作区干净
- **AND** 目标未由 Orca（工作区管理器）登记，或 Orca（工作区管理器）命令不可用、查询失败或返回无效工作树列表
- **THEN** PR Flow（拉取请求流程） MUST remove the linked worktree without `--force`（不强制删除）
- **THEN** PR Flow（拉取请求流程） MUST reread the worktree list（工作树清单） and confirm removal（确认删除）

#### Scenario: External caller removes an Orca-managed linked worktree
- **WHEN** 调用方从其他工作树通过 `--project`（项目路径参数）指定已完成流程的关联工作树
- **AND** 传入 `--remove-worktree`
- **AND** 目标是 `git worktree list`（工作树清单）中登记的关联非主工作树且工作区干净
- **AND** Orca（工作区管理器）工作树列表按规范化绝对路径匹配目标
- **THEN** PR Flow（拉取请求流程） MUST remove the linked worktree through Orca（工作区管理器）using the matched worktree identifier（使用匹配的工作树标识）
- **THEN** PR Flow（拉取请求流程） MUST NOT pass `--force`（强制参数） to Orca（工作区管理器）
- **THEN** PR Flow（拉取请求流程） MUST NOT invoke `git worktree remove`（Git 工作树删除）
- **THEN** PR Flow（拉取请求流程） MUST reread the Git（版本管理）worktree list（工作树清单） and confirm removal（确认删除）

#### Scenario: Orca-managed removal failure does not fall back to Git
- **WHEN** Orca（工作区管理器）工作树列表按规范化绝对路径匹配目标
- **AND** Orca（工作区管理器）删除命令失败
- **THEN** PR Flow（拉取请求流程） MUST stop with `EXCEPTION_REQUIRED`（需要异常处理） and `reason: orca_worktree_remove_failed`
- **THEN** stop-state details（停止状态详情） MUST preserve the Orca（工作区管理器）command failure diagnostics（命令失败诊断）
- **THEN** PR Flow（拉取请求流程） MUST NOT invoke `git worktree remove`（Git 工作树删除）

#### Scenario: Active caller retains a linked non-primary worktree
- **WHEN** `--remove-worktree`（删除工作树参数）从待删除的已登记关联非主工作树内部运行
- **AND** 调用会话当前目录在目标提交中仍存在，或该目录由 Git（版本管理）忽略
- **THEN** PR Flow（拉取请求流程） MUST complete safe branch cleanup（完成安全分支清理）without removing the current worktree（不删除当前工作树）
- **THEN** 当前工作树 MUST remain registered and physically present at the latest remote base detached HEAD（保持登记和实体存在，并位于最新远端目标提交的分离头）
- **THEN** 本地和远端源分支 MUST be absent（不存在）
- **THEN** completion status（完成状态） MUST identify active-session retention（活跃会话保留）without `removeWorktreePending`（工作树删除待处理）or an external `nextCommand`（外部下一命令）

#### Scenario: Active caller directory would disappear
- **WHEN** cleanup（清理）需要切换任一工作树的提交
- **AND** 调用会话当前目录位于该工作树内
- **AND** 当前目录在目标提交中不是目录且未被该工作树的 Git（版本管理）规则忽略
- **THEN** PR Flow（拉取请求流程） MUST stop before switching commits or deleting source branches（在切换提交或删除源分支前停止）
- **THEN** stop-state details（停止状态详情） MUST identify that the active directory would disappear（标明活跃目录将消失）and provide a recovery action（恢复动作）

#### Scenario: Linked target safely advances an occupied target branch
- **WHEN** cleanup（清理）目标是关联非主工作树
- **AND** 实际目标分支由另一个安全、干净且未执行 Git（版本管理）操作的工作树检出
- **AND** 该工作树可以仅快进到最新远端目标提交且不会使活跃当前目录消失
- **THEN** PR Flow（拉取请求流程） MAY fast-forward that occupied target worktree（可以仅快进该占用目标分支的工作树）
- **THEN** PR Flow（拉取请求流程） MUST verify its branch, commit, clean state, operation state, and active directory safety before switching（切换前验证分支、提交、干净状态、操作状态和活跃目录安全）

#### Scenario: Unsafe worktree removal is refused
- **WHEN** 删除目标是主工作树或工作区不干净
- **THEN** PR Flow（拉取请求流程） MUST refuse removal（拒绝删除）
- **THEN** PR Flow（拉取请求流程） MUST NOT use `--force`（强制参数）

#### Scenario: Hotfix removes only a synchronized linked worktree
- **WHEN** hotfix（热修复）收到 `--remove-worktree`（删除工作树参数）
- **AND** 推送完成且远端回读结果等于当前提交
- **THEN** 当前提交 MUST equal the latest remote target commit（等于最新远端目标提交） before the linked worktree MAY be removed（删除）
- **THEN** hotfix（热修复） MUST NOT query a PR or enter PR cleanup（查询拉取请求或进入拉取请求清理）
### Requirement: 已安装插件从自身位置执行 PR Flow
PR Flow Plugin（拉取请求流程插件）MUST 保留 Claude/Codex（编码助手/代码代理）和通用 Python（脚本语言）命令从已安装插件自身位置执行 `pr_flow.py`（PR Flow 脚本）的能力。脚本位置 MUST 与目标项目目录分离；目标项目仍由 `--project`（项目参数）解析。插件 MUST NOT 提供 Pi（编码助手）专属执行适配入口。

#### Scenario: 恢复命令不依赖源码仓库布局
- **WHEN** PR Flow（拉取请求流程）输出包含 `nextCommand`（下一命令）的可恢复停止状态
- **THEN** 该命令中的脚本位置 MUST 由执行中的 `pr_flow.py`（PR Flow 脚本）自身解析
- **THEN** 用户在目标仓库执行该命令时 MUST NOT 需要存在 `plugins/pr-flow/skills/pr-flow/scripts/pr_flow.py`（源码仓库脚本路径）

#### Scenario: Codex 与 Claude 保持兼容
- **WHEN** Codex（编码助手）或 Claude（克劳德）从其插件缓存运行 PR Flow（拉取请求流程）
- **THEN** 入口和恢复命令 MUST 指向该已安装版本的脚本
- **THEN** 源码仓库中的文档仍 MAY 展示维护者专用的源码路径示例，且不得要求目标仓库复制该路径
### Requirement: Auto-push refuses upstream divergence
PR Flow（拉取请求流程）MUST refuse safe auto-push（安全自动推送） when the current branch is behind its upstream（上游分支）.

#### Scenario: Complete and tweak stop before pushing a diverged branch
- **WHEN** 用户运行 complete（收尾）或 tweak（小改）
- **AND** 当前分支已有 upstream（上游分支）
- **AND** 当前分支相对 upstream（上游分支）同时有 ahead（领先）提交和 behind（落后）提交
- **THEN** 当前命令 MUST NOT run `git push`（推送）
- **THEN** 当前命令 MUST output `EXCEPTION_REQUIRED`（需要人工处理）
- **THEN** stop-state details（停止状态详情） MUST include ahead（领先）和 behind（落后）提交数
- **THEN** stop-state details（停止状态详情） MUST include a recovery command（恢复命令） to sync the upstream（上游分支） before retrying the same complete（收尾）或 tweak（小改）operation

#### Scenario: Behind-only branch stops before PR lifecycle
- **WHEN** complete（收尾） or tweak（小改） runs on a branch with upstream（上游分支）
- **AND** 当前分支 has no ahead（领先） commits
- **AND** 当前分支 is behind（落后） upstream（上游分支）
- **THEN** PR Flow（拉取请求流程） MUST stop before create、sync or merge PR（创建、同步或合并拉取请求）
- **THEN** PR Flow（拉取请求流程） MUST output `EXCEPTION_REQUIRED`（需要人工处理）
### Requirement: PR Flow preserves build-and-verify verification mode boundaries
PR Flow（拉取请求流程）MUST preserve the boundary between default fast verify（快速验证） and explicit full verify（完整验证） when it references build-and-verify（构建与验证） commands.

#### Scenario: Complete path does not force full verification
- **WHEN** 用户运行 PR Flow complete（拉取请求流程收尾）
- **THEN** PR Flow（拉取请求流程） MUST NOT invoke `build-and-verify verify --full` unless the full command is supplied by an external PR CI（拉取请求持续集成）check
- **THEN** review gate（审查门禁） mode（模式） MUST NOT be treated as a request to run full verify（完整验证）

#### Scenario: Hotfix direct push uses explicit full verification command
- **WHEN** 用户运行 PR Flow hotfix（拉取请求流程热修复）
- **THEN** PR Flow（拉取请求流程） MAY run the configured `hotfix.verifyCommand`
- **THEN** 本仓库 `hotfix.verifyCommand` MAY be `build-and-verify verify --project . --full`
- **THEN** 该 full verify（完整验证） usage（使用） MUST remain explicit in `.pr-flow/config.yaml`

#### Scenario: Tweak path does not force full verification
- **WHEN** 用户运行 PR Flow tweak（拉取请求流程小改）
- **THEN** PR Flow（拉取请求流程） MUST NOT invoke `build-and-verify verify --full`
- **THEN** tweak（小改） path（路径） MUST continue to skip review gate（审查门禁） without upgrading verification mode（验证模式）

#### Scenario: Unknown verification mode is not inferred
- **WHEN** PR Flow（拉取请求流程） consumes review gate（审查门禁） mode（模式） or check status（检查状态）
- **THEN** PR Flow（拉取请求流程） MUST NOT infer that full verify（完整验证） has run unless an external check explicitly identifies the full command
- **THEN** PR Flow（拉取请求流程） MUST keep fast verify（快速验证） and full verify（完整验证） results（结果） distinct
### Requirement: Recoverable PR Flow failures expose recovery actions
PR Flow（拉取请求流程）MUST classify known recoverable conditions consistently and MUST include a recovery action in stop-state details（停止状态详情）.

#### Scenario: A recoverable condition exposes recovery
- **WHEN** a PR Flow（拉取请求流程）run stops for one of `gh_auth_required`, `gh_pr_view_transient_failed`, `checks_pending`, `checks_unavailable`, `ruleset_merge_blocking`, `checks_or_review_blocking`, `invalid_fixes`, `pr_missing` or `missing_upstream`
- **THEN** the stop state MUST NOT be `EXCEPTION_REQUIRED`（需要异常处理）
- **THEN** recovery details MUST include `nextAction`（下一步动作）or `nextCommand`（下一步命令）

#### Scenario: Required-check status cannot be established
- **WHEN** the available external check evidence cannot establish whether the required checks（必需检查）for the current source commit（当前源提交）passed, are pending, or failed
- **THEN** PR Flow（拉取请求流程）MUST output `DISPATCH_REQUIRED`（需要外部进展）with `reason: checks_unavailable`
- **THEN** stop-state details（停止状态详情）MUST preserve user-actionable error information and the external check evidence that was observed
- **THEN** recovery details MUST include a copyable command to rerun the same user-facing flow（用户可见流程）
- **THEN** PR Flow（拉取请求流程）MUST NOT continue to review or merge
### Requirement: PR gates belong to the current source and target commits
complete（完整流程）和 tweak（小改）MUST 只使用当前源/目标提交上的非空 required checks（必需检查），并在合并前复核这两个提交；diagnose（诊断）MUST use the same check-state classification（检查状态分类）without entering merge（合并）.

#### Scenario: Current required checks all pass
- **WHEN** the external system reports a non-empty set of required checks（必需检查）for the current PR（拉取请求）
- **AND** every required check belongs to the recorded current source commit and has passed
- **AND** after the review gate（审查门禁）, the source and target commits still equal the validated snapshot
- **THEN** complete（完整流程）or tweak（小改）MAY continue to merge（合并）

#### Scenario: Required checks are empty or incomplete
- **WHEN** the required-check evidence is empty, or any required check is missing, pending, failed, cancelled, or does not belong to the current source commit
- **THEN** complete（完整流程）和 tweak（小改）MUST NOT merge（合并）
- **THEN** stop-state details（停止状态详情）MUST identify the blocking checks（阻塞检查）and current source commit（当前源提交）

#### Scenario: Required-check evidence is temporarily empty while the PR summary is pending or failing
- **WHEN** required-check evidence for the current source commit is temporarily empty
- **AND** the external PR check summary（拉取请求检查汇总）for that commit explicitly shows pending, failed, or cancelled
- **THEN** complete（完整流程）、tweak（小改）和 diagnose（诊断）MUST classify the state consistently as `checks_pending` or `checks_or_review_blocking`
- **THEN** complete（完整流程）和 tweak（小改）MUST NOT merge（合并）while that result is pending, failed, or cancelled
- **THEN** stop-state details（停止状态详情）MUST preserve the external check evidence and the reason for the classification

#### Scenario: Required-check evidence is empty but the PR summary is all green
- **WHEN** required-check evidence for the current source commit is empty
- **AND** the external PR check summary（拉取请求检查汇总）appears successful
- **THEN** PR Flow（拉取请求流程）MUST classify the state as `checks_unavailable`
- **THEN** complete（完整流程）和 tweak（小改）MUST NOT merge（合并）without proof of the required checks（必需检查）

#### Scenario: A check state is not an allowed terminal or pending state
- **WHEN** required-check evidence or the external PR check summary（拉取请求检查汇总）contains a state that is neither successful, pending, failed, nor cancelled
- **THEN** PR Flow（拉取请求流程）MUST classify the state as `checks_unavailable`
- **THEN** PR Flow（拉取请求流程）MUST NOT infer pending, failure, or success from the partial evidence

#### Scenario: Required checks are explicitly pending
- **WHEN** external check evidence for the current source commit explicitly shows that one or more required checks（必需检查）are pending
- **THEN** complete（完整流程）、tweak（小改）和 diagnose（诊断）MUST classify the state as `checks_pending`
- **THEN** complete（完整流程）和 tweak（小改）MUST wait for a later check result before any merge attempt
- **THEN** if the configured wait limit is reached without a terminal result, complete（完整流程）和 tweak（小改）MUST stop without merging

#### Scenario: Source or target commit changes after gates
- **WHEN** required checks（必需检查）或 review gate（审查门禁）完成后，PR（拉取请求）的源提交或目标提交发生变化
- **THEN** 本轮 checks（检查）、review（审查）和 mergeability（可合并状态）结果 MUST be invalidated（失效）
- **THEN** complete（完整流程）和 tweak（小改）MUST stop before merge（合并）and require a new run（重新运行）

#### Scenario: Tweak skips only review gate
- **WHEN** 用户运行 tweak（小改）
- **THEN** tweak（小改）MUST use the same latest-base、required-check and commit-revalidation（最新基线、必需检查和提交复核）rules as complete（完整流程）
- **THEN** tweak（小改）MUST skip only review gate（审查门禁）
### Requirement: PR Flow handles safe Windows long-path worktree cleanup
PR Flow（拉取请求流程）MUST 在 Windows（视窗系统）中支持安全关联工作树的非强制清理，即使被忽略的 `.local/spec-work`（本地规格运行状态）生成物产生超过默认路径限制的深层文件路径。

#### Scenario: External caller removes a safe linked worktree with generated long paths
- **WHEN** 调用方从其他工作树通过 `--project`（项目参数）执行已完成流程的 `cleanup`（清理）并传入 `--remove-worktree`（删除工作树参数）
- **AND** 目标是 Git（版本管理）登记的非 main worktree（非主工作树）、工作区干净且不由 Orca（工作区管理器）负责删除
- **AND** Windows（视窗系统）中的被忽略 `.local/spec-work`（本地规格运行状态）生成物产生超过默认路径限制的深层文件路径
- **THEN** PR Flow（拉取请求流程）MUST 使用现有非强制清理边界完成目标工作树删除
- **THEN** 目标实体目录 MUST 不再存在，Git 工作树清单 MUST 不再包含目标
- **THEN** 目标分支同步和主工作树的既有安全行为 MUST 保持不变
- **THEN** 清理 MUST NOT 要求持久写入仓库或用户 Git（版本管理）配置以支持该路径
### Requirement: PR Flow verifies physical linked worktree removal
PR Flow（拉取请求流程）MUST 在用户显式请求删除关联工作树后，同时验证目标工作树登记和目标实体目录均已消失；目录链接指向的共享目录 MUST 保持不变。

#### Scenario: Git-managed removal clears physical residuals
- **WHEN** 调用方从其他工作树通过 `--project`（项目路径参数）执行已完成流程的 `cleanup`（清理）并传入 `--remove-worktree`（删除工作树参数）
- **AND** 目标是 Git（版本管理）登记的非 main worktree（非主工作树）且工作区干净
- **AND** Git（版本管理）删除后目标实体目录仍存在
- **THEN** PR Flow（拉取请求流程）MUST remove the entire target physical directory（删除整个目标实体目录）
- **THEN** PR Flow（拉取请求流程）MUST report cleanup completion（报告清理完成） only after the Git（版本管理）登记 and physical directory（实体目录） both disappear
- **THEN** any shared directory-link targets and their contents MUST remain unchanged（保持不变）

#### Scenario: Orca-managed removal clears physical residuals
- **WHEN** 调用方从其他工作树通过 `--project`（项目路径参数）执行已完成流程的 `cleanup`（清理）并传入 `--remove-worktree`（删除工作树参数）
- **AND** 目标是 Git（版本管理）登记的非 main worktree（非主工作树）且工作区干净
- **AND** Orca（工作区管理器）按规范化绝对路径匹配并成功删除目标登记
- **AND** 删除后目标实体目录仍存在
- **THEN** PR Flow（拉取请求流程）MUST remove the entire target physical directory（删除整个目标实体目录）
- **THEN** PR Flow（拉取请求流程）MUST report cleanup completion（报告清理完成） only after the Git（版本管理）登记 and physical directory（实体目录） both disappear
- **THEN** any shared directory-link targets and their contents MUST remain unchanged（保持不变）

#### Scenario: Registration remains after adapter removal
- **WHEN** Git（版本管理）或 Orca（工作区管理器）删除命令返回成功
- **AND** Git（版本管理）工作树清单仍包含目标登记
- **THEN** PR Flow（拉取请求流程） MUST stop with `EXCEPTION_REQUIRED`（需要异常处理）
- **THEN** PR Flow（拉取请求流程） MUST NOT remove the target physical directory（删除目标实体目录）
- **THEN** PR Flow（拉取请求流程） MUST NOT report cleanup completion（报告清理完成）

#### Scenario: Physical removal fails after registration removal
- **WHEN** Git（版本管理）或 Orca（工作区管理器）删除命令成功
- **AND** Git（版本管理）工作树清单不再包含目标登记
- **AND** 目标实体目录删除失败或仍然存在
- **THEN** PR Flow（拉取请求流程） MUST stop with `EXCEPTION_REQUIRED`（需要异常处理） and reason `physical_worktree_remove_failed`
- **THEN** PR Flow（拉取请求流程） MUST NOT report cleanup completion（报告清理完成）
- **THEN** 停止状态 MUST identify the target path（目标路径） and provide an executable recovery command（可执行恢复命令） from another worktree（其他工作树）
- **THEN** PR Flow（拉取请求流程） MUST NOT recreate `.pr-flow` state（状态） inside the unregistered target worktree（已注销目标工作树）
### Requirement: PR Flow 收敛可复现开发工具链身份

PR Flow（拉取请求流程）MUST 分别消费 MySpec（自有规格）与 Build and Verify（构建与验证）公开诊断中的工具身份，并记录发布包版本或开发实现身份及其可复现源码信息。开发工具源码工作树与目标工作树相同或不同时，`init`（初始化）、`complete`（收尾）和 `tweak`（小改）均 MUST 使用同一收敛规则；工具链记录和生成工作流自身的变化 MUST NOT 改变工具实现身份。缺少可复现开发源码提交时，流程 MUST 在任何工具链文件或 PR（拉取请求）修改前停止。

#### Scenario: 同工作树首次同步后稳定收敛

- **WHEN** 开发工具源码工作树与 PR Flow 目标工作树相同，且两个工具都公开有效的开发实现身份和可复现源码提交
- **THEN** PR Flow MUST 允许 `init`、`complete` 或 `tweak` 写入所需工具链记录和生成工作流
- **THEN** 在工具实现未变化时再次运行同一入口 MUST 保持工具链文件无差异
- **THEN** 流程 MUST NOT 返回 `toolchain_same_worktree_unsupported`

#### Scenario: 两个工具身份独立变化

- **WHEN** 只有 MySpec 的受控实现内容变化
- **THEN** 工具链记录 MUST 只改变 MySpec 身份
- **WHEN** 只有 Build and Verify 的受控实现内容变化
- **THEN** 工具链记录 MUST 只改变 Build and Verify 身份
- **WHEN** 两个工具共同使用的生命周期实现变化
- **THEN** 工具链记录 MUST 同时改变两个工具身份

#### Scenario: 开发工具链记录可由远端重建

- **WHEN** PR Flow 接受一个开发工具身份并生成 CI（持续集成）安装步骤
- **THEN** 记录的源码提交 MUST 能从当前官方远端分支检出
- **THEN** 在该提交按记录的包目录执行受控打包 MUST 重建相同实现身份
- **THEN** 普通规格、测试、仓库配置、工具链记录和生成工作流 MUST NOT 改变记录的工具实现身份

#### Scenario: 可复现源码提交不可用

- **WHEN** 任一开发工具诊断未提供有效实现身份或当前远端分支可检出的源码提交
- **THEN** PR Flow MUST 在更新工具链记录、生成工作流、推送、创建或同步 PR 前返回非零停止结果
- **THEN** 停止详情 MUST 标识受影响工具并提供先发布精确实现提交再重试的恢复动作
### Requirement: PR Flow observes check reporting before merge

PR Flow（拉取请求流程）MUST distinguish checks（检查）that have not yet been reported from checks（检查）whose status cannot be read, and MUST observe the current source and target commits within bounded time before merge（合并）.

#### Scenario: Complete waits for newly created PR checks to be reported

- **WHEN** complete（收尾）or tweak（小改）observes no required checks（必需检查）and an empty PR check summary（拉取请求检查汇总）for the current source commit
- **THEN** PR Flow（拉取请求流程）MUST classify the state as `checks_not_reported`
- **THEN** PR Flow（拉取请求流程）MUST wait for checks（检查）to be reported for at most 60 seconds and no longer than the configured overall wait limit
- **THEN** PR Flow（拉取请求流程）MUST NOT enter review（审查）or merge（合并）while checks（检查）remain unreported
- **THEN** if required checks（必需检查）become pending and then pass within the wait limit, the same command MUST continue without requiring a rerun

#### Scenario: Diagnose reports unreported checks without waiting

- **WHEN** diagnose（诊断）observes no required checks（必需检查）and an empty PR check summary（拉取请求检查汇总）
- **THEN** diagnose（诊断）MUST return immediately with `DISPATCH_REQUIRED`（需要外部进展）and `reason: checks_not_reported`
- **THEN** the stop details MUST include a recovery action or command

#### Scenario: Pending checks share the original wait deadline

- **WHEN** checks（检查）are first unreported and later become pending during one complete（收尾）or tweak（小改）run
- **THEN** the pending-check wait MUST reuse the original elapsed wait time rather than reset the overall deadline
- **THEN** reaching the configured deadline MUST stop without merge（合并）

#### Scenario: Failed cancelled and unavailable checks remain distinct

- **WHEN** observed check evidence explicitly reports failure, cancellation, or cannot be established because of authentication, network, malformed, or unknown evidence
- **THEN** PR Flow（拉取请求流程）MUST distinguish failure, cancellation, and unavailable evidence in stop-state details
- **THEN** cancellation MUST provide a rerun-checks recovery action
- **THEN** unavailable evidence MUST preserve the original query error
- **THEN** none of these states MAY continue to merge（合并）

#### Scenario: Merge gates use the latest unchanged PR snapshot

- **WHEN** checks（检查）finish or a merge retry（合并重试）is about to run
- **THEN** PR Flow（拉取请求流程）MUST reread the PR（拉取请求）and revalidate required checks（必需检查）、review（审查）、source commit（源提交）and target commit（目标提交）before ordinary merge（普通合并）
- **THEN** a changed source or target commit MUST invalidate the observed gates and stop with a recovery command
### Requirement: PR Flow completes synchronous merge after ruleset convergence

PR Flow（拉取请求流程）MUST use ordinary synchronous merge（普通同步合并）as the final ruleset（规则集）decision and MUST bound retries caused by ruleset state propagation.

#### Scenario: Ruleset propagation retries ordinary merge

- **WHEN** required checks（必需检查）and review（审查）pass but ordinary merge（普通合并）is rejected by base branch policy（目标分支策略）
- **THEN** PR Flow（拉取请求流程）MUST retry ordinary merge（普通合并）for at most 60 seconds
- **THEN** every retry MUST reread and revalidate the current source commit、target commit、required checks and review decision
- **THEN** PR Flow（拉取请求流程）MUST NOT use `--auto`（自动合并）、`--admin`（管理员绕过）or an empty commit（空提交）as recovery

#### Scenario: Converged ruleset completes merge and cleanup

- **WHEN** an ordinary merge retry（普通合并重试）succeeds within the bounded ruleset propagation window
- **THEN** PR Flow（拉取请求流程）MUST report `merge_complete`
- **THEN** PR Flow（拉取请求流程）MUST enter cleanup（清理）only after the ordinary merge command succeeds

#### Scenario: Persistent ruleset rejection stops with evidence

- **WHEN** base branch policy（目标分支策略）continues to reject ordinary merge（普通合并）until the bounded propagation window expires
- **THEN** PR Flow（拉取请求流程）MUST output `DISPATCH_REQUIRED`（需要外部进展）with `reason: ruleset_merge_blocking`
- **THEN** stop-state details MUST preserve the first and final platform errors、retry count and a recovery action or command
- **THEN** PR Flow（拉取请求流程）MUST NOT report merge completion or run cleanup（清理）
### Requirement: PR Flow recovery commands preserve delivery intent

PR Flow（拉取请求流程）MUST 在可恢复停止状态的 `nextCommand`（下一命令）中保留原始生命周期调用的交付意图，使恢复执行与用户已授权的操作一致。

#### Scenario: Recovery preserves explicit worktree removal

- **WHEN** `complete`（收尾）或 `tweak`（小改）调用包含 `--remove-worktree`（删除工作树参数）并进入可恢复停止状态
- **THEN** `nextCommand`（下一命令） MUST include `--remove-worktree`
- **THEN** 执行该恢复命令并成功完成生命周期后 MUST 继续执行已授权的工作树清理

#### Scenario: Recovery preserves repeated closing references

- **WHEN** 生命周期调用包含多个重复的 `--fixes`（修复问题编号）参数并进入可恢复停止状态
- **THEN** `nextCommand`（下一命令） MUST preserve every `--fixes` value in its original relative order

#### Scenario: Commit movement remains recoverable

- **WHEN** PR（拉取请求）源提交在检查观测期间或合并前发生变化
- **THEN** PR Flow（拉取请求流程） MUST stop with `reason: head_moved`
- **THEN** stop-state details（停止状态详情） MUST include a `nextCommand`（下一命令） that preserves the original delivery intent
### Requirement: PR Flow binds auto-pushed checks to the pushed source commit
PR Flow（拉取请求流程）MUST 把 complete（收尾）或 tweak（小改）自动推送的本地提交记录为本轮当前源提交，并且只使用属于该提交的检查证据。

#### Scenario: 自动推送后远端源提交暂未收敛
- **WHEN** complete（收尾）或 tweak（小改）自动推送本地提交，而外部系统仍报告先前的 PR（拉取请求）源提交
- **THEN** PR Flow（拉取请求流程）MUST 在现有配置期限内等待 PR（拉取请求）报告已推送提交，然后才归类检查
- **THEN** 先前源提交所附检查 MUST NOT 被归类为已推送提交的检查
- **THEN** 如果远端源提交未在期限内收敛，流程 MUST 在审查或合并前停止，记录预期提交和已观测提交，并提供可复制的恢复命令

#### Scenario: 检查查询期间源提交保持稳定
- **WHEN** PR（拉取请求）已经报告自动推送的当前源提交
- **THEN** PR Flow（拉取请求流程）MUST 在读取必需检查后再次确认源提交和目标提交未变化
- **THEN** 只有属于该稳定提交快照的检查证据 MAY 用于后续审查和合并门禁
### Requirement: PR Flow diagnoses explicitly selected plugin tool commands

宿主驱动PR流程  MUST 为本进程提供全部必需工具的精确启动参数，诊断当前实际运行包，不保存机器路径或修改用户PATH。独立命令及CI固定安装语义保持。

#### Scenario: Observable outcome

- **WHEN** 查询工具身份或运行默认受管验证
- **THEN** 使用同一当前包入口；显式输入不完整即失败，自定义外部验证命令保持原语义。
### Requirement: PR Flow requires conclusive managed full hotfix verification

PR Flow（拉取请求流程）MUST 在热修复配置使用受管构建与验证工具的完整验证模式时，同时要求验证进程成功退出、最终报告通过、最终检查项非空且最终报告明确完整验证未被跳过，才允许继续既有授权与推送前复核；是否配置受管工具启动映射 MUST NOT 改变这些要求。

#### Scenario: Complete managed verification permits the existing hotfix gates

- **WHEN** 热修复运行受管构建与验证工具的完整验证，无论是否配置工具启动映射
- **AND** 验证进程退出码为 0，最终报告通过、检查项非空且完整验证未被跳过
- **THEN** 系统 MUST 允许继续既有授权和远端目标复核
- **THEN** 系统 MUST 仍在其他既有条件全部满足后才允许推送

#### Scenario: Missing or unsuccessful verification evidence stops the hotfix

- **WHEN** 受管完整验证输出为空、缺失任一必需证据、最终检查项为空、最终状态为跳过或失败、最终报告完整验证未运行，或进程非零退出
- **THEN** 系统 MUST 报告热修复验证失败
- **THEN** 系统 MUST NOT 推送或记录热修复成功审计
- **THEN** 成功退出码或报告中的通过状态 MUST NOT 单独替代其他必需证据

#### Scenario: Final report values override earlier successful values

- **WHEN** 受管完整验证先报告通过、非空检查项和完整验证已运行，随后将任一最终值报告为失败、空检查项或完整验证未运行
- **THEN** 系统 MUST 以各项最终报告值决定验证结果
- **THEN** 系统 MUST 停止热修复且不推送、不记录成功审计

#### Scenario: A nonfatal warning does not invalidate complete success evidence

- **WHEN** 受管完整验证满足全部必需成功证据，但标准错误包含合法警告
- **THEN** 系统 MUST NOT 仅因该警告判定验证失败
- **THEN** 系统 MUST 继续执行既有授权与推送前复核
### Requirement: PR Flow preserves hotfix verification environment boundaries

PR Flow（拉取请求流程）MUST 仅在热修复验证实际消费构建与验证工具的启动映射后，向验证进程提供移除该映射且保留其他环境值的环境；父环境 MUST 保持不变。自定义命令、其他工具及非完整验证模式 MUST 保持各自既有兼容行为。

#### Scenario: A consumed build and verify mapping does not reach its child

- **WHEN** 热修复使用启动映射运行构建与验证工具的完整验证、快速验证或构建模式
- **THEN** 验证进程 MUST 使用该映射选定的启动命令
- **THEN** 验证进程 MUST 不再收到已经消费的工具启动映射，其他环境值 MUST 保留
- **THEN** 父环境 MUST 保持不变

#### Scenario: Commands outside the consumed mapping boundary preserve their environment

- **WHEN** 热修复运行未配置映射的构建与验证命令、自定义验证命令或其他受管工具
- **THEN** 系统 MUST 保留该命令原有环境，不因本次完整验证证据要求额外清理环境
- **THEN** 自定义命令及其他受管工具 MUST 保留原有退出码判定语义和跨平台命令路径兼容行为

#### Scenario: Other verification modes do not require a full verification report

- **WHEN** 热修复配置使用快速验证、构建模式、自定义命令或其他工具模式
- **THEN** 系统 MUST NOT 对该命令强加受管完整验证的报告证据门禁
- **THEN** 系统 MUST 保留该模式原有成功与失败判定
### Requirement: 合并后向本机已信任的程序通知

系统 MUST 在完整合并、小改合并和独立补清理的共同成功位置，按本机登记派发一次可重送的最小事件。未启用时保持原有输出和操作。合并、分支处置、工作区移除和通知结果分别报告。

#### Scenario: 未启用或合并清理条件未满足

- **WHEN** 未登记也未声明，或只读诊断、普通提交、直接推送、尚未合并、同步失败、前置清理受阻
- **THEN** 系统 MUST NOT 启动接收程序，未启用时不新增远端查询或项目依赖

#### Scenario: 已确认合并的可信通知

- **WHEN** 远端申请已合并、主干已同步、源分支已处置且本机授权匹配
- **THEN** 系统 MUST 在释放主干分支锁后、移除工作区前核对实际合并提交属于已同步主干，向工作区外的独立接收程序仅传仓库、目标分支、申请号、实际合并版本和已同步版本，后两者允许不同
- **THEN** 系统 MUST 核验工作区身份、远端、目标分支、真实路径、解释器、运行依赖和整包内容，隔离启动、环境及输出，保留原有状态行和唯一主干版本行

#### Scenario: 拒绝未信任程序

- **WHEN** 仓库声明需要通知但缺乏登记，或登记不匹配、路径跳转、程序或依赖变化、无法证实合并版本
- **THEN** 系统 MUST 阻止执行并提示待办，不从仓库内容选择命令、参数和运行目录

#### Scenario: 通知失败和删除受阻分别恢复

- **WHEN** 通知失败、超时或中断，或派发后工作区移除失败
- **THEN** 系统 MUST 保留合并和已完成步骤的事实，超时停止受控进程及子进程。稳定凭据未保全时保留工作区，不覆盖活跃会话或主工作区的保留原因
- **THEN** 系统 MUST 在工作区外保存已派发事件的凭据。通知失败时给出只重送的独立入口，重送不再合并、不删除分支或工作区

#### Scenario: 重送时同名分支已被复用

- **WHEN** 从已同步的干净主工作区仅重送通知
- **THEN** 系统 MUST 核对原处置凭据，缺凭据时确认原本地和远端源分支均不存在。无法核实就停止，后续提示仍只允许重送
- **THEN** 接收方 MUST 按仓库、目标分支、申请号及实际合并版本核销重复事件，保证不重复产生业务效果
