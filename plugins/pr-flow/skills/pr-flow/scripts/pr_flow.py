from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import hmac
import json
import ntpath
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

try:
    import yaml
except ModuleNotFoundError as error:
    if error.name != "yaml":
        raise
    requirement = Path(__file__).resolve().parents[1] / "requirements.txt"
    raise SystemExit(f"missing_dependency: PyYAML（配置解析库）；当前解释器：{sys.executable}；"
                     f"依赖声明：{requirement}。未自动安装，请由用户决定补装。") from error


COMMANDS = ("diagnose", "init", "validate", "complete", "cleanup", "hotfix", "tweak")
PR_BODY_REQUIRED_SECTIONS = ("Summary", "Scope", "Closing References")
PR_VIEW_FIELDS = "number,state,mergeStateStatus,reviewDecision,headRefName,baseRefName,statusCheckRollup,headRefOid,baseRefOid,body"
BLOCKING_REVIEW_DECISIONS = {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}
SUPPORTED_REVIEW_GATE_MODES = {"github", "skip"}
DEFAULT_GH_PR_VIEW_RETRIES = 3
GH_CHECKS_PENDING_EXIT_CODE = 8
REQUIRED_CHECK_FIELDS = "bucket,name,state,workflow,link"
CHECK_GATE_NOT_REPORTED = "NOT_REPORTED"
CHECK_GATE_PENDING = "PENDING"
CHECK_GATE_PASSED = "PASSED"
CHECK_GATE_FAILED = "FAILED"
CHECK_GATE_CANCELLED = "CANCELLED"
CHECK_GATE_UNAVAILABLE = "UNAVAILABLE"
CHECK_GATE_HEAD_NOT_CONVERGED = "HEAD_NOT_CONVERGED"
INITIAL_CHECK_WINDOW_SECONDS = 60
INITIAL_CHECK_POLL_SECONDS = 5
RULESET_MERGE_WINDOW_SECONDS = 60
CHECK_OBSERVATION_WAIT = "wait"
CHECK_OBSERVATION_ONCE = "once"
CHECK_GATE_STOP_REASONS = {
    CHECK_GATE_NOT_REPORTED: ("DISPATCH_REQUIRED", "checks_not_reported"),
    CHECK_GATE_PENDING: ("DISPATCH_REQUIRED", "checks_pending"),
    CHECK_GATE_FAILED: ("REPLY_OR_FIX_REQUIRED", "checks_or_review_blocking"),
    CHECK_GATE_CANCELLED: ("REPLY_OR_FIX_REQUIRED", "checks_or_review_blocking"),
    CHECK_GATE_UNAVAILABLE: ("DISPATCH_REQUIRED", "checks_unavailable"),
    CHECK_GATE_HEAD_NOT_CONVERGED: ("DISPATCH_REQUIRED", "head_not_converged"),
}
GH_PR_VIEW_RETRIES_ENV = "PR_FLOW_GH_PR_VIEW_RETRIES"
PR_TEMPLATE = """## Summary

<!-- 用一句话说明本次 PR 的目的和主要变化。 -->

## Scope

<!-- 列出本次 PR 的影响范围，例如代码、测试、文档或配置。 -->

## Closing References

<!-- 写 Fixes #123；没有关闭的问题单时写 None。 -->
"""
PR_FLOW_GITIGNORE = "/runs/\n/last-status.json\n"
TOOLCHAIN_PATH = Path(".pr-flow/toolchain.json")
TOOLCHAIN_WORKFLOW_PATH = Path(".github/workflows/pr-flow-toolchain.yml")
TOOLCHAIN_TOOLS = {
    "myspec": ("myspec", "@liuli195/myspec", "plugins/my-spec"),
    "build-and-verify": ("build-and-verify", "@liuli195/build-and-verify", "plugins/build-and-verify"),
}
OFFICIAL_TOOLCHAIN_REPOSITORY = "https://github.com/liuli195/my-agent-skills"
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
EXECUTING_SCRIPT = str(Path(__file__).resolve())



def resolve_project(path: Path) -> Path:
    return path.expanduser().resolve()


def write_text_if_missing(path: Path, text: str) -> None:
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def tool_command(key: str) -> list[str]:
    """A host supplies exact current-package argv for this process, not a machine binding."""
    supplied = os.environ.get("PR_FLOW_TOOL_COMMANDS")
    if supplied is None:
        command = TOOLCHAIN_TOOLS[key][0]
        return [shutil.which(command) or command]
    try:
        commands = json.loads(supplied)
        if not isinstance(commands, dict) or set(commands) != set(TOOLCHAIN_TOOLS):
            raise ValueError("provide every required tool")
        argv = commands[key]
        if not isinstance(argv, list) or not argv or any(not isinstance(x, str) or not x for x in argv):
            raise ValueError("tool command must be an argv array")
        return argv
    except (ValueError, KeyError, TypeError) as error:
        raise PrFlowError("toolchain_command_invalid", {"reason": "toolchain_command_invalid", "tool": key}) from error


def toolchain_identities(project: Path) -> dict[str, dict[str, str]]:
    identities: dict[str, dict[str, str]] = {}
    for key, (command, package_name, package_directory) in TOOLCHAIN_TOOLS.items():
        try:
            result = subprocess.run(
                [*tool_command(key), "doctor", *(["--running"] if "PR_FLOW_TOOL_COMMANDS" in os.environ else [])],
                cwd=project if project.is_dir() else project.parent,
                check=False,
                text=True,
                capture_output=True,
            )
            report = json.loads(result.stdout) if result.returncode == 0 else None
        except (FileNotFoundError, json.JSONDecodeError):
            report = None
        toolchain = report.get("toolchain") if isinstance(report, dict) else None
        if not isinstance(toolchain, dict):
            raise PrFlowError("toolchain_doctor_failed", {"reason": "toolchain_doctor_failed", "tool": key})
        mode = toolchain.get("mode")
        identity = {"mode": mode, "packageName": toolchain.get("packageName")}
        if mode == "release":
            identity["packageVersion"] = toolchain.get("packageVersion")
        elif mode == "dev":
            identity.update({
                "sourceRepository": toolchain.get("sourceRepository"),
                "sourceCommit": toolchain.get("sourceCommit"),
                "packageDirectory": toolchain.get("packageDirectory"),
                "implementationIdentity": toolchain.get("implementationIdentity"),
            })
            source_commit = identity.get("sourceCommit")
            if not isinstance(source_commit, str) or re.fullmatch(r"[0-9a-f]{40}", source_commit) is None:
                raise PrFlowError(
                    "toolchain_source_commit_unavailable",
                    {
                        "reason": "toolchain_source_commit_unavailable",
                        "tool": key,
                        "nextAction": "Publish the exact implementation commit, then rerun PR Flow init.",
                    },
                )
        if identity.get("packageName") != package_name or not valid_toolchain_identity(identity, package_directory):
            raise PrFlowError("toolchain_identity_invalid", {"reason": "toolchain_identity_invalid", "tool": key})
        identities[key] = identity
    return identities


def valid_semver(version: str) -> bool:
    core, has_build, build = version.partition("+")
    if has_build and (not build or any(not identifier or not all(char.isascii() and (char.isalnum() or char == "-") for char in identifier) for identifier in build.split("."))):
        return False
    core, has_prerelease, prerelease = core.partition("-")
    if has_prerelease:
        for identifier in prerelease.split("."):
            if not identifier or not all(char.isascii() and (char.isalnum() or char == "-") for char in identifier):
                return False
            if all("0" <= char <= "9" for char in identifier) and len(identifier) > 1 and identifier[0] == "0":
                return False
    parts = core.split(".")
    return len(parts) == 3 and all(part and all("0" <= char <= "9" for char in part) and (len(part) == 1 or part[0] != "0") for part in parts)


def valid_toolchain_identity(identity: dict[str, Any], package_directory: str) -> bool:
    if identity.get("mode") == "release":
        version = identity.get("packageVersion")
        return isinstance(version, str) and valid_semver(version)
    implementation_identity = identity.get("implementationIdentity")
    return (
        identity.get("mode") == "dev"
        and identity.get("sourceRepository") == OFFICIAL_TOOLCHAIN_REPOSITORY
        and isinstance(identity.get("sourceCommit"), str)
        and re.fullmatch(r"[0-9a-f]{40}", identity["sourceCommit"]) is not None
        and identity.get("packageDirectory") == package_directory
        and isinstance(implementation_identity, str)
        and re.fullmatch(r"sha256:[0-9a-f]{64}", implementation_identity) is not None
    )


def toolchain_record(identities: dict[str, dict[str, str]]) -> str:
    return json.dumps({"schemaVersion": 1, "tools": identities}, ensure_ascii=False, indent=2) + "\n"


def toolchain_install_step(key: str, identity: dict[str, str]) -> str:
    _, package_name, _ = TOOLCHAIN_TOOLS[key]
    if identity["mode"] == "release":
        package = shlex.quote(f"{package_name}@{identity['packageVersion']}")
        return f"      - run: npm install --global --ignore-scripts --no-audit --no-fund {package}"
    return "\n".join((
        "      - run: |",
        f"          git clone --no-checkout {OFFICIAL_TOOLCHAIN_REPOSITORY} $RUNNER_TEMP/{key}",
        f"          git -C $RUNNER_TEMP/{key} checkout --detach {identity['sourceCommit']}",
        f"          tarball=$(python $RUNNER_TEMP/{key}/plugins/tool-lifecycle/pack.py {key} $RUNNER_TEMP)",
        "          npm install --global --ignore-scripts --no-audit --no-fund \"$tarball\"",
    ))


def toolchain_workflow(identities: dict[str, dict[str, str]]) -> str:
    installs = "\n".join(toolchain_install_step(key, identities[key]) for key in TOOLCHAIN_TOOLS)
    return "\n".join((
        "name: PR Flow toolchain",
        "",
        "on:",
        "  pull_request:",
        "  workflow_dispatch:",
        "",
        "permissions:",
        "  contents: read",
        "",
        "jobs:",
        "  pr-flow-toolchain:",
        "    runs-on: ubuntu-latest",
        "    steps:",
        "      - uses: actions/checkout@v5",
        "      - uses: actions/setup-node@v6",
        "        with:",
        "          node-version: '24'",
        "      - uses: actions/setup-python@v6",
        "        with:",
        "          python-version: '3.12'",
        installs,
        "      - run: myspec doctor --all",
        "      - run: build-and-verify verify --project .",
        "",
    ))


def toolchain_changes(project: Path, identities: dict[str, dict[str, str]]) -> dict[Path, str]:
    desired = {
        TOOLCHAIN_PATH: toolchain_record(identities),
        TOOLCHAIN_WORKFLOW_PATH: toolchain_workflow(identities),
    }
    return {
        path: text
        for path, text in desired.items()
        if not (project / path).exists() or (project / path).read_text(encoding="utf-8") != text
    }


def restore_toolchain_changes(project: Path, originals: dict[Path, bytes | None]) -> None:
    paths = [path.as_posix() for path in originals]
    if paths:
        git(project, "restore", "--staged", "--", *paths)
    for path, original in originals.items():
        target = project / path
        if original is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(original)


def commit_toolchain_changes(project: Path, changes: dict[Path, str]) -> None:
    originals = {path: (project / path).read_bytes() if (project / path).exists() else None for path in changes}
    paths = [path.as_posix() for path in changes]
    try:
        for path, text in changes.items():
            target = project / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        require_git_success(project, "git_toolchain_add_failed", "add", "--", *paths)
        staged = require_git_success(project, "git_toolchain_staged_failed", "diff", "--cached", "--name-only").stdout.splitlines()
        if set(staged) != set(paths):
            raise PrFlowError("toolchain_sync_scope_invalid", {"reason": "toolchain_sync_scope_invalid", "staged": staged})
        require_git_success(project, "git_toolchain_commit_failed", "commit", "-m", "chore: sync PR Flow toolchain")
    except Exception:
        restore_toolchain_changes(project, originals)
        raise


def sync_toolchain(project: Path) -> bool:
    if not (project / TOOLCHAIN_PATH).exists():
        return False
    committed = False
    for _ in range(2):
        identities = toolchain_identities(project)
        changes = toolchain_changes(project, identities)
        if not changes:
            return committed
        if require_git_success(project, "git_status_failed", "status", "--porcelain").stdout.strip():
            raise PrFlowError("toolchain_sync_dirty", {"reason": "toolchain_sync_dirty"})
        commit_toolchain_changes(project, changes)
        committed = True
    if not toolchain_changes(project, toolchain_identities(project)):
        return committed
    raise PrFlowError("toolchain_identity_unstable", {"reason": "toolchain_identity_unstable"})


def default_config(base_branch: str) -> dict:
    return {
        "defaults": {
            "baseBranch": base_branch,
            "mergeStrategy": "merge",
            "reviewGate": {"mode": "github"},
            "hotfix": {
                "verifyCommand": "build-and-verify verify --project . --full"
            },
            "wait": {"timeoutSeconds": 600, "pollSeconds": 15},
            "pr": {
                "bodyTemplatePath": ".pr-flow/pr-template.md",
                "requiredSections": list(PR_BODY_REQUIRED_SECTIONS),
            },
        },
        "branches": {
            base_branch: {
                "remote": "origin",
                "allowHotfixPush": False,
            },
        },
    }


def load_config(project: Path) -> dict:
    config_path = project / ".pr-flow" / "config.yaml"
    if not config_path.exists():
        raise FileNotFoundError(config_path)
    return yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}


def load_config_path(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_config_path_for_validation(path: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    try:
        config = load_config_path(path)
    except yaml.YAMLError as exc:
        return {}, [{"level": "error", "message": f"config YAML parse failed: {exc.problem or exc.__class__.__name__}"}]
    if not isinstance(config, dict):
        return {}, [{"level": "error", "message": "config must be a mapping"}]
    return config, []


def add_issue(issues: list[dict[str, str]], level: str, message: str) -> None:
    issues.append({"level": level, "message": message})


def validation_has_errors(issues: list[dict[str, str]]) -> bool:
    return any(issue["level"] == "error" for issue in issues)


def setup_github_from_config(config: dict[str, Any]) -> dict[str, Any]:
    setup = config.get("setup")
    github = setup.get("github") if isinstance(setup, dict) else None
    return github if isinstance(github, dict) else {}


def positive_int(value: Any) -> bool:
    return isinstance(value, int) and value > 0


def validate_config(config: dict[str, Any], project: Path | None = None) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    if not isinstance(config, dict):
        add_issue(issues, "error", "config must be a mapping")
        return issues

    defaults = defaults_from_config(config)
    if not defaults.get("baseBranch"):
        add_issue(issues, "error", "defaults.baseBranch missing")

    branches = config.get("branches")
    if not isinstance(branches, dict) or not branches:
        add_issue(issues, "error", "branches must contain at least one branch")

    merge_strategy = defaults.get("mergeStrategy", "merge")
    if merge_strategy and merge_strategy not in {"merge", "squash", "rebase"}:
        add_issue(issues, "error", f"defaults.mergeStrategy unsupported: {merge_strategy}")
    elif isinstance(merge_strategy, str) and merge_strategy:
        add_issue(issues, "remote task", f"enable GitHub merge method: {merge_strategy}")

    review_gate = defaults.get("reviewGate")
    review_gate = review_gate if isinstance(review_gate, dict) else {}
    review_mode = review_gate["mode"] if "mode" in review_gate else "github"
    if not isinstance(review_mode, str) or review_mode not in SUPPORTED_REVIEW_GATE_MODES:
        add_issue(issues, "error", f"defaults.reviewGate.mode unsupported: {review_mode}")
    elif review_mode == "github":
        add_issue(issues, "remote task", "configure GitHub required review")
    if "evidencePath" in review_gate:
        add_issue(issues, "warning", "defaults.reviewGate.evidencePath is deprecated and is not read")
    wait = defaults.get("wait")
    if wait is not None and not isinstance(wait, dict):
        add_issue(issues, "error", "defaults.wait must be a mapping")
    elif isinstance(wait, dict):
        for key in ("timeoutSeconds", "pollSeconds"):
            if key in wait and not positive_int(wait[key]):
                add_issue(issues, "error", f"defaults.wait.{key} must be a positive integer")

    github = setup_github_from_config(config)
    if github.get("requiredChecks"):
        add_issue(issues, "remote task", "configure GitHub Rulesets required checks")
    if github.get("codeScanning"):
        add_issue(issues, "remote task", "enable CodeQL Default setup")
        add_issue(issues, "remote task", "configure GitHub Rulesets CodeQL code scanning")
    if github.get("requiredReview") is True or github.get("requiredReviews") is True:
        add_issue(issues, "remote task", "tweak cannot bypass GitHub required review")
    if github.get("autoDeleteHeadBranch") is True:
        add_issue(issues, "warning", "GitHub auto-delete head branch overlaps with pr-flow cleanup")

    authorization = config.get("authorization")
    authorization = authorization if isinstance(authorization, dict) else {}
    for branch_name, branch in branches.items() if isinstance(branches, dict) else []:
        branch = branch if isinstance(branch, dict) else {}
        if branch.get("allowHotfixPush") is not True:
            continue
        merged_branch = branch_config_for_target(config, str(branch_name))
        if authorization.get("phraseHashAlgorithm") != "md5":
            add_issue(issues, "error", "authorization.phraseHashAlgorithm must be md5")
        if not authorization.get("phraseHash"):
            add_issue(issues, "error", "authorization.phraseHash missing")
        hotfix = merged_branch.get("hotfix")
        verify_command = hotfix.get("verifyCommand") if isinstance(hotfix, dict) else None
        if not verify_command:
            add_issue(issues, "error", f"branches.{branch_name}.hotfix.verifyCommand missing")
        if not branch.get("remote"):
            add_issue(issues, "error", f"branches.{branch_name}.remote missing")
        add_issue(issues, "remote task", f"configure GitHub Rulesets bypass for {branch_name}")

    return issues


def stable_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def worktree_context(project: Path) -> dict[str, str]:
    worktree = resolve_project(project)
    result = git(worktree, "rev-parse", "--git-common-dir")
    common = result.stdout.strip() if result.returncode == 0 else ".git"
    common_path = Path(common)
    common_dir = common_path.resolve() if common_path.is_absolute() else (worktree / common_path).resolve()
    normalized = os.path.normcase(str(worktree)) if os.name == "nt" else str(worktree)
    return {
        "worktreePath": str(worktree),
        "commonGitDir": str(common_dir),
        "worktreeKey": stable_key(normalized),
    }


def status_source_branch(project: Path, details: dict[str, Any]) -> str:
    for key in ("sourceBranch", "headRefName", "branch"):
        value = details.get(key)
        if isinstance(value, str) and value:
            return value
    result = git(project, "branch", "--show-current")
    return result.stdout.strip() if result.returncode == 0 else ""


def write_status(project: Path, command: str, status: str, details: dict) -> None:
    status_dir = project / ".pr-flow"
    status_dir.mkdir(parents=True, exist_ok=True)
    enriched = {**worktree_context(project), **details}
    source_branch = status_source_branch(project, enriched)
    if source_branch:
        enriched.setdefault("sourceBranch", source_branch)
    for target, source in (
        ("targetBranch", "baseRefName"),
        ("sourceOid", "headRefOid"),
        ("targetOid", "baseRefOid"),
    ):
        if enriched.get(source):
            enriched.setdefault(target, enriched[source])
    payload = {
        "status": status,
        "command": command,
        "details": enriched,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    (status_dir / "last-status.json").write_text(text, encoding="utf-8")
    if source_branch:
        runs_dir = status_dir / "runs"
        runs_dir.mkdir(exist_ok=True)
        (runs_dir / f"{stable_key(source_branch)}.json").write_text(text, encoding="utf-8")


def print_stop(status: str, message: str, details: dict[str, Any] | None = None) -> None:
    print(f"status: {status}")
    print(message)
    if details is not None:
        for key in ("nextAction", "nextCommand"):
            value = details.get(key)
            if isinstance(value, str) and value:
                print(f"{key}: {value}")


def git(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    command = ["git", *args]
    try:
        return subprocess.run(
            command,
            cwd=project,
            check=False,
            text=True,
            capture_output=True,
        )
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(command, 127, "", str(exc))


def gh(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("gh") or "gh"
    command = [executable, *args]
    try:
        return subprocess.run(
            command,
            cwd=project,
            check=False,
            text=True,
            capture_output=True,
        )
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(command, 127, "", str(exc))


def orca_executable() -> str:
    if configured := os.environ.get("ORCA_CLI_COMMAND"):
        return configured
    if os.environ.get("ORCA_DEV_REPO_ROOT"):
        return "orca-dev"
    return "orca-ide" if sys.platform.startswith("linux") else "orca"


def orca(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    command = [orca_executable(), *args]
    try:
        return subprocess.run(
            command,
            cwd=project,
            check=False,
            text=True,
            capture_output=True,
        )
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(command, 127, "", str(exc))


class PrFlowError(RuntimeError):
    def __init__(self, reason: str, details: dict[str, Any]) -> None:
        self.reason = str(details.get("reason") or reason)
        super().__init__(self.reason)
        self.details = details


def status_project_for_error(project: Path, error: PrFlowError) -> Path:
    status_project = error.details.get("statusProject")
    return Path(status_project) if isinstance(status_project, str) else project


def physical_worktree_remove_error(controller: Path, target: Path, error: str) -> PrFlowError:
    if os.name == "nt":
        recovery_command = f'cmd.exe /d /c rmdir /s /q "{target}"'
    else:
        recovery_command = shlex.join(["rm", "-rf", "--", str(target)])
    return PrFlowError(
        "physical_worktree_remove_failed",
        {
            "reason": "physical_worktree_remove_failed",
            "targetPath": str(target),
            "registrationRemoved": True,
            "statusProject": str(controller),
            "nextAction": (
                f"From the controller worktree {controller}, run the recovery command; "
                "Git registration is already removed."
            ),
            "nextCommand": recovery_command,
            "error": error,
        },
    )


def lock_file_path(project: Path) -> Path:
    context = worktree_context(project)
    return Path(context["commonGitDir"]) / "pr-flow-locks" / f"{context['worktreeKey']}.lock"


def base_checkout_lock_file_path(project: Path, base_ref: str) -> Path:
    context = worktree_context(project)
    return Path(context["commonGitDir"]) / "pr-flow-locks" / f"base-{stable_key(base_ref)}.lock"


def try_file_lock(handle: Any) -> bool:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def unlock_file(handle: Any) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def initialize_lock_file(path: Path, handle: Any) -> None:
    if path.stat().st_size == 0:
        handle.seek(0)
        handle.write(b"\0")
        handle.flush()


def read_lock_metadata(handle: Any) -> dict[str, Any]:
    handle.seek(1)
    try:
        value = json.loads(handle.read().decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, PermissionError):
        return {}
    return value if isinstance(value, dict) else {}


def lock_git_value(project: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=project,
            check=False,
            text=True,
            capture_output=True,
        )
    except FileNotFoundError:
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


@contextlib.contextmanager
def operation_lock(project: Path, command: str, args: argparse.Namespace):
    path = lock_file_path(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        if not try_file_lock(handle):
            details = read_lock_metadata(handle)
            details.setdefault("reason", "flow_locked")
            raise PrFlowError("flow_locked", details)
        try:
            initialize_lock_file(path, handle)
            metadata = {
                "reason": "flow_locked",
                "command": command,
                "worktree": str(resolve_project(project)),
                "sourceBranch": lock_git_value(project, "branch", "--show-current"),
                "pid": os.getpid(),
                "actor": {
                    "name": lock_git_value(project, "config", "--get", "user.name"),
                    "email": lock_git_value(project, "config", "--get", "user.email"),
                },
                "nextCommand": command_next_command(command, project, args),
            }
            handle.seek(1)
            handle.truncate()
            handle.write(json.dumps(metadata, ensure_ascii=False).encode("utf-8"))
            handle.flush()
            yield
        finally:
            unlock_file(handle)


@contextlib.contextmanager
def base_checkout_lock(project: Path, base_ref: str):
    path = base_checkout_lock_file_path(project, base_ref)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            initialize_lock_file(path, handle)
            yield
        finally:
            unlock_file(handle)


def active_lock_details(project: Path) -> dict[str, Any] | None:
    path = lock_file_path(project)
    if not path.exists():
        return None
    with path.open("a+b") as handle:
        if try_file_lock(handle):
            try:
                initialize_lock_file(path, handle)
            finally:
                unlock_file(handle)
            return None
        return read_lock_metadata(handle)


def stop(project: Path, command: str, status: str, message: str, details: dict[str, Any]) -> int:
    write_status(project, command, status, details)
    print_stop(status, message, details)
    return 1


GH_AUTH_REQUIRED_MARKERS = (
    "gh auth login",
    "not logged into any github hosts",
    "authentication required",
    "requires authentication",
    "bad credentials",
    "http 401",
)
GH_CHECKS_UNAVAILABLE_MARKERS = (
    "network",
    "connection",
    "timed out",
    "timeout",
    "eof",
    "could not resolve",
    "tls",
)
GH_NO_REQUIRED_CHECKS_MARKERS = ("no required checks reported", "no checks reported")

RECOVERABLE_NEXT_ACTIONS = {
    "gh_auth_required": {
        "nextCommand": "gh auth status",
    },
    "gh_pr_view_transient_failed": {
        "nextAction": "Wait briefly, then rerun the same PR Flow command.",
    },
    "checks_not_reported": {
        "nextAction": "Wait for GitHub required checks to be reported, then rerun the same PR Flow command.",
    },
    "checks_pending": {
        "nextAction": "Wait for GitHub checks to finish, then rerun the same PR Flow command.",
    },
    "checks_or_review_blocking": {
        "nextAction": "Fix failing checks or requested changes, then rerun the same PR Flow command.",
    },
    "checks_unavailable": {
        "nextAction": "Verify GitHub check access and status, then rerun the same PR Flow command.",
    },
    "head_moved": {
        "nextAction": "Rerun the same PR Flow command for the current source commit.",
    },
    "head_not_converged": {
        "nextAction": "等待已推送源提交出现在 PR（拉取请求）中，然后重新运行同一 PR Flow（拉取请求流程）命令。",
    },
    "base_outdated": {
        "nextAction": "Rerun the same PR Flow command against the current base commit.",
    },
    "ruleset_merge_blocking": {
        "nextAction": "Wait for ruleset requirements to pass, then rerun the same PR Flow command.",
    },
    "invalid_fixes": {
        "nextAction": "Fix the invalid issue references, then rerun the same PR Flow command.",
    },
    "toolchain_source_commit_unavailable": {
        "nextAction": "Publish the exact implementation commit, then rerun PR Flow init.",
    },
    "pr_missing": {
        "nextAction": "Run PR Flow complete with summary and scope to create the pull request.",
    },
    "missing_upstream": {
        "nextAction": "Run PR Flow complete to push the current branch and create the pull request.",
    },
}

RECOVERABLE_STOP_STATUSES = {
    "gh_auth_required": "DISPATCH_REQUIRED",
    "gh_pr_view_transient_failed": "DISPATCH_REQUIRED",
    "checks_not_reported": "DISPATCH_REQUIRED",
    "checks_pending": "DISPATCH_REQUIRED",
    "ruleset_merge_blocking": "DISPATCH_REQUIRED",
    "pr_missing": "DISPATCH_REQUIRED",
    "missing_upstream": "DISPATCH_REQUIRED",
    "checks_or_review_blocking": "REPLY_OR_FIX_REQUIRED",
    "checks_unavailable": "DISPATCH_REQUIRED",
    "head_not_converged": "DISPATCH_REQUIRED",
    "invalid_fixes": "REPLY_OR_FIX_REQUIRED",
    "toolchain_source_commit_unavailable": "DISPATCH_REQUIRED",
}


def post_create_pr_view_details(details: dict[str, Any], next_command: str | None) -> dict[str, Any]:
    converted = dict(details)
    previous_category = converted.get("transientCategory")
    if previous_category and previous_category != "post_create_view":
        converted["underlyingTransientCategory"] = previous_category
    converted["reason"] = "gh_pr_view_transient_failed"
    converted["transientCategory"] = "post_create_view"
    add_recovery_action(converted, next_command)
    return converted


def gh_auth_required(result: subprocess.CompletedProcess[str]) -> bool:
    text = f"{result.stdout}\n{result.stderr}".lower()
    return any(marker in text for marker in GH_AUTH_REQUIRED_MARKERS)


def gh_checks_unavailable(result: subprocess.CompletedProcess[str]) -> bool:
    text = f"{result.stdout}\n{result.stderr}".lower()
    return any(marker in text for marker in GH_CHECKS_UNAVAILABLE_MARKERS)


def gh_no_required_checks(result: subprocess.CompletedProcess[str]) -> bool:
    text = f"{result.stdout}\n{result.stderr}".lower()
    return any(marker in text for marker in GH_NO_REQUIRED_CHECKS_MARKERS)


def classify_command_failure(reason: str, result: subprocess.CompletedProcess[str]) -> str:
    if reason.startswith("gh_") and gh_auth_required(result):
        return "gh_auth_required"
    return reason


def add_recovery_action(details: dict[str, Any], next_command: str | None = None) -> dict[str, Any]:
    reason = str(details.get("reason") or "")
    if next_command and reason in {
        "gh_pr_view_transient_failed",
        "checks_not_reported",
        "checks_pending",
        "ruleset_merge_blocking",
        "checks_or_review_blocking",
        "checks_unavailable",
        "head_not_converged",
        "head_moved",
        "base_outdated",
    }:
        details.setdefault("nextCommand", next_command)
    for key, value in RECOVERABLE_NEXT_ACTIONS.get(reason, {}).items():
        details.setdefault(key, value)
    return details


def command_failure_details(reason: str, result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    classified_reason = classify_command_failure(reason, result)
    return add_recovery_action({
        "reason": classified_reason,
        "returncode": result.returncode,
        "stdout": result.stdout.strip(),
        "stderr": result.stderr.strip(),
    })


def transient_pr_view_category(result: subprocess.CompletedProcess[str]) -> str:
    text = f"{result.stdout}\n{result.stderr}".lower()
    return "eof" if "eof" in text else ""


def gh_pr_view_retries() -> int:
    raw = os.environ.get(GH_PR_VIEW_RETRIES_ENV)
    if raw is None:
        return DEFAULT_GH_PR_VIEW_RETRIES
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_GH_PR_VIEW_RETRIES


def gh_pr_view(project: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], str, int]:
    result = gh(project, *args)
    category = transient_pr_view_category(result) if result.returncode != 0 else ""
    retry_attempts = 0
    for _ in range(gh_pr_view_retries()):
        if result.returncode == 0 or not category:
            break
        retry_attempts += 1
        result = gh(project, *args)
        category = transient_pr_view_category(result) if result.returncode != 0 else ""
    return result, category, retry_attempts


def pr_view_failure_details(
    result: subprocess.CompletedProcess[str],
    transient_category: str,
    retry_attempts: int,
    *,
    pr: str | None = None,
    next_command: str | None = None,
) -> tuple[str, dict[str, Any]]:
    reason = "gh_pr_view_transient_failed" if transient_category else "gh_pr_view_failed"
    details = command_failure_details(reason, result)
    reason = str(details["reason"])
    if pr is not None:
        details["pr"] = pr
    if transient_category:
        details["transientCategory"] = transient_category
        details["retryAttempts"] = retry_attempts
    add_recovery_action(details, next_command)
    return reason, details


def error_status(reason: str) -> str:
    return RECOVERABLE_STOP_STATUSES.get(reason, "EXCEPTION_REQUIRED")


def add_default_next_command(details: dict[str, Any], next_command: str | None) -> dict[str, Any]:
    return add_recovery_action(details, next_command)


def script_command(parts: list[str]) -> str:
    command = [sys.executable, EXECUTING_SCRIPT, *parts]
    return subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)


def command_next_command(command: str, project: Path, args: argparse.Namespace | None = None) -> str:
    command_args = [
        command,
        "--project",
        str(project),
    ]
    if command == "cleanup" and args is not None:
        command_args.extend(["--pr", str(getattr(args, "pr", "<number>"))])
        if getattr(args, "notify_only", False):
            command_args.append("--notify-only")
    if command == "hotfix" and args is not None:
        command_args.extend(
            ["--target", str(getattr(args, "target", "<target>")), "--authorization-phrase", "REPLACE AUTHORIZATION PHRASE"]
        )
    if args is not None and getattr(args, "remove_worktree", False):
        command_args.append("--remove-worktree")
    return script_command(command_args)


def pr_body_next_command(command: str, project: Path, args: argparse.Namespace) -> str:
    command_args = [
        command,
        "--project",
        str(project),
    ]
    if command == "tweak":
        command_args.extend(["--reason", str(getattr(args, "reason", "") or "small docs polish")])
    command_args.extend(["--summary", str(getattr(args, "summary", "") or "说明本次 PR 的主要变化")])
    command_args.extend(["--scope", str(getattr(args, "scope", "") or "列出本次 PR 的影响范围")])
    for issue in getattr(args, "fixes", []) or []:
        command_args.extend(["--fixes", str(issue)])
    if getattr(args, "remove_worktree", False):
        command_args.append("--remove-worktree")
    return script_command(command_args)


def require_pr_body_args(project: Path, command: str, args: argparse.Namespace) -> tuple[str, str, list[str]]:
    summary = str(getattr(args, "summary", "") or "").strip()
    scope = str(getattr(args, "scope", "") or "").strip()
    fixes = [str(issue).strip() for issue in (getattr(args, "fixes", None) or []) if str(issue).strip()]
    invalid_fixes = [issue for issue in fixes if not issue.isdecimal() or int(issue) <= 0]
    if invalid_fixes:
        next_action = "Pass each issue number separately, for example --fixes 41 --fixes 43 --fixes 44."
        if any(issue.lower() == "none" for issue in invalid_fixes):
            next_action = "Remove --fixes when there is no issue to close."
        raise PrFlowError(
            "invalid_fixes",
            {
                "reason": "invalid_fixes",
                "invalidFixes": invalid_fixes,
                "nextAction": next_action,
            },
        )
    missing = []
    if not summary:
        missing.append("--summary")
    if not scope:
        missing.append("--scope")
    if missing:
        raise PrFlowError(
            "pr_body_required",
            {
                "reason": "pr_body_required",
                "missingArgs": missing,
                "nextCommand": pr_body_next_command(command, project, args),
            },
        )
    return summary, scope, fixes


def pr_body_config(config: dict[str, Any]) -> dict[str, Any]:
    pr_config = defaults_from_config(config).get("pr")
    return pr_config if isinstance(pr_config, dict) else {}


def pr_body_template_path(project: Path, config: dict[str, Any]) -> Path:
    value = pr_body_config(config).get("bodyTemplatePath", ".pr-flow/pr-template.md")
    path = Path(value) if isinstance(value, str) and value else Path(".pr-flow/pr-template.md")
    return path if path.is_absolute() else project / path


def strip_html_comments(value: Any) -> str:
    text = value if isinstance(value, str) else ""
    return HTML_COMMENT_RE.sub("", text).strip()


def render_pr_body(project: Path, config: dict[str, Any], summary: str, scope: str, fixes: Sequence[str]) -> str:
    template_path = pr_body_template_path(project, config)
    configured_sections = pr_body_config(config).get("requiredSections")
    configured_sections = configured_sections if isinstance(configured_sections, list) else []
    template = template_path.read_text(encoding="utf-8") if template_path.exists() else ""
    missing_sections = [
        section
        for section in PR_BODY_REQUIRED_SECTIONS
        if section not in configured_sections or f"## {section}" not in template
    ]
    if not template.strip() or missing_sections:
        raise PrFlowError(
            "pr_body_required",
            {
                "reason": "pr_body_required",
                "templatePath": str(template_path),
                "missingSections": missing_sections,
                "nextAction": "Add ## Summary, ## Scope, and ## Closing References to the PR body template.",
            },
        )
    references = "\n".join(f"Fixes #{issue}" for issue in fixes) if fixes else "None"
    # The template is a validation contract and authoring guide; rendering stays deterministic here.
    return f"## Summary\n\n{summary}\n\n## Scope\n\n{scope}\n\n## Closing References\n\n{references}\n"


def base_branch_from_config(config: dict[str, Any]) -> str:
    defaults = config.get("defaults")
    if not isinstance(defaults, dict):
        return "main"
    base_branch = defaults.get("baseBranch")
    return base_branch if isinstance(base_branch, str) and base_branch else "main"


def remote_for_base_branch(config: dict[str, Any], base_branch: str) -> str:
    branches = config.get("branches")
    if not isinstance(branches, dict):
        return "origin"
    branch_config = branches.get(base_branch)
    if not isinstance(branch_config, dict):
        return "origin"
    remote = branch_config.get("remote")
    return remote if isinstance(remote, str) and remote else "origin"


def remote_branch_snapshot(project: Path, remote: str, branch: str) -> str:
    worktree = resolve_project(project)
    normalized = os.path.normcase(str(worktree)) if os.name == "nt" else str(worktree)
    snapshot_ref = f"refs/pr-flow/{stable_key(normalized)}/base"
    refspec = f"+refs/heads/{branch}:{snapshot_ref}"
    require_git_success(
        project,
        "git_fetch_target_failed",
        "fetch",
        "--no-write-fetch-head",
        "--refmap=",
        remote,
        refspec,
    )
    result = require_git_success(project, "git_remote_target_head_failed", "rev-parse", snapshot_ref)
    oid = result.stdout.strip()
    if not oid:
        raise PrFlowError(
            "git_remote_target_head_failed",
            {"reason": "git_remote_target_head_failed", "remote": remote, "branch": branch},
        )
    return oid


def require_current_base(
    project: Path,
    config: dict[str, Any],
    base_branch: str,
    source_oid: str,
    next_command: str | None,
) -> str:
    remote = remote_for_base_branch(config, base_branch)
    base_oid = remote_branch_snapshot(project, remote, base_branch)
    ancestor = git(project, "merge-base", "--is-ancestor", base_oid, source_oid)
    if ancestor.returncode != 0:
        raise PrFlowError(
            "base_outdated",
            add_recovery_action(
                {
                    "reason": "base_outdated",
                    "sourceCommit": source_oid,
                    "baseCommit": base_oid,
                    "baseRefName": base_branch,
                    "remote": remote,
                },
                next_command,
            ),
        )
    return base_oid


def require_authorization_phrase_configured(config: dict[str, Any]) -> None:
    authorization = config.get("authorization")
    if not isinstance(authorization, dict):
        raise PrFlowError("authorization_phrase_missing", {"reason": "authorization_phrase_missing"})

    algorithm = authorization.get("phraseHashAlgorithm")
    expected_hash = authorization.get("phraseHash")
    if algorithm != "md5":
        raise PrFlowError(
            "authorization_phrase_unsupported",
            {
                "reason": "authorization_phrase_unsupported",
                "phraseHashAlgorithm": algorithm,
            },
        )
    if not isinstance(expected_hash, str) or not expected_hash:
        raise PrFlowError("authorization_phrase_missing", {"reason": "authorization_phrase_missing"})


def verify_authorization_phrase(config: dict[str, Any], phrase: str) -> None:
    require_authorization_phrase_configured(config)
    expected_hash = config["authorization"]["phraseHash"]

    actual_hash = hashlib.md5(phrase.encode("utf-8")).hexdigest()
    if not hmac.compare_digest(actual_hash, expected_hash):
        raise PrFlowError("authorization_phrase_mismatch", {"reason": "authorization_phrase_mismatch"})


def defaults_from_config(config: dict[str, Any]) -> dict[str, Any]:
    defaults = config.get("defaults")
    return defaults if isinstance(defaults, dict) else {}


def branch_config_for_target(config: dict[str, Any], target: str) -> dict[str, Any]:
    defaults = defaults_from_config(config)
    branches = config.get("branches")
    branch_config = branches.get(target) if isinstance(branches, dict) else None
    branch_config = branch_config if isinstance(branch_config, dict) else {}

    merged = dict(defaults)
    merged.update(branch_config)

    default_hotfix = defaults.get("hotfix")
    branch_hotfix = branch_config.get("hotfix")
    hotfix_config: dict[str, Any] = {}
    if isinstance(default_hotfix, dict):
        hotfix_config.update(default_hotfix)
    if isinstance(branch_hotfix, dict):
        hotfix_config.update(branch_hotfix)
    if hotfix_config:
        merged["hotfix"] = hotfix_config
    return merged


def target_explicitly_allows_hotfix_push(config: dict[str, Any], target: str) -> bool:
    branches = config.get("branches")
    branch_config = branches.get(target) if isinstance(branches, dict) else None
    if not isinstance(branch_config, dict):
        return False
    return branch_config.get("allowHotfixPush") is True


def hotfix_remote(branch_config: dict[str, Any]) -> str:
    remote = branch_config.get("remote")
    return remote if isinstance(remote, str) and remote else "origin"


def hotfix_verify_command(branch_config: dict[str, Any]) -> str:
    hotfix_config = branch_config.get("hotfix")
    verify_command = hotfix_config.get("verifyCommand") if isinstance(hotfix_config, dict) else None
    if not isinstance(verify_command, str) or not verify_command:
        raise PrFlowError("hotfix_verify_command_missing", {"reason": "hotfix_verify_command_missing"})
    return verify_command


def split_hotfix_verify_command(command: str) -> list[str]:
    if os.name != "nt":
        if "\\" not in command:
            return shlex.split(command)
        placeholder = "\0"
        return [part.replace(placeholder, "\\") for part in shlex.split(command.replace("\\", placeholder))]

    argc = ctypes.c_int()
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    shell32.CommandLineToArgvW.argtypes = (ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_int))
    shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p

    argv = shell32.CommandLineToArgvW(command, ctypes.byref(argc))
    if not argv:
        raise ValueError("windows_command_line_parse_failed")
    try:
        return [argv[index] for index in range(argc.value)]
    finally:
        kernel32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))


def wait_config_from_config(config: dict[str, Any]) -> dict[str, Any]:
    wait_config = defaults_from_config(config).get("wait")
    return wait_config if isinstance(wait_config, dict) else {}


def review_gate_config(config: dict[str, Any]) -> dict[str, Any]:
    review_gate = defaults_from_config(config).get("reviewGate")
    return review_gate if isinstance(review_gate, dict) else {"mode": "github"}


def merge_strategy_flag(config: dict[str, Any]) -> str:
    strategy = defaults_from_config(config).get("mergeStrategy", "merge")
    flags = {
        "merge": "--merge",
        "squash": "--squash",
        "rebase": "--rebase",
    }
    if not isinstance(strategy, str) or strategy not in flags:
        raise PrFlowError(
            "unknown_merge_strategy",
            {
                "reason": "unknown_merge_strategy",
                "mergeStrategy": strategy,
            },
        )
    return flags[strategy]


def stop_state(status: str, message: str, details: dict[str, Any]) -> dict[str, Any]:
    return {"status": status, "message": message, "details": details}


def stop_from_state(project: Path, command: str, state: dict[str, Any]) -> int:
    return stop(project, command, state["status"], state["message"], state["details"])


def check_value(check: dict[str, Any], key: str) -> str:
    value = check.get(key)
    return value.upper() if isinstance(value, str) else ""


def pr_checks(pr: dict[str, Any]) -> list[Any]:
    checks = pr.get("statusCheckRollup")
    return checks if isinstance(checks, list) else []


def required_checks_error_details(
    result: subprocess.CompletedProcess[str],
    pr_number: Any,
    *,
    empty: bool = False,
) -> dict[str, Any]:
    details = command_failure_details("gh_pr_checks_failed", result)
    if gh_auth_required(result):
        details["reason"] = "gh_auth_required"
    else:
        details["reason"] = "checks_unavailable"
        details["fallbackToSummary"] = (
            (result.returncode == 0 and empty) or gh_no_required_checks(result)
        ) and not gh_checks_unavailable(result)
    details["pr"] = pr_number
    return details


def raise_required_checks_error(
    result: subprocess.CompletedProcess[str],
    pr_number: Any,
    *,
    empty: bool = False,
    error: str | None = None,
    checks: Any = None,
) -> NoReturn:
    details = required_checks_error_details(result, pr_number, empty=empty)
    if checks is not None:
        details["requiredChecks"] = checks
    if error is not None:
        details["error"] = error
    raise PrFlowError(str(details["reason"]), details)


def required_checks(project: Path, pr_number: Any) -> list[dict[str, Any]]:
    result = gh(
        project,
        "pr",
        "checks",
        str(pr_number),
        "--required",
        "--json",
        REQUIRED_CHECK_FIELDS,
    )
    try:
        checks = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise_required_checks_error(result, pr_number, error=str(exc))
    if not isinstance(checks, list) or not all(isinstance(check, dict) for check in checks):
        raise_required_checks_error(result, pr_number, checks=checks)
    if not checks:
        raise_required_checks_error(result, pr_number, empty=True, checks=checks)
    if result.returncode != 0:
        if gh_auth_required(result) or gh_checks_unavailable(result) or gh_no_required_checks(result):
            raise_required_checks_error(result, pr_number, checks=checks)
        if result.returncode == GH_CHECKS_PENDING_EXIT_CODE and has_pending_check(checks):
            return checks
        if has_failing_check(checks) and not result.stderr.strip():
            return checks
        raise_required_checks_error(result, pr_number, checks=checks)
    return checks


CHECK_SUCCESS_VALUES = {"PASS", "PASSED", "SUCCESS", "SKIPPED", "NEUTRAL"}
CHECK_PENDING_VALUES = {"PENDING", "IN_PROGRESS", "QUEUED", "REQUESTED", "WAITING", "EXPECTED"}
CHECK_FAILED_VALUES = {"FAIL", "FAILURE", "FAILED", "ERROR", "TIMED_OUT", "STARTUP_FAILURE"}
CHECK_CANCELLED_VALUES = {"CANCEL", "CANCELLED", "CANCELED"}
CHECK_KNOWN_VALUES = CHECK_SUCCESS_VALUES | CHECK_PENDING_VALUES | CHECK_FAILED_VALUES | CHECK_CANCELLED_VALUES | {
    "COMPLETED",
}
CHECK_BUCKET_VALUES = {"PASS", "PENDING", "FAIL", "CANCEL"}


def check_has_value(check: dict[str, Any], values: set[str]) -> bool:
    return any(check_value(check, key) in values for key in ("bucket", "status", "state", "conclusion"))


def has_pending_check(checks: list[Any]) -> bool:
    return any(isinstance(check, dict) and check_has_value(check, CHECK_PENDING_VALUES) for check in checks)


def has_cancelled_check(checks: list[Any]) -> bool:
    return any(isinstance(check, dict) and check_has_value(check, CHECK_CANCELLED_VALUES) for check in checks)


def has_failed_check(checks: list[Any]) -> bool:
    return any(isinstance(check, dict) and check_has_value(check, CHECK_FAILED_VALUES) for check in checks)


def has_failing_check(checks: list[Any]) -> bool:
    return has_failed_check(checks) or has_cancelled_check(checks)


def check_item_is_known(check: dict[str, Any]) -> bool:
    bucket = check_value(check, "bucket")
    values = [
        value
        for value in (
            bucket,
            check_value(check, "status"),
            check_value(check, "state"),
            check_value(check, "conclusion"),
        )
        if value
    ]
    if not values or (bucket and bucket not in CHECK_BUCKET_VALUES):
        return False
    return all(value in CHECK_KNOWN_VALUES for value in values)


def check_item_is_passed(check: dict[str, Any]) -> bool:
    if not check_item_is_known(check):
        return False
    return any(
        check_value(check, key) in CHECK_SUCCESS_VALUES for key in ("bucket", "status", "state", "conclusion")
    ) and not has_pending_check([check]) and not has_failing_check([check])


def classify_check_values(checks: Any) -> str:
    if not isinstance(checks, list) or not all(isinstance(check, dict) for check in checks):
        return CHECK_GATE_UNAVAILABLE
    if not checks:
        return CHECK_GATE_NOT_REPORTED
    if not all(check_item_is_known(check) for check in checks):
        return CHECK_GATE_UNAVAILABLE
    if has_failed_check(checks):
        return CHECK_GATE_FAILED
    if has_cancelled_check(checks):
        return CHECK_GATE_CANCELLED
    if has_pending_check(checks):
        return CHECK_GATE_PENDING
    if all(check_item_is_passed(check) for check in checks):
        return CHECK_GATE_PASSED
    return CHECK_GATE_UNAVAILABLE


def classify_check_summary(summary: Any) -> str:
    state = classify_check_values(summary)
    return CHECK_GATE_UNAVAILABLE if state == CHECK_GATE_PASSED else state


def check_gate_details(
    pr: dict[str, Any],
    checks: list[dict[str, Any]] | None,
    query_error: dict[str, Any] | None,
    state: str,
    raw_checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    summary = pr.get("statusCheckRollup")
    details: dict[str, Any] = {
        "reason": CHECK_GATE_STOP_REASONS.get(state, ("", "pr_state"))[1],
        "checkGate": state,
        "pr": pr.get("number"),
        "headRefName": pr.get("headRefName"),
        "baseRefName": pr.get("baseRefName"),
        "headRefOid": pr.get("headRefOid"),
        "baseRefOid": pr.get("baseRefOid"),
        "requiredChecks": checks if checks is not None else raw_checks or [],
        "checkSummary": summary,
    }
    if query_error is not None:
        details["checkQueryError"] = query_error
    return details


def classify_check_gate(project: Path, pr: dict[str, Any]) -> dict[str, Any]:
    try:
        checks = required_checks(project, pr.get("number"))
    except PrFlowError as exc:
        checks = None
        query_error = {"reason": exc.reason, **exc.details}
    else:
        query_error = None

    raw_checks = query_error.get("requiredChecks") if query_error is not None else None
    if not isinstance(raw_checks, list):
        raw_checks = None
    state = classify_check_values(checks)
    if checks is None and query_error and query_error.get("fallbackToSummary") is True:
        summary_state = classify_check_summary(pr.get("statusCheckRollup"))
        if summary_state != CHECK_GATE_UNAVAILABLE:
            state = summary_state
    if state == CHECK_GATE_NOT_REPORTED and query_error is not None:
        query_error = {**query_error, "reason": "checks_not_reported"}
    return {"state": state, "details": check_gate_details(pr, checks, query_error, state, raw_checks)}


def check_gate_stop_state(gate: dict[str, Any], next_command: str | None = None) -> dict[str, Any] | None:
    state = gate.get("state")
    if state == CHECK_GATE_PASSED:
        return None
    status, message = CHECK_GATE_STOP_REASONS.get(state, ("DISPATCH_REQUIRED", "checks_unavailable"))
    details = dict(gate.get("details") or {})
    query_reason = (details.get("checkQueryError") or {}).get("reason")
    if state == CHECK_GATE_UNAVAILABLE and query_reason == "gh_auth_required":
        status, message = "DISPATCH_REQUIRED", "gh_auth_required"
    if state == CHECK_GATE_CANCELLED:
        details["checkStateReason"] = "checks_cancelled"
        details["nextAction"] = "Re-run the cancelled GitHub checks, then rerun the same PR Flow command."
    details["reason"] = message
    return stop_state(status, message, add_recovery_action(details, next_command))


def parse_pr_result(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    try:
        pr = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        details = command_failure_details("gh_pr_view_parse_failed", result)
        details["error"] = str(exc)
        raise PrFlowError("gh_pr_view_parse_failed", details) from exc
    if not isinstance(pr, dict):
        details = command_failure_details("gh_pr_view_parse_failed", result)
        raise PrFlowError("gh_pr_view_parse_failed", details)
    return pr


def gh_pr_not_found(result: subprocess.CompletedProcess[str]) -> bool:
    text = f"{result.stdout}\n{result.stderr}".lower()
    return "no pull request" in text or "no pull requests" in text


def gh_pr_merge_policy_blocked(result: subprocess.CompletedProcess[str]) -> bool:
    text = f"{result.stdout}\n{result.stderr}".lower()
    return "base branch policy prohibits the merge" in text


def auto_push_current_branch_if_needed(
    project: Path,
    config: dict[str, Any],
    next_command: str | None = None,
    before_push: Any | None = None,
    after_push: Any | None = None,
) -> dict[str, Any] | None:
    base_branch = base_branch_from_config(config)
    branch_result = git(project, "branch", "--show-current")
    if branch_result.returncode != 0 or not branch_result.stdout.strip():
        details = command_failure_details("git_current_branch_failed", branch_result)
        return stop_state("EXCEPTION_REQUIRED", details["reason"], details)
    branch = branch_result.stdout.strip()

    upstream_result = git(project, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream_result.returncode == 0:
        ahead_result = git(project, "rev-list", "--count", "@{u}..HEAD")
        if ahead_result.returncode != 0:
            details = command_failure_details("git_ahead_check_failed", ahead_result)
            details.update({"branch": branch, "baseBranch": base_branch, "upstream": upstream_result.stdout.strip()})
            return stop_state("EXCEPTION_REQUIRED", details["reason"], details)
        try:
            ahead_count = int(ahead_result.stdout.strip() or "0")
        except ValueError:
            details = {
                "reason": "git_ahead_check_invalid",
                "branch": branch,
                "baseBranch": base_branch,
                "upstream": upstream_result.stdout.strip(),
                "stdout": ahead_result.stdout,
            }
            return stop_state("EXCEPTION_REQUIRED", "git_ahead_check_invalid", details)
        behind_result = git(project, "rev-list", "--count", "HEAD..@{u}")
        if behind_result.returncode != 0:
            details = command_failure_details("git_behind_check_failed", behind_result)
            details.update(
                {
                    "branch": branch,
                    "baseBranch": base_branch,
                    "upstream": upstream_result.stdout.strip(),
                }
            )
            return stop_state("EXCEPTION_REQUIRED", details["reason"], details)
        try:
            behind_count = int(behind_result.stdout.strip() or "0")
        except ValueError:
            details = {
                "reason": "git_behind_check_invalid",
                "branch": branch,
                "baseBranch": base_branch,
                "upstream": upstream_result.stdout.strip(),
                "stdout": behind_result.stdout,
            }
            return stop_state("EXCEPTION_REQUIRED", "git_behind_check_invalid", details)
        if behind_count > 0:
            details = {
                "reason": "upstream_branch_diverged",
                "branch": branch,
                "baseBranch": base_branch,
                "upstream": upstream_result.stdout.strip(),
                "aheadCount": ahead_count,
                "behindCount": behind_count,
                "syncCommand": "git pull --rebase",
            }
            if next_command:
                details["nextCommand"] = next_command
            return stop_state("EXCEPTION_REQUIRED", "sync upstream before pushing", details)
        if ahead_count <= 0:
            return None
        push_args = ("push",)
        next_command = "git push"
    else:
        if branch == base_branch:
            return None
        remote = remote_for_base_branch(config, base_branch)
        push_args = ("push", "-u", remote, branch)
        next_command = f"git push -u {remote} {branch}"

    details = {"reason": "auto_push_required", "branch": branch, "baseBranch": base_branch, "nextCommand": next_command}
    if branch == base_branch:
        details["reason"] = "protected_branch_auto_push_blocked"
        return stop_state("EXCEPTION_REQUIRED", "protected_branch_auto_push_blocked", details)

    status_result = git(project, "status", "--porcelain")
    if status_result.returncode != 0:
        error_details = command_failure_details("git_status_failed", status_result)
        error_details.update(details)
        error_details["reason"] = "git_status_failed"
        return stop_state("EXCEPTION_REQUIRED", "git_status_failed", error_details)
    dirty_files = [line for line in status_result.stdout.splitlines() if line]
    if dirty_files:
        dirty_details = dict(details)
        dirty_details["reason"] = "worktree_dirty"
        dirty_details["dirtyFiles"] = dirty_files
        return stop_state("EXCEPTION_REQUIRED", "worktree_dirty", dirty_details)

    branch_rules_endpoint = f"repos/{{owner}}/{{repo}}/rules/branches/{quote(branch, safe='')}"
    rules_result = gh(project, "api", branch_rules_endpoint, "--jq", "length")
    if rules_result.returncode != 0:
        error_details = command_failure_details("gh_remote_branch_rules_lookup_failed", rules_result)
        if error_details["reason"] == "gh_auth_required":
            for key, value in details.items():
                if key not in {"reason", "nextCommand"}:
                    error_details[key] = value
            return stop_state(error_status("gh_auth_required"), "gh_auth_required", error_details)
        error_details.update(details)
        error_details["reason"] = "remote_branch_rules_lookup_failed"
        return stop_state("EXCEPTION_REQUIRED", "remote_branch_rules_lookup_failed", error_details)
    try:
        rule_count = int(rules_result.stdout.strip() or "0")
    except ValueError:
        invalid_details = dict(details)
        invalid_details["reason"] = "remote_branch_rules_lookup_invalid"
        invalid_details["stdout"] = rules_result.stdout
        return stop_state("EXCEPTION_REQUIRED", "remote_branch_rules_lookup_invalid", invalid_details)
    if rule_count > 0:
        protected_details = dict(details)
        protected_details["reason"] = "protected_branch_auto_push_blocked"
        protected_details["activeRules"] = rule_count
        return stop_state("EXCEPTION_REQUIRED", "protected_branch_auto_push_blocked", protected_details)

    if before_push is not None:
        before_push()
    push_result = git(project, *push_args)
    if push_result.returncode != 0:
        push_details = command_failure_details("git_push_failed", push_result)
        push_details.update(details)
        push_details["reason"] = "git_push_failed"
        return stop_state("PUSH_REQUIRED", "push current branch before continuing", push_details)
    if after_push is not None:
        after_push()
    return None


def find_pr(project: Path) -> dict[str, Any] | None:
    result, transient_category, retry_attempts = gh_pr_view(project, "pr", "view", "--json", PR_VIEW_FIELDS)
    if result.returncode != 0:
        if gh_pr_not_found(result):
            return None
        reason, details = pr_view_failure_details(result, transient_category, retry_attempts)
        raise PrFlowError(reason, details)
    pr = parse_pr_result(result)
    return pr if pr.get("state") == "OPEN" else None


def sync_pr(project: Path, pr: dict[str, Any]) -> dict[str, Any]:
    current = find_pr(project)
    if current is None:
        raise PrFlowError(
            "gh_pr_view_failed",
            {
                "reason": "gh_pr_view_failed",
                "pr": pr.get("number"),
                "headRefName": pr.get("headRefName"),
                "stderr": "PR disappeared during sync.",
            },
        )
    return current


def confirm_remote_branch_deleted(project: Path, remote: str, branch: str) -> None:
    result = git(project, "ls-remote", "--heads", remote, branch)
    if result.returncode != 0:
        details = command_failure_details("git_remote_delete_readback_failed", result)
        details.update({"remote": remote, "headRefName": branch})
        raise PrFlowError("git_remote_delete_readback_failed", details)
    if result.stdout.strip():
        raise PrFlowError(
            "git_remote_delete_readback_failed",
            {
                "reason": "git_remote_delete_readback_failed",
                "remote": remote,
                "headRefName": branch,
                "stdout": result.stdout.strip(),
            },
        )


def parse_worktrees(raw: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for field in raw.split("\0"):
        if not field:
            if current:
                records.append(current)
                current = {}
            continue
        key, separator, value = field.partition(" ")
        current[{"worktree": "path", "HEAD": "head"}.get(key, key)] = value if separator else True
    if current:
        records.append(current)
    return records


def list_worktrees(project: Path) -> list[dict[str, Any]]:
    result = require_git_success(project, "git_worktree_list_failed", "worktree", "list", "--porcelain", "-z")
    return parse_worktrees(result.stdout)


def normalized_path(path: str | Path) -> str:
    resolved = str(Path(path).resolve())
    return os.path.normcase(resolved) if os.name == "nt" else resolved


def lexical_path(path: str | Path) -> str:
    return os.path.normcase(
        os.path.normpath(os.path.abspath(os.path.expanduser(os.fspath(path))))
    )


def cwd_relative_to_worktree_root(cwd: Path, root: str | Path) -> Path | None:
    for cwd_key, root_key in (
        (lexical_path(cwd), lexical_path(root)),
        (normalized_path(cwd), normalized_path(root)),
    ):
        try:
            if os.path.commonpath([cwd_key, root_key]) == root_key:
                return Path(os.path.relpath(cwd_key, root_key))
        except ValueError:
            continue
    return None


def find_orca_worktree_id(project: Path, target: Path) -> str | None:
    result = orca(project, "worktree", "ps", "--json")
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout)
        worktrees = payload["result"]["worktrees"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return None
    if not isinstance(worktrees, list):
        return None
    target_key = normalized_path(target)
    for item in worktrees:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        if normalized_path(item["path"]) != target_key:
            continue
        worktree_id = item.get("worktreeId")
        return worktree_id if isinstance(worktree_id, str) and worktree_id else None
    return None


def remove_worktree(project: Path, target: Path) -> None:
    worktrees = list_worktrees(project)
    target_key = normalized_path(target)
    if not worktrees:
        raise PrFlowError("main_worktree_removal_forbidden", {"reason": "main_worktree_removal_forbidden"})
    target_registration = next(
        (item for item in worktrees if normalized_path(item["path"]) == target_key),
        None,
    )
    if target_registration is None:
        raise PrFlowError(
            "worktree_not_registered",
            {"reason": "worktree_not_registered", "targetPath": str(target)},
        )
    if normalized_path(worktrees[0]["path"]) == target_key:
        raise PrFlowError("main_worktree_removal_forbidden", {"reason": "main_worktree_removal_forbidden"})
    dirty = require_git_success(target, "git_status_failed", "status", "--short").stdout.strip()
    if dirty:
        raise PrFlowError("dirty_worktree", {"reason": "dirty_worktree", "dirty": dirty})
    controller = Path(worktrees[0]["path"])
    orca_worktree_id = find_orca_worktree_id(controller, target)
    if orca_worktree_id:
        result = orca(controller, "worktree", "rm", "--worktree", f"id:{orca_worktree_id}", "--json")
        if result.returncode != 0:
            raise PrFlowError(
                "orca_worktree_remove_failed",
                command_failure_details("orca_worktree_remove_failed", result),
            )
    else:
        remove_options = ("-c", "core.longpaths=true") if os.name == "nt" else ()
        require_git_success(
            controller,
            "git_worktree_remove_failed",
            *remove_options,
            "worktree",
            "remove",
            str(target.resolve()),
        )
    if any(normalized_path(item["path"]) == target_key for item in list_worktrees(controller)):
        raise PrFlowError(
            "git_worktree_remove_failed",
            {
                "reason": "git_worktree_remove_failed",
                "targetPath": str(target),
                "registrationRemoved": False,
            },
        )
    if not os.path.lexists(target):
        return
    try:
        shutil.rmtree(target)
    except (OSError, shutil.Error) as exc:
        raise physical_worktree_remove_error(controller, target, str(exc)) from exc
    if os.path.lexists(target):
        raise physical_worktree_remove_error(controller, target, "target directory still exists after removal")


def gh_with_body_file(project: Path, args: Sequence[str], body: str) -> subprocess.CompletedProcess[str]:
    body_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as body_file:
            body_file.write(body)
            body_path = Path(body_file.name)
        return gh(project, *args, "--body-file", str(body_path))
    finally:
        if body_path is not None:
            body_path.unlink(missing_ok=True)


def create_pr(
    project: Path,
    config: dict[str, Any],
    body: str | None = None,
    next_command: str | None = None,
) -> dict[str, Any]:
    args = ("pr", "create", "--base", base_branch_from_config(config), "--fill")
    result = gh_with_body_file(project, args, body) if body is not None else gh(project, *args)
    if result.returncode != 0:
        details = command_failure_details("gh_pr_create_failed", result)
        raise PrFlowError("gh_pr_create_failed", details)
    try:
        pr = find_pr(project)
    except PrFlowError as exc:
        if exc.reason in {"gh_pr_view_failed", "gh_pr_view_transient_failed"}:
            details = post_create_pr_view_details(exc.details, next_command)
            raise PrFlowError("gh_pr_view_transient_failed", details) from exc
        raise
    if pr is None:
        details = {"reason": "gh_pr_view_transient_failed"}
        raise PrFlowError("gh_pr_view_transient_failed", post_create_pr_view_details(details, next_command))
    return pr


def pr_number_for_command(pr: dict[str, Any]) -> str:
    pr_number = pr.get("number")
    if isinstance(pr_number, bool) or not isinstance(pr_number, (int, str)) or str(pr_number) == "":
        raise PrFlowError(
            "invalid_pr_number",
            {
                "reason": "invalid_pr_number",
                "pr": pr_number,
            },
        )
    return str(pr_number)


def update_pr_body(project: Path, pr: dict[str, Any], body: str) -> None:
    pr_number = pr_number_for_command(pr)
    result = gh_with_body_file(project, ("pr", "edit", pr_number), body)
    if result.returncode != 0:
        details = command_failure_details("gh_pr_edit_failed", result)
        details["pr"] = pr_number
        raise PrFlowError("gh_pr_edit_failed", details)


def closing_references_for_fixes(fixes: Sequence[str]) -> list[str]:
    return [f"Fixes #{issue}" for issue in fixes]


def has_closing_reference(body: str, issue: str) -> bool:
    issue_ref = re.escape(str(issue))
    return re.search(rf"(?:^|[^\w#])Fixes\s+#{issue_ref}(?![\w-])", body, re.IGNORECASE) is not None


def append_closing_references(body: str, missing_references: Sequence[str]) -> str:
    text = body.rstrip()
    references = "\n".join(missing_references)
    if "## Closing References" in text:
        return f"{text}\n{references}\n"
    return f"{text}\n\n## Closing References\n\n{references}\n"


def reconcile_existing_pr_body(project: Path, pr: dict[str, Any], body: str, fixes: Sequence[str]) -> None:
    if not strip_html_comments(pr.get("body")):
        update_pr_body(project, pr, body)
        return
    if fixes:
        existing_body = pr.get("body") if isinstance(pr.get("body"), str) else ""
        missing_references = [
            reference for issue, reference in zip(fixes, closing_references_for_fixes(fixes))
            if not has_closing_reference(existing_body, str(issue))
        ]
        if missing_references:
            update_pr_body(project, pr, append_closing_references(existing_body, missing_references))


def view_pr_for_cleanup(project: Path, pr_number: str) -> dict[str, Any]:
    fields = "number,state,headRefName,baseRefName,headRepositoryOwner"
    next_command = command_next_command("cleanup", project, argparse.Namespace(pr=pr_number))
    result, transient_category, retry_attempts = gh_pr_view(project, "pr", "view", pr_number, "--json", fields)
    if result.returncode != 0:
        reason, details = pr_view_failure_details(
            result,
            transient_category,
            retry_attempts,
            pr=pr_number,
            next_command=next_command,
        )
        raise PrFlowError(reason, details)
    return parse_pr_result(result)


def require_git_success(project: Path, reason: str, *args: str) -> subprocess.CompletedProcess[str]:
    result = git(project, *args)
    if result.returncode != 0:
        details = command_failure_details(reason, result)
        details["gitArgs"] = list(args)
        raise PrFlowError(reason, details)
    return result


def head_oid(project: Path) -> str:
    return require_git_success(project, "git_head_oid_failed", "rev-parse", "HEAD").stdout.strip()


def merge_pr(project: Path, config: dict[str, Any], pr: dict[str, Any]) -> dict[str, Any] | None:
    pr_number = pr.get("number")
    if isinstance(pr_number, bool) or not isinstance(pr_number, (int, str)) or str(pr_number) == "":
        raise PrFlowError(
            "invalid_pr_number",
            {
                "reason": "invalid_pr_number",
                "pr": pr_number,
            },
        )

    expected_head_oid = pr.get("headRefOid")
    if not isinstance(expected_head_oid, str) or not expected_head_oid:
        raise PrFlowError(
            "missing_head_ref_oid",
            {
                "reason": "missing_head_ref_oid",
                "pr": pr_number,
                "headRefName": pr.get("headRefName"),
            },
        )

    strategy_flag = merge_strategy_flag(config)
    current_head_oid = head_oid(project)
    if current_head_oid != expected_head_oid:
        raise PrFlowError(
            "head_moved",
            {
                "reason": "head_moved",
                "pr": pr_number,
                "headRefName": pr.get("headRefName"),
                "headRefOid": expected_head_oid,
                "currentHeadOid": current_head_oid,
            },
        )

    merge_args = ["pr", "merge", str(pr_number), strategy_flag, "--match-head-commit", current_head_oid]
    result = gh(project, *merge_args)
    if result.returncode != 0:
        details = command_failure_details("gh_pr_merge_failed", result)
        details.update(
            {
                "pr": pr_number,
                "headRefName": pr.get("headRefName"),
                "headRefOid": expected_head_oid,
                "mergeStrategy": defaults_from_config(config).get("mergeStrategy", "merge"),
            }
        )
        if gh_pr_merge_policy_blocked(result):
            details["reason"] = "ruleset_merge_blocking"
            raise PrFlowError("ruleset_merge_blocking", add_recovery_action(details))
        raise PrFlowError("gh_pr_merge_failed", details)
    return None


def require_cleanup_pr_fields(pr: dict[str, Any]) -> tuple[str, str]:
    head_ref = pr.get("headRefName")
    base_ref = pr.get("baseRefName")
    if not isinstance(head_ref, str) or not head_ref or not isinstance(base_ref, str) or not base_ref:
        raise PrFlowError(
            "invalid_pr_branch",
            {
                "reason": "invalid_pr_branch",
                "pr": pr.get("number"),
                "headRefName": head_ref,
                "baseRefName": base_ref,
            },
        )
    return head_ref, base_ref


def observation_commit_error(error: PrFlowError, original: dict[str, Any], current: dict[str, Any]) -> PrFlowError:
    details = dict(error.details)
    details.setdefault("pr", original.get("number"))
    details.setdefault("headRefName", current.get("headRefName"))
    details.setdefault("baseRefName", current.get("baseRefName"))
    details.setdefault("headRefOid", original.get("headRefOid"))
    details.setdefault("baseRefOid", original.get("baseRefOid"))
    details["observedHeadRefOid"] = current.get("headRefOid")
    details["observedBaseRefOid"] = current.get("baseRefOid")
    details["checkSummary"] = current.get("statusCheckRollup")
    details.setdefault("requiredChecks", [])
    return PrFlowError(error.reason, details)


def classify_expected_check_gate(
    project: Path,
    pr: dict[str, Any],
    expected_head_oid: str | None,
) -> dict[str, Any]:
    if expected_head_oid is None:
        return classify_check_gate(project, pr)
    if pr.get("headRefOid") != expected_head_oid:
        details = check_gate_details(pr, None, None, CHECK_GATE_HEAD_NOT_CONVERGED)
        details["observedHeadRefOid"] = pr.get("headRefOid")
        details["headRefOid"] = expected_head_oid
        details["expectedHeadOid"] = expected_head_oid
        return {"state": CHECK_GATE_HEAD_NOT_CONVERGED, "details": details, "prSnapshot": pr}

    gate = classify_check_gate(project, pr)
    confirmed = sync_pr(project, pr)
    require_same_pr_commits(pr, confirmed)
    if confirmed.get("headRefOid") != expected_head_oid:
        raise PrFlowError(
            "head_moved",
            {
                "reason": "head_moved",
                "pr": pr.get("number"),
                "headRefOid": expected_head_oid,
                "currentHeadOid": confirmed.get("headRefOid"),
            },
        )
    return {**gate, "prSnapshot": confirmed}


def observe_check_gate(
    project: Path,
    initial_pr: dict[str, Any],
    wait_config: dict[str, Any],
    mode: str,
    expected_head_oid: str | None = None,
) -> dict[str, Any]:
    timeout_seconds = int(wait_config.get("timeoutSeconds", 600))
    poll_seconds = int(wait_config.get("pollSeconds", 15))
    started_at = time.monotonic()
    current = initial_pr

    while True:
        gate = classify_expected_check_gate(project, current, expected_head_oid)
        current = gate.get("prSnapshot", current)
        state = gate.get("state")
        if mode == CHECK_OBSERVATION_ONCE or state not in {
            CHECK_GATE_HEAD_NOT_CONVERGED,
            CHECK_GATE_NOT_REPORTED,
            CHECK_GATE_PENDING,
        }:
            return {**gate, "prSnapshot": current}

        elapsed = time.monotonic() - started_at
        if state == CHECK_GATE_HEAD_NOT_CONVERGED:
            remaining = timeout_seconds - elapsed
            if timeout_seconds <= 0 or remaining <= 0:
                return {**gate, "prSnapshot": current}
            interval = min(max(poll_seconds, 1), INITIAL_CHECK_POLL_SECONDS, remaining)
        elif state == CHECK_GATE_NOT_REPORTED:
            remaining = min(INITIAL_CHECK_WINDOW_SECONDS - elapsed, timeout_seconds - elapsed)
            if timeout_seconds <= 0 or remaining <= 0:
                return {**gate, "prSnapshot": current}
            interval = min(max(poll_seconds, 1), INITIAL_CHECK_POLL_SECONDS, remaining)
        else:
            remaining = timeout_seconds - elapsed
            if timeout_seconds <= 0 or remaining <= 0:
                return {**gate, "prSnapshot": current}
            interval = min(max(poll_seconds, 1), remaining)

        time.sleep(interval)
        updated = sync_pr(project, current)
        if expected_head_oid is None:
            try:
                require_same_pr_commits(initial_pr, updated)
            except PrFlowError as exc:
                raise observation_commit_error(exc, initial_pr, updated) from exc
        else:
            if updated.get("baseRefOid") != initial_pr.get("baseRefOid"):
                try:
                    require_same_pr_commits(initial_pr, updated)
                except PrFlowError as exc:
                    raise observation_commit_error(exc, initial_pr, updated) from exc
            observed_head = updated.get("headRefOid")
            if observed_head not in {initial_pr.get("headRefOid"), expected_head_oid}:
                raise observation_commit_error(
                    PrFlowError(
                        "head_moved",
                        {
                            "reason": "head_moved",
                            "pr": initial_pr.get("number"),
                            "headRefOid": expected_head_oid,
                            "currentHeadOid": observed_head,
                        },
                    ),
                    initial_pr,
                    updated,
                )
        current = updated


def require_same_pr_commits(original: dict[str, Any], current: dict[str, Any]) -> None:
    if current.get("headRefOid") != original.get("headRefOid"):
        raise PrFlowError(
            "head_moved",
            {
                "reason": "head_moved",
                "pr": original.get("number"),
                "headRefOid": original.get("headRefOid"),
                "currentHeadOid": current.get("headRefOid"),
            },
        )
    if current.get("baseRefOid") != original.get("baseRefOid"):
        raise PrFlowError(
            "base_outdated",
            {
                "reason": "base_outdated",
                "pr": original.get("number"),
                "baseRefOid": original.get("baseRefOid"),
                "currentBaseRefOid": current.get("baseRefOid"),
            },
        )


def ruleset_retry_failure_details(
    original: dict[str, Any],
    retry: dict[str, Any],
    retry_attempts: int,
    next_command: str | None = None,
) -> dict[str, Any]:
    details = dict(retry)
    details["reason"] = "ruleset_merge_blocking"
    details["retryDetails"] = dict(retry)
    details["retryAttempts"] = retry_attempts
    for key in ("returncode", "stdout", "stderr"):
        if key in original:
            details[key] = original[key]
    return add_recovery_action(details, next_command)


def revalidate_merge_gates(
    project: Path,
    config: dict[str, Any],
    original_pr: dict[str, Any],
    *,
    skip_review_gate: bool,
    next_command: str | None,
    expected_head_oid: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    current = sync_pr(project, original_pr)
    require_same_pr_commits(original_pr, current)
    gate = observe_check_gate(
        project,
        current,
        wait_config_from_config(config),
        CHECK_OBSERVATION_ONCE,
        expected_head_oid,
    )
    check_stop = check_gate_stop_state(gate, next_command)
    current = gate["prSnapshot"]
    if check_stop is not None:
        return current, check_stop
    current = sync_pr(project, current)
    require_same_pr_commits(original_pr, current)
    if not skip_review_gate:
        review_stop = check_review_gate(project, config, current)
        if review_stop is not None:
            return current, review_stop
    return current, None


def retry_merge_after_ruleset_block(
    project: Path,
    config: dict[str, Any],
    pr: dict[str, Any],
    merge_details: dict[str, Any],
    *,
    skip_review_gate: bool = False,
    next_command: str | None = None,
    expected_head_oid: str | None = None,
) -> dict[str, Any] | None:
    started_at = time.monotonic()
    retry_attempts = 0
    last_merge_details = merge_details
    wait_config = wait_config_from_config(config)
    poll_seconds = max(int(wait_config.get("pollSeconds", 15)), 1)

    while True:
        if retry_attempts:
            remaining = RULESET_MERGE_WINDOW_SECONDS - (time.monotonic() - started_at)
            if remaining <= 0:
                raise PrFlowError(
                    "ruleset_merge_blocking",
                    ruleset_retry_failure_details(merge_details, last_merge_details, retry_attempts, next_command),
                )
            time.sleep(min(poll_seconds, remaining))
            if time.monotonic() - started_at >= RULESET_MERGE_WINDOW_SECONDS:
                raise PrFlowError(
                    "ruleset_merge_blocking",
                    ruleset_retry_failure_details(merge_details, last_merge_details, retry_attempts, next_command),
                )

        current, gate_stop = revalidate_merge_gates(
            project,
            config,
            pr,
            skip_review_gate=skip_review_gate,
            next_command=next_command,
            expected_head_oid=expected_head_oid,
        )
        if gate_stop is not None:
            return gate_stop

        try:
            merge_pr(project, config, current)
        except PrFlowError as exc:
            if exc.reason != "ruleset_merge_blocking":
                raise
            retry_attempts += 1
            last_merge_details = exc.details
            if time.monotonic() - started_at >= RULESET_MERGE_WINDOW_SECONDS:
                raise PrFlowError(
                    "ruleset_merge_blocking",
                    ruleset_retry_failure_details(merge_details, last_merge_details, retry_attempts, next_command),
                ) from exc
            continue
        return None


def review_gate_mode(config: dict[str, Any]) -> Any:
    review_gate = review_gate_config(config)
    return review_gate["mode"] if "mode" in review_gate else "github"


def github_review_is_blocking(pr: dict[str, Any]) -> bool:
    return pr.get("reviewDecision") in BLOCKING_REVIEW_DECISIONS


def check_review_gate(project: Path, config: dict[str, Any], pr: dict[str, Any]) -> dict[str, Any] | None:
    mode = review_gate_mode(config)
    details = {
        "reason": "review_gate_blocking",
        "reviewGateMode": mode,
        "reviewDecision": pr.get("reviewDecision"),
        "pr": pr.get("number"),
        "headRefName": pr.get("headRefName"),
        "baseRefName": pr.get("baseRefName"),
    }
    if mode == "skip":
        return None
    if mode != "github":
        details["reason"] = "unknown_review_gate_mode"
        return stop_state("EXCEPTION_REQUIRED", "unknown_review_gate_mode", details)

    if github_review_is_blocking(pr):
        return stop_state("REPLY_OR_FIX_REQUIRED", "review_gate_blocking", details)

    return None


def run_init(args: argparse.Namespace) -> int:
    project = resolve_project(args.project)
    pr_flow_dir = project / ".pr-flow"

    if args.config is None:
        print("status: confirmed_config_required")
        if getattr(args, "base_branch", None):
            print("confirmed config required: --base-branch no longer generates defaults")
        print("confirmed config required: use pr-flow-init Skill to create YAML with defaults and branches, then pass --config <path>")
        return 2

    config, issues = load_config_path_for_validation(args.config)
    if not issues:
        issues = validate_config(config, args.project)
    if validation_has_errors(issues):
        print("status: validation_failed")
        for issue in issues:
            print(f"{issue['level']}: {issue['message']}")
        return 1

    try:
        identities = toolchain_identities(project)
    except PrFlowError as exc:
        print(f"status: {exc.reason}")
        next_action = exc.details.get("nextAction")
        if isinstance(next_action, str) and next_action:
            print(f"nextAction: {next_action}")
        return 1

    config_text = yaml.safe_dump(config, allow_unicode=True, sort_keys=False)
    pr_flow_dir.mkdir(parents=True, exist_ok=True)
    (pr_flow_dir / "config.yaml").write_text(config_text, encoding="utf-8")
    write_text_if_missing(pr_flow_dir / "pr-template.md", PR_TEMPLATE)
    write_text_if_missing(pr_flow_dir / ".gitignore", PR_FLOW_GITIGNORE)
    for path, text in toolchain_changes(project, identities).items():
        target = project / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    print("status: initialized")
    for issue in issues:
        if issue["level"] == "warning":
            print(f"warning: {issue['message']}")
        elif issue["level"] == "remote task":
            print(f"GitHub remote task: {issue['message']}")
    return 0


def run_validate(args: argparse.Namespace) -> int:
    config, issues = load_config_path_for_validation(args.config)
    if not issues:
        issues = validate_config(config, args.project)
    if validation_has_errors(issues):
        print("status: validation_failed")
    else:
        print("status: validation_passed")
    for issue in issues:
        print(f"{issue['level']}: {issue['message']}")
    return 1 if validation_has_errors(issues) else 0


def run_diagnose(args: argparse.Namespace) -> int:
    project = resolve_project(args.project)
    try:
        config = load_config(project)
    except FileNotFoundError:
        details = {"reason": "missing_config", "path": ".pr-flow/config.yaml"}
        return stop(project, args.command, "EXCEPTION_REQUIRED", "missing_config", details)

    if not (project / TOOLCHAIN_PATH).exists():
        print("upgrade available: rerun pr-flow-init to record the managed toolchain")
    base_branch = base_branch_from_config(config)
    branch_result = git(project, "branch", "--show-current")
    if branch_result.returncode != 0 or not branch_result.stdout.strip():
        details = command_failure_details("git_current_branch_failed", branch_result)
        return stop(project, args.command, "EXCEPTION_REQUIRED", details["reason"], details)
    branch = branch_result.stdout.strip()

    upstream_result = git(project, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    upstream = upstream_result.stdout.strip() if upstream_result.returncode == 0 else ""

    status_result = git(project, "status", "--short")
    if status_result.returncode != 0:
        details = command_failure_details("git_status_failed", status_result)
        details["branch"] = branch
        details["baseBranch"] = base_branch
        details["upstream"] = upstream
        return stop(project, args.command, "EXCEPTION_REQUIRED", details["reason"], details)
    dirty = status_result.stdout.strip()

    try:
        require_current_base(
            project,
            config,
            base_branch,
            head_oid(project),
            command_next_command(args.command, project),
        )
    except PrFlowError as exc:
        return stop(project, args.command, error_status(exc.reason), exc.reason, exc.details)

    if upstream_result.returncode != 0 and branch != base_branch:
        details = command_failure_details("missing_upstream", upstream_result)
        details.update(
            {
                "branch": branch,
                "baseBranch": base_branch,
                "upstream": "",
                "dirty": dirty,
                "reason": "missing_upstream",
                "nextCommand": pr_body_next_command(
                    "complete",
                    project,
                    argparse.Namespace(summary="", scope="", fixes=[]),
                ),
                "optionalFixesArg": "--fixes 98",
            }
        )
        return stop(project, args.command, "DISPATCH_REQUIRED", "missing_upstream", details)

    pr_result, transient_category, retry_attempts = gh_pr_view(project, "pr", "view", "--json", PR_VIEW_FIELDS)
    gh_details: dict[str, Any] = {
        "branch": branch,
        "baseBranch": base_branch,
        "upstream": upstream,
        "dirty": dirty,
    }
    if pr_result.returncode != 0:
        reason, failure_details = pr_view_failure_details(
            pr_result,
            transient_category,
            retry_attempts,
            next_command=command_next_command(args.command, project),
        )
        gh_details.update(failure_details)
        if not transient_category and gh_pr_not_found(pr_result) and branch != base_branch:
            gh_details["reason"] = "pr_missing"
            gh_details["nextCommand"] = pr_body_next_command(
                "complete",
                project,
                argparse.Namespace(summary="", scope="", fixes=[]),
            )
            gh_details["optionalFixesArg"] = "--fixes 98"
            return stop(project, args.command, "DISPATCH_REQUIRED", "pr_missing", gh_details)
        return stop(project, args.command, error_status(reason), reason, gh_details)

    try:
        pr = json.loads(pr_result.stdout)
    except json.JSONDecodeError as exc:
        gh_details.update({"reason": "gh_pr_view_parse_failed", "error": str(exc), "stdout": pr_result.stdout.strip()})
        return stop(project, args.command, "EXCEPTION_REQUIRED", "gh_pr_view_parse_failed", gh_details)
    if not isinstance(pr, dict):
        gh_details.update({"reason": "gh_pr_view_parse_failed", "stdout": pr_result.stdout.strip()})
        return stop(project, args.command, "EXCEPTION_REQUIRED", "gh_pr_view_parse_failed", gh_details)

    gh_details.update(
        {
            "reason": "pr_state",
            "pr": pr.get("number"),
            "reviewDecision": pr.get("reviewDecision"),
            "mergeStateStatus": pr.get("mergeStateStatus"),
            "isDraft": pr.get("isDraft"),
            "headRefName": pr.get("headRefName"),
            "baseRefName": pr.get("baseRefName"),
            "headRefOid": pr.get("headRefOid"),
            "baseRefOid": pr.get("baseRefOid"),
        }
    )
    if not strip_html_comments(pr.get("body")):
        gh_details["reason"] = "pr_body_required"
        gh_details["nextCommand"] = pr_body_next_command(
            "complete",
            project,
            argparse.Namespace(summary="", scope="", fixes=[]),
        )
        gh_details["optionalFixesArg"] = "--fixes 98"
        return stop(project, args.command, "EXCEPTION_REQUIRED", "pr_body_required", gh_details)
    gate = observe_check_gate(project, pr, {}, CHECK_OBSERVATION_ONCE)
    gh_details.update(gate.get("details") or {})
    gate_stop = check_gate_stop_state(gate, command_next_command(args.command, project))
    if gate_stop is not None:
        gate_stop["details"] = {**gh_details, **gate_stop["details"]}
        return stop_from_state(project, args.command, gate_stop)
    if pr.get("reviewDecision") in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
        gh_details["reason"] = "checks_or_review_blocking"
        return stop(
            project,
            args.command,
            "REPLY_OR_FIX_REQUIRED",
            "checks_or_review_blocking",
            add_recovery_action(gh_details, command_next_command(args.command, project)),
        )
    if pr.get("isDraft") is True:
        gh_details["reason"] = "pr_is_draft"
        gh_details["nextCommand"] = "gh pr ready"
        return stop(project, args.command, "DISPATCH_REQUIRED", "pr_is_draft", gh_details)

    gh_details["reason"] = "ready_to_complete"
    gh_details["nextCommand"] = pr_body_next_command(
        "complete",
        project,
        argparse.Namespace(summary="", scope="", fixes=[]),
    )
    gh_details["optionalFixesArg"] = "--fixes 98"
    write_status(project, args.command, "ready", gh_details)
    print("status: ready")
    print("ready_to_complete")
    return 0


def toolchain_upgrade_available(project: Path) -> bool:
    return not (project / TOOLCHAIN_PATH).exists()


def run_lifecycle(
    project: Path,
    config: dict[str, Any],
    command: str,
    *,
    skip_review_gate: bool = False,
    before_checks: Any | None = None,
    pr_body: str | None = None,
    fixes: Sequence[str] = (),
    next_command: str | None = None,
    remove_worktree_after: bool = False,
) -> int:
    try:
        if toolchain_upgrade_available(project):
            print("upgrade available: rerun pr-flow-init to record the managed toolchain")
        else:
            sync_toolchain(project)
        pr = find_pr(project)
        existing_pr = pr is not None
        base_oid: str | None = None

        def check_base() -> None:
            nonlocal base_oid
            if base_oid is not None:
                return
            source_oid = pr.get("headRefOid") if pr is not None else None
            if not isinstance(source_oid, str) or not source_oid:
                if existing_pr:
                    raise PrFlowError(
                        "missing_head_ref_oid",
                        {"reason": "missing_head_ref_oid", "pr": pr.get("number"), "headRefName": pr.get("headRefName")},
                    )
                source_oid = head_oid(project)
            base_oid = require_current_base(
                project,
                config,
                base_branch_from_config(config),
                source_oid,
                next_command,
            )

        expected_head_oid: str | None = None

        def remember_pushed_head() -> None:
            nonlocal expected_head_oid
            expected_head_oid = head_oid(project)

        if command in {"complete", "tweak"}:
            push_stop = auto_push_current_branch_if_needed(
                project,
                config,
                next_command,
                check_base,
                remember_pushed_head,
            )
            if push_stop is not None:
                return stop_from_state(project, command, push_stop)
        check_base()
        if pr is None:
            pr = create_pr(project, config, pr_body, next_command)
        initial_pr = pr
        refreshed_pr = sync_pr(project, initial_pr)
        if expected_head_oid is None:
            try:
                require_same_pr_commits(initial_pr, refreshed_pr)
            except PrFlowError as exc:
                raise observation_commit_error(exc, initial_pr, refreshed_pr) from exc
        elif refreshed_pr.get("headRefOid") not in {initial_pr.get("headRefOid"), expected_head_oid}:
            raise observation_commit_error(
                PrFlowError(
                    "head_moved",
                    {
                        "reason": "head_moved",
                        "pr": initial_pr.get("number"),
                        "headRefOid": expected_head_oid,
                        "currentHeadOid": refreshed_pr.get("headRefOid"),
                    },
                ),
                initial_pr,
                refreshed_pr,
            )
        pr = refreshed_pr
        if pr_body is not None and existing_pr:
            reconcile_existing_pr_body(project, pr, pr_body, fixes)
        if before_checks is not None:
            before_checks(pr)
    except PrFlowError as exc:
        return stop(project, command, error_status(exc.reason), exc.reason, add_default_next_command(exc.details, next_command))

    try:
        gate = observe_check_gate(
            project,
            pr,
            wait_config_from_config(config),
            CHECK_OBSERVATION_WAIT,
            expected_head_oid,
        )
    except PrFlowError as exc:
        return stop(project, command, error_status(exc.reason), exc.reason, add_default_next_command(exc.details, next_command))
    check_stop = check_gate_stop_state(gate, next_command)
    if check_stop is not None:
        return stop_from_state(project, command, check_stop)
    pr = gate["prSnapshot"]

    try:
        pr, gate_stop = revalidate_merge_gates(
            project,
            config,
            pr,
            skip_review_gate=skip_review_gate,
            next_command=next_command,
            expected_head_oid=expected_head_oid,
        )
    except PrFlowError as exc:
        return stop(project, command, error_status(exc.reason), exc.reason, add_default_next_command(exc.details, next_command))
    if gate_stop is not None:
        return stop_from_state(project, command, gate_stop)

    current_branch = require_git_success(project, "git_current_branch_failed", "branch", "--show-current").stdout.strip()
    head_ref = pr.get("headRefName")
    if current_branch != head_ref:
        details = {
            "reason": "current_branch_mismatch",
            "currentBranch": current_branch,
            "headRefName": head_ref,
            "pr": pr.get("number"),
        }
        return stop(project, command, "EXCEPTION_REQUIRED", "current_branch_mismatch", details)

    try:
        merge_pr(project, config, pr)
    except PrFlowError as exc:
        if exc.reason == "ruleset_merge_blocking":
            try:
                recovery_stop = retry_merge_after_ruleset_block(
                    project,
                    config,
                    pr,
                    exc.details,
                    skip_review_gate=skip_review_gate,
                    next_command=next_command,
                    expected_head_oid=expected_head_oid,
                )
            except PrFlowError as recovery_exc:
                return stop(
                    project,
                    command,
                    error_status(recovery_exc.reason),
                    recovery_exc.reason,
                    add_default_next_command(recovery_exc.details, next_command),
                )
            if recovery_stop is not None:
                return stop_from_state(project, command, recovery_stop)
        else:
            return stop(
                project,
                command,
                error_status(exc.reason),
                exc.reason,
                add_default_next_command(exc.details, next_command),
            )

    print("status: merge_complete")
    print(f"pr: {pr_number_for_command(pr)}")
    cleanup_args = argparse.Namespace(
        command="cleanup",
        project=project,
        pr=str(pr.get("number")),
        remove_worktree=remove_worktree_after,
    )
    return run_cleanup(cleanup_args)


def add_cleanup_recovery(details: dict[str, Any], pr_number: str | None = None) -> dict[str, Any]:
    if details.get("reason") == "physical_worktree_remove_failed":
        details.setdefault("recovery", details.get("nextAction", "Remove the residual directory externally."))
        return details
    recovery_pr = str(details.get("pr") or pr_number or "<number>")
    details.setdefault(
        "recovery",
        f"Resolve the reported condition, then rerun `pr-flow-cleanup --project . --pr {recovery_pr}`.",
    )
    return details


def run_complete(args: argparse.Namespace) -> int:
    project = resolve_project(args.project)
    try:
        config = load_config(project)
        summary, scope, fixes = require_pr_body_args(project, args.command, args)
        body = render_pr_body(project, config, summary, scope, fixes)
    except FileNotFoundError:
        details = {"reason": "missing_config", "path": ".pr-flow/config.yaml"}
        return stop(project, args.command, "EXCEPTION_REQUIRED", "missing_config", details)
    except PrFlowError as exc:
        return stop(project, args.command, error_status(exc.reason), exc.reason, add_recovery_action(exc.details))
    return run_lifecycle(
        project,
        config,
        args.command,
        pr_body=body,
        fixes=fixes,
        next_command=pr_body_next_command(args.command, project, args),
        remove_worktree_after=getattr(args, "remove_worktree", False),
    )


def run_tweak(args: argparse.Namespace) -> int:
    project = resolve_project(args.project)
    try:
        config = load_config(project)
        summary, scope, fixes = require_pr_body_args(project, args.command, args)
        body = render_pr_body(project, config, summary, scope, fixes)
    except FileNotFoundError:
        details = {"reason": "missing_config", "path": ".pr-flow/config.yaml"}
        return stop(project, args.command, "EXCEPTION_REQUIRED", "missing_config", details)
    except PrFlowError as exc:
        return stop(project, args.command, error_status(exc.reason), exc.reason, add_recovery_action(exc.details))

    return run_lifecycle(
        project,
        config,
        args.command,
        skip_review_gate=True,
        pr_body=body,
        fixes=fixes,
        next_command=pr_body_next_command(args.command, project, args),
        remove_worktree_after=getattr(args, "remove_worktree", False),
    )


def run_hotfix_verify_command(project: Path, command: str) -> subprocess.CompletedProcess[str]:
    try:
        command_args = split_hotfix_verify_command(command)
    except ValueError as exc:
        raise PrFlowError(
            "hotfix_verify_command_parse_failed",
            {
                "reason": "hotfix_verify_command_parse_failed",
                "command": command,
                "error": str(exc),
            },
        ) from exc
    if not command_args:
        raise PrFlowError("hotfix_verify_command_missing", {"reason": "hotfix_verify_command_missing"})
    requires_full_report = (
        command_args[:2] == ["build-and-verify", "verify"] and "--full" in command_args[2:]
    )
    subprocess_options: dict[str, Any] = {}
    if command_args[0] in TOOLCHAIN_TOOLS and "PR_FLOW_TOOL_COMMANDS" in os.environ:
        is_build_and_verify = command_args[0] == "build-and-verify"
        command_args = [*tool_command(command_args[0]), *command_args[1:]]
        if is_build_and_verify:
            child_environment = os.environ.copy()
            child_environment.pop("PR_FLOW_TOOL_COMMANDS")
            subprocess_options["env"] = child_environment
    if os.name == "nt" and not ntpath.dirname(command_args[0]):
        command_args[0] = shutil.which(command_args[0]) or command_args[0]

    try:
        result = subprocess.run(
            command_args,
            cwd=project,
            check=False,
            text=True,
            capture_output=True,
            shell=False,
            **subprocess_options,
        )
    except FileNotFoundError as exc:
        raise PrFlowError(
            "hotfix_verify_failed",
            {
                "reason": "hotfix_verify_failed",
                "command": command,
                "returncode": 127,
                "stdout": "",
                "stderr": str(exc),
            },
        ) from exc

    full_report: dict[str, str] = {}
    if requires_full_report:
        for line in result.stdout.splitlines():
            key, separator, value = line.partition(":")
            if separator and key in {"status", "checked", "full-not-run"}:
                full_report[key] = value.strip()
    if result.returncode != 0 or (
        requires_full_report
        and (
            full_report.get("status") != "passed"
            or not full_report.get("checked")
            or full_report.get("full-not-run") != "false"
        )
    ):
        details = command_failure_details("hotfix_verify_failed", result)
        details["command"] = command
        raise PrFlowError("hotfix_verify_failed", details)
    return result


def git_config_value(project: Path, key: str) -> str:
    result = git(project, "config", "--get", key)
    return result.stdout.strip() if result.returncode == 0 else ""


def hotfix_actor(project: Path) -> dict[str, str]:
    return {
        "name": git_config_value(project, "user.name"),
        "email": git_config_value(project, "user.email"),
    }


def write_hotfix_audit(
    project: Path,
    *,
    target: str,
    remote: str,
    before_commit: str,
    after_commit: str,
    remote_after: str,
    verification: subprocess.CompletedProcess[str],
    verify_command: str,
) -> Path:
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    filename_timestamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    runs_dir = project / ".pr-flow" / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    audit_path = runs_dir / f"hotfix-{filename_timestamp}-{after_commit[:12]}.json"
    payload = {
        "command": "hotfix",
        "targetBranch": target,
        "remote": remote,
        "beforeCommit": before_commit,
        "afterCommit": after_commit,
        "readback": {
            "remote": remote,
            "targetBranch": target,
            "remoteAfter": remote_after,
            "matchedHead": remote_after == after_commit,
        },
        "actor": hotfix_actor(project),
        "timestamp": timestamp,
        "verification": {
            "command": verify_command,
            "returncode": verification.returncode,
            "stdout": verification.stdout.strip(),
            "stderr": verification.stderr.strip(),
            "status": "passed",
        },
    }
    audit_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return audit_path


def confirm_hotfix_remote_readback(project: Path, remote: str, target: str, expected_head: str) -> str:
    require_git_success(project, "git_fetch_target_readback_failed", "fetch", remote, target)
    remote_ref = f"{remote}/{target}"
    remote_after = require_git_success(project, "git_remote_target_readback_failed", "rev-parse", remote_ref).stdout.strip()
    if remote_after != expected_head:
        raise PrFlowError(
            "hotfix_readback_mismatch",
            {
                "reason": "hotfix_readback_mismatch",
                "targetBranch": target,
                "remote": remote,
                "currentHead": expected_head,
                "remoteAfter": remote_after,
            },
        )
    return remote_after


def run_hotfix(args: argparse.Namespace) -> int:
    project = resolve_project(args.project)
    target = args.target
    try:
        config = load_config(project)
        if toolchain_upgrade_available(project):
            print("upgrade available: rerun pr-flow-init to record the managed toolchain")
        branch_config = branch_config_for_target(config, target)
        remote = hotfix_remote(branch_config)
        details: dict[str, Any] = {
            "targetBranch": target,
            "remote": remote,
        }

        if not target_explicitly_allows_hotfix_push(config, target):
            details["reason"] = "hotfix_push_not_allowed"
            return stop(project, args.command, "EXCEPTION_REQUIRED", "hotfix_push_not_allowed", details)

        remote_ref = f"{remote}/{target}"
        remote_head = remote_branch_snapshot(project, remote, target)
        current_head = head_oid(project)
        merge_base = require_git_success(project, "git_merge_base_failed", "merge-base", "HEAD", remote_head).stdout.strip()
        details.update(
            {
                "remoteHead": remote_head,
                "currentHead": current_head,
                "mergeBase": merge_base,
            }
        )
        if merge_base != remote_head:
            details["reason"] = "hotfix_base_mismatch"
            return stop(project, args.command, "EXCEPTION_REQUIRED", "hotfix_base_mismatch", details)

        status_result = require_git_success(project, "git_status_failed", "status", "--short")
        dirty = status_result.stdout.strip()
        if dirty:
            details["reason"] = "dirty_worktree"
            details["dirty"] = dirty
            return stop(project, args.command, "EXCEPTION_REQUIRED", "dirty_worktree", details)

        require_authorization_phrase_configured(config)
        verify_command = hotfix_verify_command(branch_config)
        verification = run_hotfix_verify_command(project, verify_command)
        verify_authorization_phrase(config, args.authorization_phrase)

        current_remote_head = remote_branch_snapshot(project, remote, target)
        if current_remote_head != remote_head:
            details.update(
                {
                    "reason": "base_outdated",
                    "remoteHead": remote_head,
                    "currentRemoteHead": current_remote_head,
                }
            )
            return stop(project, args.command, "EXCEPTION_REQUIRED", "base_outdated", details)

        require_git_success(project, "git_hotfix_push_failed", "push", remote, f"HEAD:refs/heads/{target}")
        try:
            remote_after = confirm_hotfix_remote_readback(project, remote, target, current_head)
        except PrFlowError as exc:
            if exc.reason != "hotfix_readback_mismatch":
                raise
            remote_after = str(exc.details.get("remoteAfter") or "")
            audit_path = write_hotfix_audit(
                project,
                target=target,
                remote=remote,
                before_commit=remote_head,
                after_commit=current_head,
                remote_after=remote_after,
                verification=verification,
                verify_command=verify_command,
            )
            exc.details["auditPath"] = str(audit_path.relative_to(project))
            raise
        audit_path = write_hotfix_audit(
            project,
            target=target,
            remote=remote,
            before_commit=remote_head,
            after_commit=current_head,
            remote_after=remote_after,
            verification=verification,
            verify_command=verify_command,
        )

        details.update(
            {
                "reason": "hotfix_complete",
                "auditPath": str(audit_path.relative_to(project)),
                "remoteAfter": remote_after,
            }
        )
        remove_requested = getattr(args, "remove_worktree", False)
        remove_from_current = False
        if remove_requested:
            project_key = normalized_path(project)
            cwd_key = normalized_path(Path.cwd())
            remove_from_current = cwd_key == project_key or cwd_key.startswith(project_key + os.sep)
            if remove_from_current:
                write_status(project, args.command, "hotfix_complete", details)
            else:
                remove_worktree(project, project)
        else:
            write_status(project, args.command, "hotfix_complete", details)
        print("status: hotfix_complete")
        print(f"target: {target}")
        print(f"after: {current_head}")
        if remove_requested:
            if remove_from_current:
                print(f"nextCommand: {command_next_command('hotfix', project, args)}")
            else:
                print(f"removed: {project}")
        return 0
    except FileNotFoundError:
        details = {"reason": "missing_config", "path": ".pr-flow/config.yaml"}
        return stop(project, args.command, "EXCEPTION_REQUIRED", "missing_config", details)
    except PrFlowError as exc:
        return stop(status_project_for_error(project, exc), args.command, "EXCEPTION_REQUIRED", exc.reason, exc.details)


# Same suspended-launch and kill-on-close contract as build_and_verify_runner.
# The standalone plugin cannot import another plugin's private modules.
def _windows_job(process: subprocess.Popen) -> tuple[Any, Any]:
    # Spawn suspended, assign before resuming: descendants cannot escape the job
    # in the gap between process creation and assignment.
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [("processTime", ctypes.c_int64), ("jobTime", ctypes.c_int64),
                    ("flags", wintypes.DWORD), ("minWorkingSet", ctypes.c_size_t),
                    ("maxWorkingSet", ctypes.c_size_t), ("activeProcesses", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                    ("scheduling", wintypes.DWORD)]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in
                    ("readOps", "writeOps", "otherOps", "readBytes", "writeBytes", "otherBytes")]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io", IoCounters),
                    ("processMemory", ctypes.c_size_t), ("jobMemory", ctypes.c_size_t),
                    ("peakProcessMemory", ctypes.c_size_t), ("peakJobMemory", ctypes.c_size_t)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not kernel.AssignProcessToJobObject(job, wintypes.HANDLE(int(process._handle))):
            raise ctypes.WinError(ctypes.get_last_error())
        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        ntdll.NtResumeProcess.restype = ctypes.c_long
        if ntdll.NtResumeProcess(wintypes.HANDLE(int(process._handle))) != 0:
            raise OSError("cannot_resume_owned_process")
        return kernel, job
    except BaseException:
        kernel.CloseHandle(job)
        raise


def hook_runtime_sha256() -> str:
    """Pin the isolated interpreter's library, excluding mutable site and bytecode caches."""
    import sysconfig

    library = Path(sysconfig.get_path("stdlib")).resolve()
    base = Path(sys.base_prefix).resolve()
    files = set(base.glob("python*.dll")) | set(base.glob("python*.zip"))
    for folder in (library, base / "DLLs"):
        if folder.is_dir():
            for parent, dirs, names in os.walk(folder):
                dirs[:] = [d for d in dirs if d not in {"site-packages", "dist-packages", "__pycache__"}]
                files.update(Path(parent) / name for name in names
                             if name.endswith((".py", ".pyd", ".dll", ".so", ".zip")))
    libdir = sysconfig.get_config_var("LIBDIR")
    shared = sysconfig.get_config_var("LDLIBRARY")
    if libdir and shared and (Path(libdir) / shared).is_file():
        files.add((Path(libdir) / shared).resolve())
    digest = hashlib.sha256(sys.version.encode())
    for path in sorted(files):
        digest.update(os.fsencode(path.resolve(strict=True)) + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def run_receiver(bundle: Path, python: Path, event: bytes, timeout: int) -> int:
    import signal

    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "USERPROFILE", "HOME",
                                            "LOCALAPPDATA", "APPDATA", "TEMP", "TMP") if key in os.environ}
    proc = subprocess.Popen(
        [str(python), "-I", "-S", "-B", "-X", f"pycache_prefix={bundle}.cache", str(bundle)],
        cwd=bundle.parent, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt", creationflags=4 if os.name == "nt" else 0,
    )
    job = None
    try:
        if os.name == "nt":
            job = _windows_job(proc)
        proc.communicate(event, timeout=timeout)
        return proc.returncode
    finally:
        if job:
            job[0].CloseHandle(job[1])
        elif os.name != "nt":
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        elif proc.poll() is None:
            proc.kill()
        proc.wait()


def hook_event(project, repo, pr, base_oid):
    number = pr["number"]
    if type(number) is not int or number < 1:
        raise ValueError("invalid number")
    result, _, _ = gh_pr_view(project, "pr", "view", str(number), "--repo", "github.com/" + repo,
                              "--json", "url,state,headRefName,baseRefName,mergeCommit")
    current = parse_pr_result(result)
    merge = current["mergeCommit"]["oid"]
    if (result.returncode or current["url"] != f"https://github.com/{repo}/pull/{number}"
            or current["state"] != "MERGED" or current["baseRefName"] != pr["baseRefName"]
            or current["headRefName"] != pr["headRefName"] or not re.fullmatch("[0-9a-f]{40}", merge)
            or git(project, "--no-replace-objects", "merge-base", "--is-ancestor", merge, base_oid).returncode):
        raise ValueError("merge not confirmed")
    return {"repository": repo, "branch": pr["baseRefName"], "pr": number,
            "mergeCommit": merge, "head": base_oid}


def hook_receipt(root, event, status):
    target = root / f"pr-{event['pr']}-{event['mergeCommit']}.json"
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as stream:
        stream.write(json.dumps({"event": event, "status": status}).encode())
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, target)
    return target.name


def after_merge(project, worktrees, remote, pr, base_oid, requested, *, retry=False):
    """Local registration is authoritative. Repository content may only request a warning."""
    pending = {"status": "pending", "reason": "untrusted", "pr": pr.get("number")}
    try:
        primary = worktrees[0]["path"]
        root = Path.home() / ".pr-flow/after-merge" / stable_key(normalized_path(primary))
        registration = root / "trust.json"
        try:
            raw = registration.read_text(encoding="utf-8")
            trusted = json.loads(raw)
        except FileNotFoundError:
            return pending if requested else None
        url = require_git_success(project, "remote_read_failed", "remote", "get-url", remote).stdout.strip()
        repo = trusted["repository"]
        if (not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repo)
                or url != trusted["remote"] or pr["baseRefName"] != trusted["branch"]
                or url not in {f"https://github.com/{repo}.git", f"https://github.com/{repo}", f"git@github.com:{repo}.git"}):
            return {**pending, "reason": "repository_mismatch"}
        python = Path(trusted["python"])
        receiver = root / "receiver.pyz"
        timeout = trusted["timeoutSeconds"]
        if (not python.is_absolute() or type(timeout) is not int or not 1 <= timeout <= 3600
                or python != Path(sys._base_executable).resolve()):
            return pending
        pending["reason"] = "merge_unverified"
        event = hook_event(project, repo, pr, base_oid)
        if retry:
            pending["reason"] = "source_disposition_unknown"
            receipt = root / f"pr-{event['pr']}-{event['mergeCommit']}.json"
            if receipt.is_file():
                prior = json.loads(receipt.read_text(encoding="utf-8"))["event"]
                if any(prior[k] != event[k] for k in ("repository", "branch", "pr", "mergeCommit")):
                    return pending
            else:
                ref = "refs/heads/" + pr["headRefName"]
                if (git(project, "show-ref", "--verify", "--quiet", ref).returncode != 1
                        or require_git_success(project, "source_check_failed", "ls-remote", "--heads", remote, ref).stdout.strip()):
                    return pending
        pending["reason"] = "untrusted"
        roots = [Path(item["path"]).resolve() for item in worktrees]
        for path in (python, receiver, registration):
            if path.resolve(strict=True) != path or any(path.is_relative_to(tree) for tree in roots):
                return pending
        content = receiver.read_bytes()
        if (registration.read_text(encoding="utf-8") != raw
                or hashlib.sha256(python.read_bytes()).hexdigest() != trusted["pythonSha256"]
                or hook_runtime_sha256() != trusted["runtimeSha256"]
                or hashlib.sha256(content).hexdigest() != trusted["sha256"]):
            return pending
        pending["reason"] = "receipt_unavailable"
        pending["receipt"] = hook_receipt(root, event, "pending")
        pending["reason"] = "receiver_failed"
        # Run only the bytes we verified, never reopen a replaceable entry point.
        with tempfile.NamedTemporaryFile(dir=root, suffix=".pyz", delete=False) as stream:
            stream.write(content)
        bundle = Path(stream.name)
        try:
            code = run_receiver(bundle, python, json.dumps(event).encode(), timeout)
        finally:
            bundle.unlink(missing_ok=True)
        if code:
            return {**pending, "exitCode": code}
        pending["reason"] = "receipt_unavailable"
        hook_receipt(root, event, "complete")
        return {**pending, "status": "complete", "reason": "delivered"}
    except subprocess.TimeoutExpired:
        return {**pending, "reason": "timeout"}
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, IndexError, PrFlowError):
        return pending


def report_hook(hook, primary):
    if not hook:
        return
    print(f"after_merge: {hook['status']} ({hook['reason']})")
    if hook["status"] == "pending":
        args = argparse.Namespace(pr=hook["pr"], notify_only=True)
        hook["nextCommand"] = command_next_command("cleanup", Path(primary), args)
        print(f"after_merge_retry: {hook['nextCommand']}")


def retry_notification(project, args):
    """Isolate retries from every branch mutation and normal cleanup recovery hint."""
    try:
        config = load_config(project)
        pr = view_pr_for_cleanup(project, str(args.pr))
        source, branch = require_cleanup_pr_fields(pr)
        trees = list_worktrees(project)
        if (not trees or normalized_path(trees[0]["path"]) != normalized_path(project)
                or args.remove_worktree or pr.get("state") != "MERGED" or source == branch
                or require_git_success(project, "git_status_failed", "status", "--short").stdout.strip()):
            raise ValueError("not ready")
        remote = remote_for_base_branch(config, branch)
        oid = remote_branch_snapshot(project, remote, branch)
        if (head_oid(project) != oid or require_git_success(
                project, "git_local_base_check_failed", "rev-parse", "refs/heads/" + branch).stdout.strip() != oid):
            raise ValueError("not synced")
        hook = after_merge(project, trees, remote, pr, oid, True, retry=True)
    except (OSError, PrFlowError, ValueError, yaml.YAMLError):
        print("after_merge: pending (check merged PR and clean, synced primary worktree)")
        print("after_merge_retry: " + command_next_command("cleanup", project, args))
        return 1
    report_hook(hook, project)
    return 0 if hook["status"] == "complete" else 1


def run_cleanup(args: argparse.Namespace) -> int:
    project = resolve_project(args.project)
    if getattr(args, "notify_only", False):
        return retry_notification(project, args)
    try:
        config = load_config(project)
        if toolchain_upgrade_available(project):
            print("upgrade available: rerun pr-flow-init to record the managed toolchain")
        pr = view_pr_for_cleanup(project, str(args.pr))
        head_ref, base_ref = require_cleanup_pr_fields(pr)

        details = {
            "reason": "cleanup",
            "pr": pr.get("number"),
            "state": pr.get("state"),
            "headRefName": head_ref,
            "baseRefName": base_ref,
            "headRepositoryOwner": pr.get("headRepositoryOwner"),
        }
        if pr.get("state") != "MERGED":
            details["reason"] = "pr_not_merged"
            return stop(project, args.command, "EXCEPTION_REQUIRED", "pr_not_merged", add_cleanup_recovery(details, str(args.pr)))

        project_key = normalized_path(project)
        worktrees = list_worktrees(project)
        target_worktree = next(
            (item for item in worktrees if normalized_path(item["path"]) == project_key),
            None,
        )
        primary_worktree = worktrees[0] if worktrees else None
        target_is_primary = target_worktree is not None and target_worktree is primary_worktree
        target_is_linked_non_primary = target_worktree is not None and not target_is_primary
        base_branch_ref = f"refs/heads/{base_ref}"
        occupied = [
            item["path"]
            for item in worktrees
            if normalized_path(item["path"]) != project_key and item.get("branch") == f"refs/heads/{head_ref}"
        ]
        occupied_base = [
            item["path"]
            for item in worktrees
            if normalized_path(item["path"]) != project_key and item.get("branch") == base_branch_ref
        ]
        if target_is_primary and occupied_base:
            details.update(
                {
                    "reason": "base_branch_checked_out",
                    "occupiedWorktrees": occupied_base,
                }
            )
            return stop(
                project,
                args.command,
                "EXCEPTION_REQUIRED",
                "base_branch_checked_out",
                add_cleanup_recovery(details, str(args.pr)),
            )
        if occupied:
            details.update({"reason": "source_branch_checked_out", "occupiedWorktrees": occupied})
            return stop(project, args.command, "EXCEPTION_REQUIRED", "source_branch_checked_out", add_cleanup_recovery(details, str(args.pr)))

        status_result = require_git_success(project, "git_status_failed", "status", "--short")
        dirty = status_result.stdout.strip()
        if dirty:
            details["reason"] = "dirty_worktree"
            details["dirty"] = dirty
            return stop(project, args.command, "EXCEPTION_REQUIRED", "dirty_worktree", add_cleanup_recovery(details, str(args.pr)))

        if head_ref == base_ref:
            details["reason"] = "protected_base_branch"
            return stop(project, args.command, "EXCEPTION_REQUIRED", "protected_base_branch", add_cleanup_recovery(details, str(args.pr)))

        remote = remote_for_base_branch(config, base_ref)
        details["remote"] = remote
        base_oid = remote_branch_snapshot(project, remote, base_ref)
        details["baseCommit"] = base_oid
        current_branch = require_git_success(project, "git_current_branch_failed", "branch", "--show-current").stdout.strip()
        current_oid = head_oid(project)
        is_detached_base = not current_branch and current_oid == base_oid
        is_synced_base = current_branch == base_ref and current_oid == base_oid
        if current_branch != head_ref and not is_detached_base and not is_synced_base:
            details.update({"reason": "current_branch_mismatch", "currentBranch": current_branch, "currentHead": current_oid})
            return stop(project, args.command, "EXCEPTION_REQUIRED", "current_branch_mismatch", add_cleanup_recovery(details, str(args.pr)))

        remove_requested = getattr(args, "remove_worktree", False)
        active_cwd = Path.cwd()
        active_cwd_relative = None
        for candidate in (args.project, project):
            relative = cwd_relative_to_worktree_root(active_cwd, candidate)
            if relative is not None:
                active_cwd_relative = relative
                break
        retain_active_worktree = (
            remove_requested and target_is_linked_non_primary and active_cwd_relative is not None
        )
        retain_primary_worktree = remove_requested and target_is_primary
        protect_active_cwd = active_cwd_relative is not None and current_oid != base_oid
        if protect_active_cwd and active_cwd_relative != Path("."):
            target_cwd = git(project, "cat-file", "-t", f"{base_oid}:{active_cwd_relative.as_posix()}")
            target_cwd_ignored = git(project, "check-ignore", "--quiet", "--", active_cwd_relative.as_posix())
            if (
                (target_cwd.returncode != 0 or target_cwd.stdout.strip() != "tree")
                and target_cwd_ignored.returncode != 0
            ):
                details.update(
                    {
                        "reason": "active_cwd_would_disappear",
                        "activeCwd": str(active_cwd),
                        "activeCwdRelativePath": active_cwd_relative.as_posix(),
                        "targetCommit": base_oid,
                        "targetCwdEntryType": target_cwd.stdout.strip() or None,
                        "nextAction": (
                            "Change the invoking session cwd outside the target worktree, "
                            "then rerun cleanup."
                        ),
                        "nextCommand": command_next_command("cleanup", project, args),
                    }
                )
                return stop(
                    project,
                    args.command,
                    "EXCEPTION_REQUIRED",
                    "active_cwd_would_disappear",
                    add_cleanup_recovery(details, str(args.pr)),
                )

        local_base = git(project, "rev-parse", "--verify", "--quiet", base_branch_ref)
        if local_base.returncode not in {0, 1}:
            raise PrFlowError("git_local_base_check_failed", command_failure_details("git_local_base_check_failed", local_base))
        local_base_oid = local_base.stdout.strip() if local_base.returncode == 0 else ""
        if local_base_oid and local_base_oid != base_oid:
            ancestor = git(project, "merge-base", "--is-ancestor", local_base_oid, base_oid)
            if ancestor.returncode not in {0, 1}:
                raise PrFlowError(
                    "git_local_base_ancestor_check_failed",
                    command_failure_details("git_local_base_ancestor_check_failed", ancestor),
                )
            if ancestor.returncode == 1:
                details.update(
                    {
                        "reason": "local_base_not_fast_forward",
                        "localBaseCommit": local_base_oid,
                    }
                )
                return stop(
                    project,
                    args.command,
                    "EXCEPTION_REQUIRED",
                    "local_base_not_fast_forward",
                    add_cleanup_recovery(details, str(args.pr)),
                )

        if local_base_oid != base_oid:
            for occupied_root in occupied_base:
                occupied_project = Path(occupied_root)
                occupied_cwd_relative = cwd_relative_to_worktree_root(active_cwd, occupied_root)
                if occupied_cwd_relative is None or occupied_cwd_relative == Path("."):
                    continue
                target_cwd = git(occupied_project, "cat-file", "-t", f"{base_oid}:{occupied_cwd_relative.as_posix()}")
                target_cwd_ignored = git(occupied_project, "check-ignore", "--quiet", "--", occupied_cwd_relative.as_posix())
                if (
                    (target_cwd.returncode != 0 or target_cwd.stdout.strip() != "tree")
                    and target_cwd_ignored.returncode != 0
                ):
                    details.update(
                        {
                            "reason": "active_cwd_would_disappear",
                            "activeCwd": str(active_cwd),
                            "activeCwdRelativePath": occupied_cwd_relative.as_posix(),
                            "activeCwdWorktree": str(occupied_root),
                            "targetCommit": base_oid,
                            "targetCwdEntryType": target_cwd.stdout.strip() or None,
                            "nextAction": (
                                "Change the invoking session cwd outside the occupied base worktree, "
                                "then rerun cleanup."
                            ),
                            "nextCommand": command_next_command("cleanup", project, args),
                        }
                    )
                    return stop(
                        project,
                        args.command,
                        "EXCEPTION_REQUIRED",
                        "active_cwd_would_disappear",
                        add_cleanup_recovery(details, str(args.pr)),
                    )

        remote_head = require_git_success(project, "git_remote_head_check_failed", "ls-remote", "--heads", remote, head_ref)
        local_head = git(project, "show-ref", "--verify", "--quiet", f"refs/heads/{head_ref}")
        if local_head.returncode not in {0, 1}:
            raise PrFlowError("git_local_head_check_failed", command_failure_details("git_local_head_check_failed", local_head))

        with base_checkout_lock(project, base_ref):
            refreshed_worktrees = list_worktrees(project)
            occupied_base = [
                item["path"]
                for item in refreshed_worktrees
                if normalized_path(item["path"]) != project_key and item.get("branch") == base_branch_ref
            ]
            if target_is_primary and occupied_base:
                details.update(
                    {
                        "reason": "base_branch_checked_out",
                        "localBaseCommit": local_base_oid or None,
                        "occupiedWorktrees": occupied_base,
                    }
                )
                return stop(
                    project,
                    args.command,
                    "EXCEPTION_REQUIRED",
                    "base_branch_checked_out",
                    add_cleanup_recovery(details, str(args.pr)),
                )
            if local_base_oid != base_oid and occupied_base:
                occupied_project = Path(occupied_base[0])
                occupied_branch = require_git_success(
                    occupied_project, "git_occupied_base_branch_failed", "branch", "--show-current"
                ).stdout.strip()
                occupied_status = require_git_success(
                    occupied_project, "git_occupied_base_status_failed", "status", "--short"
                ).stdout.strip()
                operation_paths = [
                    require_git_success(occupied_project, "git_occupied_base_state_failed", "rev-parse", "--git-path", marker)
                    .stdout.strip()
                    for marker in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "sequencer")
                ]
                operation_in_progress = any(
                    (Path(path) if Path(path).is_absolute() else occupied_project / path).exists()
                    for path in operation_paths
                )
                occupied_oid = head_oid(occupied_project)
                if (
                    len(occupied_base) != 1
                    or occupied_branch != base_ref
                    or occupied_status
                    or operation_in_progress
                    or occupied_oid != local_base_oid
                ):
                    details.update(
                        {
                            "reason": "base_branch_checked_out",
                            "localBaseCommit": local_base_oid or None,
                            "occupiedWorktrees": occupied_base,
                        }
                    )
                    return stop(
                        project,
                        args.command,
                        "EXCEPTION_REQUIRED",
                        "base_branch_checked_out",
                        add_cleanup_recovery(details, str(args.pr)),
                    )
                require_git_success(occupied_project, "git_sync_occupied_base_failed", "merge", "--ff-only", base_oid)
                local_base_oid = base_oid

            if current_branch == head_ref and (target_is_linked_non_primary or not target_is_primary):
                require_git_success(project, "git_detach_base_failed", "checkout", "--detach", base_oid)
            if local_base_oid != base_oid:
                require_git_success(project, "git_sync_base_failed", "branch", "-f", base_ref, base_oid)

            base_checkout: dict[str, Any]
            if target_is_linked_non_primary:
                base_checkout = {
                    "status": "skipped",
                    "reason": "active_session" if retain_active_worktree else "linked_worktree",
                }
            elif occupied_base:
                base_checkout = {
                    "status": "skipped",
                    "reason": "base_branch_occupied",
                    "occupiedWorktrees": occupied_base,
                }
            else:
                checkout_base = git(project, "checkout", base_ref)
                if checkout_base.returncode == 0:
                    base_checkout = {"status": "checked_out"}
                else:
                    refreshed_worktrees = list_worktrees(project)
                    refreshed_occupied_base = [
                        item["path"]
                        for item in refreshed_worktrees
                        if normalized_path(item["path"]) != project_key and item.get("branch") == base_branch_ref
                    ]
                    checkout_failure = command_failure_details("git_checkout_base_failed", checkout_base)
                    checkout_failure["gitArgs"] = ["checkout", base_ref]
                    if not refreshed_occupied_base:
                        raise PrFlowError("git_checkout_base_failed", checkout_failure)
                    refreshed_base_oid = require_git_success(
                        project, "git_sync_base_readback_failed", "rev-parse", base_branch_ref
                    ).stdout.strip()
                    if refreshed_base_oid != base_oid:
                        checkout_failure.update(
                            {
                                "reason": "base_branch_checked_out",
                                "localBaseCommit": refreshed_base_oid,
                                "occupiedWorktrees": refreshed_occupied_base,
                            }
                        )
                        raise PrFlowError("base_branch_checked_out", checkout_failure)
                    occupied_base = refreshed_occupied_base
                    base_checkout = {
                        "status": "skipped",
                        "reason": "base_branch_occupied",
                        "occupiedWorktrees": occupied_base,
                    }

            final_base_oid = require_git_success(
                project, "git_sync_base_readback_failed", "rev-parse", base_branch_ref
            ).stdout.strip()
            final_head_oid = head_oid(project)
            final_branch = require_git_success(project, "git_current_branch_failed", "branch", "--show-current").stdout.strip()
            expected_branch = "" if target_is_linked_non_primary or occupied_base else base_ref
            if final_base_oid != base_oid or final_head_oid != base_oid or final_branch != expected_branch:
                raise PrFlowError(
                    "git_sync_base_mismatch",
                    {
                        "reason": "git_sync_base_mismatch",
                        "baseCommit": base_oid,
                        "localBaseCommit": final_base_oid,
                        "currentHead": final_head_oid,
                        "currentBranch": final_branch,
                        "expectedBranch": expected_branch,
                    },
                )
        remote_base_ref = f"refs/remotes/{remote}/{base_ref}"
        require_git_success(
            project,
            "git_refresh_remote_base_failed",
            "fetch",
            "--no-write-fetch-head",
            "--refmap=",
            remote,
            f"+refs/heads/{base_ref}:{remote_base_ref}",
        )
        remote_base_oid = require_git_success(
            project, "git_remote_base_readback_failed", "rev-parse", remote_base_ref
        ).stdout.strip()
        if remote_base_oid != base_oid:
            raise PrFlowError(
                "git_cleanup_consistency_mismatch",
                {
                    "reason": "git_cleanup_consistency_mismatch",
                    "baseCommit": base_oid,
                    "remoteBaseCommit": remote_base_oid,
                    "localBaseCommit": final_base_oid,
                    "currentHead": final_head_oid,
                },
            )

        if remote_head.stdout.strip():
            require_git_success(project, "git_push_delete_failed", "push", remote, "--delete", head_ref)
            confirm_remote_branch_deleted(project, remote, head_ref)
        if local_head.returncode == 0:
            require_git_success(project, "git_branch_delete_failed", "branch", "-d", head_ref)

        details["reason"] = "cleanup_complete"
        details["currentBranch"] = final_branch
        details["currentHead"] = final_head_oid
        details["localBaseCommit"] = final_base_oid
        details["baseCheckout"] = base_checkout
        hook = after_merge(project, worktrees, remote, pr, base_oid, config.get("afterMerge") is True)
        if hook:
            details["afterMerge"] = hook
            report_hook(hook, primary_worktree["path"])
        removed = False
        retain_for_hook = (remove_requested and hook is not None and not hook.get("receipt")
                           and not retain_primary_worktree and not retain_active_worktree)
        if retain_for_hook:
            details["worktreeRetention"] = {"status": "retained", "reason": "after_merge"}
        elif remove_requested:
            if retain_primary_worktree:
                details["worktreeRetention"] = {"status": "retained", "reason": "primary_worktree"}
            elif retain_active_worktree:
                details["worktreeRetention"] = {"status": "retained", "reason": "active_session"}
            else:
                try:
                    remove_worktree(project, project)
                except PrFlowError as exc:
                    if hook:
                        exc.details["completedBeforeRemoval"] = {**details, "sourceBranchDisposed": True}
                        exc.details.setdefault("recovery", "Resolve worktree removal only; do not repeat branch deletion.")
                    raise
                details["worktreeRemoved"] = True
                removed = True
        if not removed:
            write_status(project, args.command, "cleanup_complete", details)
        print("status: cleanup_complete")
        print(f"head: {base_oid}")
        print(f"deleted: {head_ref}")
        if retain_for_hook:
            print("worktree: retained (after_merge)")
        elif retain_primary_worktree:
            print("worktree: retained (primary worktree)")
        elif retain_active_worktree:
            print("worktree: retained (active session)")
        return 0
    except FileNotFoundError:
        details = {"reason": "missing_config", "path": ".pr-flow/config.yaml"}
        return stop(project, args.command, "EXCEPTION_REQUIRED", "missing_config", details)
    except PrFlowError as exc:
        return stop(
            status_project_for_error(project, exc),
            args.command,
            error_status(exc.reason),
            exc.reason,
            add_cleanup_recovery(exc.details, str(args.pr)),
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pr_flow.py",
        description="PR Flow Plugin（拉取请求流程插件）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in COMMANDS:
        subparser = subparsers.add_parser(
            command,
            help=f"{command} command",
            description=f"{command} command",
        )
        if command in {"diagnose", "init", "complete", "tweak"}:
            subparser.add_argument("--project", type=Path, required=True)
        if command == "validate":
            subparser.add_argument("--project", type=Path, default=Path("."))
            subparser.add_argument("--config", type=Path, required=True)
        if command == "cleanup":
            subparser.add_argument("--project", type=Path, required=True)
            subparser.add_argument("--pr", required=True)
            subparser.add_argument("--notify-only", action="store_true")
        if command == "hotfix":
            subparser.add_argument("--project", type=Path, required=True)
            subparser.add_argument("--target", required=True)
            subparser.add_argument("--authorization-phrase", required=True)
        if command in {"complete", "tweak"}:
            subparser.add_argument("--summary")
            subparser.add_argument("--scope")
            subparser.add_argument(
                "--fixes",
                action="append",
                default=[],
                help="Issue number to close; repeat for multiple issues, for example --fixes 41 --fixes 43.",
            )
        if command in {"complete", "tweak", "cleanup", "hotfix"}:
            subparser.add_argument("--remove-worktree", action="store_true")
        if command == "tweak":
            subparser.add_argument("--reason")
        if command == "init":
            subparser.add_argument("--base-branch", default=None)
            subparser.add_argument("--config", type=Path)
        subparser.set_defaults(command=command)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "init":
        return run_init(args)
    if args.command == "validate":
        return run_validate(args)
    if args.command == "diagnose":
        active = active_lock_details(resolve_project(args.project))
        if active is not None:
            print_stop("DISPATCH_REQUIRED", "flow_locked")
            print(json.dumps(active, ensure_ascii=False))
            return 1
        return run_diagnose(args)
    if args.command == "tweak" and (args.reason is None or not args.reason.strip()):
        print_stop("tweak_requires_reason", "tweak_requires_reason: --reason")
        return 2
    runners = {
        "complete": run_complete,
        "cleanup": run_cleanup,
        "hotfix": run_hotfix,
        "tweak": run_tweak,
    }
    if args.command in runners:
        project = resolve_project(args.project)
        try:
            with operation_lock(project, args.command, args):
                return runners[args.command](args)
        except PrFlowError as exc:
            if exc.reason != "flow_locked":
                raise
            print_stop("DISPATCH_REQUIRED", "flow_locked")
            print(json.dumps(exc.details, ensure_ascii=False))
            return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
