"""Apply personal subagent settings to Codex. Requires Python 3.11+."""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import tomllib
from contextlib import contextmanager

ASSETS = Path(__file__).resolve().parents[1] / "assets"
ROLES = ("explorer", "implementer", "reviewer", "architect")
FIELDS = {"model", "model_reasoning_effort"}
EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}


def parse(raw):
    return tomllib.loads(raw.decode("utf-8-sig"))


def settings(raw):
    roles = parse(raw)
    if set(roles) != set(ROLES):
        raise ValueError("配置需要四个角色：" + ", ".join(ROLES))
    for role, values in roles.items():
        if not isinstance(values, dict) or set(values) != FIELDS:
            raise ValueError(f"{role} 需要 model 和 model_reasoning_effort")
        model, effort = values["model"], values["model_reasoning_effort"]
        if not isinstance(model, str) or not model.strip() or any(c.isspace() for c in model):
            raise ValueError(f"{role} 模型名称无效")
        if not isinstance(effort, str) or effort not in EFFORTS:
            raise ValueError(f"{role} 思考强度无效")
    return roles


def read_optional(path):
    if path.is_symlink():
        raise ValueError(f"请先核对链接指向：{path}")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def replace_string(text, key, literal, value):
    expected = tomllib.loads(text) | {key: value}
    assignments = re.compile(r"""(?m)^[ \t]*([\w-]+|"(?:\\.|[^"\\\r\n])*"|'[^'\r\n]*')[ \t]*=[ \t]*""")
    endings = re.compile(r"""["'](?=[ \t]*(?:#|\r?\n|\Z))""")
    for assignment in assignments.finditer(text):
        try:
            key_matches = key in tomllib.loads(assignment[1] + " = 0")
        except tomllib.TOMLDecodeError:
            continue
        if key_matches:
            for end in endings.finditer(text, assignment.end()):
                candidate = text[:assignment.end()] + literal + text[end.end():]
                try:
                    if tomllib.loads(candidate) == expected:
                        return candidate
                except tomllib.TOMLDecodeError:
                    continue
    raise ValueError(f"无法保留其他字段并更新 {key}")


def render(raw, role, values):
    before = parse(raw)
    if before.get("name") != role:
        raise ValueError(f"角色文件的名称与 {role} 不符")
    if all(before.get(k) == v for k, v in values.items()):
        return raw
    text = raw.decode("utf-8-sig")
    newline = "\r\n" if "\r\n" in text else "\n"
    for key, value in values.items():
        literal = json.dumps(value, ensure_ascii=False)
        if key not in before:
            text = f"{key} = {literal}{newline}" + text
            continue
        # Only edit an assignment whose replacement changes exactly this root key.
        if before[key] == value:
            continue
        text = replace_string(text, key, literal, value)
    result = text.encode("utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8")
    if parse(result) != before | values:
        raise ValueError(f"{role} 出现意外变更")
    return result


def replace(path, raw):
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        staged = Path(temp.name)
    try:
        staged.write_bytes(raw)
        if mode is not None:
            staged.chmod(mode)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


@contextmanager
def apply_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".apply.lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def run(check):
    personal = Path.home() / ".agents/subagent-policy/roles.toml"
    agents = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "agents"
    original = read_optional(personal)
    source = (ASSETS / "roles.toml").read_bytes() if original is None else original
    roles = settings(source)
    changes = {}
    if original is None:
        changes[personal] = (None, source)
    for role in ROLES:
        path = agents / f"{role}.toml"
        old = read_optional(path)
        template = (ASSETS / "agents" / path.name).read_bytes() if old is None else old
        new = render(template, role, roles[role])
        if new != old:
            changes[path] = (old, new)
    if check:
        for path in changes:
            print(f"待应用：{path}")
        return int(bool(changes))
    written = []
    try:
        for path, (old, new) in changes.items():
            if read_optional(path) != old:
                raise ValueError(f"文件已被其他程序修改：{path}")
            path.parent.mkdir(parents=True, exist_ok=True)
            replace(path, new)
            written.append(path)
    except (OSError, ValueError) as failure:
        unresolved = []
        for path in reversed(written):
            old, new = changes[path]
            try:
                if read_optional(path) != new:
                    raise ValueError("应用期间发生其他修改")
                if old is None:
                    path.unlink()
                else:
                    replace(path, old)
            except (OSError, ValueError) as error:
                unresolved.append(f"{path}: {error}")
        if unresolved:
            raise ValueError(f"{failure}；恢复失败：" + ", ".join(unresolved)) from failure
        raise
    print(f"配置文件 {personal}，更新文件数 {len(changes)}")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只读核对当前设置")
    args = parser.parse_args()
    try:
        if args.check:
            sys.exit(run(True))
        with apply_lock(Path.home() / ".agents/subagent-policy"):
            sys.exit(run(False))
    except (OSError, ValueError) as error:
        sys.exit(f"应用失败：{error}")
