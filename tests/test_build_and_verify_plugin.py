import contextlib
import copy
from types import SimpleNamespace


import importlib.util


import io


import json


import os


import re


import shutil


import shlex


import subprocess


import sys


from pathlib import Path


from typing import Any, Callable


import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


PLUGIN_ROOT = REPO_ROOT / "plugins" / "build-and-verify"


CODEX_REPO_MARKETPLACE = REPO_ROOT / ".agents" / "plugins" / "marketplace.json"


CLAUDE_REPO_MARKETPLACE = REPO_ROOT / ".claude-plugin" / "marketplace.json"


RELEASE_FLOW_PROJECTION = REPO_ROOT / ".release-flow" / "projection.yaml"


RELEASE_FLOW_CONFIG = REPO_ROOT / ".release-flow" / "config.yaml"


RELEASE_FLOW_SCRIPT = REPO_ROOT / "plugins" / "release-flow" / "skills" / "release-flow" / "scripts" / "release_flow.py"


BUILD_AND_VERIFY_SCRIPT = PLUGIN_ROOT / "python" / "build_and_verify.py"


_BUILD_AND_VERIFY_MODULE = None
_MEMORY = None


PLUGIN_NAME = "build-and-verify"


INIT_SKILL_NAME = "build-and-verify-init"


INIT_SKILL_ROOT = PLUGIN_ROOT / "skills" / INIT_SKILL_NAME


INIT_REFERENCE_ROOT = INIT_SKILL_ROOT / "references"


REVIEW_SKILL_NAME = "build-and-verify-review"


REVIEW_SKILL_ROOT = PLUGIN_ROOT / "skills" / REVIEW_SKILL_NAME


REVIEW_REFERENCE_ROOT = REVIEW_SKILL_ROOT / "references"


REQUIRED_INIT_REFERENCES = {
    "questionnaire.md",
    "ecosystem-detection.md",
    "config-draft.md",
    "validation.md",
}


PLUGIN_DESCRIPTION = "Repository Build and Verify Entry Point（本仓库构建检查与验证入口）"


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_runner_config(
    project: Path,
    *,
    build_checks: list[dict[str, Any]] | None = None,
    verify_checks: list[dict[str, Any]] | None = None,
    verify_config: dict[str, Any] | None = None,
) -> None:
    config = {
        "version": 1,
        "build": {"checks": build_checks or []},
        "verify": {"checks": verify_checks or []},
    }
    if verify_config:
        config["verify"].update(verify_config)
    build_dir = project / ".build-and-verify"
    build_dir.mkdir(parents=True, exist_ok=True)
    write_json(build_dir / "config.json", config)
    (build_dir / "cache").mkdir(parents=True, exist_ok=True)


def completed(
    command: Any,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[Any]:
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


_LOG_COMMANDS: dict[tuple[Any, ...], tuple[str, str]] = {}


_FAIL_ONCE_COMMANDS: dict[tuple[Any, ...], dict[str, Any]] = {}


def command_key(command: Any) -> tuple[Any, ...] | None:
    if isinstance(command, list):
        return tuple(command)
    return None


def simulate_registered_command(
    command: Any, cwd: Path | str | None
) -> subprocess.CompletedProcess[Any] | None:
    key = command_key(command)
    if key is None:
        return None
    project = Path(cwd or ".")
    if _MEMORY is not None and key in _LOG_COMMANDS:
        label, log_name = _LOG_COMMANDS[key]
        _MEMORY.logs.setdefault(project / log_name, []).append(label)
        return completed(command)
    if _MEMORY is not None and key in _FAIL_ONCE_COMMANDS:
        state = _FAIL_ONCE_COMMANDS[key]
        _MEMORY.logs.setdefault(project / "run.log", []).append(str(state["label"]))
        code = 0 if state["failed"] else 7
        state["failed"] = True
        return completed(command, code)
    if key in _LOG_COMMANDS:
        label, log_name = _LOG_COMMANDS[key]
        log_path = project / log_name
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as file:
            file.write(label + "\n")
        return completed(command)
    if key in _FAIL_ONCE_COMMANDS:
        state = _FAIL_ONCE_COMMANDS[key]
        log_path = project / "run.log"
        with log_path.open("a", encoding="utf-8") as file:
            file.write(str(state["label"]) + "\n")
        if not state["failed"]:
            state["failed"] = True
            return completed(command, 7)
        return completed(command)
    return None


class FakeRunner:
    def __init__(
        self,
        outcomes: dict[Any, subprocess.CompletedProcess[Any]] | None = None,
    ) -> None:
        self.calls: list[Any] = []
        self.outcomes = outcomes or {}

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        key = tuple(command) if isinstance(command, list) else command
        outcome = self.outcomes.get(key)
        if outcome is None:
            outcome = simulate_registered_command(command, kwargs.get("cwd"))
        if outcome is None:
            raise AssertionError(f"unexpected command: {command!r}")
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def run_build_and_verify(*args: str) -> subprocess.CompletedProcess[str]:
    return call_build_and_verify_main(*args)


def run_build_and_verify_subprocess(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(BUILD_AND_VERIFY_SCRIPT), *args],
        cwd=REPO_ROOT,
        check=False,
        text=True,
        capture_output=True,
    )


def load_build_and_verify_module():
    global _BUILD_AND_VERIFY_MODULE
    if _BUILD_AND_VERIFY_MODULE is not None:
        return _BUILD_AND_VERIFY_MODULE
    spec = importlib.util.spec_from_file_location(
        "build_and_verify_entrypoint", BUILD_AND_VERIFY_SCRIPT
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    runner = module._runner()
    run_verify = runner.run_verify

    def run_verify_with_test_runtime(*args, **kwargs):
        kwargs.setdefault("runtime_version", "test-runtime")
        kwargs.setdefault("execution_context", "cloud")
        return run_verify(*args, **kwargs)

    runner.run_verify = run_verify_with_test_runtime
    _BUILD_AND_VERIFY_MODULE = module
    return module


def load_build_and_verify_runner_module():
    return load_build_and_verify_module()._runner()


class FakeRunnerModule:
    def __init__(
        self,
        runner_module,
        runner: Callable[..., subprocess.CompletedProcess[Any]],
        changed_files: list[str] | None,
    ) -> None:
        self.runner_module = runner_module
        self.runner = runner
        self.changed_files = changed_files

    def __getattr__(self, name: str):
        return getattr(self.runner_module, name)

    def run_build(self, project: Path, *, pr: bool = False) -> int:
        return int(self.runner_module.run_build(project, runner=self.runner, pr=pr))

    def run_verify(
        self,
        project: Path,
        *,
        pr: bool = False,
        full: bool = False,
        baseline: str | None = None,
        performance_report: bool = False,
        runtime_version: str = "unknown",
        synthetic_changed_paths: list[str] | None = None,
        implementation_identity: str | None = None,
        execution_context: str | None = None,
        diagnostic: bool = False,
        started_at: float | None = None,
        invocation_control=None,
    ) -> int:
        def call_runner() -> int:
            return int(self.runner_module.run_verify(
                project,
                runner=self.runner,
                pr=pr,
                full=full,
                baseline=baseline,
                performance_report=performance_report,
                runtime_version=runtime_version,
                synthetic_changed_paths=(self.changed_files if synthetic_changed_paths is None else synthetic_changed_paths),
                implementation_identity=implementation_identity,
                execution_context=execution_context or "cloud",
                diagnostic=diagnostic,
                started_at=started_at,
                invocation_control=invocation_control,
            ))

        if synthetic_changed_paths is not None:
            return call_runner()
        if self.changed_files is None:
            return call_runner()
        original_changed_files = self.runner_module._changed_files
        self.runner_module._changed_files = lambda _project: list(self.changed_files)
        try:
            return call_runner()
        finally:
            self.runner_module._changed_files = original_changed_files


def run_check(
    project: Path,
    *args: str,
    runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    changed_files: list[str] | None = None,
    baseline: str | None = None,
    execution_context: str | None = None,
    runtime_version: str = "test-runtime",
    implementation_identity: str = "test-implementation",
) -> subprocess.CompletedProcess[str]:
    module = load_build_and_verify_module()
    original_runner_module = module._RUNNER_MODULE
    runner = runner or _declared_runner(project)
    module._RUNNER_MODULE = FakeRunnerModule(module._runner(), runner, changed_files)
    argv = [*args, "--project", str(project)]
    if execution_context is not None:
        argv.extend(["--execution-context", execution_context])
    if baseline is not None:
        argv.extend(["--base", baseline])
    stdout = io.StringIO()
    stderr = io.StringIO()
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(module, "_runtime_metadata", lambda: {
                "runtime_version": runtime_version, "implementation_identity": implementation_identity,
            })
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                returncode = int(module.main(argv))
    finally:
        module._RUNNER_MODULE = original_runner_module
    return subprocess.CompletedProcess(
        args=[str(BUILD_AND_VERIFY_SCRIPT), *argv],
        returncode=returncode,
        stdout=stdout.getvalue(),
        stderr=stderr.getvalue(),
    )


def call_build_and_verify_main(*args: str) -> subprocess.CompletedProcess[str]:
    module = load_build_and_verify_module()
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        try:
            returncode = int(module.main(list(args)))
        except SystemExit as error:
            returncode = error.code if isinstance(error.code, int) else 1
    return subprocess.CompletedProcess(
        args=[str(BUILD_AND_VERIFY_SCRIPT), *args],
        returncode=returncode,
        stdout=stdout.getvalue(),
        stderr=stderr.getvalue(),
    )






def git(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=project,
        check=False,
        text=True,
        capture_output=True,
    )


def command_that_logs(label: str, log_name: str = "run.log") -> list[str]:
    code = (
        "from pathlib import Path\n"
        f"with Path({log_name!r}).open('a', encoding='utf-8') as file:\n"
        f"    file.write({label!r} + '\\n')\n"
    )
    command = [sys.executable, "-c", code]
    _LOG_COMMANDS[tuple(command)] = (label, log_name)
    return command


def init_wizard_command_tokens(command: Any) -> list[str]:
    if isinstance(command, str):
        try:
            return shlex.split(command)
        except ValueError:
            return command.split()
    if isinstance(command, list):
        return [str(token) for token in command]
    return []


def init_wizard_command_name(command: Any) -> str:
    tokens = init_wizard_command_tokens(command)
    if not tokens:
        return ""
    return tokens[0].strip('"')


def init_wizard_uses_pytest_parallel(command: Any) -> bool:
    return load_build_and_verify_runner_module().uses_pytest_xdist(command)


def init_wizard_node_package_manager_resolution(
    project: Path,
    *,
    selected: str | None = None,
) -> dict[str, Any]:
    lockfiles = [
        ("pnpm-lock.yaml", "pnpm"),
        ("yarn.lock", "yarn"),
        ("package-lock.json", "npm"),
    ]
    found = [manager for lockfile, manager in lockfiles
        if (_memory_contains(project / lockfile) if _MEMORY is not None else (project / lockfile).exists())]
    if len(found) > 1 and selected is None:
        return {
            "requires_user_choice": True,
            "lockfiles": found,
            "package_manager": None,
            "commands": [],
        }
    package_manager = selected or (found[0] if found else "npm")
    package_json = read_json(project / "package.json")
    scripts = package_json.get("scripts", {})
    commands = []
    for script in scripts:
        if package_manager == "npm":
            commands.append(f"npm run {script}")
        else:
            commands.append(f"{package_manager} {script}")
    return {
        "requires_user_choice": False,
        "lockfiles": found,
        "package_manager": package_manager,
        "commands": commands,
    }


def init_wizard_ensure_unique_check_ids(
    candidates: list[dict[str, str]],
) -> dict[str, Any]:
    seen_by_section: dict[str, set[str]] = {}
    rename_reasons: list[str] = []
    unique_candidates: list[dict[str, str]] = []
    for candidate in candidates:
        section = candidate["section"]
        original_id = candidate["id"]
        seen = seen_by_section.setdefault(section, set())
        check_id = original_id
        suffix = 2
        while check_id in seen:
            check_id = f"{original_id}-{suffix}"
            suffix += 1
        if check_id != original_id:
            rename_reasons.append(
                f"{original_id} -> {check_id}: 同一分组内 check id（检查项标识）冲突"
            )
        seen.add(check_id)
        unique_candidates.append({**candidate, "id": check_id})
    return {"candidates": unique_candidates, "rename_reasons": rename_reasons}


def init_wizard_non_empty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def init_wizard_path_exists(project: Path, pattern: str) -> bool:
    if re.search(r"[*?\[]", pattern):
        return any(project.glob(pattern))
    return (project / pattern).exists()


def init_wizard_issue(problem: str, impact: str, suggestion: str) -> dict[str, str]:
    return {
        "问题": problem,
        "影响": impact,
        "建议": suggestion,
        "是否阻止写入": "不阻止",
    }


def init_wizard_iter_checks(config: dict[str, Any]):
    for section in ("build", "verify"):
        checks = config.get(section, {}).get("checks", [])
        for check in checks:
            yield section, check


def init_wizard_targeted_dependency_issues(
    project: Path,
    config: dict[str, Any],
    *,
    executable_resolver: Callable[[str], str | None] = shutil.which,
    xdist_available: bool = True,
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for section, check in init_wizard_iter_checks(config):
        check_id = check.get("id", "<missing-id>")
        command = check.get("command")
        command_tokens = init_wizard_command_tokens(command)
        workers = check.get("pytestXdistWorkers")
        command_needs_xdist = init_wizard_uses_pytest_parallel(command) or (
            workers is not None and "pytest" in command_tokens
        )
        if command_needs_xdist and not xdist_available:
            issues.append(
                init_wizard_issue(
                    f"{check_id} 需要 pytest-xdist（Pytest 并行插件），但当前环境不可用",
                    "该 check（检查项）后续 verify（验证）可能失败。",
                    "请安装 pytest-xdist（Pytest 并行插件），或移除 `pytestXdistWorkers`（Pytest 工作进程数）后再运行。",
                )
            )

        command_name = init_wizard_command_name(command)
        if command_name and executable_resolver(command_name) is None:
            issues.append(
                init_wizard_issue(
                    f"{check_id} 调用的可执行入口 `{command_name}` 不可找到",
                    f"{section}（检查分组）运行到该命令时会失败。",
                    "确认该工具已安装并在 PATH（命令搜索路径）中，或修改 command（命令）。",
                )
            )

        for field in ("paths", "inputs"):
            for pattern in check.get(field, []) or []:
                if not init_wizard_path_exists(project, pattern):
                    issues.append(
                        init_wizard_issue(
                            f"{check_id} 的 {field}（路径清单）指向缺失文件或目录：`{pattern}`",
                            "快速验证选择或 cache key（缓存键）可能不符合预期。",
                            "确认路径是否应保留；如果是未来才会出现的路径，可继续写入配置。",
                        )
                    )
    return issues


def assert_init_wizard_config_structure(config: dict[str, Any]) -> None:
    assert isinstance(config, dict)
    for section in ("build", "verify"):
        section_config = config.get(section)
        assert isinstance(section_config, dict)
        checks = section_config.get("checks")
        assert isinstance(checks, list)
        seen_ids: set[str] = set()
        for check in checks:
            assert isinstance(check, dict)
            check_id = check.get("id")
            assert init_wizard_non_empty_string(check_id)
            assert check_id not in seen_ids
            seen_ids.add(check_id)
            command = check.get("command")
            assert init_wizard_non_empty_string(command) or (
                isinstance(command, list)
                and bool(command)
                and all(init_wizard_non_empty_string(token) for token in command)
            )
            for field in ("paths", "inputs"):
                value = check.get(field)
                assert value is None or (
                    isinstance(value, list)
                    and all(init_wizard_non_empty_string(item) for item in value)
                )
            assert "parallel" not in check
            check_parallel = check.get("checkParallel")
            assert check_parallel is None or isinstance(check_parallel, bool)
            workers = check.get("pytestXdistWorkers")
            assert workers is None or workers == "auto" or (
                not isinstance(workers, bool) and isinstance(workers, int) and workers > 0
            )
            check_timeout_seconds = check.get("timeoutSeconds")
            assert check_timeout_seconds is None or (
                not isinstance(check_timeout_seconds, bool)
                and isinstance(check_timeout_seconds, (int, float))
                and check_timeout_seconds > 0
            )

    verify_config = config.get("verify", {})
    max_parallel = verify_config.get("maxParallel")
    assert max_parallel is None or (
        not isinstance(max_parallel, bool)
        and isinstance(max_parallel, int)
        and max_parallel >= 0
    )
    timeout_seconds = verify_config.get("timeoutSeconds")
    assert timeout_seconds is None or (
        not isinstance(timeout_seconds, bool)
        and isinstance(timeout_seconds, (int, float))
        and timeout_seconds > 0
    )


def test_build_and_verify_main_returns_error_without_command(capsys) -> None:
    module = load_build_and_verify_module()

    result = module.main([])
    captured = capsys.readouterr()

    assert result == 2
    assert "usage:" in captured.err


def command_that_fails_once(label: str) -> list[str]:
    code = (
        "from pathlib import Path\n"
        "marker = Path('fail-once.marker')\n"
        "Path('run.log').open('a', encoding='utf-8').write(" + repr(label) + " + '\\n')\n"
        "if marker.exists():\n"
        "    raise SystemExit(0)\n"
        "marker.write_text('failed', encoding='utf-8')\n"
        "raise SystemExit(7)\n"
    )
    command = [sys.executable, "-c", code]
    _FAIL_ONCE_COMMANDS[tuple(command)] = {"label": label, "failed": False}
    return command


def plugin_names(catalog: dict) -> list[str]:
    return [plugin["name"] for plugin in catalog["plugins"]]


def plugin_after(names: list[str], left: str) -> str:
    return names[names.index(left) + 1]


def release_projection_plugins() -> list[str]:
    lines = RELEASE_FLOW_PROJECTION.read_text(encoding="utf-8").splitlines()
    in_codex_generator = False
    in_plugins = False
    plugins: list[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped == "- path: .agents/plugins/marketplace.json":
            in_codex_generator = True
            continue
        if in_codex_generator and stripped.startswith("- path: ") and plugins:
            break
        if in_codex_generator and stripped == "plugins:":
            in_plugins = True
            continue
        if in_plugins:
            if line.startswith("      - "):
                plugins.append(stripped.removeprefix("- "))
                continue
            if plugins:
                break

    return plugins




def test_build_and_verify_plugin_has_dual_manifests() -> None:
    codex_manifest = read_json(PLUGIN_ROOT / ".codex-plugin" / "plugin.json")
    claude_manifest = read_json(PLUGIN_ROOT / ".claude-plugin" / "plugin.json")

    assert codex_manifest["name"] == PLUGIN_NAME
    assert claude_manifest["name"] == PLUGIN_NAME
    assert codex_manifest["version"] == claude_manifest["version"]
    assert codex_manifest["version"]
    assert codex_manifest["description"] == PLUGIN_DESCRIPTION
    assert claude_manifest["description"] == PLUGIN_DESCRIPTION
    assert codex_manifest["skills"] == "./skills"
    assert claude_manifest["skills"] == "./skills"


def test_build_and_verify_plugin_uses_cli_for_init_and_verify_without_runtime_snapshots() -> None:
    skill_root = PLUGIN_ROOT / "skills"
    cli_path = PLUGIN_ROOT / "bin" / "build-and-verify.js"
    skill_dirs = sorted(path.name for path in skill_root.iterdir() if path.is_dir())
    runtime_skill_text = (skill_root / PLUGIN_NAME / "SKILL.md").read_text(encoding="utf-8")
    runtime_front_matter = runtime_skill_text.split("---", 2)[1]
    init_skill_text = (INIT_SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    init_front_matter = init_skill_text.split("---", 2)[1]

    assert skill_dirs == [PLUGIN_NAME, INIT_SKILL_NAME, REVIEW_SKILL_NAME]
    assert cli_path.is_file()
    assert runtime_skill_text.startswith("---\n")
    assert f"name: {PLUGIN_NAME}" in runtime_front_matter
    assert "本仓库 build（构建检查）和 verify（验证）的统一入口" in runtime_skill_text
    assert "默认 verify（验证）使用 fast（快速）模式" in runtime_skill_text
    assert "`--full`（完整）只允许 PR Flow hotfix（拉取请求流程热修复）直推流程和 PR CI（拉取请求持续集成）使用" in runtime_skill_text
    assert "不安装依赖" in runtime_skill_text
    assert "不写用户级配置" in runtime_skill_text
    assert "不配置 CI（持续集成）" in runtime_skill_text
    assert "不内置仓库业务逻辑" in runtime_skill_text
    assert "`init`（初始化）只写入项目配置；`build-and-verify` CLI（命令行程序）是唯一运行入口。" in runtime_skill_text
    assert "build-and-verify init --project ." in runtime_skill_text
    assert "build-and-verify build --project ." in runtime_skill_text
    assert "build-and-verify verify --project ." in runtime_skill_text
    assert ".build-and-verify/runtime/" not in runtime_skill_text
    assert "update-runtime" not in runtime_skill_text
    assert "scripts/build_and_verify.py" not in runtime_skill_text
    assert "timeoutSeconds" in runtime_skill_text
    assert "pytest-xdist" in runtime_skill_text
    assert "verify.fullBudgetSeconds" in runtime_skill_text
    assert "--performance-report" in runtime_skill_text
    assert ".build-and-verify/runs/performance-report.json" in runtime_skill_text
    assert "不改变功能验证退出状态" in runtime_skill_text
    assert "未触发报告时不创建、不覆盖也不删除已有报告" in runtime_skill_text

    assert init_skill_text.startswith("---\n")
    assert f"name: {INIT_SKILL_NAME}" in init_front_matter
    assert "questionnaire.md" in init_skill_text
    assert "ecosystem-detection.md" in init_skill_text
    assert "config-draft.md" in init_skill_text
    assert "validation.md" in init_skill_text
    assert init_skill_text.index("questionnaire.md") < init_skill_text.index("ecosystem-detection.md")
    assert init_skill_text.index("ecosystem-detection.md") < init_skill_text.index("config-draft.md")
    assert init_skill_text.index("config-draft.md") < init_skill_text.index("validation.md")
    assert "用户沉默不能视为确认" in init_skill_text
    assert "不新增命令行初始化脚本" in init_skill_text
    assert "不安装依赖" in init_skill_text
    assert "不写用户级配置" in init_skill_text
    assert "不配置 CI（持续集成）" in init_skill_text
    assert "dry run" not in init_skill_text
    assert "试运行）" not in init_skill_text


def test_build_and_verify_review_defines_confirmed_flow() -> None:
    skill = (REVIEW_SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    review = (REVIEW_REFERENCE_ROOT / "review.md").read_text(encoding="utf-8")
    config_draft = (INIT_REFERENCE_ROOT / "config-draft.md").read_text(encoding="utf-8")
    review_contract_text = skill + review + config_draft

    assert f"name: {REVIEW_SKILL_NAME}" in skill.split("---", 2)[1]
    assert "../build-and-verify-init/references/ecosystem-detection.md" in skill
    assert "../build-and-verify-init/references/config-draft.md" in skill
    assert "../build-and-verify-init/references/validation.md" in skill
    assert "不得在未确认时运行候选 command（命令）" in review_contract_text
    for token in [
        "命令来源",
        "构建或验证分组",
        "重复关系",
        "paths（受影响路径）",
        "inputs（缓存输入）",
        "副作用风险",
        "废弃字段",
        "缺失",
        "错误",
        "重复",
        "缓存",
        "风险",
        "High（高）",
        "Medium（中）",
        "Low（低）",
        "逐项接受或拒绝",
        "整体写入确认",
        "init --config --overwrite",
        "verify --full",
        "不得自动回滚",
        "动态扫描命令",
        "实际读取范围",
        "专用检查",
        "静态证据不足",
        "总成本",
        "Git（版本管理）可见改动",
        "保留现场",
        "不自动清理或恢复",
    ]:
        assert token in review_contract_text
    assert "不修改仓库脚本" in review_contract_text
    assert "运行边界" not in review_contract_text
    assert "不修改测试代码" in review_contract_text
    assert "不自动调整并行数、超时或完整验证预算" in review_contract_text
    for reference in [
        INIT_REFERENCE_ROOT / "ecosystem-detection.md",
        INIT_REFERENCE_ROOT / "config-draft.md",
        INIT_REFERENCE_ROOT / "validation.md",
        REVIEW_REFERENCE_ROOT / "review.md",
    ]:
        assert reference.is_file()
    ordered_steps = [
        "确认目标仓库和扫描授权",
        "按 `references/review.md`（审查规则）输出分组结果和修改建议",
        "让用户逐项接受或拒绝建议",
        "定向依赖检查和环境检查",
        "等待整体写入确认",
        "init --config --overwrite",
        "执行配置结构校验",
        "verify --full",
    ]
    positions = [skill.index(step) for step in ordered_steps]
    assert positions == sorted(positions)


def test_build_and_verify_init_references_all_required_files() -> None:
    assert INIT_SKILL_ROOT.is_dir()
    assert INIT_REFERENCE_ROOT.is_dir()
    assert {
        path.name for path in INIT_REFERENCE_ROOT.iterdir() if path.is_file()
    } == REQUIRED_INIT_REFERENCES


def test_build_and_verify_init_questionnaire_contains_fixed_flow() -> None:
    text = (INIT_REFERENCE_ROOT / "questionnaire.md").read_text(encoding="utf-8")
    required_options = [
        "使用当前目录。",
        "使用用户提供的绝对路径。",
        "允许扫描仓库文件。",
        "不允许扫描，改为手动提供命令。",
        "接受建议候选 checks（检查项）。",
        "修改候选 checks（检查项）。",
        "手动新增 checks（检查项）。",
        "接受建议 paths（受影响路径）。",
        "修改 paths（受影响路径）。",
        "接受建议运行参数。",
        "修改 `verify.maxParallel`（最大并行检查数）。",
        "修改 `verify.timeoutSeconds`（超时秒数）。",
        "启用、修改或保持禁用 `verify.fullBudgetSeconds`（完整验证预算秒数）。",
        "确认写入。",
        "返回前面问题修改草案。",
    ]
    required_questions = [
        "Q1 目标仓库路径确认",
        "Q2 扫描授权",
        "Q3 候选 check（检查项）确认",
        "Q4 paths（受影响路径）确认",
        "Q5 并行和超时确认",
        "Q6 覆盖与最终写入确认",
    ]

    for question in required_questions:
        assert question in text
        section_start = text.index(f"## {question}")
        next_question_index = required_questions.index(question) + 1
        if next_question_index < len(required_questions):
            section_end = text.index(f"## {required_questions[next_question_index]}")
            section = text[section_start:section_end]
        else:
            section = text[section_start:]
        assert "固定选项" in section
        assert "选择后果" in section
        assert "跳转规则" in section
    for option in required_options:
        assert option in text
    assert "固定选项" in text
    assert "选择后果" in text
    assert "跳转规则" in text
    assert "不得自由编造初始化问题" in text
    assert "不得跳过 Q6 最终写入确认" in text
    assert "用户沉默不能视为确认" in text
    assert "inputs（缓存输入）默认由 agent（代理）根据 paths（受影响路径）和 command（命令）来源推导" in text
    assert "覆盖已有配置时自动使用默认备份路径" in text
    assert "Q7" not in text
    assert "Q8" not in text
    assert "Q9" not in text
    assert "Q10" not in text
    assert "Q6 inputs（缓存输入）确认" not in text
    assert "Q9 备份路径确认" not in text
    assert "dry run" not in text
    assert "试运行）" not in text


def test_build_and_verify_init_current_specs_match_simplified_flow() -> None:
    active_spec = (
        REPO_ROOT / "myspec" / "specs" / "test-framework-plugin" / "spec.md"
    ).read_text(encoding="utf-8")

    assert "默认从 `paths`（受影响路径）和 command（命令）来源推导 `inputs`" in active_spec
    assert "不得单独要求用户选择备份路径" in active_spec
    assert "通用候选" in active_spec
    assert "10 个固定问题" not in active_spec
    assert "inputs（缓存输入）确认" not in active_spec
    assert "备份路径确认" not in active_spec
    assert "首版只识别 Node（节点运行时）和 Python（Python 语言）" not in active_spec


def test_build_and_verify_init_ecosystem_detection_covers_node_python_and_fallback() -> None:
    text = (INIT_REFERENCE_ROOT / "ecosystem-detection.md").read_text(encoding="utf-8")
    exact_node_rules = [
        "`pnpm-lock.yaml` -> `pnpm <script>`",
        "`yarn.lock` -> `yarn <script>`",
        "`package-lock.json` -> `npm run <script>`",
        "无 lockfile（锁文件） -> `npm run <script>`",
        "`build` -> `build.node`",
        "`test` -> `verify.node-tests`",
        "`lint` -> `verify.node-lint`",
        "`typecheck` -> `verify.node-typecheck`",
        "`check` -> `verify.node-check`",
        "`verify` -> `verify.node-verify`",
    ]
    exact_python_rules = [
        "pytest（Python 测试运行器） -> `verify.python-tests`",
        "tox（测试环境工具） -> `verify.python-tox`",
        "nox（自动化任务工具） -> `verify.python-nox`",
    ]

    for token in [
        "package.json",
        "scripts",
        "build",
        "test",
        "lint",
        "typecheck",
        "pyproject.toml",
        "pytest.ini",
        "tox.ini",
        "noxfile.py",
        "requirements*.txt",
        "未识别生态",
        "手动提供 build（构建检查）和 verify（验证）命令",
    ]:
        assert token in text
    for rule in exact_node_rules:
        assert rule in text
    for rule in exact_python_rules:
        assert rule in text
    for token in [
        "同一分组内 check id（检查项标识）冲突",
        "改成唯一 id（标识）",
        "向用户说明改名原因",
        "只使用第一个匹配的 lockfile（锁文件）选择包管理器",
        "如果多个 lockfile（锁文件）同时存在，必须展示冲突并让用户选择一个包管理器",
        "不得同时生成多个互相冲突的 command（命令）",
        "Mixed Repository（混合仓库）",
        "同时展示两类候选 checks（检查项）",
        "不根据文件数量、语言比例或 agent（代理）偏好自动删减候选项",
        "由用户选择纳入哪些 checks（检查项）",
    ]:
        assert token in text
    assert "dry run" not in text
    assert "试运行）" not in text


def test_build_and_verify_init_references_limit_pyproject_to_detection_signal() -> None:
    references = {
        path.name: path.read_text(encoding="utf-8")
        for path in INIT_REFERENCE_ROOT.glob("*.md")
    }
    ecosystem_lines = [
        line
        for line in references["ecosystem-detection.md"].splitlines()
        if "pyproject.toml" in line
    ]
    config_draft_lines = [
        line
        for line in references["config-draft.md"].splitlines()
        if "pyproject.toml" in line
    ]

    assert "- `pyproject.toml`（项目配置）" in ecosystem_lines
    assert ecosystem_lines
    assert all("command（命令）" not in line for line in ecosystem_lines)
    assert config_draft_lines
    assert all("command（命令）" not in line for line in config_draft_lines)
    assert all(
        "paths（受影响路径）" in line or "inputs（缓存输入）" in line
        for line in config_draft_lines
    )
    assert "pyproject.toml" not in references["questionnaire.md"]
    assert "pyproject.toml" not in references["validation.md"]


def test_build_and_verify_init_template_node_lockfile_conflict_requires_user_choice(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'package.json', json.dumps({'scripts': {'build': 'vite build', 'test': 'vitest'}}, indent=2), encoding='utf-8')
    _remember_input(project / 'package-lock.json', '{}', encoding='utf-8')
    _remember_input(project / 'yarn.lock', '', encoding='utf-8')
    unresolved = init_wizard_node_package_manager_resolution(project)
    resolved = init_wizard_node_package_manager_resolution(project, selected='yarn')
    assert unresolved['requires_user_choice'] is True
    assert unresolved['commands'] == []
    assert resolved['requires_user_choice'] is False
    assert resolved['package_manager'] == 'yarn'
    assert all((command.startswith('yarn ') for command in resolved['commands']))
    assert all(('npm run' not in command for command in resolved['commands']))


def test_build_and_verify_init_generic_candidate_rules_are_constrained() -> None:
    questionnaire = (INIT_REFERENCE_ROOT / "questionnaire.md").read_text(encoding="utf-8")
    ecosystem = (INIT_REFERENCE_ROOT / "ecosystem-detection.md").read_text(encoding="utf-8")
    config_draft = (INIT_REFERENCE_ROOT / "config-draft.md").read_text(encoding="utf-8")

    for token in [
        "Generic Candidate Discovery（通用候选发现）",
        "不得运行候选 command（命令）",
        "Makefile（任务文件）",
        "`scripts/`（脚本目录）",
        "`tests/`（测试目录）",
        "`openspec/`（开放规格目录）",
        "source（来源）",
        "confidence（置信度）",
        "reason（纳入理由）",
        "risk（风险提示）",
        "High（高）",
        "Medium（中）",
        "Low（低）",
        "deploy（部署）",
        "publish（发布）",
        "release（发布流程）",
        "push（推送）",
        "delete（删除）",
        "remove（移除）",
        "migrate（迁移）",
    ]:
        assert token in ecosystem

    for token in [
        "已有配置候选、生态候选和通用候选",
        "高置信度候选",
        "中低置信度候选",
    ]:
        assert token in questionnaire

    for token in [
        "高置信度候选可以默认建议纳入",
        "中低置信度候选只能展示给用户选择",
        "风险候选不得默认纳入",
    ]:
        assert token in config_draft


def test_build_and_verify_init_template_deduplicates_conflicting_check_ids() -> None:
    candidates = [
        {"section": "verify", "id": "verify.node-tests", "script": "test"},
        {"section": "verify", "id": "verify.node-tests", "script": "test:unit"},
        {"section": "build", "id": "build.node", "script": "build"},
    ]

    result = init_wizard_ensure_unique_check_ids(candidates)

    verify_ids = [
        candidate["id"] for candidate in result["candidates"] if candidate["section"] == "verify"
    ]
    assert verify_ids == ["verify.node-tests", "verify.node-tests-2"]
    assert result["rename_reasons"] == [
        "verify.node-tests -> verify.node-tests-2: 同一分组内 check id（检查项标识）冲突"
    ]


def test_build_and_verify_init_config_draft_rules_cover_commands_paths_inputs_and_runtime_tuning() -> None:
    text = (INIT_REFERENCE_ROOT / "config-draft.md").read_text(encoding="utf-8")

    for token in [
        "build.checks",
        "verify.checks",
        "check id（检查项标识）",
        "短横线",
        "command（命令）默认使用字符串形式",
        "列表形式 command（命令）只在用户明确要求",
        "paths（受影响路径）",
        "inputs（缓存输入）",
        "verify.maxParallel",
        "verify.timeoutSeconds",
        "verify.fullBudgetSeconds",
        "checkParallel",
        "pytestXdistWorkers",
        "auto（自动）语义",
        "只能在解释含义并获得用户确认后写入",
        "动态扫描命令",
        "实际读取范围",
        "专用检查",
        "静态证据不足",
        "候选命令探测",
        "总成本",
        "Git（版本管理）可见改动",
        "保留现场",
        "不自动清理或恢复",
    ]:
        assert token in text
    assert "运行边界" not in text
    assert "inputs（缓存输入）默认从 paths（受影响路径）和 command（命令）来源推导" in text
    assert "写入前必须逐项展示 inputs（缓存输入）并等待用户确认" not in text
    assert "`parallel: true`" not in text


def test_build_and_verify_init_references_have_cross_file_flow_invariants() -> None:
    questionnaire = (INIT_REFERENCE_ROOT / "questionnaire.md").read_text(encoding="utf-8")
    ecosystem = (INIT_REFERENCE_ROOT / "ecosystem-detection.md").read_text(encoding="utf-8")
    config_draft = (INIT_REFERENCE_ROOT / "config-draft.md").read_text(encoding="utf-8")
    validation = (INIT_REFERENCE_ROOT / "validation.md").read_text(encoding="utf-8")

    assert "候选 Node（节点运行时）和 Python（Python 语言）checks（检查项）" in questionnaire
    assert "展示脚本名、原始 script（脚本）内容、建议 check id（检查项标识）和建议 command（命令）" in ecosystem
    assert "展示检测到的配置文件、建议 check id（检查项标识）和建议 command（命令）" in ecosystem
    assert "写入后执行 config（配置）结构校验" in validation
    assert "dry run" not in questionnaire + validation
    assert "试运行）" not in questionnaire + validation

    assert "短横线风格" in config_draft
    for check_id in [
        "build.node",
        "verify.node-tests",
        "verify.node-lint",
        "verify.node-typecheck",
        "verify.node-check",
        "verify.node-verify",
    ]:
        assert check_id in ecosystem


def test_build_and_verify_init_documents_optional_full_budget() -> None:
    skill = (INIT_SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    assert "verify.enforceLocalBudget" in skill
    questionnaire = (INIT_REFERENCE_ROOT / "questionnaire.md").read_text(encoding="utf-8")
    ecosystem = (INIT_REFERENCE_ROOT / "ecosystem-detection.md").read_text(encoding="utf-8")
    config_draft = (INIT_REFERENCE_ROOT / "config-draft.md").read_text(encoding="utf-8")
    validation = (INIT_REFERENCE_ROOT / "validation.md").read_text(encoding="utf-8")

    for text in [skill, questionnaire, ecosystem, config_draft, validation]:
        assert "verify.fullBudgetSeconds" in text
    assert "用户确认正整数后" in questionnaire + config_draft
    assert "未启用时省略" in questionnaire + config_draft
    assert "关闭时仅警告" in skill


def test_build_and_verify_init_skill_closes_interactive_validation_loop_inside_plugin() -> None:
    text = (INIT_SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")

    for token in [
        "Closed Loop（闭环）",
        "必须在插件内完成",
        "不得把交互式配置、config validation（配置校验）、targeted dependency checks（定向依赖检查）或 environment checks（环境检查）外包给 OpenSpec（开放规格）、测试文件或仓库外说明",
        "references/questionnaire.md",
        "references/ecosystem-detection.md",
        "references/config-draft.md",
        "references/validation.md",
        "targeted dependency checks（定向依赖检查）结果",
        "environment checks（环境检查）结果",
        "config（配置）结构校验结果",
    ]:
        assert token in text
    assert "dry run" not in text
    assert "试运行）" not in text


def test_build_and_verify_init_skill_calls_runtime_init_config_overwrite() -> None:
    skill = (INIT_SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    validation = (INIT_REFERENCE_ROOT / "validation.md").read_text(encoding="utf-8")

    assert "init --config --overwrite" in skill
    assert "init --config --overwrite" in validation
    assert "仍只写空模板" not in skill
    assert "不得由 agent（代理）直接写 `.build-and-verify/config.json`" in skill


def test_build_and_verify_init_references_use_check_parallel_and_pytest_workers() -> None:
    text = "\n".join(
        (INIT_SKILL_ROOT / name).read_text(encoding="utf-8")
        for name in [
            "SKILL.md",
            "references/questionnaire.md",
            "references/ecosystem-detection.md",
            "references/config-draft.md",
            "references/validation.md",
        ]
    )

    assert "checkParallel" in text
    assert "pytestXdistWorkers" in text
    assert "`parallel: true`" not in text
    assert "保留 check id（检查项标识）、command（命令）、paths（受影响路径）、inputs（缓存输入）、parallel" not in text


def test_build_and_verify_init_validation_rules_cover_dependency_backup_and_config_validation() -> None:
    text = (INIT_REFERENCE_ROOT / "validation.md").read_text(encoding="utf-8")

    for token in [
        "targeted dependency checks（定向依赖检查）",
        "environment checks（环境检查）",
        "pytest-xdist",
        "可执行入口",
        "缺失文件或目录",
        "不安装依赖",
        ".build-and-verify/backups/config-YYYYMMDD-HHMMSS.json",
        "如果 backups（备份）目录不存在，必须先创建该目录",
        "Local Git Ignore（本地 Git 忽略）",
        "/cache/",
        "/runs/",
        "/backups/",
        "config（配置）结构校验",
        "verify.timeoutSeconds",
        "verify.fullBudgetSeconds",
        "checkParallel",
        "pytestXdistWorkers",
        "大于 0 的 number（数字）",
        "允许为空 string list（字符串清单）",
        "Closed Loop（闭环）",
        "写入前摘要必须同时列出 targeted dependency checks（定向依赖检查）结果和 environment checks（环境检查）结果",
        "尝试创建再删除临时探针文件",
        "纯空白字符串必须视为无效",
        "不得把校验结果留到插件外部流程补做",
    ]:
        assert token in text
    assert "dry run" not in text
    assert "试运行）" not in text
    ordered_steps = [
        "写入前执行 targeted dependency checks（定向依赖检查）",
        "写入前执行 environment checks（环境检查）",
        "用户最终确认后，把草案保存为临时 confirmed config（已确认配置）",
        "init --config --overwrite",
        "写入后执行 config（配置）结构校验",
    ]
    positions = [text.index(step) for step in ordered_steps]
    assert positions == sorted(positions)


def test_build_and_verify_init_spec_targets_test_framework_plugin_capability() -> None:
    spec_path = REPO_ROOT / "myspec" / "specs" / "test-framework-plugin" / "spec.md"
    text = spec_path.read_text(encoding="utf-8")

    assert "Runtime and initialization skill surfaces" in text
    assert "build-and-verify-init" in text
    assert "template-driven guided initialization" in text
    assert "Guided initialization drafts generic repository checks" in text
    assert "Guided initialization protects existing configuration" in text
    assert "Guided initialization validates config and environment before completion" in text
    assert "Targeted dependency checks report issues before write without blocking write" in text
    assert "Config structure is validated after write" in text
    assert "dry run" not in text
    assert "试运行）" not in text


def test_build_and_verify_registered_in_shared_and_package_marketplaces() -> None:
    for catalog_path in (CLAUDE_REPO_MARKETPLACE, CODEX_REPO_MARKETPLACE):
        assert PLUGIN_NAME in plugin_names(read_json(catalog_path))
    assert PLUGIN_NAME in release_projection_plugins()
    for relative in (".claude-plugin/marketplace.json", ".agents/plugins/marketplace.json"):
        assert plugin_names(read_json(PLUGIN_ROOT / relative)) == [PLUGIN_NAME]


def test_build_and_verify_registered_in_release_flow_sources() -> None:
    release_files = [
        RELEASE_FLOW_SCRIPT,
    ]

    for path in release_files:
        text = path.read_text(encoding="utf-8")
        assert "build-and-verify" in text, f"{path} does not reference build-and-verify"
        assert "test-framework" not in text, f"{path} still references test-framework"


def test_build_and_verify_active_surfaces_do_not_keep_old_entrypoints() -> None:
    assert not (REPO_ROOT / "pyproject.toml").exists()
    assert not (REPO_ROOT / ".test-framework").exists()
    assert not (REPO_ROOT / "plugins" / "test-framework").exists()
    active_paths = [
        REPO_ROOT / ".build-and-verify" / "config.json",
        REPO_ROOT / ".pr-flow" / "config.yaml",
        REPO_ROOT / ".release-flow" / "config.yaml",
        REPO_ROOT / ".release-flow" / "projection.yaml",
        CODEX_REPO_MARKETPLACE,
        CLAUDE_REPO_MARKETPLACE,
        RELEASE_FLOW_SCRIPT,
        REPO_ROOT / "plugins" / "pr-flow" / "skills" / "pr-flow" / "scripts" / "pr_flow.py",
    ]
    active_paths.extend(sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")))
    active_paths.extend(sorted((REPO_ROOT / ".github" / "workflows").glob("*.yaml")))
    active_paths.extend(sorted((REPO_ROOT / ".comet").glob("*.yaml")))
    plugin_paths = [
        path
        for path in PLUGIN_ROOT.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]
    plugin_forbidden = [
        "plugins/test-framework",
        ".test-framework",
        "test_framework.py",
        "test_framework_runner.py",
        "verify.test-framework",
    ]
    active_forbidden = [*plugin_forbidden, "pyproject.toml"]

    for path in active_paths:
        text = path.read_text(encoding="utf-8")
        for old_entrypoint in active_forbidden:
            assert old_entrypoint not in text, f"{path} still references {old_entrypoint}"

    for path in plugin_paths:
        text = path.read_text(encoding="utf-8")
        for old_entrypoint in plugin_forbidden:
            assert old_entrypoint not in text, f"{path} still references {old_entrypoint}"


def test_build_and_verify_root_build_checks_cover_plugins() -> None:
    config = read_json(REPO_ROOT / ".build-and-verify" / "config.json")
    check_by_id = {check["id"]: check for check in config["build"]["checks"]}

    assert list(check_by_id) == [
        "build.local-plugin-package",
        "build.release-metadata",
    ]
    local_plugin_build = check_by_id["build.local-plugin-package"]
    assert local_plugin_build["command"] == "python scripts/local_plugin_build.py"
    assert "scripts/local_plugin_build.py" in local_plugin_build["inputs"]
    release_metadata = check_by_id["build.release-metadata"]
    assert release_metadata["command"] == (
        "python plugins/release-flow/skills/release-flow/scripts/release_flow.py "
        "validate --project ."
    )
    assert "plugins/my-spec/package.json" in release_metadata["inputs"]
    assert "plugins/build-and-verify/package.json" in release_metadata["inputs"]


@pytest.mark.parametrize(
    "changed_path",
    [
        "plugins/my-spec/package.json",
        "plugins/build-and-verify/package.json",
        "plugins/release-flow/skills/release-flow/scripts/release_flow.py",
        ".github/workflows/release.yml",
    ],
)
def test_root_fast_verification_selects_release_flow_for_release_metadata(
    changed_path: str,
) -> None:
    config = read_json(REPO_ROOT / ".build-and-verify" / "config.json")
    runner = load_build_and_verify_runner_module()

    selected = runner._selected_checks(config["verify"]["checks"], [changed_path])

    assert "verify.release-flow" in [check["id"] for check in selected]


def test_build_and_verify_pytest_options_live_in_explicit_commands() -> None:
    config = read_json(REPO_ROOT / ".build-and-verify" / "config.json")
    verify_checks = config["verify"]["checks"]

    assert "pyproject.toml" not in json.dumps(config, ensure_ascii=False)
    for check in verify_checks:
        command = check["command"]
        if "pytest" in command:
            tokens = command.split()
            assert " -q " in f" {command} "
            assert "-n" not in tokens
            assert check["pytestXdistWorkers"] == 2
            assert "-p" in tokens
            assert "no:cacheprovider" in tokens
            assert " tests/" in f" {command} "
            assert any(token.startswith("tests/") and token.split("::", 1)[0].endswith(".py") for token in tokens)






@pytest.mark.parametrize('real', [None, 'sample', ['missing'], ['sample', 'sample']])
def test_runtime_guard_invalid_real_check_lists_fail_before_execution(tmp_path: Path, real) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'sample', 'command': ['unknown'], 'inputs': []}])
    path = project / '.build-and-verify/config.json'
    config = read_json(path)
    config['version'] = 2
    if real is not None:
        config['verify']['realChecks'] = real
    write_json(path, config)
    executor = _declared_runner()
    result = run_check(project, 'verify', runner=executor, changed_files=['code.py'])
    assert result.returncode == 1
    assert 'verify.realChecks' in result.stderr
    assert executor.calls == []


@pytest.mark.parametrize('real', [[], ['first'], ['first', 'second']])
def test_runtime_guard_real_roles_do_not_select_checks(tmp_path: Path, real) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': name, 'command': ['external'], 'paths': [f'{name}/**'], 'inputs': []} for name in ('first', 'second')])
    path = project / '.build-and-verify/config.json'
    config = read_json(path)
    config.update(version=2)
    config['verify']['realChecks'] = real
    write_json(path, config)
    executor = _declared_runner()
    result = run_check(project, 'verify', runner=executor, changed_files=['unrelated.py'])
    assert result.returncode == 0
    assert 'status: skipped' in result.stdout
    assert executor.calls == []


def test_runtime_guard_missing_protection_evidence_cannot_cache_success(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'ordinary', 'command': [sys.executable, 'memory.py'], 'inputs': []}])
    path = project / '.build-and-verify/config.json'
    config = read_json(path)
    config.update(version=2)
    config['verify']['realChecks'] = []
    write_json(path, config)
    executor = _declared_runner()
    result = run_check(project, 'verify', runner=executor, changed_files=['memory.py'])
    assert result.returncode == 1
    assert 'runtime_guard_evidence_missing' in result.stderr
    repeated = run_check(project, 'verify', runner=executor, changed_files=['memory.py'])
    assert repeated.returncode == 1 and 'cache-hit:' not in repeated.stdout
    assert len(executor.calls) == 2


@pytest.fixture
def guard_evidence(monkeypatch):
    path = Path("/memory/guard-evidence/events.jsonl")
    documents = {}
    original_glob, original_read = Path.glob, Path.read_text
    def glob(directory, pattern):
        if directory != path.parent:
            return original_glob(directory, pattern)
        assert pattern == path.name + ".unit-*.jsonl"
        return iter(file for file in documents if file.parent == directory
                    and file.name.startswith(path.name + ".unit-") and file.name.endswith(".jsonl"))
    def read(file, *args, **kwargs):
        if file.parent != path.parent:
            return original_read(file, *args, **kwargs)
        value = documents[file]
        if isinstance(value, BaseException):
            raise value
        return value
    monkeypatch.setattr(Path, "glob", glob)
    monkeypatch.setattr(Path, "read_text", read)
    return SimpleNamespace(guard=load_build_and_verify_runner_module()._test_guard(), path=path, documents=documents)


def _guard_record_text(records):
    return "\n".join(json.dumps({"time": 1.0, **record}) for record in records)


@pytest.mark.parametrize("child_unit,finish,passed", [
    ("worker-0", True, True), ("wrong-worker", True, False), ("worker-0", False, False),
])
def test_runtime_guard_matches_work_units_across_launcher_pids(guard_evidence, child_unit, finish, passed) -> None:
    records = [
        {"event": "start", "pid": 100, "unit": "root", "role": "root", "segment": "0"},
        {"event": "worker", "pid": 100, "unit": "root", "child": 200, "childUnit": child_unit},
        {"event": "start", "pid": 300, "unit": "worker-0", "role": "worker", "segment": "0"},
        {"event": "finish", "pid": 100, "unit": "root"},
    ]
    if finish:
        records.append({"event": "finish", "pid": 300, "unit": "worker-0"})
    path = guard_evidence.path
    for pid in (100, 300):
        guard_evidence.documents[path.with_name(f"{path.name}.unit-0-python-{pid}.jsonl")] = _guard_record_text(
            [record for record in records if record["pid"] == pid])
    error = guard_evidence.guard.evidence_error(path, 1)
    assert (error is None) is passed
    if not passed:
        assert "runtime_guard_evidence_incomplete" in error


def test_runtime_guard_aggregates_only_unit_evidence_for_python_and_node_threads(guard_evidence) -> None:
    state = guard_evidence
    records = {
        "0-python-100": [
            {"event": "start", "pid": 100, "unit": "100", "role": "root", "segment": "0"},
            {"event": "worker", "pid": 100, "child": 300, "childUnit": "python-worker"},
            {"event": "finish", "pid": 100, "unit": "100", "time": 9.0},
        ],
        "0-python-300": [
            {"event": "start", "pid": 300, "unit": "python-worker", "role": "worker", "segment": "0"},
            {"event": "finish", "pid": 300, "unit": "python-worker"},
        ],
        "1-node-400-0": [
            {"event": "start", "pid": 400, "unit": "400:0", "role": "root", "segment": "1"},
            {"event": "worker", "pid": 400, "child": 400, "childUnit": "400:1"},
            {"event": "finish", "pid": 400, "unit": "400:0"},
        ],
        "1-node-400-1": [
            {"event": "start", "pid": 400, "unit": "400:1", "role": "worker", "segment": "1"},
            {"event": "finish", "pid": 400, "unit": "400:1"},
        ],
    }
    state.documents.update({state.path.with_name(f"{state.path.name}.unit-{unit}.jsonl"): _guard_record_text(events)
                            for unit, events in records.items()})
    state.documents[state.path.with_name(state.path.name + ".capture-100-0")] = "not evidence"
    state.documents[state.path] = "not a legacy evidence fallback"
    assert state.guard.evidence_error(state.path, 2) is None
    assert state.guard.evidence_summary(state.path) == {
        "adapter": state.guard.ADAPTER_VERSION, "workers": 2, "started": 1.0, "finished": 9.0,
    }
    assert "runtime_guard_evidence_incomplete" in state.guard.evidence_error(state.path, 3)


@pytest.mark.parametrize("failure", ["missing", "missing-worker", "json", "record", "read"])
def test_runtime_guard_rejects_missing_or_damaged_unit_files(guard_evidence, failure) -> None:
    state = guard_evidence
    root = state.path.with_name(state.path.name + ".unit-0-python-100.jsonl")
    worker = state.path.with_name(state.path.name + ".unit-0-python-200.jsonl")
    state.documents[root] = _guard_record_text([
        {"event": "start", "pid": 100, "role": "root", "segment": "0"},
        {"event": "worker", "pid": 100, "child": 200},
        {"event": "finish", "pid": 100},
    ])
    state.documents[worker] = _guard_record_text([
        {"event": "start", "pid": 200, "role": "worker", "segment": "0"},
        {"event": "finish", "pid": 200},
    ])
    if failure == "missing": state.documents.clear()
    elif failure == "missing-worker": state.documents.pop(worker)
    elif failure == "json": state.documents[worker] += "\n{"
    elif failure == "record": state.documents[worker] += "\n{}"
    elif failure == "read": state.documents[worker] = OSError("cannot read evidence")
    error = state.guard.evidence_error(state.path, 1)
    expected = "runtime_guard_evidence_incomplete" if failure in {"missing-worker", "record"} else "runtime_guard_evidence_missing"
    assert expected in error


@pytest.mark.parametrize("limit", [None, 7, 0])
def test_runtime_guard_completes_short_evidence_writes_and_rejects_zero_progress(limit) -> None:
    guard = load_build_and_verify_runner_module()._test_guard()
    data = b'{"event":"start","pid":321}\n'
    written = bytearray()
    calls = []
    def write(fd, data):
        assert fd == 42
        calls.append(data)
        size = len(data) if limit is None else min(len(data), limit)
        written.extend(data[:size])
        return size
    if limit == 0:
        with pytest.raises(OSError, match="runtime_guard_evidence_write_failed"):
            guard._write_evidence(write, 42, data)
        assert written == b"" and calls == [data]
    else:
        guard._write_evidence(write, 42, data)
        assert written == data
        assert len(calls) == (1 if limit is None else (len(data) + limit - 1) // limit)


@pytest.mark.parametrize('command', ['set PYTEST_DISABLE_PLUGIN_AUTOLOAD=1&& set NUMBA_DISABLE_JIT=1&& ".\\.venv\\Scripts\\python.exe" -m pytest "tests/test_math.py::test_values[a b]" --ignore=tests/slow -k "not slow and math"', 'set PYTEST_ADDOPTS=-n 4&& .\\.venv\\Scripts\\python.exe -m pytest -p xdist.plugin tests/test_tree.py', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest "tests/test_math.py::test_values[a b]" -k "not slow" && python direct.py', 'PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest "tests/test_math.py::test_values[a b]" -k "not slow" && node --test "tests/memory test.mjs"', 'set NODE_ENV=test&& "C:\\Program Files\\nodejs\\node.exe" "scripts\\direct script.js" --value="a b"', [sys.executable, '-m', 'unittest', 'tests.test_memory']])
def test_runtime_guard_preserves_representative_python_commands(tmp_path: Path, command) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'ordinary', 'command': command, 'inputs': []}])
    path = project / '.build-and-verify/config.json'
    config = read_json(path)
    config.update(version=2)
    config['verify']['realChecks'] = []
    write_json(path, config)
    executor = _declared_runner()
    result = run_check(project, 'verify', runner=executor, changed_files=['memory.py'])
    assert result.returncode == 1 and 'runtime_guard_evidence_missing' in result.stderr
    assert len(executor.calls) == 1
    adapted = executor.calls[0]
    if isinstance(command, str):
        if 'node.exe' in command:
            assert adapted.startswith('set NODE_ENV=test&&')
            assert '"scripts\\direct script.js" --value="a b"' in adapted
            return
        if command.startswith('set '):
            prefix = command[:command.rindex('&&') + 2]
            assert adapted.startswith(prefix)
        assert command[command.index(' -m '):].split('&&', 1)[0].rstrip() in adapted
        if '&& node --test' in command:
            assert 'node --test "tests/memory test.mjs"' in adapted
        assert ('NUMBA_DISABLE_JIT' in adapted) == ('NUMBA_DISABLE_JIT' in command)
        assert ('-p xdist.plugin' in adapted) == ('-p xdist.plugin' in command)
    else:
        assert adapted[-3:] == ['-m', 'unittest', 'tests.test_memory']


@pytest.mark.parametrize('command', ['python -m pytest tests/test_memory.py && npm test', 'tox -e py', ['uv', 'run', 'python', '-m', 'pytest'], 'npm test', 'pnpm test', 'yarn test', 'nox -s tests'])
def test_runtime_guard_unknown_segments_never_silently_fall_back(tmp_path: Path, command) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'check', 'command': command, 'inputs': []}])
    executor = _declared_runner()
    legacy = run_check(project, 'verify', runner=executor, changed_files=['memory.py'])
    assert legacy.returncode == 0 and executor.calls == [command]
    path = project / '.build-and-verify/config.json'
    config = read_json(path)
    config.update(version=2)
    config['verify']['realChecks'] = []
    write_json(path, config)
    executor = _declared_runner()
    protected = run_check(project, 'verify', runner=executor, changed_files=['memory.py'])
    assert protected.returncode == 1
    assert 'runtime_guard_uncovered_command' in protected.stderr
    assert executor.calls == []


@pytest.mark.parametrize('real', [['first'], ['first', 'second']])
def test_runtime_guard_multiple_real_checks_share_existing_scheduler(tmp_path: Path, real) -> None:
    project = tmp_path / 'project'
    commands = [['external', name] for name in real]
    write_runner_config(project, verify_checks=[{'id': name, 'command': command, 'checkParallel': True, 'inputs': []} for name, command in zip(real, commands)], verify_config={'maxParallel': 8, 'fullBudgetSeconds': 60})
    path = project / '.build-and-verify/config.json'
    config = read_json(path)
    config.update(version=2)
    config['verify']['realChecks'] = real
    write_json(path, config)
    executor = _declared_runner()
    result = run_check(project, 'verify', runner=executor, changed_files=['memory.py'])
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(executor.calls) == sorted(commands)
    assert read_json(path) == config
    report = run_check(project, 'verify', '--full', '--performance-report', runner=_declared_runner(), changed_files=['memory.py'])
    assert report.returncode == 0, report.stdout + report.stderr
    payload = read_json(project / '.build-and-verify/runs/performance-report.json')
    assert all((check['testRuntimeRole'] == 'real-unprotected' for check in payload['checks']))


@pytest.mark.parametrize("payload", ["not-json", "null", "[]", "{}",
    '{"platform":1,"uname":["s","n","r","v","m",""]}',
    '{"platform":"p","uname":["s","n","r","v","m"]}',
    '{"platform":"p","uname":["s","n","r","v","m",null]}',
    '{"platform":"p","uname":["s","n","r","v","m",""],"extra":true}'])
def test_runtime_guard_rejects_invalid_platform_payload_in_process(payload):
    guard = load_build_and_verify_runner_module()._test_guard()
    with pytest.raises(ValueError):
        guard._decode_platform_snapshot(payload)


@pytest.mark.parametrize("context", ["cloud", "local"])
@pytest.mark.parametrize("cached", [False, True])
def test_verify_platform_discovery_failure_does_not_run_or_cache_checks(tmp_path, monkeypatch, context, cached):
    project = tmp_path / "project"
    checks = [{"id": name, "command": [sys.executable, "memory.py"],
        "checkParallel": True, "inputs": []} for name in ("first", "second")]
    write_runner_config(project, verify_checks=checks)
    path = project / ".build-and-verify/config.json"
    config = read_json(path)
    config.update(version=2)
    config["verify"]["realChecks"] = []
    write_json(path, config)
    runner = load_build_and_verify_runner_module()
    if cached:
        for check in checks:
            key = runner._cache_key(project, config, check, ["memory.py"], "test-implementation")
            runner._cache_store(project, key, check)
    probes = []
    def failed_probe():
        probes.append("probe")
        raise RuntimeError("parent discovery failed")
    monkeypatch.setattr(runner.platform, "platform", failed_probe)
    executor = FakeRunner()
    # Repeating a failure must not create a passed result for the next call.
    for _ in range(2):
        result = run_check(project, "verify", "--execution-context", context,
            runner=executor, changed_files=["memory.py"])
        assert executor.calls == []
        if cached:
            assert result.returncode == 0, result.stdout + result.stderr
            assert result.stdout.count("cache-hit:") == 2
        else:
            assert result.returncode == 1
            assert "runtime_guard_platform_metadata_failed: parent discovery failed" in result.stderr
            assert "cache-hit:" not in result.stdout
    assert probes == ([] if cached else ["probe", "probe"])


@pytest.mark.parametrize("context", ["cloud", "local"])
@pytest.mark.parametrize("version,real", [(1, []), (2, ["metadata-free"])])
def test_verify_legacy_and_real_checks_do_not_sample_platform(tmp_path, monkeypatch, context, version, real):
    project = tmp_path / "project"
    command = [sys.executable, "-c", "print('unchanged')"]
    write_runner_config(project, verify_checks=[{"id": "metadata-free", "command": command, "inputs": []}])
    path = project / ".build-and-verify/config.json"
    config = read_json(path)
    config["version"] = version
    if version == 2:
        config["verify"]["realChecks"] = real
    write_json(path, config)
    runner = load_build_and_verify_runner_module()
    def unexpected_probe():
        raise AssertionError("platform metadata should not be sampled")
    monkeypatch.setattr(runner.platform, "platform", unexpected_probe)
    monkeypatch.setattr(runner.platform, "uname", unexpected_probe)
    executor = FakeRunner({tuple(command): completed(command)})
    result = run_check(project, "verify", "--execution-context", context,
        runner=executor, changed_files=["memory.py"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert executor.calls == [command]


def test_build_and_verify_init_template_detects_pytest_xdist_dependency(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    config = {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'verify.pytest-parallel', 'command': 'python -m pytest', 'pytestXdistWorkers': 'auto'}, {'id': 'verify.pytest-serial', 'command': 'python -m pytest'}]}}
    issues = init_wizard_targeted_dependency_issues(project, config, executable_resolver=lambda command: command if command in {'python', 'pytest'} else None, xdist_available=False)
    assert len([issue for issue in issues if 'pytest-xdist' in issue['问题']]) == 1
    assert all((issue['是否阻止写入'] == '不阻止' for issue in issues))


@pytest.mark.parametrize(
    "command",
    [
        "pytest -n auto",
        "python -m pytest -n auto",
        "python -m pytest --numprocesses=auto",
        [sys.executable, "-m", "pytest", "-n", "auto"],
        "tools/pytest -n auto",
        r"tools\pytest -n auto",
        "python -m unittest -n auto",
    ],
)
def test_build_and_verify_init_template_pytest_xdist_detection_matches_runner(
    command: Any,
) -> None:
    runner = load_build_and_verify_runner_module()

    assert init_wizard_uses_pytest_parallel(command) is runner.uses_pytest_xdist(command)


def test_build_and_verify_init_template_detects_missing_executable(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    config = {'version': 1, 'build': {'checks': [{'id': 'build.missing-tool', 'command': 'missing-build-tool --version'}]}, 'verify': {'checks': []}}
    issues = init_wizard_targeted_dependency_issues(project, config, executable_resolver=lambda _command: None)
    assert any(('可执行入口 `missing-build-tool` 不可找到' in issue['问题'] for issue in issues))
    assert all((issue['是否阻止写入'] == '不阻止' for issue in issues))


def test_build_and_verify_init_and_review_document_future_inputs_separately() -> None:
    validation = (INIT_REFERENCE_ROOT / "validation.md").read_text(encoding="utf-8")
    review = (REVIEW_REFERENCE_ROOT / "review.md").read_text(encoding="utf-8")

    for text in (validation, review):
        assert "无匹配通配符 inputs（缓存输入）" in text
        assert "Future Input（未来输入）" in text
        assert "当前无匹配但合法" in text
        assert "不含通配符的 paths（受影响路径）或 inputs（缓存输入）缺失" in text
        assert "字面路径不存在，可能存在拼写错误" in text
        assert "无匹配通配符 paths（受影响路径）" in text
        assert "保持原有无匹配提示，不得称 Future Input（未来输入）" in text


def test_build_and_verify_init_template_detects_missing_paths_and_inputs(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    config = {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'verify.missing-paths', 'command': command_that_logs('unused'), 'paths': ['missing-src/**'], 'inputs': ['missing-config.toml']}]}}
    issues = init_wizard_targeted_dependency_issues(project, config)
    assert any(('missing-src/**' in issue['问题'] for issue in issues))
    assert any(('missing-config.toml' in issue['问题'] for issue in issues))
    assert all((issue['是否阻止写入'] == '不阻止' for issue in issues))


@pytest.mark.parametrize(
    ("field", "value", "valid"),
    [
        ("id", "verify.runtime", True),
        ("id", "  ", False),
        ("command", command_that_logs("runtime"), True),
        ("command", "  ", False),
        ("command", [sys.executable, "-c", "print('ok')"], True),
        ("command", [sys.executable, "  "], False),
        ("paths", ["src"], True),
        ("paths", [], True),
        ("paths", [""], False),
        ("paths", ["  "], False),
        ("inputs", ["README.md"], True),
        ("inputs", [], True),
        ("inputs", [""], False),
        ("inputs", ["  "], False),
    ],
)
def test_build_and_verify_init_template_validates_check_string_fields(
    field: str,
    value: Any,
    valid: bool,
) -> None:
    check = {"id": "verify.runtime", "command": command_that_logs("runtime")}
    check[field] = value
    config = {
        "version": 1,
        "build": {"checks": []},
        "verify": {"checks": [check]},
    }

    if valid:
        assert_init_wizard_config_structure(config)
    else:
        with pytest.raises(AssertionError):
            assert_init_wizard_config_structure(config)


@pytest.mark.parametrize(
    ("field", "value", "valid"),
    [
        ("maxParallel", 0, True),
        ("maxParallel", 1, True),
        ("maxParallel", 128, True),
        ("maxParallel", True, False),
        ("maxParallel", -1, False),
        ("maxParallel", "1", False),
        ("timeoutSeconds", 0.5, True),
        ("timeoutSeconds", 1, True),
        ("timeoutSeconds", 3600, True),
        ("timeoutSeconds", 0, False),
        ("timeoutSeconds", -1, False),
        ("timeoutSeconds", True, False),
        ("timeoutSeconds", "60", False),
    ],
)
def test_build_and_verify_init_template_validates_runtime_tuning_boundaries(
    field: str,
    value: Any,
    valid: bool,
) -> None:
    config = {
        "version": 1,
        "build": {"checks": []},
        "verify": {"checks": []},
    }
    config["verify"][field] = value

    if valid:
        assert_init_wizard_config_structure(config)
    else:
        with pytest.raises(AssertionError):
            assert_init_wizard_config_structure(config)


@pytest.mark.parametrize(
    ("field", "value", "valid"),
    [
        ("checkParallel", True, True),
        ("checkParallel", False, True),
        ("checkParallel", "true", False),
        ("pytestXdistWorkers", "auto", True),
        ("pytestXdistWorkers", 1, True),
        ("pytestXdistWorkers", 0, False),
        ("pytestXdistWorkers", True, False),
        ("parallel", True, False),
        ("timeoutSeconds", 0.5, True),
        ("timeoutSeconds", 1, True),
        ("timeoutSeconds", None, True),
        ("timeoutSeconds", 0, False),
        ("timeoutSeconds", -1, False),
        ("timeoutSeconds", True, False),
        ("timeoutSeconds", "60", False),
    ],
)
def test_build_and_verify_init_template_validates_per_check_runtime_tuning(
    field: str,
    value: Any,
    valid: bool,
) -> None:
    check = {"id": "verify.runtime", "command": command_that_logs("runtime")}
    if value is not None:
        check[field] = value
    config = {
        "version": 1,
        "build": {"checks": []},
        "verify": {"checks": [check]},
    }

    if valid:
        assert_init_wizard_config_structure(config)
    else:
        with pytest.raises(AssertionError):
            assert_init_wizard_config_structure(config)


def test_build_pr_filters_checks_and_preserves_local_default(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    local_command = ['local']
    remote_command = ['remote']
    write_runner_config(project, build_checks=[{'id': 'local', 'command': local_command, 'pr': False}, {'id': 'remote', 'command': remote_command}])
    runner = _declared_runner()
    pr_result = run_check(project, 'build', '--pr', runner=runner)
    assert pr_result.returncode == 0
    assert 'scene: pr' in pr_result.stdout
    assert 'excluded-by-pr: local' in pr_result.stdout
    assert 'checked: remote' in pr_result.stdout
    assert runner.calls == [remote_command]
    runner.calls.clear()
    local_result = run_check(project, 'build', runner=runner)
    assert local_result.returncode == 0
    assert 'checked: local, remote' in local_result.stdout
    assert runner.calls == [local_command, remote_command]


def test_verify_pr_filters_path_config_change_and_full(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'app.py', 'changed\n', encoding='utf-8')
    _remember_input(project / 'docs' / 'guide.md', 'guide\n', encoding='utf-8')
    checks = [{'id': name, 'command': [name], 'paths': [path], 'pr': pr} for name, path, pr in [('source', 'src/**', True), ('docs', 'docs/**', True), ('local', 'src/**', False)]]
    write_runner_config(project, verify_checks=checks)
    runner = _declared_runner()
    selected = run_check(project, 'verify', '--pr', runner=runner, changed_files=['src/app.py'])
    assert selected.returncode == 0, selected.stdout + selected.stderr
    assert 'scene: pr' in selected.stdout
    assert 'excluded-by-pr: local' in selected.stdout
    assert 'checked: source\n' in selected.stdout
    assert 'status: passed' in selected.stdout
    assert runner.calls == [['source']]
    config_path = project / '.build-and-verify' / 'config.json'
    config = read_json(config_path)
    config['note'] = 'changed'
    write_json(config_path, config)
    runner.calls.clear()
    config_selected = run_check(project, 'verify', '--pr', runner=runner, changed_files=['.build-and-verify/config.json'])
    assert config_selected.returncode == 0, config_selected.stdout + config_selected.stderr
    assert 'selection-reason: config-changed' in config_selected.stdout
    assert 'checked: source, docs\n' in config_selected.stdout
    assert 'local' not in config_selected.stdout.split('checked: ', 1)[1]
    assert runner.calls == [['source'], ['docs']]
    runner.calls.clear()
    pr_full = run_check(project, 'verify', '--pr', '--full', runner=runner)
    assert pr_full.returncode == 0, pr_full.stdout + pr_full.stderr
    assert 'checked: source, docs\n' in pr_full.stdout
    assert runner.calls == [['source'], ['docs']]
    runner.calls.clear()
    local_full = run_check(project, 'verify', '--full', runner=runner)
    assert local_full.returncode == 0, local_full.stdout + local_full.stderr
    assert 'checked: source, docs, local\n' in local_full.stdout
    assert runner.calls == [['source'], ['docs'], ['local']]


@pytest.mark.parametrize('section', ['build', 'verify'])
def test_pr_non_boolean_fails_before_any_check(tmp_path: Path, section: str) -> None:
    project = tmp_path / 'project'
    check = {'id': 'invalid', 'command': ['invalid'], 'pr': 'false'}
    write_runner_config(project, build_checks=[check] if section == 'build' else None, verify_checks=[check] if section == 'verify' else None)
    runner = _declared_runner()
    result = run_check(project, section, '--pr', *(['--full'] if section == 'verify' else []), runner=runner)
    assert result.returncode == 1
    assert f'{section}.checks[0].pr must be boolean' in result.stderr
    assert 'status: failed' in result.stdout
    assert runner.calls == []


def test_pr_empty_selection_is_skipped_for_build_and_full_verify(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    local = {'id': 'local', 'command': ['local'], 'pr': False}
    write_runner_config(project, build_checks=[local], verify_checks=[local])
    runner = _declared_runner()
    build = run_check(project, 'build', '--pr', runner=runner)
    full = run_check(project, 'verify', '--pr', '--full', '--performance-report', runner=runner)
    for result in (build, full):
        assert result.returncode == 0, result.stdout + result.stderr
        assert 'excluded-by-pr: local' in result.stdout
        assert 'checked: \n' in result.stdout
        assert 'status: skipped' in result.stdout
        assert 'status: passed' not in result.stdout
    assert not _memory_contains(project / '.build-and-verify' / 'runs' / 'performance-report.json')
    assert runner.calls == []


def test_pr_empty_full_verify_still_rejects_invalid_budget(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'local', 'command': ['local'], 'pr': False}], verify_config={'fullBudgetSeconds': 0})
    runner = _declared_runner()
    result = run_check(project, 'verify', '--pr', '--full', runner=runner)
    assert result.returncode == 1
    assert 'verify.fullBudgetSeconds must be positive integer' in result.stderr
    assert 'status: failed' in result.stdout
    assert runner.calls == []


def test_build_and_verify_runner_build_verify_and_full_verify(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'app.py', "print('changed')\n", encoding='utf-8')
    _remember_input(project / 'docs' / 'guide.md', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': [{'id': 'build-main', 'command': command_that_logs('build-main')}]}, 'verify': {'checks': [{'id': 'verify-src', 'command': command_that_logs('verify-src'), 'paths': ['src/**'], 'inputs': ['src']}, {'id': 'verify-docs', 'command': command_that_logs('verify-docs'), 'paths': ['docs/**'], 'inputs': ['docs']}]}})
    build = run_check(project, 'build')
    verify = run_check(project, 'verify', changed_files=['src/app.py', 'docs/guide.md'])
    full_verify = run_check(project, 'verify', '--full', changed_files=['src/app.py', 'docs/guide.md'])
    assert build.returncode == 0, build.stdout + build.stderr
    assert 'checked: build-main' in build.stdout
    assert verify.returncode == 0, verify.stdout + verify.stderr
    assert 'checked: verify-src, verify-docs' in verify.stdout
    assert 'full-not-run: true' in verify.stdout
    assert full_verify.returncode == 0, full_verify.stdout + full_verify.stderr
    assert 'checked: verify-src, verify-docs' in full_verify.stdout
    assert 'full-not-run: false' in full_verify.stdout
    assert 'cache-hit' not in full_verify.stdout
    assert _read_memory_text(project / 'run.log', encoding='utf-8').splitlines() == ['build-main', 'verify-src', 'verify-docs', 'verify-src', 'verify-docs']


def test_build_and_verify_runner_full_verify_allows_empty_checks(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_runner_config(project)
    result = run_check(project, 'verify', '--full', '--performance-report')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'checked:' in result.stdout
    assert 'full-not-run: false' in result.stdout
    assert 'status: passed' in result.stdout
    assert read_json(project / '.build-and-verify' / 'runs' / 'performance-report.json')['checks'] == []


@pytest.mark.parametrize('field,value', [*(('fullBudgetSeconds', value) for value in [True, 0, -1, 1.5, '1']), *(('enforceLocalBudget', value) for value in [0, 1, 'true', None])])
def test_build_and_verify_invalid_budget_config_rejects_before_checks(tmp_path: Path, field: str, value: object) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'verify', 'command': ['verify'], 'inputs': []}], verify_config={field: value})
    runner = _declared_runner()
    result = run_check(project, 'verify', '--full', runner=runner, changed_files=[])
    assert result.returncode == 1
    expected = 'positive integer' if field == 'fullBudgetSeconds' else 'boolean'
    assert f'verify.{field} must be {expected}' in result.stderr
    assert 'check-start:' not in result.stdout
    assert runner.calls == []


def test_build_and_verify_performance_report_requires_full(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'verify', 'command': ['verify'], 'inputs': []}])
    runner = _declared_runner()
    result = run_check(project, 'verify', '--performance-report', runner=runner)
    assert result.returncode == 2
    assert '--performance-report requires --full' in result.stderr
    assert runner.calls == []


@pytest.mark.parametrize(('budget', 'total', 'explicit_report', 'functional_returncode', 'writes_report', 'warns'), [(10, 9.0, False, 0, False, False), (10, 9.0, True, 0, True, False), (10, 10.004, False, 0, False, False), (10, 11.0, False, 0, True, True), (10, 11.0, True, 1, True, True), (None, 9.0, True, 0, True, False)])
def test_build_and_verify_full_performance_report_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, budget: int | None, total: float, explicit_report: bool, functional_returncode: int, writes_report: bool, warns: bool) -> None:
    monkeypatch.setenv('BUILD_AND_VERIFY_EXECUTION_CONTEXT', 'cloud')
    project = tmp_path / 'project'
    verify_config = {'fullBudgetSeconds': budget} if budget is not None else None
    write_runner_config(project, verify_checks=[{'id': 'verify', 'command': ['verify'], 'inputs': []}], verify_config=verify_config)
    runner = FakeRunner({('verify',): completed(['verify'], returncode=functional_returncode)})
    ticks = iter([0.0, 0.0, 0.0, total])
    monkeypatch.setattr(load_build_and_verify_runner_module().time, 'monotonic', lambda: next(ticks))
    args = ['verify', '--full']
    if explicit_report:
        args.append('--performance-report')
    result = run_check(project, *args, runner=runner, changed_files=[])
    assert result.returncode == (1 if functional_returncode else 0)
    assert ('performance-warning:' in result.stdout) is warns
    report_path = project / '.build-and-verify' / 'runs' / 'performance-report.json'
    assert _memory_contains(report_path) is writes_report
    if writes_report:
        report = read_json(report_path)
        assert report['totalSeconds'] == round(total, 2)
        assert report['budgetSeconds'] == budget
        assert report['overBudget'] is (total > budget if budget is not None else None)
        assert report['verificationStatus'] == ('failed' if functional_returncode else 'passed')


def test_review_report_crossing_deadline_cannot_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from unittest.mock import Mock
    module = load_build_and_verify_module()
    runner = module._runner()
    project = tmp_path / 'project'
    write_runner_config(project, verify_config={'fullBudgetSeconds': 1}, verify_checks=[{'id': 'quick', 'command': ['quick'], 'inputs': []}])
    executor = FakeRunner({('quick',): completed(['quick'], stdout='CHECK_COMPLETED\n')})
    clock = [0.0]
    control = runner.RunControl(1.0)
    timer = Mock()
    reports = []

    def report_io(path: Path, payload: dict) -> bool:
        assert path == project / '.build-and-verify/runs/performance-report.json'
        reports.append(dict(payload))
        if len(reports) == 1:
            assert not control.expired()
            assert payload['checks'][0]['status'] == 'passed'
            clock[0] = 1.1
        return True
    monkeypatch.delenv('BUILD_AND_VERIFY_STARTED_MONOTONIC', raising=False)
    monkeypatch.setenv('CI', 'false')
    monkeypatch.setenv('GITHUB_ACTIONS', 'false')
    monkeypatch.setattr(runner.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(runner, '_invocation_guard', lambda *args, **kwargs: (control, timer))
    monkeypatch.setattr(runner, '_write_performance_report', report_io)
    monkeypatch.setattr(module, '_RUNNER_MODULE', FakeRunnerModule(runner, executor, ['code.py']))
    monkeypatch.setattr(module, '_runtime_metadata', lambda: {'runtime_version': 'test-runtime', 'implementation_identity': 'test-implementation'})
    monkeypatch.setattr(sys, 'argv', [str(BUILD_AND_VERIFY_SCRIPT), 'verify', '--project', str(project), '--execution-context', 'local', '--full', '--performance-report'])
    assert module.main() == 1
    assert executor.calls == [['quick']]
    assert reports[-1]['verificationStatus'] == 'failed'
    assert reports[-1]['reason'] == 'total_budget_timeout'
    assert control.finished.is_set() and control.phase == 'finalization'
    timer.cancel.assert_called_once()
    output = capsys.readouterr().out
    assert 'check-end: quick status=passed' in output
    assert 'total_budget_timeout' in output and 'status: failed' in output
    assert 'status: passed' not in output


def test_local_budget_keeps_guard_until_migration_and_finalization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from unittest.mock import Mock
    module = load_build_and_verify_module()
    runner = module._runner()
    legacy = tmp_path / '.build-and-verify/runtime'
    write_runner_config(tmp_path, verify_config={'fullBudgetSeconds': 1})
    original_iterdir = Path.iterdir

    def runtime_members(path):
        if path == legacy:
            return iter(legacy / name for name in (*module.RUNTIME_FILES, module.VERSION_FILE))
        return original_iterdir(path)
    clock = [0.9]
    control = runner.RunControl(1.0)
    timer = Mock()
    events = []

    def cancel() -> None:
        assert control.finished.is_set()
        assert control.phase == 'finalization'
        events.append('cancel')

    def migrate(project: Path, runtime: Path) -> int:
        assert project == tmp_path and runtime == legacy
        timer.cancel.assert_not_called()
        assert not control.finished.is_set()
        assert control.phase == 'migration'
        events.append('migration')
        clock[0] = 1.1
        timer.cancel.assert_not_called()
        return 0
    timer.cancel.side_effect = cancel
    monkeypatch.delenv('BUILD_AND_VERIFY_STARTED_MONOTONIC', raising=False)
    monkeypatch.setenv('CI', 'false')
    monkeypatch.setenv('GITHUB_ACTIONS', 'false')
    monkeypatch.setattr(Path, 'iterdir', runtime_members)
    monkeypatch.setattr(runner.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(runner, '_invocation_guard', lambda *args, **kwargs: (control, timer))
    monkeypatch.setattr(module, '_runtime_metadata', lambda: {'runtime_version': 'test-runtime', 'implementation_identity': 'test-implementation'})
    monkeypatch.setattr(module, '_legacy_runtime', lambda project: (legacy, True))
    monkeypatch.setattr(module, '_migration_ready', lambda project: True)
    monkeypatch.setattr(module, '_migrate_legacy_runtime', migrate)
    monkeypatch.setattr(sys, 'argv', [str(BUILD_AND_VERIFY_SCRIPT), 'verify', '--project', str(tmp_path), '--execution-context', 'local'])
    assert module.main() == 1
    assert events == ['migration', 'cancel']
    timer.cancel.assert_called_once()
    assert control.cancelled.is_set()
    output = capsys.readouterr().out
    assert 'status: failed' in output and 'status: passed' not in output


@pytest.mark.parametrize('settings,context,extra', [({'enforceLocalBudget': False}, 'local', ()), ({}, 'cloud', ()), ({}, 'ci', ()), ({}, 'local', ('--pr',))])
def test_local_budget_warning_exemption_policy_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: dict, context: str, extra: tuple[str, ...]) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_config={'fullBudgetSeconds': 1, **settings}, verify_checks=[{'id': name, 'command': [name], 'inputs': []} for name in ('slow', 'later')])
    runner = FakeRunner({('slow',): completed(['slow']), ('later',): completed(['later'], stdout='LATER_STARTED\n')})
    monkeypatch.setenv('CI', 'false')
    monkeypatch.setenv('GITHUB_ACTIONS', 'false')
    monkeypatch.delenv('BUILD_AND_VERIFY_STARTED_MONOTONIC', raising=False)
    monkeypatch.setattr(load_build_and_verify_runner_module().time, 'monotonic', lambda: 1.2 if len(runner.calls) >= 2 else 0.0)
    result = run_check(project, 'verify', '--full', '--execution-context', context, *extra, runner=runner, changed_files=[])
    assert result.returncode == 0, result.stdout + result.stderr
    assert runner.calls == [['slow'], ['later']]
    assert 'LATER_STARTED' in result.stdout
    assert 'performance-warning:' in result.stdout


def test_build_and_verify_performance_report_schema_is_exact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('BUILD_AND_VERIFY_EXECUTION_CONTEXT', 'cloud')
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'first', 'command': ['first'], 'inputs': []}, {'id': 'second', 'command': ['second'], 'inputs': []}])
    runner = FakeRunner({('first',): completed(['first']), ('second',): completed(['second'], returncode=1)})
    ticks = iter([0.0, 0.0, 1.234, 2.0, 4.567, 10.0])
    monkeypatch.setattr(load_build_and_verify_runner_module().time, 'monotonic', lambda: next(ticks))
    result = run_check(project, 'verify', '--full', '--performance-report', runner=runner, changed_files=[])
    assert result.returncode == 1
    report = read_json(project / '.build-and-verify' / 'runs' / 'performance-report.json')
    assert set(report) == {'schemaVersion', 'runtimeVersion', 'generatedAt', 'totalSeconds', 'budgetSeconds', 'overBudget', 'verificationStatus', 'checks'}
    assert report['generatedAt'].endswith('Z')
    assert report['checks'] == [{'id': 'first', 'status': 'passed', 'durationSeconds': 1.23}, {'id': 'second', 'status': 'failed', 'durationSeconds': 2.57}]


def test_build_and_verify_incomplete_full_results_skip_performance(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'interrupted', 'command': ['interrupted'], 'checkParallel': True, 'inputs': []}, {'id': 'not-returned', 'command': ['not-returned'], 'checkParallel': True, 'inputs': []}], verify_config={'fullBudgetSeconds': 1})
    report_path = project / '.build-and-verify' / 'runs' / 'performance-report.json'
    original = b'{"previous": true}\n'
    _remember_input(report_path, original)
    runner = FakeRunner({('interrupted',): KeyboardInterrupt('interrupted')})
    result = run_check(project, 'verify', '--full', '--performance-report', runner=runner, changed_files=[])
    assert result.returncode == 1
    assert 'performance-warning:' not in result.stdout
    assert 'performance-report' not in result.stdout + result.stderr
    assert _read_memory_bytes(report_path) == original


def test_build_and_verify_fast_verify_leaves_performance_report_unchanged(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'fast', 'command': ['fast'], 'inputs': []}], verify_config={'fullBudgetSeconds': 1})
    report_path = project / '.build-and-verify' / 'runs' / 'performance-report.json'
    original = b'{"previous": true}\n'
    _remember_input(report_path, original)
    result = run_check(project, 'verify', runner=_declared_runner(), changed_files=['src/app.py'])
    assert result.returncode == 0
    assert 'performance' not in result.stdout + result.stderr
    assert _read_memory_bytes(report_path) == original


def test_build_and_verify_fast_verify_ignores_invalid_full_budget(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'fast', 'command': ['fast'], 'inputs': []}], verify_config={'fullBudgetSeconds': 0})
    runner = _declared_runner()
    result = run_check(project, 'verify', runner=runner, changed_files=['src/app.py'])
    assert result.returncode == 0, result.stdout + result.stderr
    assert runner.calls == [['fast']]
    assert 'fullBudgetSeconds' not in result.stdout + result.stderr


def test_build_and_verify_report_write_failure_preserves_functional_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / 'project'
    write_runner_config(project, verify_checks=[{'id': 'verify', 'command': ['verify'], 'inputs': []}])
    def fail_report(path, payload):
        assert path == project / '.build-and-verify/runs/performance-report.json'
        assert payload['verificationStatus'] == 'passed'
        return False
    monkeypatch.setattr(load_build_and_verify_runner_module(), '_write_performance_report', fail_report)
    result = run_check(project, 'verify', '--full', '--performance-report', runner=_declared_runner(), changed_files=[])
    assert result.returncode == 0
    assert 'performance-report-warning:' in result.stderr


def test_build_and_verify_runner_rejects_legacy_parallel_field(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'legacy-parallel', 'command': command_that_logs('legacy-parallel'), 'parallel': True, 'inputs': []}]}})
    result = run_check(project, 'verify', '--full')
    assert result.returncode == 1
    assert 'parallel is no longer supported; use checkParallel' in result.stderr
    assert 'status: failed' in result.stdout


@pytest.mark.parametrize('value', [True, False])
def test_build_and_verify_runner_accepts_check_parallel_bool(tmp_path: Path, value: bool) -> None:
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'check-parallel', 'command': command_that_logs('check-parallel'), 'checkParallel': value, 'inputs': []}]}})
    result = run_check(project, 'verify', '--full')
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('value', ['true', 1, 0, None])
def test_build_and_verify_runner_rejects_invalid_check_parallel(tmp_path: Path, value: object) -> None:
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'bad-check-parallel', 'command': command_that_logs('bad-check-parallel'), 'checkParallel': value, 'inputs': []}]}})
    result = run_check(project, 'verify', '--full')
    assert result.returncode == 1
    assert 'checkParallel must be boolean' in result.stderr


def test_build_and_verify_runner_full_verify_runs_parallel_checks_concurrently(tmp_path: Path, capsys) -> None:
    import threading
    import time
    module = load_build_and_verify_module()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'parallel-a', 'command': ['parallel-a'], 'checkParallel': True, 'inputs': []}, {'id': 'parallel-b', 'command': ['parallel-b'], 'checkParallel': True, 'inputs': []}, {'id': 'serial-c', 'command': ['serial-c'], 'checkParallel': False, 'inputs': []}]}})
    active = 0
    max_active = 0
    lock = threading.Lock()

    def fake_runner(command, **_kwargs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.2)
        with lock:
            active -= 1
        return subprocess.CompletedProcess(command, 0, stdout=f'{command[0]}\n', stderr='')
    result = module._runner().run_verify(project, runner=fake_runner, full=True)
    captured = capsys.readouterr()
    assert result == 0
    assert max_active > 1
    assert 'serial-c' in captured.out
    assert 'duration: parallel-a seconds=' in captured.out
    assert 'duration: parallel-b seconds=' in captured.out
    assert 'duration: serial-c seconds=' in captured.out
    assert 'full-not-run: false' in captured.out


def test_build_and_verify_runner_fast_verify_runs_check_parallel_cache_misses_concurrently(tmp_path: Path, capsys) -> None:
    import threading
    module = load_build_and_verify_module()
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'app.py', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'fast-a', 'command': ['fast-a'], 'paths': ['src/**'], 'inputs': ['src'], 'checkParallel': True}, {'id': 'fast-b', 'command': ['fast-b'], 'paths': ['src/**'], 'inputs': ['src'], 'checkParallel': True}]}})
    active = 0
    max_active = 0
    lock = threading.Lock()
    barrier = threading.Barrier(2)

    def fake_runner(command, **_kwargs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        barrier.wait(timeout=2)
        with lock:
            active -= 1
        return subprocess.CompletedProcess(command, 0, stdout=f'{command[0]}\n', stderr='')
    result = module._runner().run_verify(project, runner=fake_runner, full=False)
    captured = capsys.readouterr()
    assert result == 0
    assert max_active > 1
    assert 'checked: fast-a, fast-b' in captured.out
    assert 'full-not-run: true' in captured.out


def test_build_and_verify_runner_full_verify_honors_max_parallel_checks(tmp_path: Path) -> None:
    import threading
    import time
    module = load_build_and_verify_module()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'maxParallel': 2, 'checks': [{'id': 'parallel-a', 'command': ['parallel-a'], 'checkParallel': True, 'inputs': []}, {'id': 'parallel-b', 'command': ['parallel-b'], 'checkParallel': True, 'inputs': []}, {'id': 'parallel-c', 'command': ['parallel-c'], 'checkParallel': True, 'inputs': []}]}})
    active = 0
    max_active = 0
    lock = threading.Lock()

    def fake_runner(command, **_kwargs):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.1)
        with lock:
            active -= 1
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')
    result = module._runner().run_verify(project, runner=fake_runner, full=True)
    assert result == 0
    assert max_active == 2


def test_build_and_verify_runner_full_verify_zero_max_parallel_means_unlimited(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import time
    module = load_build_and_verify_module()
    monkeypatch.setattr(module._runner().os, 'cpu_count', lambda: 2)
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'maxParallel': 0, 'checks': [{'id': 'parallel-a', 'command': ['parallel-a'], 'checkParallel': True, 'inputs': []}, {'id': 'parallel-b', 'command': ['parallel-b'], 'checkParallel': True, 'inputs': []}, {'id': 'parallel-c', 'command': ['parallel-c'], 'checkParallel': True, 'inputs': []}]}})
    active = 0
    max_active = 0
    lock = threading.Lock()
    barrier = threading.Barrier(3)

    def fake_runner(command, **_kwargs):
        nonlocal active, max_active
        try:
            with lock:
                active += 1
                max_active = max(max_active, active)
            barrier.wait(timeout=2)
        finally:
            with lock:
                active -= 1
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')
    result = module._runner().run_verify(project, runner=fake_runner, full=True)
    assert result == 0
    assert max_active == 3


def test_build_and_verify_runner_rejects_negative_max_parallel(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'maxParallel': -1, 'checks': [{'id': 'parallel-a', 'command': ['parallel-a'], 'checkParallel': True, 'inputs': []}]}})
    result = run_check(project, 'verify', '--full')
    assert result.returncode == 1
    assert 'verify.maxParallel must be non-negative integer' in result.stderr
    assert 'status: failed' in result.stdout


def test_build_and_verify_runner_reports_missing_xdist_before_running_pytest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    module = load_build_and_verify_module()
    runner = module._runner()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'pytest-parallel', 'command': 'python -m pytest -n 8 tests', 'checkParallel': False, 'inputs': []}]}})
    calls = []

    def fake_runner(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')
    monkeypatch.setattr(runner.importlib.util, 'find_spec', lambda _name: None)
    result = runner.run_verify(project, runner=fake_runner, full=True)
    captured = capsys.readouterr()
    assert result == 1
    assert calls == []
    assert 'missing_dependency: pytest-parallel: pytest-xdist is required' in captured.err
    assert 'status: failed' in captured.out


@pytest.mark.parametrize('workers', ['auto', 1, 8])
def test_build_and_verify_runner_applies_pytest_xdist_workers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: object) -> None:
    module = load_build_and_verify_module()
    runner = module._runner()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'pytest-workers', 'command': [sys.executable, '-m', 'pytest', 'tests'], 'pytestXdistWorkers': workers, 'inputs': []}]}})
    monkeypatch.delenv('PYTEST_XDIST_AUTO_NUM_WORKERS', raising=False)
    calls = []

    def fake_runner(command, **kwargs):
        calls.append((command, kwargs.get('env')))
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')
    monkeypatch.setattr(runner.importlib.util, 'find_spec', lambda name: object() if name == 'xdist' else None)
    result = runner.run_verify(project, runner=fake_runner, full=True)
    assert result == 0
    assert calls[0][0] == [sys.executable, '-m', 'pytest', '-n', str(workers), 'tests']
    if workers == 'auto':
        assert calls[0][1]['PYTEST_XDIST_AUTO_NUM_WORKERS'] == '4'
    else:
        assert calls[0][1] is None


def test_build_and_verify_runner_preserves_windows_shell_command_when_applying_xdist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_build_and_verify_module()
    runner = module._runner()
    project = tmp_path / 'project'
    command = 'set PYTEST_DISABLE_PLUGIN_AUTOLOAD=1&& .\\.venv\\Scripts\\python.exe -m pytest tests\\example.py'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'pytest-workers', 'command': command, 'pytestXdistWorkers': 4, 'inputs': []}]}})
    calls = []

    def fake_runner(actual_command, **kwargs):
        calls.append(actual_command)
        return subprocess.CompletedProcess(actual_command, 0, stdout='', stderr='')
    monkeypatch.setattr(runner.importlib.util, 'find_spec', lambda name: object() if name == 'xdist' else None)
    result = runner.run_verify(project, runner=fake_runner, full=True)
    assert result == 0
    assert calls == [command.replace('-m pytest', '-m pytest -n 4')]


def test_build_and_verify_runner_keeps_existing_pytest_xdist_auto_worker_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_build_and_verify_module()
    runner = module._runner()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'pytest-workers', 'command': [sys.executable, '-m', 'pytest', 'tests'], 'pytestXdistWorkers': 'auto', 'inputs': []}]}})
    calls = []

    def fake_runner(command, **kwargs):
        calls.append((command, kwargs.get('env')))
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')
    monkeypatch.setenv('PYTEST_XDIST_AUTO_NUM_WORKERS', '7')
    monkeypatch.setattr(runner.importlib.util, 'find_spec', lambda name: object() if name == 'xdist' else None)
    result = runner.run_verify(project, runner=fake_runner, full=True)
    assert result == 0
    assert calls == [([sys.executable, '-m', 'pytest', '-n', 'auto', 'tests'], None)]


@pytest.mark.parametrize('workers', [0, -1, True, '8', ''])
def test_build_and_verify_runner_rejects_invalid_pytest_xdist_workers(tmp_path: Path, workers: object) -> None:
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'bad-workers', 'command': [sys.executable, '-m', 'pytest'], 'pytestXdistWorkers': workers, 'inputs': []}]}})
    result = run_check(project, 'verify', '--full')
    assert result.returncode == 1
    assert 'pytestXdistWorkers must be "auto" or positive integer' in result.stderr


def test_build_and_verify_runner_rejects_pytest_xdist_workers_on_non_pytest_command(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'not-pytest', 'command': [sys.executable, '-m', 'unittest'], 'pytestXdistWorkers': 8, 'inputs': []}]}})
    result = run_check(project, 'verify', '--full')
    assert result.returncode == 1
    assert 'pytestXdistWorkers requires pytest command' in result.stderr


def test_build_and_verify_runner_requires_xdist_for_pytest_xdist_workers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    module = load_build_and_verify_module()
    runner = module._runner()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'pytest-workers', 'command': [sys.executable, '-m', 'pytest'], 'pytestXdistWorkers': 'auto', 'inputs': []}]}})
    calls = []

    def fake_runner(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')
    monkeypatch.setattr(runner.importlib.util, 'find_spec', lambda _name: None)
    result = runner.run_verify(project, runner=fake_runner, full=True)
    captured = capsys.readouterr()
    assert result == 1
    assert calls == []
    assert 'missing_dependency: pytest-workers: pytest-xdist is required' in captured.err


def test_build_and_verify_runner_full_verify_aggregates_missing_xdist_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    module = load_build_and_verify_module()
    runner = module._runner()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'pytest-a', 'command': 'python -m pytest -n 8 tests/a', 'checkParallel': True, 'inputs': []}, {'id': 'pytest-b', 'command': [sys.executable, '-m', 'pytest', '-n', '8', 'tests/b'], 'checkParallel': True, 'inputs': []}]}})
    calls = []

    def fake_runner(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout='', stderr='')
    monkeypatch.setattr(runner.importlib.util, 'find_spec', lambda _name: None)
    result = runner.run_verify(project, runner=fake_runner, full=True)
    captured = capsys.readouterr()
    assert result == 1
    assert calls == []
    assert 'missing_dependency: pytest-a: pytest-xdist is required' in captured.err
    assert 'missing_dependency: pytest-b: pytest-xdist is required' in captured.err
    assert 'failed: pytest-a, pytest-b' in captured.out
    assert 'status: failed' in captured.out


@pytest.mark.parametrize('timeout_seconds', [0, -1, True])
def test_build_and_verify_runner_rejects_invalid_check_timeout_seconds(tmp_path: Path, timeout_seconds: object) -> None:
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'invalid-timeout', 'command': command_that_logs('invalid-timeout'), 'timeoutSeconds': timeout_seconds, 'checkParallel': False, 'inputs': []}]}})
    result = run_check(project, 'verify', '--full')
    assert result.returncode == 1
    assert 'invalid_timeoutSeconds: invalid-timeout' in result.stderr
    assert 'status: failed' in result.stdout


def test_build_and_verify_runner_full_verify_reports_parallel_check_timeout(tmp_path: Path, capsys) -> None:
    module = load_build_and_verify_module()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'timeoutSeconds': 1, 'checks': [{'id': 'parallel-a', 'command': ['parallel-a'], 'checkParallel': True, 'inputs': []}]}})

    def fake_runner(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get('timeout'))
    result = module._runner().run_verify(project, runner=fake_runner, full=True)
    captured = capsys.readouterr()
    assert result == 1
    assert 'check_timeout: parallel-a exceeded 1s' in captured.err
    assert 'failed: parallel-a' in captured.out
    assert 'status: failed' in captured.out


def test_build_and_verify_runner_full_verify_reports_parallel_check_exception(tmp_path: Path, capsys) -> None:
    module = load_build_and_verify_module()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'parallel-a', 'command': ['parallel-a'], 'checkParallel': True, 'inputs': []}]}})

    def fake_runner(_command, **_kwargs):
        raise RuntimeError('boom')
    result = module._runner().run_verify(project, runner=fake_runner, full=True)
    captured = capsys.readouterr()
    assert result == 1
    assert 'parallel_check_exception: parallel-a: RuntimeError: boom' in captured.err
    assert 'failed: parallel-a' in captured.out
    assert 'status: failed' in captured.out


def test_build_and_verify_runner_full_verify_reports_keyboard_interrupt_from_parallel_check(tmp_path: Path, capsys) -> None:
    module = load_build_and_verify_module()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'parallel-a', 'command': ['parallel-a'], 'checkParallel': True, 'inputs': []}]}})

    def fake_runner(_command, **_kwargs):
        raise KeyboardInterrupt('worker interrupted')
    result = module._runner().run_verify(project, runner=fake_runner, full=True)
    captured = capsys.readouterr()
    assert result == 1
    assert 'parallel_check_interrupted: parallel-a: KeyboardInterrupt: worker interrupted' in captured.err
    assert 'failed: parallel-a' in captured.out
    assert 'status: failed' in captured.out


def test_build_and_verify_runner_full_verify_skips_serial_checks_after_parallel_interrupt(tmp_path: Path, capsys) -> None:
    module = load_build_and_verify_module()
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'parallel-a', 'command': ['parallel-a'], 'checkParallel': True, 'inputs': []}, {'id': 'serial-after-interrupt', 'command': ['serial-after-interrupt'], 'checkParallel': False, 'inputs': []}]}})
    calls = []

    def fake_runner(command, **_kwargs):
        calls.append(command)
        if command == ['parallel-a']:
            raise KeyboardInterrupt('worker interrupted')
        return subprocess.CompletedProcess(command, 0, stdout='serial ran\n', stderr='')
    result = module._runner().run_verify(project, runner=fake_runner, full=True)
    captured = capsys.readouterr()
    assert result == 1
    assert calls == [['parallel-a']]
    assert 'serial ran' not in captured.out
    assert 'failed: parallel-a' in captured.out
    assert 'checked: parallel-a, serial-after-interrupt' in captured.out
    assert 'status: failed' in captured.out


def test_build_and_verify_runner_full_verify_reports_serial_failure_after_parallel_pass(tmp_path: Path, capsys) -> None:
    module = load_build_and_verify_module()
    project = tmp_path / 'project'
    cache_dir = project / '.build-and-verify' / 'cache'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'parallel-pass', 'command': ['parallel-pass'], 'checkParallel': True, 'inputs': []}, {'id': 'serial-fail', 'command': ['serial-fail'], 'checkParallel': False, 'inputs': []}]}})

    def fake_runner(command, **_kwargs):
        if command == ['serial-fail']:
            return subprocess.CompletedProcess(command, 1, stdout='', stderr='serial failed\n')
        return subprocess.CompletedProcess(command, 0, stdout='parallel passed\n', stderr='')
    result = module._runner().run_verify(project, runner=fake_runner, full=True)
    captured = capsys.readouterr()
    cache_files = list(_cache_files(cache_dir))
    assert result == 1
    assert 'parallel passed' in captured.out
    assert 'serial failed' in captured.err
    assert 'failed: serial-fail' in captured.out
    assert 'checked: parallel-pass, serial-fail' in captured.out
    assert 'status: failed' in captured.out
    assert len(cache_files) == 1
    assert read_json(cache_files[0]) == {'status': 'passed', 'id': 'parallel-pass'}


def test_build_and_verify_runner_reads_changed_files_with_single_git_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_build_and_verify_module()
    runner = module._runner()
    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        if command == ['git', 'diff', '--name-only', '--cached']:
            return subprocess.CompletedProcess(command, 0, stdout='staged.txt\n', stderr='')
        if command == ['git', 'diff', '--name-only']:
            return subprocess.CompletedProcess(command, 0, stdout='unstaged.txt\n', stderr='')
        if command == ['git', 'ls-files', '--others', '--exclude-standard']:
            return subprocess.CompletedProcess(command, 0, stdout='untracked.txt\n', stderr='')
        if command == ['git', 'status', '--porcelain=v1', '-z', '--untracked-files=all']:
            return subprocess.CompletedProcess(command, 0, stdout='M  staged.txt\x00 M unstaged.txt\x00?? untracked.txt\x00', stderr='')
        raise AssertionError(command)
    monkeypatch.setattr(runner.subprocess, 'run', fake_run)
    changed = runner._changed_files(tmp_path)
    assert changed == ['staged.txt', 'unstaged.txt', 'untracked.txt']
    assert calls == [['git', 'status', '--porcelain=v1', '-z', '--untracked-files=all']]


def test_build_and_verify_runner_reads_git_status_rename_and_copy_destinations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_build_and_verify_module()
    runner = module._runner()

    def fake_run(command, **_kwargs):
        if command == ['git', 'status', '--porcelain=v1', '-z', '--untracked-files=all']:
            return subprocess.CompletedProcess(command, 0, stdout='R  renamed.txt\x00old-name.txt\x00C  copied.txt\x00source.txt\x00', stderr='')
        raise AssertionError(command)
    monkeypatch.setattr(runner.subprocess, 'run', fake_run)
    assert runner._git_status_names(tmp_path) == ['renamed.txt', 'copied.txt']


def test_build_and_verify_runner_uses_passed_result_cache(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'cached.py', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'cache-check', 'command': command_that_logs('cache-check'), 'paths': ['src/cached.py'], 'inputs': ['src/cached.py']}]}})
    first = run_check(project, 'verify', changed_files=['src/cached.py'])
    cache_files = list(_cache_files(project / '.build-and-verify' / 'cache'))
    second = run_check(project, 'verify', changed_files=['src/cached.py'])
    assert first.returncode == 0, first.stdout + first.stderr
    assert len(cache_files) == 1
    assert read_json(cache_files[0]) == {'status': 'passed', 'id': 'cache-check'}
    assert second.returncode == 0, second.stdout + second.stderr
    assert 'cache-hit: cache-check' in second.stdout
    assert _read_memory_text(project / 'run.log', encoding='utf-8').splitlines() == ['cache-check']


def test_build_and_verify_runner_full_verify_ignores_existing_default_cache(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'cached.py', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'full-ignores-fast-cache', 'command': command_that_logs('full-ignores-fast-cache'), 'paths': ['src/cached.py'], 'inputs': ['src/cached.py']}]}})
    default = run_check(project, 'verify', changed_files=['src/cached.py'])
    cached_default = run_check(project, 'verify', changed_files=['src/cached.py'])
    full = run_check(project, 'verify', '--full', changed_files=['src/cached.py'])
    assert default.returncode == 0, default.stdout + default.stderr
    assert cached_default.returncode == 0, cached_default.stdout + cached_default.stderr
    assert full.returncode == 0, full.stdout + full.stderr
    assert 'cache-hit: full-ignores-fast-cache' in cached_default.stdout
    assert 'cache-hit:' not in full.stdout
    assert _read_memory_text(project / 'run.log', encoding='utf-8').splitlines() == ['full-ignores-fast-cache', 'full-ignores-fast-cache']


def test_build_and_verify_runner_full_verify_refreshes_cache_for_default_verify(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'cached.py', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'full-primes-cache', 'command': command_that_logs('full-primes-cache'), 'paths': ['src/cached.py'], 'inputs': ['src/cached.py']}]}})
    full = run_check(project, 'verify', '--full', changed_files=['src/cached.py'])
    default = run_check(project, 'verify', changed_files=['src/cached.py'])
    assert full.returncode == 0, full.stdout + full.stderr
    assert default.returncode == 0, default.stdout + default.stderr
    assert 'cache-hit:' not in full.stdout
    assert 'cache-hit: full-primes-cache' in default.stdout
    assert _read_memory_text(project / 'run.log', encoding='utf-8').splitlines() == ['full-primes-cache']


def test_build_and_verify_runner_default_check_cache_key_tracks_changed_files(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'default-check', 'command': command_that_logs('default-check')}]}})
    _remember_input(project / 'a.txt', 'a\n', encoding='utf-8')
    first = run_check(project, 'verify', changed_files=['a.txt'])
    _remember_input(project / 'b.txt', 'b\n', encoding='utf-8')
    second = run_check(project, 'verify', changed_files=['b.txt'])
    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    assert 'cache-hit: default-check' not in second.stdout
    assert _read_memory_text(project / 'run.log', encoding='utf-8').splitlines() == ['default-check', 'default-check']


def test_build_and_verify_runner_reports_missing_list_command_without_traceback(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'app.txt', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'missing-command', 'command': ['missing-build-and-verify-executable'], 'paths': ['src/app.txt'], 'inputs': ['src/app.txt']}]}})
    result = run_check(project, 'verify', runner=FakeRunner({('missing-build-and-verify-executable',): FileNotFoundError()}))
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert 'command_not_found: missing-command' in output
    assert 'Traceback' not in output


def test_build_and_verify_runner_verify_reports_missing_config_without_traceback(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _forget_memory_value(project / '.build-and-verify' / 'config.json')
    result = run_check(project, 'verify')
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert 'missing_config: .build-and-verify/config.json' in output
    assert 'status: failed' in result.stdout
    assert 'Traceback' not in output


@pytest.mark.parametrize('invalid_input', ['../outside.txt', '{outside}'])
def test_build_and_verify_runner_rejects_inputs_outside_project(tmp_path: Path, invalid_input: str) -> None:
    project = tmp_path / 'project'
    outside = tmp_path / 'outside.txt'
    _remember_input(outside, 'outside\n', encoding='utf-8')
    _remember_input(project / 'src' / 'app.txt', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'invalid-input', 'command': command_that_logs('invalid-input'), 'paths': ['src/**'], 'inputs': [invalid_input.format(outside=outside)]}]}})
    result = run_check(project, 'verify')
    assert result.returncode != 0
    assert 'invalid_input_path' in result.stderr
    assert not _memory_contains(project / 'run.log')


def test_build_and_verify_runner_full_verify_rejects_inputs_outside_project(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'app.txt', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'invalid-input', 'command': command_that_logs('invalid-input'), 'paths': ['src/**'], 'inputs': ['../outside.txt']}]}})
    result = run_check(project, 'verify', '--full')
    assert result.returncode != 0
    assert 'invalid_input_path: ../outside.txt' in result.stderr
    assert not _memory_contains(project / 'run.log')


@pytest.mark.parametrize('mutation', ['check_id', 'command', 'inputs', 'config'])
def test_build_and_verify_runner_cache_key_changes_with_check_contract(tmp_path: Path, mutation: str) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'sample.py', 'changed\n', encoding='utf-8')
    _remember_input(project / 'inputs' / 'v1.txt', 'v1\n', encoding='utf-8')
    _remember_input(project / 'inputs' / 'v2.txt', 'v2\n', encoding='utf-8')

    def config(*, version: int=1, check_id: str='cache-contract', command: list[str] | None=None, inputs: list[str] | None=None) -> dict:
        return {'version': version, 'build': {'checks': []}, 'verify': {'checks': [{'id': check_id, 'command': command or command_that_logs('base'), 'paths': ['src/**'], 'inputs': inputs or ['inputs/v1.txt']}]}}
    write_json(project / '.build-and-verify' / 'config.json', config())
    first = run_check(project, 'verify', changed_files=['src/sample.py'])
    cached = run_check(project, 'verify', changed_files=['src/sample.py'])
    assert first.returncode == 0, first.stdout + first.stderr
    cache_files = list(_cache_files(project / '.build-and-verify' / 'cache'))
    assert len(cache_files) == 1
    assert read_json(cache_files[0])['status'] == 'passed'
    assert cached.returncode == 0, cached.stdout + cached.stderr
    assert 'cache-hit: cache-contract' in cached.stdout
    assert _read_memory_text(project / 'run.log', encoding='utf-8').splitlines() == ['base']
    changed_config = config()
    expected_checked = 'cache-contract'
    expected_log = 'base'
    if mutation == 'check_id':
        changed_config = config(check_id='cache-contract-renamed')
        expected_checked = 'cache-contract-renamed'
    elif mutation == 'command':
        changed_config = config(command=command_that_logs('changed-command'))
        expected_log = 'changed-command'
    elif mutation == 'inputs':
        changed_config = config(inputs=['inputs/v2.txt'])
    elif mutation == 'config':
        changed_config['verify']['maxParallel'] = 2
    else:
        raise AssertionError(f'unsupported mutation: {mutation}')
    write_json(project / '.build-and-verify' / 'config.json', changed_config)
    changed = run_check(project, 'verify', changed_files=['src/sample.py'])
    assert changed.returncode == 0, changed.stdout + changed.stderr
    assert 'cache-hit:' not in changed.stdout
    assert f'checked: {expected_checked}' in changed.stdout
    assert _read_memory_text(project / 'run.log', encoding='utf-8').splitlines() == ['base', expected_log]
    reused = run_check(project, 'verify', changed_files=['src/sample.py'])
    assert reused.returncode == 0 and f'cache-hit: {expected_checked}' in reused.stdout
    assert _read_memory_text(project / 'run.log', encoding='utf-8').splitlines() == ['base', expected_log]


def test_build_and_verify_runner_cache_miss_does_not_fall_back_to_full(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'sample.txt', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'verify.sample', 'command': command_that_logs('verify.sample', 'sample-count.txt'), 'paths': ['src/**'], 'inputs': ['src/sample.txt']}, {'id': 'verify.full-only', 'command': command_that_logs('verify.full-only', 'full-ran.txt'), 'paths': ['other/**'], 'inputs': ['other']}]}})
    result = run_check(project, 'verify', changed_files=['src/sample.txt'])
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'cache-hit:' not in result.stdout
    assert 'checked: verify.sample' in result.stdout
    assert 'full-not-run: true' in result.stdout
    assert _read_memory_text(project / 'sample-count.txt', encoding='utf-8').splitlines() == ['verify.sample']
    assert not _memory_contains(project / 'full-ran.txt')


def test_build_and_verify_cache_key_covers_runtime_and_cache_versions() -> None:
    template = (PLUGIN_ROOT / "python" / "build_and_verify_runner.py").read_text(encoding="utf-8")

    assert '"cache_version": CACHE_VERSION' in template
    assert '"framework_version": FRAMEWORK_VERSION' in template
    assert '"python_version": platform.python_version()' in template


def test_build_and_verify_runner_does_not_cache_failed_results(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'src' / 'fails.py', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'fail-once', 'command': command_that_fails_once('fail-once'), 'paths': ['src/fails.py'], 'inputs': ['src/fails.py']}]}})
    first = run_check(project, 'verify', changed_files=['src/fails.py'])
    second = run_check(project, 'verify', changed_files=['src/fails.py'])
    assert first.returncode != 0
    assert second.returncode == 0, second.stdout + second.stderr
    assert 'cache-hit: fail-once' not in second.stdout
    assert _read_memory_text(project / 'run.log', encoding='utf-8').splitlines() == ['fail-once', 'fail-once']


def test_build_and_verify_runner_no_check_does_not_fall_back_to_full(tmp_path: Path) -> None:
    project = tmp_path / 'project'
    _remember_input(project / 'docs' / 'guide.md', 'changed\n', encoding='utf-8')
    write_json(project / '.build-and-verify' / 'config.json', {'version': 1, 'build': {'checks': []}, 'verify': {'checks': [{'id': 'src-only', 'command': command_that_logs('src-only'), 'paths': ['src/**'], 'inputs': ['src']}]}})
    result = run_check(project, 'verify', changed_files=['docs/guide.md'])
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'checked:' in result.stdout
    assert 'full-not-run: true' in result.stdout
    assert not _memory_contains(project / 'run.log')

@pytest.mark.parametrize("command", ["build", "verify"])
@pytest.mark.parametrize("raw,error", [
    (None, "missing_config: .build-and-verify/config.json"),
    ("{not json\n", "invalid_config: .build-and-verify/config.json"),
])
def test_runner_configuration_read_errors_fail_without_execution(tmp_path, command, raw, error):
    project = tmp_path / "project"
    if raw is not None:
        _remember_input(project / ".build-and-verify/config.json", raw)
    executor = FakeRunner()
    result = run_check(project, command, runner=executor)
    assert result.returncode == 1
    assert error in result.stderr and "Traceback" not in result.stdout + result.stderr
    assert "status: failed" in result.stdout and executor.calls == []


@pytest.mark.parametrize("config,error", [
    ([], "root must be object"),
    ({"build": "bad"}, "build must be object"),
    ({"build": {"checks": "bad"}}, "build.checks must be list"),
    ({"build": {"checks": ["bad"]}}, "build.checks[0] must be object"),
    ({"build": {"checks": [{"id": "bad", "command": 123}]}}, "command must be non-empty string or list of non-empty strings"),
    ({"build": {"checks": [{"id": "bad"}]}}, "command must be non-empty string or list of non-empty strings"),
    ({"build": {"checks": [{"id": "bad", "command": ["ok", 123]}]}}, "command must be non-empty string or list of non-empty strings"),
    ({"verify": {"checks": [{"id": "bad", "command": "ok", "paths": "src/**"}]}}, "verify.checks[0].paths must be list of non-empty strings"),
    ({"verify": {"checks": [{"id": "bad", "command": "ok", "inputs": ["src", 123]}]}}, "verify.checks[0].inputs must be list of non-empty strings"),
    ({"build": {"checks": [{"id": "", "command": "ok"}]}}, "build.checks[0].id must be non-empty string"),
    ({"build": {"checks": [{"id": "same", "command": "ok"}, {"id": "same", "command": "ok"}]}}, "build.checks[1].id must be unique"),
    ({"build": {"checks": [{"id": "bad", "command": ""}]}}, "command must be non-empty string or list of non-empty strings"),
    ({"verify": {"checks": [{"id": "bad", "command": "ok", "paths": [""]}]}}, "verify.checks[0].paths must be list of non-empty strings"),
])
def test_runner_invalid_configuration_stops_before_scheduling(tmp_path, config, error):
    project = tmp_path / "project"
    write_json(project / ".build-and-verify/config.json", config)
    executor = FakeRunner()
    result = run_check(project, "build", runner=executor)
    assert result.returncode == 1 and "invalid_config:" in result.stderr
    assert error in result.stderr and "Traceback" not in result.stdout + result.stderr
    assert executor.calls == []


@pytest.mark.parametrize("as_string", [False, True])
def test_runner_build_aggregates_exact_command_failure(tmp_path, as_string):
    project = tmp_path / "project"
    commands = ["first", "second"] if as_string else [["first"], ["second"]]
    write_runner_config(project, build_checks=[{"id": name, "command": command}
        for name, command in zip(("first", "second"), commands)])
    calls = []
    def execute(command, **kwargs):
        assert command == commands[len(calls)]
        assert kwargs["cwd"] == project and kwargs["shell"] is as_string
        assert kwargs["encoding"] == "utf-8" and kwargs["errors"] == "replace"
        calls.append(command)
        return completed(command, 9 if len(calls) == 2 else 0, stderr="second failed\n" if len(calls) == 2 else "")
    result = run_check(project, "build", runner=execute)
    assert result.returncode == 1 and calls == commands
    assert "checked: first, second" in result.stdout and "status: failed" in result.stdout
    assert "second failed" in result.stderr


@pytest.mark.parametrize("command,full", [("build", False), ("verify", False), ("verify", True)])
@pytest.mark.parametrize("invalid_input", ["../outside.txt", "/outside.txt"])
def test_runner_input_boundaries_reject_before_commands(tmp_path, command, full, invalid_input):
    project = tmp_path / "project"
    check = {"id": "outside", "command": ["must-not-start"], "inputs": [invalid_input]}
    write_runner_config(project, build_checks=[check], verify_checks=[check])
    executor = FakeRunner()
    result = run_check(project, command, *(["--full"] if full else []), runner=executor, changed_files=["src/app.py"])
    assert result.returncode == 1 and f"invalid_input_path: {invalid_input}" in result.stderr
    assert executor.calls == [] and _cache_files(project / ".build-and-verify/cache") == []


@pytest.mark.parametrize("pattern,changed,expected", [
    ("src/[ab].py", "src/a.py", True), ("src/[ab].py", "src/c.py", False),
    ("src/**/*.py", "src/sub/deep.py", True), ("docs/", "docs", True),
    ("docs/", "docs/guide.md", True), ("/", "docs/guide.md", False),
])
def test_runner_path_patterns_keep_glob_and_directory_semantics(pattern, changed, expected):
    assert load_build_and_verify_runner_module()._path_matches(pattern, changed) is expected


def test_runner_pathless_checks_require_a_change_and_empty_checks_skip(tmp_path):
    runner = load_build_and_verify_runner_module()
    default = {"id": "default", "command": ["default"]}
    scoped = {"id": "source", "command": ["source"], "paths": ["src/**"]}
    assert runner._selected_checks([default, scoped], ["docs/guide.md"]) == [default]
    assert runner._selected_checks([default], []) == []
    project = tmp_path / "project"
    write_runner_config(project)
    executor = FakeRunner()
    result = run_check(project, "verify", runner=executor, changed_files=[])
    assert result.returncode == 0 and "status: skipped" in result.stdout
    assert "reason: no_changed_files" in result.stdout and "full-not-run: true" in result.stdout
    assert executor.calls == []


def test_runner_cache_identity_tracks_runtime_and_rejects_missing_runtime(tmp_path, capsys):
    project = tmp_path / "project"
    write_runner_config(project, build_checks=[{"id": "build", "command": ["build"]}],
        verify_checks=[{"id": "versioned", "command": ["versioned"], "inputs": []}])
    runner = load_build_and_verify_runner_module()
    executor = _declared_runner()
    for version, full in [("1.0.0", False), ("1.0.0", False), ("2.0.0", False), ("3.0.0", True), ("3.0.0", False)]:
        assert runner.run_verify(project, runner=executor, runtime_version=version, full=full, synthetic_changed_paths=["code.py"]) == 0
    assert executor.calls == [["versioned"], ["versioned"], ["versioned"]]
    assert capsys.readouterr().out.count("cache-hit: versioned") == 2
    assert len(_cache_files(project / ".build-and-verify/cache")) == 3
    executor.calls.clear()
    for full in (False, True):
        assert runner.run_verify(project, runner=executor, runtime_version="", full=full, synthetic_changed_paths=["code.py"]) == 1
    assert executor.calls == [] and capsys.readouterr().err.count("missing_runtime_version") == 2
    assert len(_cache_files(project / ".build-and-verify/cache")) == 3
    assert runner.run_build(project, runner=executor) == 0 and executor.calls == [["build"]]


def test_runner_cache_identity_changes_only_when_implementation_changes(tmp_path):
    project = tmp_path / "project"
    write_runner_config(project, verify_checks=[{"id": "identity", "command": ["identity"], "inputs": []}])
    executor = _declared_runner()
    results = [run_check(project, "verify", runner=executor, changed_files=["code.py"], implementation_identity=identity)
        for identity in ("implementation-a", "implementation-a", "implementation-b")]
    assert all(result.returncode == 0 for result in results)
    assert "cache-hit: identity" in results[1].stdout
    assert "cache-hit:" not in results[2].stdout and executor.calls == [["identity"], ["identity"]]


@pytest.mark.parametrize("version_field", ["FRAMEWORK_VERSION", "CACHE_VERSION", "python_version"])
def test_runner_cache_key_includes_framework_cache_and_interpreter(tmp_path, monkeypatch, version_field):
    project = tmp_path / "project"
    write_runner_config(project, verify_checks=[{"id": "identity", "command": ["identity"], "inputs": []}])
    runner = load_build_and_verify_runner_module()
    config = runner._load_config(project)
    check = config["verify"]["checks"][0]
    before = runner._cache_key(project, config, check, [])
    if version_field == "python_version":
        monkeypatch.setattr(runner.platform, version_field, lambda: "different-python")
    else:
        monkeypatch.setattr(runner, version_field, "different-version")
    assert runner._cache_key(project, config, check, []) != before


def test_runner_git_fallback_combines_sources_and_filters_generated_inputs(tmp_path, monkeypatch):
    runner = load_build_and_verify_runner_module()
    responses = {
        ("status", "--porcelain=v1", "-z", "--untracked-files=all"): (1, ""),
        ("diff", "--name-only", "--cached"): (0, "staged.py\n"),
        ("diff", "--name-only"): (0, "unstaged.py\n"),
        ("ls-files", "--others", "--exclude-standard"): (0, "untracked.py\n"),
    }
    def git_process(command, **kwargs):
        assert command[0] == "git" and kwargs["cwd"] == tmp_path
        code, output = responses[tuple(command[1:])]
        return completed(command, code, stdout=output)
    monkeypatch.setattr(runner.subprocess, "run", git_process)
    assert runner._changed_files(tmp_path) == ["staged.py", "unstaged.py", "untracked.py"]
    for key in responses:
        responses[key] = (1, "")
    _remember_input(tmp_path / "src/app.py", "source")
    _remember_input(tmp_path / ".git/noise", "ignored")
    _remember_input(tmp_path / ".build-and-verify/cache/hit.json", "ignored")
    assert runner._changed_files(tmp_path) == ["src/app.py"]


@pytest.mark.parametrize("kind", ["cache", "report"])
@pytest.mark.parametrize("replace_fails", [False, True])
def test_runner_atomic_outputs_write_only_a_temporary_leaf_before_replace(tmp_path, memory_runtime, monkeypatch, kind, replace_fails):
    runner = load_build_and_verify_runner_module()
    events = []
    monkeypatch.setattr(Path, "mkdir", lambda path, **kwargs: events.append(("mkdir", path)))
    monkeypatch.setattr(Path, "write_text", lambda path, value, **kwargs: events.append(("write", path, json.loads(value))))
    def replace(path, destination):
        events.append(("replace", path, destination))
        if replace_fails:
            raise OSError("replace denied")
        return destination
    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(Path, "unlink", lambda path, **kwargs: events.append(("unlink", path)))
    destination = (runner._cache_path(tmp_path, "cache-key") if kind == "cache"
        else tmp_path / ".build-and-verify/runs/performance-report.json")
    payload = {"status": "passed", "id": "check"} if kind == "cache" else {"verificationStatus": "passed"}
    def write():
        if kind == "cache":
            return memory_runtime.cache_store(tmp_path, "cache-key", {"id": "check"})
        return memory_runtime.report_writer(destination, payload)
    if replace_fails and kind == "cache":
        with pytest.raises(OSError, match="replace denied"):
            write()
    else:
        result = write()
        if kind == "report":
            assert result is not replace_fails
    temporary = events[1][1]
    assert temporary.parent == destination.parent and temporary != destination
    assert events[:3] == [("mkdir", destination.parent), ("write", temporary, payload), ("replace", temporary, destination)]
    assert events[3:] == ([("unlink", temporary)] if replace_fails else [])


def test_runner_preparation_shares_inputs_without_changing_cache_identity(tmp_path, monkeypatch):
    runner = load_build_and_verify_runner_module()
    path = tmp_path / "src/input.txt"
    _remember_input(path, "stable")
    checks = [{"id": "first", "command": ["first"], "inputs": ["src", "*.txt"]},
              {"id": "second", "command": ["second"], "inputs": [r".\src", "**/*.txt"]}]
    config = {"version": 1, "verify": {"checks": checks}}
    queries, reads = [], []
    original_open = Path.open
    def read(path, mode="r", *args, **kwargs):
        if mode == "rb":
            reads.append(path)
        return original_open(path, mode, *args, **kwargs)
    def query(command, **kwargs):
        assert command[:7] == ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--"]
        assert kwargs["cwd"] == tmp_path
        queries.append(command[-1])
        return completed(command, stdout="src/input.txt\0")
    monkeypatch.setattr(Path, "open", read)
    monkeypatch.setattr(runner.subprocess, "run", query)
    expected = [runner._cache_key(tmp_path, config, check, []) for check in checks]
    assert queries == [".", "."]
    queries.clear()
    reads.clear()
    inputs, files = {}, {}
    actual = [runner._cache_key(tmp_path, config, check, [], input_memo=inputs, git_files_memo=files) for check in checks]
    assert actual == expected
    assert queries == ["."] and reads == [path] * 3


def test_directory_fallback_walks_explicit_local_link(tmp_path, monkeypatch):
    runner = load_build_and_verify_runner_module()
    alias = tmp_path / "alias"
    _remember_input(alias / "a.txt", "first")
    monkeypatch.setattr(os, "walk", lambda root: iter([(str(root), [], ["a.txt"] if root == alias else [])]))
    original_resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda path, *args, **kwargs:
        tmp_path / "src" / path.relative_to(alias) if path.is_relative_to(alias) else original_resolve(path, *args, **kwargs))
    first = runner._hash_input(tmp_path, "alias")
    assert [entry["path"] for entry in first["files"]] == ["alias/a.txt"]
    _remember_input(alias / "a.txt", "other")
    assert runner._hash_input(tmp_path, "alias") != first


def test_default_inputs_scan_once_and_keep_directory_boundary(tmp_path, monkeypatch):
    runner = load_build_and_verify_runner_module()
    scans, normalized = [], []
    original = runner._normalize_path
    def normalize(path):
        normalized.append(path)
        return original(path)
    def scan(project):
        scans.append(project)
        return ["guard/a.txt", "guarded/b.txt"]
    monkeypatch.setattr(runner, "_all_project_files", scan)
    monkeypatch.setattr(runner, "_normalize_path", normalize)
    assert runner._default_cache_inputs(tmp_path, ["guard/", "guard/**"], {}) == ["guard/a.txt"]
    assert scans == [tmp_path] and "guarded/b.txt" not in normalized


@pytest.mark.parametrize("same_directory", [True, False])
def test_case_variants_follow_directory_identity(tmp_path, monkeypatch, same_directory):
    runner = load_build_and_verify_runner_module()
    monkeypatch.setattr(os.path, "normcase", lambda name: str(name).lower())
    monkeypatch.setattr(Path, "samefile", lambda self, other: same_directory)
    check = {"id": "guard", "paths": ["guard/**"]}
    assert bool(runner._selected_checks([check], ["GUARD/a.txt"], tmp_path)) == same_directory
    _remember_input(tmp_path / "guard/b.txt", "first")
    _remember_input(tmp_path / "GUARD/a.txt", "other")
    monkeypatch.setattr(runner.subprocess, "run", lambda command, **kwargs:
        completed(command, stdout="guard/b.txt\0GUARD/a.txt\0"))
    files = runner._hash_input(tmp_path, "guard")["files"]
    assert [item["path"] for item in files] == (["GUARD/a.txt", "guard/b.txt"] if same_directory else ["guard/b.txt"])


def test_directory_inputs_keep_visible_names_and_match_complete_components(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "samefile", lambda path, other: path == other)
    runner = load_build_and_verify_runner_module()
    names = ["guard/b.txt", "GUARD/a.txt", "RESEARCH/a.txt", "guarded/c.txt", "guard/b.txt"]
    for name in names:
        _remember_input(tmp_path / name, "first")
    _remember_input(tmp_path / "guard/ignored.txt", "ignored")
    def query(command, **kwargs):
        visible = [n for n in names if command[-1] == "." or n.startswith(command[-1] + "/")]
        return completed(command, stdout="\0".join(visible) + "\0")
    monkeypatch.setattr(runner.subprocess, "run", query)
    insensitive = os.name == "nt"
    expected = ["GUARD/a.txt", "guard/b.txt"] if insensitive else ["guard/b.txt"]
    assert [item["path"] for item in runner._hash_input(tmp_path, "guard")["files"]] == expected
    if insensitive:
        assert runner._hash_input(tmp_path, "research")["files"][0]["path"] == "RESEARCH/a.txt"
    for pattern in ["guard/", "guard/**", "parent/guard"]:
        prefix = "parent/" if pattern.startswith("parent") else ""
        assert runner._path_matches(pattern, prefix + "GUARD/a.txt") == insensitive
        assert not runner._path_matches(pattern, prefix + "guarded/a.txt")


@pytest.mark.parametrize("input_pattern", ["src/input.txt", "src", "src/*.txt"])
def test_runner_preparation_snapshot_ends_before_execution_and_next_invocation(tmp_path, memory_runtime, monkeypatch, input_pattern):
    path = tmp_path / "src/input.txt"
    _remember_input(path, "first")
    write_runner_config(tmp_path, verify_checks=[
        {"id": "modify", "command": ["modify"], "inputs": []},
        {"id": "target", "command": ["target"], "inputs": [input_pattern]}])
    monkeypatch.setenv("CI", "false")
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    calls = []
    def execute(command, **kwargs):
        calls.append(command)
        if command == ["modify"]:
            memory_runtime.inputs[path] = b"other"
        return completed(command)
    first = run_check(tmp_path, "verify", runner=execute, changed_files=["input.txt"], execution_context="local")
    second = run_check(tmp_path, "verify", runner=execute, changed_files=["input.txt"], execution_context="local")
    assert first.returncode == second.returncode == 0
    assert calls == [["modify"], ["target"]] and "cache-hit: target" in second.stdout
    memory_runtime.inputs[path] = b"third"
    third = run_check(tmp_path, "verify", runner=execute, changed_files=["input.txt"], execution_context="local")
    assert third.returncode == 0 and "cache-hit: target" not in third.stdout
    assert calls == [["modify"], ["target"], ["target"]]


def test_directory_cache_tracks_edits_additions_deletions_and_ignored_files(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "samefile", lambda path, other: path == other)
    runner = load_build_and_verify_runner_module()
    folder = "GUARD" if os.name == "nt" else "guard"
    names = ["guard/b.txt", f"{folder}/a.txt", "guarded/c.txt"]
    for name in names:
        _remember_input(tmp_path / name, "first")
    def query(command, **kwargs):
        assert command[-1] == "."
        return completed(command, stdout="\0".join(names) + "\0")
    monkeypatch.setattr(runner.subprocess, "run", query)
    write_runner_config(tmp_path, verify_checks=[
        {"id": "target", "command": ["target"], "paths": ["guard/"], "inputs": ["guard"]}])
    executor = _declared_runner()
    def cached():
        result = run_check(tmp_path, "verify", runner=executor, changed_files=[names[1]], execution_context="local")
        assert result.returncode == 0 and "checked: target" in result.stdout
        return "cache-hit: target" in result.stdout
    assert not cached()
    _remember_input(tmp_path / "guard/ignored.txt", "ignored")
    _remember_input(tmp_path / "guarded/c.txt", "other")
    assert cached()
    _remember_input(tmp_path / names[1], "other")
    assert not cached()
    names.append("guard/new.txt")
    _remember_input(tmp_path / names[-1], "new")
    assert not cached()
    _forget_memory_value(tmp_path / names[0])
    assert not cached()


def test_runner_preparation_never_memoizes_failed_reads(tmp_path, monkeypatch):
    path = tmp_path / "input.txt"
    _remember_input(path, "input")
    write_runner_config(tmp_path, verify_checks=[{"id": name, "command": [name], "inputs": ["input.txt"]}
        for name in ("first", "second")])
    original_open, reads = Path.open, []
    def read(target, mode="r", *args, **kwargs):
        if target == path and mode == "rb":
            reads.append(target)
            raise PermissionError("read denied")
        return original_open(target, mode, *args, **kwargs)
    monkeypatch.setattr(Path, "open", read)
    monkeypatch.setenv("CI", "false")
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    executor = FakeRunner()
    result = run_check(tmp_path, "verify", runner=executor, changed_files=["input.txt"], execution_context="local")
    assert result.returncode == 1 and result.stderr.count("read denied") == 2
    assert reads == [path, path] and executor.calls == []
    assert _cache_files(tmp_path / ".build-and-verify/cache") == []


@pytest.mark.parametrize("context", ["cloud", "local"])
def test_runner_cache_tracks_content_and_deletion_for_explicit_and_default_inputs(tmp_path, context, monkeypatch):
    monkeypatch.setenv("CI", "false")
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    path = tmp_path / "src/input.txt"
    _remember_input(path, "first")
    checks = [{"id": "literal", "command": ["literal"], "inputs": ["src/input.txt"]},
              {"id": "glob", "command": ["glob"], "inputs": [r".\src\*.txt"]},
              {"id": "default-glob", "command": ["default-glob"], "paths": ["src/**"]},
              {"id": "pathless", "command": ["pathless"]}]
    write_runner_config(tmp_path, verify_checks=checks)
    executor = _declared_runner()
    def verify():
        return run_check(tmp_path, "verify", runner=executor, changed_files=["src/input.txt"], execution_context=context)
    first, unchanged = verify(), verify()
    assert first.returncode == unchanged.returncode == 0
    assert len(executor.calls) == 4 and unchanged.stdout.count("cache-hit:") == 4
    _remember_input(path, "other")
    changed = verify()
    assert changed.returncode == 0 and "cache-hit:" not in changed.stdout
    _forget_memory_value(path)
    deleted = verify()
    assert deleted.returncode == 0 and "cache-hit:" not in deleted.stdout
    assert len(executor.calls) == 12


def test_runner_glob_inputs_follow_only_visible_matches_and_allow_future_files(tmp_path, monkeypatch):
    runner = load_build_and_verify_runner_module()
    visible, ignored = tmp_path / "requirements.txt", tmp_path / "requirements-ignored.txt"
    _remember_input(visible, "visible")
    _remember_input(ignored, "ignored")
    names = ["requirements.txt"]
    def query(command, **kwargs):
        assert command == ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "."]
        return completed(command, stdout="\0".join(names) + "\0")
    monkeypatch.setattr(runner.subprocess, "run", query)
    first = runner._hash_input(tmp_path, r".\requirements*.txt")
    assert first["path"] == "requirements*.txt" and len(first["files"]) == 1
    _remember_input(ignored, "ignored-change")
    assert runner._hash_input(tmp_path, "requirements*.txt") == first
    literal = runner._hash_input(tmp_path, ignored.name)
    _remember_input(ignored, "another-change")
    assert runner._hash_input(tmp_path, ignored.name) != literal
    assert runner._hash_input(tmp_path, "future-*.txt")["files"] == []
    _remember_input(tmp_path / "future-config.txt", "future")
    names.append("future-config.txt")
    assert len(runner._hash_input(tmp_path, "future-*.txt")["files"]) == 1
    _remember_input(visible, "visible-change")
    assert runner._hash_input(tmp_path, "requirements*.txt") != first


def test_runner_globs_reject_only_matching_resolved_external_entries(tmp_path, monkeypatch):
    runner = load_build_and_verify_runner_module()
    link = tmp_path / "outside-link.txt"
    _remember_input(link, "outside")
    original_resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda path, *args, **kwargs:
        tmp_path.parent / "outside.txt" if path == link else original_resolve(path, *args, **kwargs))
    monkeypatch.setattr(runner.subprocess, "run", lambda command, **kwargs: completed(command, stdout=link.name + "\0"))
    assert runner._hash_input(tmp_path, "requirements*.txt")["files"] == []
    with pytest.raises(ValueError, match=r"invalid_input_path: \*\.txt"):
        runner._hash_input(tmp_path, "*.txt")
    _remember_input(tmp_path / "src/inside.txt", "inside")
    link = tmp_path / "src/link.txt"
    _remember_input(link, "outside")
    monkeypatch.setattr(runner.subprocess, "run", lambda command, **kwargs: completed(command, stdout="src/link.txt\0"))
    with pytest.raises(ValueError, match="invalid_input_path: src/link.txt"):
        runner._hash_input(tmp_path, "src")


@pytest.mark.parametrize("failure,error", [("base", "invalid_baseline: base"),
    ("head", "baseline_git_repository_required"), ("status", "baseline_git_repository_required"),
    ("dirty", "baseline_worktree_not_clean"), ("diff", "baseline_diff_failed")])
def test_runner_baseline_errors_never_select_checks(tmp_path, monkeypatch, failure, error):
    runner = load_build_and_verify_runner_module()
    def query(command, **kwargs):
        arguments = command[1:]
        if arguments[:1] == ["rev-parse"]:
            is_base = arguments[-1] == "base^{commit}"
            return completed(command, int(failure == ("base" if is_base else "head")), stdout=("a" if is_base else "b") * 40)
        if arguments[:1] == ["status"]:
            return completed(command, int(failure == "status"), stdout=" M dirty.txt\0" if failure == "dirty" else "")
        assert arguments[:3] == ["diff", "--name-only", "-z"]
        return completed(command, int(failure == "diff"), stdout="src/app.py\0")
    monkeypatch.setattr(runner.subprocess, "run", query)
    assert runner._baseline_changed_files(tmp_path, "base") == (None, error)


def test_runner_full_baseline_conflict_fails_before_external_commands(tmp_path):
    write_runner_config(tmp_path, verify_checks=[{"id": "check", "command": ["check"], "inputs": []}])
    executor = FakeRunner()
    result = run_check(tmp_path, "verify", "--full", baseline="base", runner=executor, changed_files=[])
    assert result.returncode == 1 and "baseline_not_allowed_with_full" in result.stderr
    assert executor.calls == []


@pytest.fixture
def tmp_path():
    # Ordinary tests use a value, not pytest's disk-creating temporary directory.
    return Path("/memory/build-and-verify-tests").resolve()


def _remember_input(path, value, *args, **kwargs):
    assert _MEMORY is not None
    raw = value if isinstance(value, bytes) else value.encode("utf-8")
    if path.name == "config.json":
        _MEMORY.documents[path] = raw
    else:
        _MEMORY.inputs[path] = raw
    return len(value)


def _read_memory_bytes(path, *args, **kwargs):
    assert _MEMORY is not None
    if path in _MEMORY.documents: return _MEMORY.documents[path]
    if path in _MEMORY.inputs: return _MEMORY.inputs[path]
    if path in _MEMORY.logs: return ("\n".join(_MEMORY.logs[path]) + "\n").encode()
    raise AssertionError(f"unexpected memory input: {path}")


def _read_memory_text(path, *args, **kwargs):
    return _read_memory_bytes(path).decode("utf-8")


def _memory_contains(path):
    return path in _MEMORY.documents or path in _MEMORY.inputs or path in _MEMORY.logs


def _forget_memory_value(path, *args, **kwargs):
    _MEMORY.documents.pop(path, None)
    _MEMORY.inputs.pop(path, None)
    _MEMORY.logs.pop(path, None)


def _cache_files(directory):
    return sorted(path for path in _MEMORY.documents if path.parent == directory)


def _declared_runner(project=None):
    """Exact responses only for this fixture's declared external commands."""
    responses = {}
    module = load_build_and_verify_runner_module()
    documents = _MEMORY.documents if _MEMORY is not None else {
        project / ".build-and-verify/config.json": (project / ".build-and-verify/config.json").read_bytes(),
    }
    for path, raw in documents.items():
        if path.name != "config.json": continue
        try: config = json.loads(raw)
        except (ValueError, TypeError): continue
        if not isinstance(config, dict): continue
        for section in ("build", "verify"):
            group = config.get(section, {})
            if not isinstance(group, dict): continue
            for check in group.get("checks", []):
                if not isinstance(check, dict) or "command" not in check: continue
                command = check["command"]
                if not isinstance(command, (str, list)): continue
                if config.get("version", 1) == 2 and check.get("id") not in config.get("verify", {}).get("realChecks", []):
                    try: command, _ = module._test_guard().protected_command(command, Path("/memory/evidence/events.jsonl"), module._test_guard().platform_snapshot())
                    except ValueError: continue
                key = tuple(command) if isinstance(command, list) else command
                if key not in _LOG_COMMANDS and key not in _FAIL_ONCE_COMMANDS:
                    responses[key] = completed(command)
    return FakeRunner(responses)


@pytest.fixture(autouse=True)
def memory_runtime(monkeypatch):
    state = SimpleNamespace(documents={}, inputs={}, logs={})
    monkeypatch.setattr(sys.modules[__name__], "_MEMORY", state)
    runner = load_build_and_verify_runner_module()
    # Keep OS metadata outside this fixture's in-memory subprocess boundary.
    metadata = runner.platform.uname_result("TestOS", "host", "release", "version", "machine")
    metadata.__dict__["processor"] = ""
    monkeypatch.setattr(runner.platform, "uname", lambda: metadata)
    monkeypatch.setattr(runner.platform, "platform", lambda: "TestOS-platform")
    state.cache_store = runner._cache_store
    state.report_writer = runner._write_performance_report
    original_read_json = read_json
    def config_write(path, data):
        assert path.name in {"config.json", "confirmed.json", "draft.json"}, f"unexpected configuration output: {path}"
        state.documents[path] = (json.dumps(data, ensure_ascii=False) + "\n").encode()
    def config_read(path):
        if path in state.documents: return json.loads(state.documents[path])
        if path in state.inputs: return json.loads(state.inputs[path])
        if path.is_relative_to(REPO_ROOT): return original_read_json(path)
        raise AssertionError(f"unexpected configuration read: {path}")
    def runner_config(project, *, build_checks=None, verify_checks=None, verify_config=None):
        config = {"version": 1, "build": {"checks": build_checks or []}, "verify": {"checks": verify_checks or []}}
        if verify_config: config["verify"].update(verify_config)
        config_write(project / ".build-and-verify/config.json", config)
    # Replace only filesystem leaves inside this fixture's finite input root.
    # Parsing, error classification, matching, sorting and hashing stay production code.
    memory_root = Path("/memory/build-and-verify-tests").resolve()
    original_read_text = Path.read_text
    original_open = Path.open
    original_exists = Path.exists
    original_is_file = Path.is_file
    original_is_dir = Path.is_dir
    original_walk = os.walk
    def memory_files():
        return set(state.documents) | set(state.inputs) | set(state.logs)
    def memory_read_text(path, *args, **kwargs):
        if not path.is_relative_to(memory_root):
            return original_read_text(path, *args, **kwargs)
        if path.name == "config.json" and path.parent.name == ".build-and-verify" and path not in state.documents:
            raise FileNotFoundError(path)
        return _read_memory_text(path, *args, **kwargs)
    def memory_open(path, mode="r", *args, **kwargs):
        if not path.is_relative_to(memory_root):
            return original_open(path, mode, *args, **kwargs)
        assert mode == "rb", f"unexpected memory open: {path}, {mode}"
        return io.BytesIO(_read_memory_bytes(path))
    def memory_is_file(path, *args, **kwargs):
        if not path.is_relative_to(memory_root):
            return original_is_file(path, *args, **kwargs)
        return path in memory_files()
    def memory_is_dir(path, *args, **kwargs):
        if not path.is_relative_to(memory_root):
            return original_is_dir(path, *args, **kwargs)
        return any(path in child.parents for child in memory_files())
    def memory_exists(path, *args, **kwargs):
        if not path.is_relative_to(memory_root):
            return original_exists(path, *args, **kwargs)
        return memory_is_file(path) or memory_is_dir(path)
    def memory_walk(root, *args, **kwargs):
        root = Path(root)
        if not root.is_relative_to(memory_root):
            return original_walk(root, *args, **kwargs)
        assert not args and not kwargs, f"unexpected memory walk options: {args}, {kwargs}"
        files = memory_files()
        def entries(directory):
            dirs = sorted({path.relative_to(directory).parts[0] for path in files
                if directory in path.parents and path.parent != directory})
            names = sorted(path.name for path in files if path.parent == directory)
            yield str(directory), dirs, names
            for name in dirs:
                yield from entries(directory / name)
        return entries(root)
    def git_process(command, **kwargs):
        project = Path(kwargs["cwd"])
        assert project.is_relative_to(memory_root), f"unexpected Git project: {project}"
        if command == ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"]:
            changed = sorted(path.relative_to(project).as_posix() for path in state.inputs if path.is_relative_to(project))
            return completed(command, stdout="".join(f" M {relative}\0" for relative in changed))
        if (isinstance(command, list) and len(command) == 8
            and command[:7] == ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--"]):
            assert command[7] == "." or memory_is_dir(project / command[7]), f"unexpected Git input: {command[7]}"
            return completed(command, 128)
        raise AssertionError(f"unexpected subprocess: {command!r}")
    def store(project, key, check):
        state.documents[runner._cache_path(project, key)] = json.dumps({"status": "passed", "id": check["id"]}).encode()
    def cache_load(project, key):
        raw = state.documents.get(runner._cache_path(project, key))
        if raw is None: return False
        try: return json.loads(raw).get("status") == "passed"
        except json.JSONDecodeError: return False
    def report(path, payload):
        state.documents[path] = json.dumps(payload).encode()
        return True
    class EvidenceDirectory:
        name = "/memory/evidence"
        def __init__(self, *args, **kwargs): pass
        def cleanup(self): pass
    monkeypatch.setattr(sys.modules[__name__], "write_json", config_write)
    monkeypatch.setattr(sys.modules[__name__], "read_json", config_read)
    monkeypatch.setattr(sys.modules[__name__], "write_runner_config", runner_config)
    monkeypatch.setattr(Path, "read_text", memory_read_text)
    monkeypatch.setattr(Path, "open", memory_open)
    monkeypatch.setattr(Path, "exists", memory_exists)
    monkeypatch.setattr(Path, "is_file", memory_is_file)
    monkeypatch.setattr(Path, "is_dir", memory_is_dir)
    monkeypatch.setattr(os, "walk", memory_walk)
    monkeypatch.setattr(runner.subprocess, "run", git_process)
    monkeypatch.setattr(runner, "_cache_load", cache_load)
    monkeypatch.setattr(runner, "_cache_store", store)
    monkeypatch.setattr(runner, "_write_performance_report", report)
    monkeypatch.setattr(runner.tempfile, "TemporaryDirectory", EvidenceDirectory)
    monkeypatch.setattr(sys.modules[__name__], "init_wizard_path_exists", lambda project, pattern: any(runner._path_matches(pattern, relative) for relative in runner._all_project_files(project)))
    yield state
