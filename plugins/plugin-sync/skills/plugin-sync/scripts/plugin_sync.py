"""Offline preparation and receipts; Creator calls belong to the host skill."""
from __future__ import annotations
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import tarfile
import tempfile
import time
import uuid
import zipfile

class SwitchError(Exception):
    pass


def remaining_timeout(limit: float, deadline: float) -> float:
    remaining = min(limit, deadline - time.monotonic())
    if remaining <= 0:
        raise SwitchError("operation budget exhausted; no further client writes are allowed")
    return remaining


def verified_snapshot(path: str, plugin: str, expected: str, mode: str, deadline: float) -> dict:
    """Validate the existing pack.py manifest and exact directory without rebuilding."""
    if not path or not expected or len(expected) != 64:
        raise SwitchError("save-account requires --snapshots and the reviewed --expected-sha256")
    manifest_path = Path(path).resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    snapshot = snapshot_header(manifest, plugin, expected, mode)
    return check_snapshot_directory(manifest_path, snapshot, expected, deadline)


def snapshot_header(manifest, plugin, expected, mode):
    if manifest.get("version") != 1:
        raise SwitchError("unsupported snapshot manifest version")
    snapshot = manifest["plugins"][plugin]
    package_name = snapshot.get("packageName")
    if mode != "RELEASE" or snapshot.get("accountMode") != "RELEASE" or package_name != plugin:
        raise SwitchError("save-account requires an explicitly packaged matching account mode and packageName")
    hashes = ((snapshot["sha256"], 64), (snapshot["inputVersion"], 64), (snapshot["sourceCommit"], 40))
    if (snapshot["sha256"] != expected or any(not isinstance(value, str) or len(value) != size
            or any(character not in "0123456789abcdef" for character in value) for value, size in hashes)
            or not isinstance(snapshot["sourceDirty"], bool)
            or not snapshot.get("metadataSource", {}).get("repository")):
        raise SwitchError("snapshot digest or recorded source provenance is not verified")
    if snapshot["sourceDirty"]:
        raise SwitchError("a dirty development snapshot cannot overwrite a RELEASE object")
    release_ref = snapshot.get("releaseRef")
    if not isinstance(release_ref, str) or not release_ref.startswith("refs/tags/") or not release_ref.removeprefix("refs/tags/"):
        raise SwitchError("RELEASE snapshots require the reviewed existing release tag reference")
    return snapshot


def check_snapshot_directory(manifest_path, snapshot, expected, deadline):
    package_name = snapshot["packageName"]
    root = manifest_path.parent
    artifact = root / snapshot["artifact"]
    recorded_path = snapshot.get("pluginPath")
    if (not isinstance(recorded_path, str) or ".." in recorded_path.replace("\\", "/").split("/")
            or recorded_path.replace("\\", "/").rsplit("/", 1)[-1] != artifact.stem):
        raise SwitchError("snapshot pluginPath is not the recorded archive directory")
    # CI paths are machine-local. Only the verified sibling directory is transmitted.
    directory = root / artifact.stem
    if (artifact.parent != root or artifact.suffix != ".zip" or artifact.is_symlink() or not artifact.is_file()
            or directory.is_symlink() or not directory.is_dir()
            or artifact.stat().st_size != snapshot["sizeBytes"]):
        raise SwitchError("snapshot archive or pluginPath is not a verified sibling artifact")
    snapshot = {**snapshot, "pluginPath": str(directory)}
    # Bound compressed and expanded input together below the user's disk budget.
    with zipfile.ZipFile(artifact) as archive:
        if artifact.stat().st_size + sum(item.file_size for item in archive.infolist()) > 500_000_000:
            raise SwitchError("snapshot exceeds the bounded save budget; request user approval")
        if hashlib.sha256(artifact.read_bytes()).hexdigest() != expected:
            raise SwitchError("snapshot archive digest mismatch")
        entries = archive.namelist()
        paths = list(directory.rglob("*"))
        files = {item.relative_to(directory).as_posix(): item for item in paths if item.is_file()}
        if (len(entries) != len(set(entries)) or set(files) != set(entries)
                or any(item.is_symlink() for item in paths)):
            raise SwitchError("snapshot directory does not match the complete archive")
        for name, item in files.items():
            remaining_timeout(120, deadline)
            if (item.stat().st_size != archive.getinfo(name).file_size
                    or item.read_bytes() != archive.read(name)
                    or (os.name != "nt" and archive.getinfo(name).create_system == 3
                        and (item.stat().st_mode & 0o111) != ((archive.getinfo(name).external_attr >> 16) & 0o111))):
                raise SwitchError("snapshot directory content or executable mode mismatch")
    metadata = json.loads((directory / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    if metadata.get("name") != package_name or metadata.get("version") != snapshot["version"]:
        raise SwitchError("snapshot plugin identity or version mismatch")
    return snapshot


def unpack_delivery_bundle(bundle: Path, destination: Path | None, deadline: float):
    """Unpack one transport container into a newly owned directory, never into user contents."""
    if bundle.is_symlink() or not bundle.is_file() or bundle.stat().st_size > 500_000_000:
        raise SwitchError("delivery bundle is not a bounded regular file")
    with tarfile.open(bundle, "r:") as archive:
        members = archive.getmembers()
        total = bundle.stat().st_size
        seen = set()
        for member in members:
            remaining_timeout(120, deadline)
            relative = PurePosixPath(member.name)
            name = relative.as_posix()
            if (relative.is_absolute() or ".." in relative.parts or "\\" in member.name or ":" in member.name
                    or name in seen or member.size < 0 or not (member.isfile() or member.isdir())):
                raise SwitchError("delivery bundle contains an unsafe path or file type")
            seen.add(name)
            total += member.size
            if total > 500_000_000:
                raise SwitchError("delivery bundle exceeds the bounded extraction budget")
        if destination is None:
            return {PurePosixPath(m.name).as_posix(): (archive.extractfile(m).read(), m.mode)
                    for m in members if m.isfile()}
        def bounded_data_filter(member: tarfile.TarInfo, target: str) -> tarfile.TarInfo | None:
            remaining_timeout(120, deadline)
            return tarfile.data_filter(member, target)
        archive.extractall(destination, members=members, filter=bounded_data_filter)
        remaining_timeout(120, deadline)
    manifest = destination / "snapshots.json"
    if not manifest.is_file() or manifest.is_symlink():
        raise SwitchError("delivery bundle has no regular snapshots.json")
    return manifest



def version_key(value):
    match = re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value or "")
    if not match:
        raise ValueError("a strict stable semantic version is required")
    return tuple(map(int, match.groups()))


def safe_files(files):
    if not isinstance(files, dict):
        raise ValueError("file inventory must be a path/digest mapping")
    for path, digest in files.items():
        relative = PurePosixPath(path)
        if (relative.is_absolute() or ".." in relative.parts or "\\" in path
                or relative.as_posix() != path or ":" in path or not relative.parts
                or not re.fullmatch("[0-9a-f]{64}", digest or "")):
            raise ValueError("invalid complete file inventory")
    return files


def prepare_plan(snapshot, current, remote_files, target_files, *, managed_files=(), inventory_complete=False,
                 personal_context=False, owned_plugins=(), verified_operation=None):
    """Public offline seam: reviewed inputs produce exactly one host tool plan."""
    target_files = safe_files(target_files)
    if not inventory_complete or not target_files:
        raise ValueError("complete official file inventory is required")
    archive = str(Path(snapshot["pluginPath"]).parent / snapshot["artifact"])
    plan = {"packageName": snapshot["packageName"], "version": snapshot["version"],
            "sha256": snapshot["sha256"], "files": target_files, "accountWrites": 0}
    version_key(snapshot["version"])
    if current is None:
        if not personal_context:
            raise ValueError("fresh successful official personal account listing is required before create")
        if any(item.get("name") == snapshot["packageName"] for item in owned_plugins):
            raise ValueError("same name object exists; map its exact identity before create")
        plan.update(tool="create_plugin", params={"archive": archive},
                    priorObjectIds=sorted(item["plugin_id"] for item in owned_plugins))
    else:
        if (current.get("scope") != "USER" or current.get("discoverability") != "PRIVATE"
                or current.get("name") != snapshot["packageName"]
                or not current.get("plugin_id") or not current.get("current_release_id")):
            raise ValueError("personal private identity and current release must be explicit")
        remote_files = safe_files(remote_files)
        target_version, current_version = version_key(snapshot["version"]), version_key(current.get("version"))
        if target_version == current_version:
            if remote_files != target_files:
                prior = verified_operation if isinstance(verified_operation, dict) else {}
                old_plan, old_read = prior.get("plan", {}), prior.get("readback", {})
                if (prior.get("status") != "verified" or prior.get("verificationMethod") != "accepted_wrapper_metadata"
                        or old_plan.get("planSha256") != plan_digest(old_plan)
                        or old_plan.get("packageName") != current["name"] or old_plan.get("version") != current["version"]
                        or old_plan.get("sha256") != snapshot["sha256"]
                        or old_plan.get("files") != target_files or old_read.get("files") != remote_files
                        or any(old_read.get(key) != current.get(key) for key in
                               ("plugin_id", "name", "version", "current_release_id", "scope", "discoverability"))):
                    raise ValueError("same version has different content; no automatic patch bump")
                accepted_metadata_record(old_plan, prior.get("receipt"), old_read,
                                         prior.get("verification", {}).get("evidence"))
                plan["verifiedOperationId"] = old_plan["operationId"]
            plan.update(tool=None, status="unchanged", remotePluginId=current["plugin_id"])
            return plan
        if target_version < current_version:
            raise ValueError("target version must be higher")
        removed = set(remote_files) - set(target_files)
        if removed - set(managed_files):
            raise ValueError("unmanaged or generated remote files require explicit resolution")
        plan.update(tool="update_plugin", params={"archive": archive, "plugin_id": current["plugin_id"],
                    "expected_release_id": current["current_release_id"], "delete_paths": sorted(removed)})
    plan["operationId"] = str(uuid.uuid4())
    plan["planSha256"] = plan_digest(plan)
    return plan


def plan_digest(plan):
    return hashlib.sha256(json.dumps({k: v for k, v in plan.items() if k != "planSha256"},
                                    sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def rejection_record(proof, operation_id, digest, tool, remote_id, recorded_at):
    """Validate host-normalized evidence; never invent Creator error codes."""
    error = proof.get("officialError", {})
    raw = json.dumps(error, sort_keys=True, ensure_ascii=False)
    quote = proof.get("notAppliedQuote")
    try:
        fresh = (datetime.fromisoformat(proof.get("readAt", "").replace("Z", "+00:00"))
                 >= datetime.fromisoformat(recorded_at))
    except (ValueError, TypeError):
        fresh = False
    current = proof.get("currentReadback", {})
    if (proof.get("operationId") != operation_id or proof.get("planSha256") != digest
            or proof.get("tool") != tool or proof.get("remotePluginId") != remote_id
            or proof.get("classification") != "explicit_not_applied"
            or not isinstance(error, dict) or error.get("isError") is not True
            or proof.get("officialErrorSha256") != hashlib.sha256(raw.encode()).hexdigest()
            or not isinstance(quote, str) or len(quote) < 10 or quote not in raw
            or not fresh or not isinstance(current, dict)
            or (remote_id and (current.get("plugin_id") != remote_id
                or current.get("scope") != "USER" or current.get("discoverability") != "PRIVATE"
                or not current.get("current_release_id")))):
        raise ValueError("explicit official rejection evidence is incomplete; unknown remains blocked")
    # The host must interpret this verbatim quote; a generic isError/timeout is not proof.
    return {"status": "rejected", "evidence": proof}


def reconcile_legacy(state, plugin, mode, success, readback):
    source = state["plugins"][plugin]["account"][mode]
    old = source["saveState"]
    snapshot = old.get("snapshot", {})
    remote_id = old.get("responseRemotePluginId")
    if (old.get("status") != "unverified" or old.get("operation") not in ("create", "update")
            or not remote_id or source.get("remotePluginId") != remote_id
            or success.get("plugin_id", success.get("remotePluginId")) != remote_id
            or success.get("version", snapshot.get("version")) != snapshot.get("version")
            or not snapshot.get("sha256") or readback.get("artifactSha256") != snapshot["sha256"]
            or not readback.get("complete") or not readback.get("files")
            or readback.get("plugin_id") != remote_id or readback.get("name") != snapshot.get("packageName")
            or source.get("version") != snapshot.get("version")
            or readback.get("version") != snapshot.get("version")
            or readback.get("scope") != "USER" or readback.get("discoverability") != "PRIVATE"
            or not readback.get("current_release_id")):
        raise ValueError("historical success and exact official content are not proven; record retained")
    safe_files(readback["files"])
    old["resolution"] = {"status": "verified", "officialSuccess": success, "readback": readback}
    return state


def strict_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result
    def constant(value):
        raise ValueError("invalid JSON constant")
    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def manifest_changes(source, observed, prefix=""):
    changes = []
    for key in sorted(set(source) | set(observed)):
        path = prefix + "/" + key.replace("~", "~0").replace("/", "~1")
        if key in source and key in observed and isinstance(source[key], dict) and isinstance(observed[key], dict):
            changes.extend(manifest_changes(source[key], observed[key], path))
        elif (key not in source or key not in observed
              or json.dumps(source[key], sort_keys=True) != json.dumps(observed[key], sort_keys=True)):
            changes.append({"path": path, "action": "replace" if key in source else "add",
                "before": {"present": key in source, **({"value": source[key]} if key in source else {})},
                "after": {"present": key in observed, **({"value": observed[key]} if key in observed else {})}})
    return changes


def accepted_metadata_record(plan, receipt, readback, proof):
    """Audit one explicitly accepted creation result; never infer account identity from display fields."""
    if not isinstance(proof, dict) or not isinstance(receipt, dict) or not isinstance(readback, dict):
        raise ValueError("accepted metadata requires original success and complete readback")
    expected = {"operationId": plan["operationId"], "planSha256": plan["planSha256"], "archiveSha256": plan["sha256"],
                "plugin_id": receipt.get("plugin_id"), "release_id": receipt.get("release_id"), "version": plan["version"]}
    if (plan["tool"] != "create_plugin" or receipt.get("status") != "created"
            or any(proof.get(key) != value or not value for key, value in expected.items())
            or receipt.get("version") != plan["version"]
            or any(item.get("scope") != "USER" or item.get("discoverability") != "PRIVATE" for item in (receipt, readback))
            or readback.get("plugin_id") != receipt.get("plugin_id")
            or readback.get("current_release_id") != receipt.get("release_id")
            or readback.get("name") != plan["packageName"] or readback.get("version") != plan["version"]
            or readback.get("complete") is not True):
        raise ValueError("accepted metadata identity or source binding mismatch")
    acceptance = proof.get("acceptance", {})
    owned = proof.get("owned", {})
    if not isinstance(acceptance, dict) or not isinstance(owned, dict) or not isinstance(owned.get("plugins"), list):
        raise ValueError("invalid acceptance or personal ownership evidence")
    matching = [p for p in owned["plugins"] if isinstance(p, dict) and p.get("plugin_id") == receipt["plugin_id"]]
    if (acceptance.get("accepted") is not True or not isinstance(acceptance.get("reference"), str)
            or not acceptance["reference"].strip() or "next_cursor" not in owned or owned["next_cursor"] is not None
            or len(matching) != 1 or any(matching[0].get(k) != readback.get(k)
                for k in ("plugin_id", "name", "version", "current_release_id", "scope", "discoverability"))):
        raise ValueError("explicit acceptance and official personal ownership evidence required")
    path = ".codex-plugin/plugin.json"  # The release snapshot format already validated by this module.
    target, actual = safe_files(plan["files"]), safe_files(readback["files"])
    if set(target) != set(actual) or path not in target or any(target[k] != actual[k] for k in target if k != path):
        raise ValueError("non-wrapper files must match exactly")
    parsed = []
    for field, digest in (("sourceManifest", target[path]), ("observedManifest", actual[path])):
        text = proof.get(field)
        if not isinstance(text, str) or len(text.encode()) > 1_048_576 or hashlib.sha256(text.encode()).hexdigest() != digest:
            raise ValueError("raw manifest evidence digest mismatch")
        value = strict_json(text)
        if not isinstance(value, dict):
            raise ValueError("manifest must be an object")
        parsed.append(value)
    changes = manifest_changes(*parsed)
    allowed = {"/author/name", "/author/email", "/interface/developerName"}
    if (not changes or len(changes) > 3 or any(c["path"] not in allowed or c["after"].get("present") is not True
            or any(v.get("present") and (not isinstance(v.get("value"), str) or not v["value"].strip())
                   for v in (c["before"], c["after"])) for c in changes)
            or not isinstance(proof.get("changes"), list)
            or sorted(proof["changes"], key=lambda c: c.get("path", "")) != changes):
        raise ValueError("manifest differs outside the exact accepted values and actions")
    return {"method": "accepted_wrapper_metadata", "evidence": proof,
            "sourceManifestSha256": target[path], "observedManifestSha256": actual[path]}


def transition(state, plan, *, receipt=None, readback=None, rejection=None, accepted_metadata=None):
    """Mark before host sends; only exact official readback can resolve a sent plan."""
    if plan.get("planSha256") != plan_digest(plan) or not plan.get("tool"):
        raise ValueError("plan changed or does not require a save")
    for mapping in state.get("plugins", {}).values():
        for source in mapping.get("account", {}).values():
            saved = source.get("saveState", {})
            if (saved.get("status") not in (None, "verified")
                    and saved.get("resolution", {}).get("status") not in ("verified", "rejected")):
                raise ValueError("legacy unresolved save must be reconciled before another send")
    operations = state.setdefault("operations", {})
    operation = operations.get(plan["operationId"])
    if receipt is None and readback is None and rejection is None and accepted_metadata is None:
        if operation is not None:
            raise ValueError("operation already exists; never resend a recorded plan")
        if any(item.get("status") in ("pending", "unknown", "unverified") for item in operations.values()):
            raise ValueError("unresolved save; read back before any new send")
        operations[plan["operationId"]] = {"status": "pending", "plan": plan, "recordedAt": datetime.now(timezone.utc).isoformat()}
        return state
    if not operation or operation.get("plan") != plan or operation.get("status") not in ("pending", "unknown", "unverified"):
        raise ValueError("no matching unresolved operation")
    audit = None
    if accepted_metadata is not None:
        original_receipt = operation.get("receipt", receipt)
        if receipt is not None and original_receipt != receipt:
            raise ValueError("original successful receipt cannot be replaced")
        audit = accepted_metadata_record(plan, original_receipt, readback, accepted_metadata)
        receipt = original_receipt
    if rejection is not None:
        operation["resolution"] = rejection_record(rejection, plan["operationId"], plan["planSha256"],
                                                    plan["tool"], plan["params"].get("plugin_id"), operation["recordedAt"])
        operation["status"] = "rejected"
        return state
    if receipt is not None:
        operation["receipt"] = receipt
    operation["readback"] = readback
    successful_receipt = isinstance(receipt, dict) and receipt.get("status") in ("created", "updated")
    if not successful_receipt and not isinstance(readback, dict):
        operation["status"] = "unknown"
        return state
    remote_id = receipt.get("plugin_id") if successful_receipt else readback.get("plugin_id")
    release_id = receipt.get("release_id") if successful_receipt else readback.get("current_release_id")
    operation.update(status="unverified", remotePluginId=remote_id)
    expected = plan["params"].get("plugin_id")
    files_match = False
    if isinstance(readback, dict):
        try:
            files_match = safe_files(readback.get("files", {})) == plan["files"]
        except ValueError:
            pass
    if audit is not None:
        files_match = True
    owned = readback.get("owned", {}) if isinstance(readback, dict) else {}
    fresh_created = ("next_cursor" in owned and owned["next_cursor"] is None
                     and remote_id not in plan.get("priorObjectIds", [])
                     and len([x for x in owned.get("plugins", []) if x.get("name") == plan["packageName"]
                              and x.get("plugin_id") == remote_id]) == 1)
    if (not remote_id or (expected and expected != remote_id)
            or (not expected and not successful_receipt and not fresh_created)
            or (successful_receipt and (receipt.get("scope") != "USER"
                or receipt.get("discoverability") != "PRIVATE" or receipt.get("version") != plan["version"]))
            or not isinstance(readback, dict) or not readback.get("complete")
            or readback.get("plugin_id") != remote_id or readback.get("version") != plan["version"]
            or readback.get("name") != plan["packageName"]
            or readback.get("scope") != "USER" or readback.get("discoverability") != "PRIVATE"
            or readback.get("current_release_id") != release_id or not release_id
            or not files_match):
        return state
    operation.update(status="verified", currentReleaseId=release_id, reconciledFromReadback=not successful_receipt, installed="not_verified",
                     discovered="not_verified", runtime="not_verified")
    operation["verificationMethod"] = "accepted_wrapper_metadata" if audit else "exact_bytes"
    if audit is not None:
        operation["verification"] = audit
    state.setdefault("plugins", {}).setdefault(plan["packageName"], {}).update({"remotePluginId": remote_id,
        "version": plan["version"], "currentReleaseId": release_id,
        "sha256": plan["sha256"], "managedFiles": readback["files"], "sourceFiles": plan["files"]})
    return state


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def atomic_json(path, value, original=None):
    with write_lock(Path(path)):
        replace_bytes(Path(path), original, json_bytes(value))


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def read_optional(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def replace_bytes(path, original, target, before_publish=None, *, expected_id=None):
    def check_owner():
        if expected_id is not None and file_identity(path) != expected_id:
            raise ValueError(f"cannot prove ownership of configuration: {path}")

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        if (path.read_bytes() if path.exists() else None) != original:
            raise ValueError(f"{path}: content changed before write; prepare again")
        if target is None:
            check_owner()
            path.unlink()
            return
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".sync-", delete=False) as f:
            temporary = Path(f.name)
            f.write(target)
            f.flush()
            os.fsync(f.fileno())
        if before_publish:
            before_publish(file_identity(temporary))
        if read_optional(path) != original:
            raise ValueError(f"{path}: content changed during write")
        if original is None:
            # Atomic create: do not replace a competing writer's new file.
            os.link(temporary, path)
        else:
            check_owner()
            temporary.replace(path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def skill_name(raw):
    front = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)(.*)", raw.decode("utf-8-sig"), re.S)
    if not front or not front[2].strip():
        raise ValueError("missing skill header or body")
    names = re.findall(r"^name:[ \t]*([^\r\n]+)", front[1], re.M)
    if len(names) != 1 or not re.fullmatch(r"[\w.-]+", names[0].strip().strip("'\"")):
        raise ValueError("invalid skill name")
    return names[0].strip().strip("'\"")


def skill_roots(root, files, declared):
    prefix = PurePosixPath(declared)
    if prefix != PurePosixPath("skills"):
        raise ValueError("invalid skill directory")
    groups, seen = {}, set()
    for key in sorted(files):
        path = PurePosixPath(key)
        if path.name != "SKILL.md" or not path.is_relative_to(prefix):
            continue
        name = skill_name(files[key])
        if len(path.parts) < 3 or ".." in path.parts or name != path.parent.name:
            raise ValueError(f"skill directory mismatch: {key}")
        if name.casefold() in seen:
            raise ValueError(f"duplicate skill: {name}")
        seen.add(name.casefold())
        groups.setdefault(str(root / path.parent.parent), []).append(name)
    if not groups:
        raise ValueError(f"missing skills: {root}")
    return groups


MAIN_PROJECT = Path(r"D:\My Project\my-agent-skills")
DEV_MARKET = "my-agent-skills-marketplace-dev"


def development_roots(project, market):
    import runpy
    registry = runpy.run_path(str(project / "plugins/release-flow/skills/release-flow/scripts/release_flow.py"))["PLUGIN_REGISTRY"]
    roots = {}
    if market["name"] != DEV_MARKET or len(registry) != 9:
        raise ValueError("unexpected development source")
    for entry in market["plugins"]:
        name = entry["name"]
        folder = ".local/dev-plugin-packages" if registry[name].get("commandTool") else "plugins"
        if name in roots or entry["source"] != {"source": "local", "path": f"./{folder}/{name}"}:
            raise ValueError(f"duplicate or wrong development source: {name}")
        roots[name] = project / folder / name
    if roots.keys() != registry.keys():
        raise ValueError(f"{project / '.agents/plugins/marketplace.json'}: missing {sorted(registry.keys() - roots.keys())}")
    return roots


def check_path(path):
    if not path.is_absolute() or path.resolve() != path or any(
            p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
        raise ValueError(f"unsafe or redirected path: {path}")
    return path


def package_files(root):
    check_path(root)
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink() or path.is_junction() or path.name.startswith(".env"):
            raise ValueError(f"unsafe package member: {path}")
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def hashes(files):
    return {k: hashlib.sha256(v).hexdigest() for k, v in sorted(files.items())}


def file_difference(root, expected, actual):
    for key in sorted(expected.keys() | actual.keys()):
        if key not in actual:
            return f"missing {root / key}"
        if key not in expected:
            return f"unexpected {root / key}"
        if actual[key] != expected[key]:
            return f"changed {root / key}"
    return f"source or metadata changed at {root}"


def package_record(root, name, files, expected=None):
    digests = hashes(files)
    if expected is not None and digests != expected:
        raise ValueError(f"package content mismatch: {file_difference(root, expected, digests)}")
    meta = json.loads(files[".codex-plugin/plugin.json"])
    if meta["name"] != name:
        raise ValueError(f"package name mismatch: {name}")
    version_key(meta["version"])
    return {"path": str(root), "version": meta["version"], "files": digests,
            "roots": skill_roots(root, files, meta["skills"])}


def source_git(*args, request=None):
    import subprocess
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(MAIN_PROJECT), *args],
                            capture_output=True, timeout=30, input=request)
    if result.returncode:
        raise ValueError(f"cannot verify main source: {args[0]}")
    return result.stdout if request is not None else result.stdout.decode().strip()


def development_packages(selected=None):
    import runpy
    project = check_path(MAIN_PROJECT)
    if (Path(source_git("rev-parse", "--show-toplevel")) != project
            or source_git("remote", "get-url", "origin").removesuffix(".git") != "https://github.com/liuli195/my-agent-skills"):
        raise ValueError(f"unexpected main source: {project}")
    changed = source_git("status", "--porcelain", "-uall", "--", "plugins", ".agents/plugins", ".release-flow")
    if changed:
        raise ValueError(f"changed main source: {project}: {changed}")
    commit = source_git("rev-parse", "HEAD")
    roots = development_roots(project, read_json(project / ".agents/plugins/marketplace.json"))
    packages = {}
    for name, root in roots.items():
        if selected is not None and name not in selected:
            continue
        files = package_files(root)
        source = project / "plugins" / name
        proof = None
        if root != source:
            if ".development-package.json" not in files:
                raise ValueError(f"missing {root / '.development-package.json'}")
            proof = json.loads(files.pop(".development-package.json"))
            api = runpy.run_path(str(source / "python/management.py"))
            try:
                expected = hashes(api["_development_package_files"](project, source))
                identity = api["_implementation_identity_for_package"](source)
            except api["ManagementError"] as exc:
                raise ValueError(f"development proof unavailable: {name}") from exc
            if (proof["format"] != 1 or Path(proof["sourceRoot"]) != project
                    or proof["packageDirectory"] != f"plugins/{name}" or proof["files"] != expected
                    or proof["implementationIdentity"] != identity):
                raise ValueError(f"development proof mismatch: {root / '.development-package.json'}")
        else:
            tracked = source_git("ls-files", "-z", "--", f"plugins/{name}").rstrip("\0").split("\0")
            inventory = {item.removeprefix(f"plugins/{name}/") for item in tracked}
            if not files:
                raise ValueError(f"missing development package: {root}")
            if inventory != files.keys():
                missing = inventory - files.keys()
                if missing:
                    raise ValueError(f"missing development resource: {root / min(missing)}")
                raise ValueError(f"unexpected development resource: {root / min(files.keys() - inventory)}")
            expected = None
        record = package_record(root, name, files, expected)
        other = json.loads(files[".claude-plugin/plugin.json"])
        if other["name"] != name or other["version"] != record["version"]:
            raise ValueError(f"development manifest mismatch: {name}")
        packages[name] = dict(record, source=f"{name}@{DEV_MARKET}", commit=commit,
                              implementation=proof["implementationIdentity"] if proof else None)
    return packages


def verify_private_files(files, upstream, approved):
    import runpy
    for key in ("repository", "commit", "version", "archiveSha256", "license", "adaptations"):
        if upstream[key] != approved[key]:
            raise ValueError(f"private source mismatch: {key}")
    if upstream.get("packageVersion") != approved.get("packageVersion"):
        raise ValueError("private package version mismatch")
    original = dict(files)
    original.pop(".codex-plugin/plugin.json")
    roots = {p.removeprefix("./") for p in approved["skills"]}
    if {p[:-9] for p in original if p.endswith("/SKILL.md")} != roots:
        raise ValueError("private skill list mismatch")
    if upstream["adaptations"]:
        adapt = runpy.run_path(str(MAIN_PROJECT / "plugins/tool-lifecycle/private_sources.py"))["adapt_boolean"]
        for rule in reversed(upstream["adaptations"]):
            reverse = dict(rule, before=rule["after"], after=rule["before"])
            original[rule["path"]] = adapt(original[rule["path"]], reverse)
    license_info = approved["license"]
    actual = hashes(original)
    if actual != upstream["originalFiles"] or actual.get(license_info["path"]) != license_info["sha256"]:
        raise ValueError("private original files or license mismatch")


def check_release(snapshot, release):
    version_key(release["tagName"].removeprefix("v"))
    if (release["repository"] != "liuli195/my-agent-skills" or release["isDraft"] is not False
            or release["isPrerelease"] is not False or not release["publishedAt"]
            or release["repository"] != snapshot["metadataSource"]["repository"]
            or snapshot["sourceCommit"] != release["tagCommit"]
            or snapshot["releaseRef"] != "refs/tags/" + release["tagName"]):
        raise ValueError("release evidence mismatch")


def private_record(files, snapshot, release, approved, base):
    name = approved["name"]
    check_release(snapshot, release)
    version = approved.get("packageVersion", approved["version"])
    if snapshot["version"] != version or snapshot["packageName"] != name:
        raise ValueError("private release evidence mismatch")
    upstream = snapshot["upstream"]
    if hashlib.sha256(json.dumps(upstream, sort_keys=True).encode()).hexdigest() != snapshot["inputVersion"]:
        raise ValueError("private input mismatch")
    verify_private_files(files, upstream, approved)
    record = package_record(base / name / snapshot["sha256"], name, files)
    if record["version"] != version:
        raise ValueError("private version mismatch")
    return dict(record, source=snapshot["releaseRef"], snapshot=snapshot, release=release, approved=approved, modes={})


def check_private_tag(record, approved):
    ref = record["source"]
    if (source_git("rev-parse", ref + "^{commit}") != record["snapshot"]["sourceCommit"]
            or json.loads(source_git("show", ref + ":.release-flow/private-sources.json"))["sources"] != [approved]):
        raise ValueError("release tag or approved private source mismatch")


def read_private_bundle(bundle, evidence, approved, base):
    deadline = time.monotonic() + 120
    items = unpack_delivery_bundle(bundle, None, deadline)
    snapshot = snapshot_header(json.loads(items["snapshots.json"][0]), approved["name"],
                               evidence["expectedSha256"], "RELEASE")
    files, modes = archive_files(items, snapshot, deadline)
    if modes:
        raise ValueError("unexpected private executable")
    return private_record(files, snapshot, evidence["release"], approved, base), files


def archive_files(items, snapshot, deadline, *, tag=None):
    import io
    modes = {}
    artifact = snapshot["artifact"]
    stem = artifact.removesuffix(".zip")
    if (artifact != snapshot["packageName"] + "-" + snapshot["inputVersion"][:20] + ".zip"
            or snapshot["pluginPath"].replace("\\", "/").split("/")[-1] != stem):
        raise ValueError(f"artifact path mismatch: {artifact}")
    payload = items[artifact][0]
    if len(payload) != snapshot["sizeBytes"] or hashlib.sha256(payload).hexdigest() != snapshot["sha256"]:
        raise ValueError(f"archive mismatch: {artifact}")
    files = {k[len(stem)+1:]: v[0] for k, v in items.items() if k.startswith(stem + "/")}
    safe_files(hashes(files))
    expected = check_tag_inputs(tag[0], snapshot, tag[1], files) if tag else None
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        if (len(files) != len(archive.namelist()) or set(files) != set(archive.namelist())
                or len({k.casefold() for k in files}) != len(files)):
            raise ValueError(f"incomplete archive: {artifact}")
        for key, data in files.items():
            remaining_timeout(120, deadline)
            info = archive.getinfo(key)
            executable = items[stem + "/" + key][1] & 0o111
            archived = (info.external_attr >> 16) & 0o111
            if expected is not None:
                if archived != expected.get(key, 0):
                    raise ValueError(f"archive execution permissions differ from tag: {key}")
                if executable != expected.get(key, 0):
                    raise ValueError(f"expanded execution permissions differ from tag: {key}")
            if info.file_size != len(data) or archive.read(key) != data or executable != archived:
                raise ValueError(f"content or mode mismatch: {key}")
            if executable:
                modes[key] = executable
    return files, modes


def merge_skills(config, packages, occupied):
    entries = config.get("entries", [])
    if not isinstance(entries, list):
        raise ValueError("invalid skill entries")
    paths = {Path(entry["path"]) for entry in entries}
    names = {name.casefold() for name in occupied}
    added = []
    for package in packages.values():
        for root, skills in package["roots"].items():
            if Path(root) in paths:
                raise ValueError(f"unowned or duplicate path: {root}")
            for name in skills:
                if name.casefold() in names:
                    raise ValueError(f"duplicate skill: {name} at {root}")
                names.add(name.casefold())
            paths.add(Path(root))
            added.append({"path": root})
    return {**config, "entries": entries + added}


def user_skills(config, path, packages):
    home = path.parents[2]
    roots = {path.parent / "skills", home / ".agents/skills"}
    managed = {Path(root) for pkg in packages.values() for root in pkg["roots"]}
    for entry in config.get("entries", []):
        raw = entry["path"]
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("invalid user path")
        root = (path.parent / Path(raw).expanduser()).resolve()
        if root in managed or not root.exists():
            raise ValueError(f"unowned or missing user skill directory: {root}")
        roots.add(root)
        for nested in entry.get("include_only", []):
            if not isinstance(nested, str) or not (root / nested).resolve().is_relative_to(root):
                raise ValueError("invalid user skill filter")
            roots.add(root / nested)
    names = set()
    for root in roots:
        if root.exists():
            candidates = [root] if root.is_file() else [root / "SKILL.md", *root.glob("*/SKILL.md")]
            for skill in candidates:
                if skill.is_file() and skill.name == "SKILL.md":
                    names.add(skill_name(skill.read_bytes()))
    return names


def json_object(raw):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate JSON keys")
        return obj
    value = {} if raw is None else json.loads(raw, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def client_record(state, config):
    return state.get("skills", {}).get("antigravity", {}).get(str(config))


def with_record(state, config, record):
    clients = state.get("skills", {})
    entries = clients.get("antigravity", {})
    return json_bytes({**state, "skills": {**clients, "antigravity": {**entries, str(config): record}}})


def enable_skills(state, config, packages, occupied, apply, verify, *, initial=None, private_root=None, private_id=None):
    state_raw = read_optional(state)
    config_raw = read_optional(config)
    if initial is not None and (state_raw, config_raw) != initial:
        raise ValueError(f"{state} or {config}: inputs changed since initial read")
    saved = json_object(state_raw)
    previous = client_record(saved, config)
    if previous is not None and previous["packages"] != packages:
        old = previous["packages"]
        for name in sorted(old.keys() | packages.keys()):
            if old.get(name) != packages.get(name):
                prior, new = old.get(name, {}), packages.get(name, {})
                root = Path(new.get("path", prior.get("path", str(config))))
                detail = file_difference(root, prior.get("files", {}), new.get("files", {}))
                raise ValueError(f"{state}: {name}: {detail}; first enable cannot switch")
    if previous is not None and previous["status"] == "verified":
        current = json_object(config_raw)
        owned = previous["entries"]
        others = list(current.get("entries", []))
        for entry in owned:
            if others.count(entry) != 1:
                raise ValueError(f"{config}: expected one entry for {entry['path']}, found {others.count(entry)}")
            others.remove(entry)
        if merge_skills({"entries": []}, packages, occupied)["entries"] != owned:
            raise ValueError(f"{state}: managed entries differ from the package roots for {config}")
        verify()
        if read_optional(state) != state_raw or read_optional(config) != config_raw:
            raise ValueError(f"{state} or {config}: inputs changed during verification")
        return "unchanged" if apply else "checked"

    if previous is None:
        original, prior_state = config_raw, state_raw
    elif previous["status"] in ("pending", "written"):
        original = previous["original"].encode() if previous["original"] is not None else None
        prior_state = previous["priorState"].encode() if previous["priorState"] is not None else None
    else:
        raise ValueError(f"{state}: unknown local operation")
    before = json_object(original)
    planned = merge_skills(before, packages, occupied)
    target = json_bytes(planned)
    record = {"packages": packages, "entries": planned["entries"][len(before.get("entries", [])):],
              "original": original.decode() if original is not None else None,
              "configSha256": hashlib.sha256(target).hexdigest()}
    resume = previous is not None and previous["status"] == "written"
    if previous is not None:
        private_id = previous.get("privateId")
    config_id = file_identity(config) if config_raw is not None else None

    def require_identity():
        if private_root is not None and file_identity(private_root) != private_id:
            raise ValueError(f"cannot prove ownership of private directory: {private_root}")
        if config_id is not None and file_identity(config) != config_id:
            raise ValueError(f"cannot prove ownership of configuration: {config}")

    recovery = dict(record, priorState=prior_state.decode() if prior_state is not None else None,
                    privateId=private_id)

    def unfinished(status):
        return with_record(json_object(prior_state), config, dict(recovery, configId=config_id, status=status))

    pending = unfinished("pending")
    written = unfinished("written")
    final = with_record(saved, config, dict(record, status="verified"))
    if previous is not None and (state_raw != (written if resume else pending)
                                 or config_raw != (target if resume else original)):
        raise ValueError(f"{state}: cannot prove ownership of interrupted write to {config}")
    if previous is not None or apply:
        require_identity()
    if not apply:
        return "pending" if previous else "planned"
    if not resume:
        # A readable pending record may still be held open against replacement on Windows.
        replace_bytes(state, state_raw, pending)
    wrote_config = False
    active = written if resume else pending
    try:
        if not resume:
            def publishing(identity):
                nonlocal config_id
                require_identity()
                config_id = identity

            if read_optional(state) != pending:
                raise ValueError(f"{state}: pending record changed before configuration write")
            replace_bytes(config, original, target, before_publish=publishing, expected_id=config_id)
            wrote_config = True
            require_identity()
            written = unfinished("written")
            replace_bytes(state, pending, written)
            active = written
        if read_optional(config) != target:
            raise ValueError(f"{config}: configuration differs from planned entries")
        if read_optional(state) != written:
            raise ValueError(f"{state}: record differs from planned sources")
        verify()
        if read_optional(config) != target:
            raise ValueError(f"{config}: configuration changed during verification")
        require_identity()
        replace_bytes(state, written, final)
        active = final
        require_identity()
        if read_optional(state) != final or read_optional(config) != target:
            raise ValueError(f"{state} or {config}: final readback differs from plan")
    except Exception as exc:
        if read_optional(state) != active:
            raise ValueError(f"{state}: record changed; recovery blocked") from exc
        if wrote_config:
            if read_optional(config) != target:
                raise ValueError(f"{config}: concurrent change; retained {state}") from exc
            require_identity()
            replace_bytes(config, target, original, before_publish=publishing, expected_id=config_id)
            if read_optional(config) != original:
                raise ValueError(f"{config}: original not restored; retained {state}") from exc
            if original is not None:
                require_identity()
                if previous is not None:
                    # Restoring the original bytes published a new file. Rebind only this pending entry.
                    state_raw = with_record(saved, config, dict(previous, configId=config_id))
        # Restore only this invocation's changes, including on a pending retry.
        if active != state_raw:
            replace_bytes(state, active, state_raw)
        if read_optional(state) != state_raw:
            raise ValueError(f"{state}: record recovery failed") from exc
        raise
    return "applied"


def install_private(root, files, modes=None, track=None):
    check_path(root)
    created = not root.exists()
    if created:
        root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root.parent, prefix=".skills-") as tmp:
            staged = Path(tmp) / "package"
            for key, content in files.items():
                path = staged / key
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as out:
                    out.write(content)
                if modes and key in modes and os.name != "nt":
                    path.chmod(path.stat().st_mode | modes[key])
            if package_files(staged) != files or root.exists():
                raise ValueError("private staging or destination changed")
            if track:
                track(root, files, file_identity(staged))
            staged.rename(root)
    if package_files(root) != files:
        raise ValueError("private package content mismatch")
    return created


def apply_first_enable(root, files, state, config, old_state, old_config, apply):
    identity = file_identity(root) if root.exists() else None

    def track(path, contents, staged_id):
        nonlocal identity
        identity = staged_id

    created = install_private(root, files, track=track)
    try:
        if identity is None or file_identity(root) != identity:
            raise ValueError(f"cannot prove ownership of private directory: {root}")
        if read_optional(state) != old_state or read_optional(config) != old_config:
            raise ValueError("inputs changed after planning")
        return apply(private_id=identity)
    except Exception as exc:
        if created:
            identities = cleanup_identities(root, files, identity)
            if (read_optional(state) != old_state or read_optional(config) != old_config
                    or package_files(root) != files or file_identity(root) != identity):
                raise ValueError(f"recovery blocked; retained {root}: {exc}") from exc
            remove_known_files(root, files, identities)
        raise


def switch_selection(values, names):
    result = {}
    for value in values or []:
        name, _, mode = value.partition("=")
        if name not in names or mode not in ("dev", "release") or name in result:
            raise ValueError(f"unknown or duplicate selection: {value}")
        result[name] = mode
    if "plugin-sync" in result:
        result["plugin-sync"] = result.pop("plugin-sync")
    return result


def switch_entries(config, owned, old, new, occupied):
    if merge_skills({}, old, occupied)["entries"] != owned:
        raise ValueError("recorded entry ownership mismatch")
    entries = config["entries"]
    users = list(entries)
    for entry in owned:
        if users.count(entry) != 1:
            raise ValueError(f"missing, edited or duplicate entry: {entry['path']}")
        users.remove(entry)
    merge_skills({"entries": users}, new, occupied)
    replacements = {}
    for name, prior in old.items():
        if prior["roots"] != new[name]["roots"]:
            roots = list(new[name]["roots"])
            for path in prior["roots"]:
                replacements[path] = [{"path": p} for p in roots]
                roots = []
    return {**config, "entries": [item for e in entries for item in replacements.get(e["path"], [e])]}


def release_update(old, new):
    if old["source"].startswith("refs/tags/") and old["version"] == new["version"]:
        if old["files"] != new["files"] or old["modes"] != new["modes"]:
            raise ValueError(f"same version with different content: {old['path']}")
        return old
    return new


def tagged_inputs(commit, names):
    import ast
    import io
    registry_path = "plugins/release-flow/skills/release-flow/scripts/release_flow.py"
    tree = ast.parse(source_git("show", commit + ":" + registry_path))
    registry, = [ast.literal_eval(node.value) for node in tree.body
                 if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "PLUGIN_REGISTRY"]
    paths = {"plugins/tool-lifecycle/pack.py"}
    for name in names:
        paths.update(registry[name]["releaseInputs"])
    entries = {}
    for entry in source_git("ls-tree", "-rz", commit, "--", *sorted(paths)).rstrip("\0").split("\0"):
        header, path = entry.split("\t", 1)
        mode, kind, oid = header.split()
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ValueError(f"unexpected release input: {path}")
        entries[path] = (int(mode, 8) & 0o777, oid)
    stream = io.BytesIO(source_git("cat-file", "--batch", request="".join(
        oid + "\n" for _, oid in entries.values()).encode()))
    inputs = {}
    for path, (mode, oid) in entries.items():
        actual, kind, size = stream.readline().split()
        content = stream.read(int(size))
        if actual.decode() != oid or kind != b"blob" or len(content) != int(size) or stream.read(1) != b"\n":
            raise ValueError(f"cannot read release input: {path}")
        inputs[path] = mode, content
    return registry, inputs


def check_tag_inputs(record, snap, inputs, files):
    paths = record["releaseInputs"]
    name = snap["packageName"]
    if paths[0] != f"plugins/{name}":
        raise ValueError(f"unexpected release root: {name}")
    registered = dict(record, snapshotRepository=snap["metadataSource"]["repository"],
                      snapshotAccountMode="RELEASE", snapshotReleaseRef=snap["releaseRef"])
    digest = hashlib.sha256(json.dumps(registered, sort_keys=True).encode())
    digest.update(inputs["plugins/tool-lifecycle/pack.py"][1])
    expected = {}
    permissions = {}
    for raw in sorted(inputs):
        path = PurePosixPath(raw)
        if not any(path.is_relative_to(p) for p in paths):
            continue
        if set(path.parts) & {"__pycache__", "node_modules", ".git"} or path.suffix == ".pyc":
            continue
        mode, content = inputs[raw]
        digest.update(raw.encode() + b"\0" + str(mode).encode() + b"\0" + content + b"\0")
        if path.is_relative_to(paths[0]):
            key = path.relative_to(paths[0]).as_posix()
            expected[key] = content
            permissions[key] = mode & 0o111
    if digest.hexdigest() != snap["inputVersion"]:
        raise ValueError(f"{name}: release inputVersion mismatch")
    if record.get("releaseShape") == "npm":
        for key in (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json"):
            expected.pop(key, None)
            permissions.pop(key, None)
    if record.get("commandTool") or record.get("releaseShape") == "npm":
        mode, content = inputs["plugins/tool-lifecycle/python/management.py"]
        expected["python/management.py"] = content
        permissions["python/management.py"] = mode & 0o111
    if files.keys() != expected.keys():
        raise ValueError(f"{name}: release inventory mismatch: {sorted(expected.keys() ^ files.keys())}")
    for key, content in expected.items():
        if key == ".codex-plugin/plugin.json":  # pack.py enriches this manifest for account delivery.
            for metadata in (json.loads(files[key]), json.loads(content)):
                if metadata["name"] != name or metadata["version"] != snap["version"]:
                    raise ValueError(f"release manifest mismatch: {name}/{key}")
        elif files[key] != content:
            raise ValueError(f"{name}: release resource mismatch: {key}")
    return {k:v for k,v in permissions.items() if v}


def release_candidates(names, bundle, evidence, base):
    deadline = time.monotonic() + 120
    items = unpack_delivery_bundle(bundle, None, deadline)
    manifest = json_object(items["snapshots.json"][0])
    release = evidence["release"]
    results = {}
    tagged = None
    for name in names:
        snap = snapshot_header(manifest, name, evidence["expectedSha256"][name], "RELEASE")
        check_release(snap, release)
        ref = snap["releaseRef"]
        if source_git("rev-parse", ref + "^{commit}") != snap["sourceCommit"]:
            raise ValueError(f"release tag mismatch: {ref}")
        if tagged is None:
            tagged = tagged_inputs(snap["sourceCommit"], names)
        registry, inputs = tagged
        files, modes = archive_files(items, snap, deadline, tag=(registry[name], inputs))
        root = base / name / snap["sha256"]
        record = package_record(root, name, files)
        other = json.loads(files[".claude-plugin/plugin.json"])
        if other["name"] != name or other["version"] != snap["version"]:
            raise ValueError(f"release manifest mismatch: {name}")
        results[name] = (dict(record, source=ref, snapshot=snap, release=release, modes=modes), files)
    return results


def file_identity(path):
    info = path.stat()
    if not info.st_ino:
        raise ValueError(f"file identity unavailable: {path}")
    return [info.st_dev, info.st_ino]


def assert_unused(root, records, config, original):
    for client in records.get("skills", {}).values():
        for entry in client.values():
            if entry.get("status") != "verified" or any(
                    Path(p["path"]).is_relative_to(root) for p in entry["packages"].values()):
                raise ValueError(f"still in use or unknown: {root}")
    for entry in json_object(original)["entries"]:
        path = (config.parent / Path(entry["path"]).expanduser()).resolve()
        if path.is_relative_to(root) or root.is_relative_to(path):
            raise ValueError(f"user entry references {root}")


def journal_digest(journal):
    fields = {k:v for k,v in journal.items() if k != "journalSha256"}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def check_switch_journal(journal, state):
    required = {"status", "original", "target", "priorState", "created", "publishedId", "journalSha256"}
    if (set(journal) not in (required, required | {"candidate"})
            or any(set(item) != {"path", "identity", "files"} for item in journal["created"])):
        raise ValueError(f"cannot prove switch ownership: unexpected journal fields at {state}")
    if journal["journalSha256"] != journal_digest(journal):
        raise ValueError(f"cannot prove switch ownership: journal changed at {state}")


def confirm_record_writable(state, raw):
    replace_bytes(state, raw, raw)
    if read_optional(state) != raw:
        raise ValueError(f"record changed during write check: {state}")


def rollback_switch(state, config, active, journal, check_old, *, base=None, restarting=False):
    try:
        check_switch_journal(journal, state)
        raw = journal["priorState"].encode()
        prior = client_record(json_object(raw), config)
        current_state = json_object(active)
        if (not prior or prior.get("status") != "verified" or journal.get("status") != "switching"
                or client_record(current_state, config) != journal):
            raise ValueError(f"cannot prove switch ownership: {state}")
        # Account receipts and other clients can change while a switch is interrupted.
        raw = with_record(current_state, config, prior)
        original, target = journal["original"].encode(), journal["target"].encode()
        check_old()
        if read_optional(state) != active:
            raise ValueError(f"concurrent record change: {state}")
        current = read_optional(config)
        if current != original and (current != target or file_identity(config) != journal["publishedId"]):
            raise ValueError(f"cannot prove ownership: {config}")
        batch = []
        for item in reversed(journal.get("created", [])):
            root = check_path(Path(item["path"]))
            if (root.parent.parent != base or not re.fullmatch("[a-f0-9]{64}", root.name)
                    or not re.fullmatch("[a-z0-9-]+", root.parent.name)):
                raise ValueError(f"unsafe recovery directory: {root}")
            if not root.exists():
                continue
            assert_unused(root, json_object(raw), config, original)
            identities = cleanup_identities(root, item["files"], item["identity"])
            files = package_files(root)
            if hashes(files) != item["files"] or file_identity(root) != item["identity"]:
                raise ValueError(f"changed recovery inputs; retained {root}")
            check_cleanup_members(identities)
            batch.append((root, files, identities))

        def check_batch(expected_config):
            for root, files, identities in batch:
                if package_files(root) != files:
                    raise ValueError(f"changed recovery inputs; retained {root}")
                check_cleanup_members(identities)
            if read_optional(state) != active or read_optional(config) != expected_config:
                raise ValueError(f"changed recovery inputs: {state} or {config}")

        if restarting:
            confirm_record_writable(state, active)
        check_batch(current)
        if current != original:
            replace_bytes(config, target, original, expected_id=journal["publishedId"])
        if read_optional(config) != original:
            raise ValueError(f"configuration recovery failed: {config}")
        check_old()
        check_batch(original)
        for root, files, identities in batch:
            if read_optional(state) != active or read_optional(config) != original:
                raise ValueError(f"changed recovery inputs; retained {root}")
            remove_known_files(root, files, identities)
            if root.exists():
                raise ValueError(f"recovery directory still present: {root}")
        if read_optional(config) != original:
            raise ValueError(f"configuration changed during recovery: {config}")
        replace_bytes(state, active, raw)
        if read_optional(state) != raw or read_optional(config) != original:
            raise ValueError("original record or configuration changed")
    except Exception as exc:
        raise ValueError(f"not restored: {exc}; preserve {state}, restore old resources and recheck") from exc


def switch_transaction(state, config, raw, original, final, target, check_old, check_new,
                       *, before_commit=None, check_restored=None, installs=(), base=None):
    if read_optional(state) != raw or read_optional(config) != original:
        raise ValueError(f"{state} or {config}: changed before switch")
    check_old()
    prior = client_record(json_object(raw), config)
    journal = {"status": "switching", "original": original.decode(), "target": target.decode(),
               "priorState": with_record({}, config, prior).decode(), "created": [], "publishedId": None}
    if before_commit:
        journal["candidate"] = client_record(json_object(final), config)
    active = None

    def remember(identity, created=None):
        nonlocal active, journal
        candidate = dict(journal, publishedId=identity)
        if created is not None:
            candidate["created"] = [*journal["created"], created]
        candidate["journalSha256"] = journal_digest(candidate)
        pending = with_record(json_object(raw), config, candidate)
        replace_bytes(state, raw if active is None else active, pending)
        active, journal = pending, candidate
        if read_optional(state) != pending:
            raise ValueError(f"switch journal readback mismatch: {state}")

    def track(root, files, identity):
        remember(None, {"path":str(root), "identity":identity, "files":hashes(files)})

    try:
        for root, files, modes in installs:
            install_private(root, files, modes, track)
        if base is not None:
            check_new()
        check_old()
        if original != target:
            replace_bytes(config, original, target, before_publish=remember)
        else:
            remember(None)
        if read_optional(config) != target or read_optional(state) != active:
            raise ValueError("switch readback mismatch")
        check_new()
        if before_commit:
            before_commit()
        check_old()
        if read_optional(config) != target:
            raise ValueError(f"{config}: changed while checking new packages")
        replace_bytes(state, active, final)
        active = final
        if read_optional(state) != final or read_optional(config) != target:
            raise ValueError("final switch readback mismatch")
    except Exception as exc:
        if active is None:
            raise
        try:
            if active == final:
                pending = with_record(json_object(raw), config, journal)
                replace_bytes(state, final, pending)
                active = pending
            rollback_switch(state, config, active, journal, check_restored or check_old, base=base)
        except Exception as recovery:
            raise ValueError(f"switch failed: {exc}; attempted rollback of {config} and {state}; "
                             f"{recovery}; retain evidence and recheck before retrying") from recovery
        raise ValueError(f"switch failed: {exc}; old sources restored and verified") from exc


def verify_packages(packages, base, refresh=()):
    dev = {k for k, v in packages.items() if "snapshot" not in v}
    live = development_packages(dev) if dev else {}
    checked = dict(packages)
    for name, saved in packages.items():
        root = Path(saved["path"])
        if name in dev:
            current = live[name]
            if dict(current, commit=saved["commit"]) != saved:
                if name not in refresh or saved["path"] != current["path"] or saved["source"] != current["source"]:
                    raise ValueError(f"{name}: {file_difference(root, saved['files'], current['files'])}")
                checked[name] = current
            continue
        snap = saved["snapshot"]
        if (not re.fullmatch("[a-f0-9]{64}", snap["sha256"]) or not re.fullmatch("[a-z0-9-]+", name)
                or root != base / name / snap["sha256"]):
            raise ValueError(f"unmanaged release directory: {root}")
        files = package_files(root)
        record = package_record(root, name, files, saved["files"])
        snapshot_header({"version": 1, "plugins": {name:snap}}, name, snap["sha256"], "RELEASE")
        check_release(snap, saved["release"])
        if (saved["source"] != snap["releaseRef"] or saved["version"] != snap["version"]
                or any(saved[key] != value for key, value in record.items())):
            raise ValueError(f"installed release proof changed: {root}")
        if "approved" in saved:
            approved = saved["approved"]
            if approved["name"] != name or saved.get("modes", {}) != {}:
                raise ValueError(f"private approval mismatch: {root}")
            private_record(files, snap, saved["release"], approved, base)
        if os.name != "nt":
            for key in files:
                if (root / key).stat().st_mode & 0o111 != saved.get("modes", {}).get(key, 0):
                    raise ValueError(f"execution permissions changed: {root / key}")
    return checked


def interrupted_switch(args, state, config, raw, journal, base):
    if args.select or args.bundle or args.evidence or args.refresh or args.cleanup or args.unused_proof:
        raise ValueError(f"interrupted switch: recover {state} first without new selections")
    check_switch_journal(journal, state)
    prior = client_record(json_object(journal["priorState"].encode()), config)
    if not prior or prior["status"] != "verified":
        raise ValueError(f"missing recovery evidence for {config}")
    if args.apply:
        def check_prior():
            packages = prior["packages"]
            verify_packages(packages, base)
            current = json_object(journal["original"].encode())
            users = {"entries":[e for e in current["entries"] if e not in prior["entries"]]}
            switch_entries(current, prior["entries"], packages, packages, user_skills(users, config, packages))
        rollback_switch(state, config, raw, journal, check_prior, base=base, restarting=True)
    print(json.dumps({"status": "restored" if args.apply else "pending", "phase": "switching",
                      "reason": "interrupted switch", "state": str(state), "config": str(config)}))
    return 0 if args.apply else 1


def sync_script(package):
    return Path(package["path"]) / "skills/plugin-sync/scripts/plugin_sync.py"


def fresh_check(state, package, target):
    import subprocess
    import sys
    script = sync_script(package)
    cmd = [sys.executable, "-B", str(script), "skills", "--client", "antigravity",
           "--state", str(state), "--verify-switch", hashlib.sha256(target).hexdigest()]
    try:
        child = subprocess.run(cmd, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"verification timed out: {script}") from exc
    if child.returncode or json.loads(child.stdout)["status"] != "checked":
        raise ValueError(f"new process could not verify {script}: {(child.stdout or child.stderr)[:500]!r}")


def verify_switch_child(args, state, config, raw, original, saved, base):
    if saved and saved["status"] == "switching":
        check_switch_journal(saved, state)
    if (args.apply or not saved or saved["status"] != "switching" or saved["target"].encode() != original
            or hashlib.sha256(original).hexdigest() != args.verify_switch):
        raise ValueError(f"invalid verification request: {state}")
    candidate = saved["candidate"]
    packages = candidate["packages"]
    if sync_script(packages["plugin-sync"]) != Path(__file__).resolve():
        raise ValueError("wrong verification executable")
    verify_packages(packages, base)
    current = json_object(original)
    users = {"entries":[e for e in current["entries"] if e not in candidate["entries"]]}
    switch_entries(current, candidate["entries"], packages, packages, user_skills(users, config, packages))
    if read_optional(state) != raw or read_optional(config) != original:
        raise ValueError("inputs changed during new process verification")
    print(json.dumps({"status":"checked"}))
    return 0


def switch_command(args, state, config, raw, original, saved, base):
    old = saved["packages"]
    private, = [k for k, v in old.items() if "approved" in v]
    if len(old) != 10 or original is None:
        raise ValueError(f"incomplete installation: {state} or {config}")
    selected = switch_selection(args.select, old)
    if selected.get(private) == "dev":
        raise ValueError("private development source forbidden")
    if args.previous_bundle and private not in selected:
        raise ValueError("previous bundle requires a private release selection")
    to_release = [k for k, mode in selected.items() if mode == "release"]
    to_dev = [k for k, mode in selected.items() if mode == "dev"]
    if bool(to_release) != bool(args.bundle) or bool(args.bundle) != bool(args.evidence):
        raise ValueError("selecting releases requires one --bundle and --evidence pair")
    if args.refresh and (not to_dev or to_release or any("snapshot" in old[k] for k in to_dev)):
        raise ValueError("refresh only explicitly selected active development sources")
    if args.unused_proof and not args.cleanup:
        raise ValueError("unused proof without cleanup target")
    current = json_object(original)
    users = {**current, "entries": [e for e in current["entries"] if e not in saved["entries"]]}
    occupied = user_skills(users, config, old)
    switch_entries(current, saved["entries"], old, old, occupied)
    checked = verify_packages(old, base, to_dev if args.refresh else ())
    new = dict(checked)
    if args.cleanup:
        return cleanup_release(args, base, state, config, raw, original, saved)
    needed = {k for k in to_dev if "snapshot" in old[k]}
    if needed:
        dev = development_packages(needed)
        for name in needed:
            new[name] = dev[name]
    installs = {}
    if to_release:
        evidence = read_json(args.evidence)
        own = [k for k in to_release if k != private]
        candidates = release_candidates(own, Path(args.bundle), evidence, base) if own else {}
        if private in to_release:
            approved, = read_json(MAIN_PROJECT / ".release-flow/private-sources.json")["sources"]
            prior = old[private]
            if approved["name"] != private or prior["approved"]["name"] != private:
                raise ValueError("unregistered private package")
            check_private_tag(prior, prior["approved"])
            if "modes" not in prior:
                if not args.previous_bundle:
                    raise ValueError("previous private release bundle required for permission proof")
                proof, _ = read_private_bundle(Path(args.previous_bundle),
                    {"release": prior["release"], "expectedSha256": prior["snapshot"]["sha256"]},
                    prior["approved"], base)
                if proof != dict(prior, modes={}):
                    raise ValueError("previous private release proof mismatch")
                old = {**old, private: proof}
            candidate, files = read_private_bundle(Path(args.bundle),
                dict(evidence, expectedSha256=evidence["expectedSha256"][private]), approved, base)
            check_private_tag(candidate, approved)
            if version_key(candidate["version"]) < version_key(prior["version"]):
                raise ValueError("private release downgrade forbidden")
            candidates[private] = candidate, files
        for name in to_release:
            candidate, files = candidates[name]
            for previous in saved.get("releaseHistory", {}).get(name, {}).values():
                release_update(previous, candidate)
            for previous in saved.get("retired", {}).values():
                if previous["snapshot"]["packageName"] == name:
                    release_update(previous, candidate)
            new[name] = release_update(old[name], candidate)
            if new[name] != old[name]:
                root = check_path(Path(candidate["path"]))
                if root.exists():
                    verify_packages({name:candidate}, base)
                installs[name] = files
    target = switch_entries(current, saved["entries"], old, new, user_skills(users, config, new))
    changed = [k for k in selected if new[k] != old[k]]
    if read_optional(state) != raw or read_optional(config) != original:
        raise ValueError(f"{state} or {config}: changed during planning")
    owned = merge_skills({}, new, set())["entries"]
    status = "unchanged" if args.apply else "checked"
    if changed:
        status = "planned"
    if changed and args.apply:
        target_raw = original if target == current else json_bytes(target)
        retired = dict(saved.get("retired", {}))
        history = saved.get("releaseHistory", {})
        for name in changed:
            if "snapshot" in old[name]:
                history.setdefault(name, {})[old[name]["version"]] = {
                    k:old[name][k] for k in ("source","path","version","files","modes")}
                root = check_path(Path(old[name]["path"]))
                retired[str(root)] = dict(old[name], retiredIdentity=file_identity(root))
            retired.pop(new[name]["path"], None)
        record = dict(saved, packages=new, entries=owned, retired=retired, releaseHistory=history,
                      configSha256=hashlib.sha256(target_raw).hexdigest())
        final = with_record(json_object(raw), config, record)

        def verify_active(packages):
            verify_packages(packages, base)
            merge_skills({}, packages, user_skills(users, config, packages))

        pending = [(Path(new[k]["path"]), files, new[k]["modes"]) for k, files in installs.items()]
        verify_child = None
        if "plugin-sync" in changed:
            verify_child = lambda: fresh_check(state, new["plugin-sync"], target_raw)
        switch_transaction(state, config, raw, original, final, target_raw,
                           lambda: verify_active(checked), lambda: verify_active(new),
                           before_commit=verify_child, check_restored=lambda: verify_active(old),
                           installs=pending, base=base)
        status = "applied"
    print(json.dumps({"status":status, "client":args.client, "config":str(config), "changed":changed,
                      "add":[e["path"] for e in owned if e not in saved["entries"]],
                      "remove":[e["path"] for e in saved["entries"] if e not in owned],
                      "packages":{k:{field:v[field] for field in ("source","version","path","roots")}
                                  for k,v in new.items()}, "sessionVerified":False}))
    return 0


def cleanup_identities(root, files, identity):
    # Bind all expected members before the first content scan, including their parents.
    identities = {root:identity}
    for relative in files:
        target = root / relative
        if not target.is_relative_to(root) or ".." in target.parts:
            raise ValueError(f"unsafe cleanup member: {target}")
        for path in (target, *target.parents):
            if path in identities:
                break
            identities[path] = file_identity(check_path(path))
    return identities


def check_cleanup_members(identities):
    for path, expected in identities.items():
        if file_identity(check_path(path)) != expected:
            raise ValueError(f"package member changed; retained {path}")


def remove_known_files(root, files, identities):
    def check_member(path):
        check_path(path)
        for member in (path, *path.parents):
            if file_identity(member) != identities[member]:
                raise ValueError(f"package member changed; retained {member}")
            if member == root:
                break

    if package_files(root) != files:
        raise ValueError(f"content changed; retained {root}")
    check_cleanup_members(identities)
    folders = {root}
    for relative, content in files.items():
        target = root / relative
        check_member(target)
        if target.read_bytes() != content:
            raise ValueError(f"cleanup blocked: {target}")
        check_member(target)
        target.unlink()
        folders.update(p for p in target.parents if p.is_relative_to(root))
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        check_member(folder)
        folder.rmdir()


def cleanup_release(args, base, state, config, raw, original, saved):
    if args.select or args.bundle or args.refresh or not args.unused_proof:
        raise ValueError("cleanup requires separate authorization and unused proof")
    root = check_path(Path(args.cleanup))
    old = saved.get("retired", {}).get(str(root))
    if not old or "snapshot" not in old or "approved" in old:
        raise ValueError(f"not a retired managed release: {root}")
    snap = old["snapshot"]
    proof = dict(read_json(args.unused_proof))
    if (old["path"] != str(root) or root != base / snap["packageName"] / snap["sha256"]
            or proof.get("path") != str(root) or proof.get("sha256") != snap["sha256"]
            or proof.get("approved") is not True or proof.get("unused") is not True
            or proof.get("configSha256") != hashlib.sha256(original).hexdigest()):
        raise ValueError(f"missing or stale cleanup approval: {root}")
    records = json_object(raw)
    assert_unused(root, records, config, original)
    identity = old.get("retiredIdentity")
    if identity != file_identity(root):
        raise ValueError(f"missing or changed retired directory identity: {root}")
    identities = cleanup_identities(root, old["files"], identity)
    files = package_files(root)
    verify_packages({snap["packageName"]:old}, base)
    check_cleanup_members(identities)
    if (hashes(files) != old["files"] or file_identity(root) != identity
            or read_optional(state) != raw or read_optional(config) != original):
        raise ValueError(f"cleanup inputs changed: {root}")
    if args.apply:
        if read_json(args.unused_proof) != proof or read_optional(state) != raw or read_optional(config) != original:
            raise ValueError(f"cleanup approval or references changed: {root}")
        assert_unused(root, records, config, original)
        confirm_record_writable(state, raw)
        if (read_json(args.unused_proof) != proof or read_optional(state) != raw
                or read_optional(config) != original):
            raise ValueError(f"cleanup approval or references changed: {root}")
        remove_known_files(root, files, identities)
        if root.exists() or read_optional(config) != original:
            raise ValueError(f"cleanup incomplete or configuration changed: {root}")
        retired = dict(saved["retired"])
        del retired[str(root)]
        final = with_record(records, config, dict(saved, retired=retired))
        replace_bytes(state, raw, final)
        if read_optional(state) != final or read_optional(config) != original or root.exists():
            raise ValueError(f"cleanup readback failed: {root}, {state}, {config}")
    print(json.dumps({"status":"applied" if args.apply else "planned", "cleanup":str(root)}))
    return 0


@contextmanager
def exclusive_lock(path):
    # The OS releases this lock on process exit. Never remove a shared lock file.
    check_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError(f"cannot acquire exclusive lock: {path}: {exc}") from exc
        yield


def skills_lock():
    return exclusive_lock(Path.home() / ".gemini/plugin-sync/skills.lock")


@contextmanager
def write_lock(path):
    path = path.absolute()
    with exclusive_lock(path.with_name(path.name + ".sync-lock")):
        legacy = path.with_name(path.name + ".lock")
        if legacy.exists() or legacy.is_symlink():
            raise ValueError(f"legacy lock present; verify ownership before retrying: {legacy}")
        if path.exists() and not os.access(path, os.W_OK):
            raise ValueError(f"not writable: {path}")
        yield


def skills_command(args):
    home = Path.home()
    config = check_path(home / ".gemini/config/skills.json")
    base = check_path(home / ".gemini/plugin-sync/packages")
    state = check_path(Path(args.state))
    if state == config or state.is_relative_to(base) or state.is_relative_to(MAIN_PROJECT / "plugins"):
        raise ValueError("invalid state path")
    if args.apply:
        # Reserve the shared account record before changing any managed files.
        with write_lock(state), write_lock(config):
            return sync_skills(args, state, config, base)
    return sync_skills(args, state, config, base)


def sync_skills(args, state, config, base):
    from functools import partial
    old_state, old_config = read_optional(state), read_optional(config)
    saved = client_record(json_object(old_state), config)
    if args.previous_bundle and (not saved or saved["status"] != "verified" or not args.select):
        raise ValueError("previous bundle requires a verified private upgrade")
    if args.verify_switch:
        return verify_switch_child(args, state, config, old_state, old_config, saved, base)
    if saved and saved["status"] == "switching":
        return interrupted_switch(args, state, config, old_state, saved, base)
    if saved and saved["status"] == "verified":
        installed = saved["packages"]
        first_selection = sorted(f"{k}=release" if "approved" in p else f"{k}=dev"
                                 for k, p in installed.items())
        switched = any("modes" in p and "approved" not in p for p in installed.values())
        if (args.refresh or args.cleanup or args.previous_bundle or switched or saved.get("releaseHistory")
                or (not args.bundle and len(installed) == 10)
                or (args.select and sorted(args.select) != first_selection)):
            return switch_command(args, state, config, old_state, old_config, saved, base)
    if args.refresh or args.cleanup or args.unused_proof:
        raise ValueError("refresh or cleanup requires a verified installation")
    if bool(args.bundle) != bool(args.evidence) or (not saved and not args.bundle):
        raise ValueError(f"{state}: missing private --bundle and --evidence for first enable")
    packages = development_packages()
    approved, = read_json(MAIN_PROJECT / ".release-flow/private-sources.json")["sources"]
    name = approved["name"]
    selection = [f"{k}=dev" for k in packages] + [f"{name}=release"]
    if args.select and sorted(args.select) != sorted(selection):
        raise ValueError("first enable requires all development sources and the approved private release")
    if args.bundle and args.evidence:
        evidence = read_json(args.evidence)
        record, files = read_private_bundle(Path(args.bundle), evidence, approved, base)
    else:
        prior = saved["packages"][name]
        snapshot = prior["snapshot"]
        if not re.fullmatch("[a-f0-9]{64}", snapshot["sha256"]):
            raise ValueError("invalid saved archive identity")
        root = base / name / snapshot["sha256"]
        files = package_files(root)
        if hashes(files) != prior["files"]:
            raise ValueError(file_difference(root, prior["files"], hashes(files)))
        record = private_record(files, snapshot, prior["release"], approved, base)
    check_private_tag(record, approved)
    if saved and "modes" not in saved["packages"][name]:
        # Rechecking an older first-enable record must not silently migrate it.
        record.pop("modes", None)
    packages[name] = record
    root = check_path(Path(record["path"]))
    if root.exists():
        actual = package_files(root)
        if actual != files:
            raise ValueError(f"private destination conflict: {file_difference(root, files, actual)}")
    if saved:
        if not root.exists():
            raise ValueError(f"recorded private package missing: {root}")
        for key, package in packages.items():
            if key != name:
                package["commit"] = saved["packages"][key]["commit"]
    current = json_object(old_config)
    if saved:
        owned = saved["entries"]
        current = {**current, "entries": [e for e in current.get("entries", []) if e not in owned]}
    occupied = user_skills(current, config, packages)

    def verify():
        actual = package_files(root)
        if actual != files:
            raise ValueError(f"private package readback failed: {file_difference(root, files, actual)}")
        for key, latest in development_packages().items():
            if dict(latest, commit=packages[key]["commit"]) != packages[key]:
                detail = file_difference(Path(latest["path"]), packages[key]["files"], latest["files"])
                raise ValueError(f"development package changed during enable: {detail}")

    enable = partial(enable_skills, state, config, packages, occupied, verify=verify,
                     initial=(old_state, old_config), private_root=root)
    if saved and saved["status"] == "verified":
        status = enable(apply=args.apply)
    else:
        status = enable(apply=False)
        if args.apply:
            status = apply_first_enable(root, files, state, config, old_state, old_config,
                                        partial(enable, apply=True))
    details = {}
    additions = [r for p in packages.values() for r in p["roots"]] if status == "planned" else []
    if status == "pending":
        phase = saved["status"]
        if phase == "pending":
            additions = [entry["path"] for entry in saved["entries"]]
            reason = "interrupted before configuration write"
        else:
            reason = "configuration written; verification and final record outstanding"
        details = {"phase": phase, "reason": reason, "state": str(state)}
    print(json.dumps({"status": status, "client": args.client, "config": str(config),
                      "add": additions, **details,
                      "packages": {k: {field: v[field] for field in ("source", "version", "path", "roots")}
                                   for k, v in packages.items()}, "sessionVerified": False}))
    return 1 if status == "pending" else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    skills = commands.add_parser("skills")
    skills.add_argument("--client", choices=["antigravity"], required=True)
    skills.add_argument("--state", required=True)
    skills.add_argument("--bundle")
    skills.add_argument("--previous-bundle")
    skills.add_argument("--evidence")
    skills.add_argument("--select", action="append")
    skills.add_argument("--refresh", action="store_true")
    skills.add_argument("--cleanup")
    skills.add_argument("--unused-proof")
    skills.add_argument("--apply", action="store_true")
    skills.add_argument("--verify-switch", help=argparse.SUPPRESS)
    prepare = commands.add_parser("prepare")
    for name in ("bundle", "delivery-dir", "plugin", "expected-sha256", "evidence", "output"):
        prepare.add_argument("--" + name, required=True)
    record = commands.add_parser("record")
    for name in ("state", "plan"):
        record.add_argument("--" + name, required=True)
    record.add_argument("--receipt")
    record.add_argument("--readback")
    record.add_argument("--rejection-evidence")
    record.add_argument("--accepted-metadata", help="Exact user-accepted wrapper differences bound to this successful create")
    legacy = commands.add_parser("reconcile-legacy")
    for name in ("state", "plugin", "mode", "success", "readback"):
        legacy.add_argument("--" + name, required=True)
    legacy.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    staging = None
    try:
        if args.action == "skills":
            if args.apply:
                with skills_lock():
                    return skills_command(args)
            return skills_command(args)
        if args.action == "prepare":
            evidence = read_json(args.evidence)
            root = Path(args.delivery_dir)
            if root.is_symlink():
                raise ValueError("delivery root must not be a link")
            root.mkdir(parents=True, exist_ok=True)
            staging = Path(tempfile.mkdtemp(prefix=".creator-package-", dir=root))
            deadline = time.monotonic() + 120
            manifest = unpack_delivery_bundle(Path(args.bundle), staging, deadline)
            snapshot = verified_snapshot(manifest, args.plugin, args.expected_sha256, "RELEASE", deadline)
            release = evidence["release"]
            if (release.get("isDraft") is not False or release.get("isPrerelease") is not False
                    or not release.get("publishedAt") or release.get("tagCommit") != snapshot["sourceCommit"]
                    or snapshot["releaseRef"] != "refs/tags/" + release.get("tagName", "")
                    or release.get("repository") != snapshot["metadataSource"]["repository"]):
                raise ValueError("official published release evidence does not match package")
            directory = Path(snapshot["pluginPath"])
            target = {f.relative_to(directory).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
                      for f in directory.rglob("*") if f.is_file()}
            owned = evidence.get("owned", {})
            personal = "next_cursor" in owned and owned["next_cursor"] is None and isinstance(owned.get("plugins"), list)
            current = evidence.get("current")
            if current and not any(x.get("plugin_id") == current.get("plugin_id") for x in owned.get("plugins", [])):
                raise ValueError("object is not in the complete personal account listing")
            plan = prepare_plan(snapshot, current, evidence.get("files", {}), target,
                managed_files=evidence.get("managedFiles", []), inventory_complete=evidence.get("complete") is True,
                personal_context=personal, owned_plugins=owned.get("plugins", []),
                verified_operation=evidence.get("verifiedOperation"))
            atomic_json(args.output, plan)
            print(json.dumps(plan, ensure_ascii=False))
        elif args.action == "reconcile-legacy":
            path = Path(args.state)
            original = path.read_bytes()
            state = reconcile_legacy(json.loads(original), args.plugin, args.mode,
                                     read_json(args.success), read_json(args.readback))
            if args.apply:
                atomic_json(path, state, original)
            print(json.dumps({"status": "reconciled" if args.apply else "checked", "accountWrites": 0}, ensure_ascii=False))
        else:
            if args.rejection_evidence and (args.receipt or args.readback or args.accepted_metadata):
                raise ValueError("rejection evidence and success/readback modes are exclusive")
            accepted_metadata = None
            if args.accepted_metadata:
                accepted_metadata = strict_json(Path(args.accepted_metadata).read_text(encoding="utf-8"))
                if not isinstance(accepted_metadata, dict) or not args.readback:
                    raise ValueError("accepted metadata requires an object and complete readback")
            plan = read_json(args.plan)
            path = Path(args.state)
            original = path.read_bytes() if path.exists() else None
            state = json.loads(original) if original else {}
            if not args.receipt and not args.readback and not args.rejection_evidence and not args.accepted_metadata:
                archive = Path(plan["params"]["archive"])
                if hashlib.sha256(archive.read_bytes()).hexdigest() != plan["sha256"]:
                    raise ValueError("reviewed archive changed; do not send")
            transition(state, plan, receipt=read_json(args.receipt) if args.receipt else None,
                       readback=read_json(args.readback) if args.readback else None,
                       rejection=read_json(args.rejection_evidence) if args.rejection_evidence else None,
                       accepted_metadata=accepted_metadata)
            atomic_json(path, state, original)
            print(json.dumps(state, ensure_ascii=False))
        return 0
    except (SwitchError, ValueError, KeyError, OSError, TypeError, AttributeError, SyntaxError, zipfile.BadZipFile, tarfile.TarError) as error:
        details = {}
        if args.action == "skills":
            details = {"config": str(Path.home() / ".gemini/config/skills.json"), "state": args.state,
                       "bundle": args.bundle, "evidence": args.evidence}
        print(json.dumps({"status": "blocked", "error": str(error), "accountWrites": 0, "retainedDirectory": str(staging) if staging else None, **details}, ensure_ascii=False))
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
