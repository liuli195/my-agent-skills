import json
from pathlib import Path
import runpy

import pytest


PLUGIN_SYNC_ROOT = Path(__file__).resolve().parents[1] / "plugins" / "plugin-sync" / "skills" / "plugin-sync"


def test_plugin_sync_delegates_build_and_verify_lifecycle() -> None:
    text = (PLUGIN_SYNC_ROOT / "references/update-build-and-verify-runtime.md").read_text(encoding="utf-8")
    for command in ["build-and-verify doctor", "build-and-verify init", "build-and-verify update"]:
        assert command in text
    assert "explicit user authorization" in text
    for forbidden in ["update-runtime", "runtime_current", "runtime_stale", "PR Flow"]:
        assert forbidden not in text


def test_plugin_sync_prepares_one_creator_update_without_a_network_client():
    import runpy
    import pytest
    api = runpy.run_path(str(PLUGIN_SYNC_ROOT / "scripts/plugin_sync.py"))
    snapshot = {"packageName": "example", "version": "1.1.0", "sha256": "a" * 64,
                "artifact": "example.zip", "pluginPath": "/prepared/example"}
    current = {"plugin_id": "plugins_existing", "name": "example", "version": "1.0.0",
               "scope": "USER", "discoverability": "PRIVATE", "current_release_id": "release_old"}
    remote = {"skills/entry/SKILL.md": "b" * 64, "obsolete.txt": "c" * 64}
    target = {"skills/entry/SKILL.md": "a" * 64}
    plan = api["prepare_plan"](snapshot, current, remote, target, managed_files=list(remote), inventory_complete=True)
    assert plan["tool"] == "update_plugin"
    assert plan["params"] == {"archive": str(Path("/prepared/example.zip")), "plugin_id": "plugins_existing",
                              "expected_release_id": "release_old", "delete_paths": ["obsolete.txt"]}
    assert plan["accountWrites"] == 0
    with pytest.raises(ValueError, match="same version"):
        api["prepare_plan"]({**snapshot, "version": "1.0.0"}, current, remote, target,
                            managed_files=list(remote), inventory_complete=True)


    state = {"plugins": {"example": {"account": {"DEV": {"kept": True}}, "clientSource": "unchanged"}}}
    api["transition"](state, plan)
    with pytest.raises(ValueError, match="already exists"):
        api["transition"](state, plan)
    receipt = {"status": "updated", "plugin_id": "plugins_existing", "version": "1.1.0",
               "scope": "USER", "discoverability": "PRIVATE", "release_id": "release_new"}
    after = {"complete": True, "plugin_id": "plugins_existing", "version": "1.1.0", "scope": "USER",
             "discoverability": "PRIVATE", "current_release_id": "release_new", "files": target,
             "name": "example"}
    api["transition"](state, plan, receipt={"status": "unknown"})
    assert state["operations"][plan["operationId"]]["status"] == "unknown"
    api["transition"](state, plan, readback=after)
    assert state["operations"][plan["operationId"]]["status"] == "verified"
    assert state["operations"][plan["operationId"]]["installed"] == "not_verified"

    assert state["plugins"]["example"]["account"]["DEV"] == {"kept": True}
    assert state["plugins"]["example"]["clientSource"] == "unchanged"
    before = repr(state)
    with pytest.raises(ValueError, match="already exists"):
        api["transition"](state, plan)
    assert repr(state) == before

    import hashlib
    import json
    another = api["prepare_plan"](snapshot, current, remote, target, managed_files=list(remote), inventory_complete=True)
    pending = {}
    api["transition"](pending, another)
    error = {"isError": True, "message": "The expected release changed; no update was applied."}
    proof = {"operationId": another["operationId"], "planSha256": another["planSha256"],
             "tool": "update_plugin", "remotePluginId": "plugins_existing", "classification": "explicit_not_applied",
             "officialError": error, "officialErrorSha256": hashlib.sha256(json.dumps(error, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
             "notAppliedQuote": "no update was applied", "readAt": pending["operations"][another["operationId"]]["recordedAt"], "currentReadback": current}
    api["transition"](pending, another, rejection=proof)
    assert pending["operations"][another["operationId"]]["status"] == "rejected"
    api["transition"](pending, plan)
    old = {"status": "unverified", "operation": "create", "responseRemotePluginId": "plugins_existing",
           "snapshot": {"packageName": "example", "version": "1.1.0", "sha256": "a" * 64}}
    history = {"plugins": {"example": {"account": {"RELEASE": {"remotePluginId": "plugins_existing", "version": "1.1.0", "saveState": old}}}}}
    api["reconcile_legacy"](history, "example", "RELEASE", {"remotePluginId": "plugins_existing", "shareUrl": ""}, {**after, "artifactSha256": "a" * 64})
    assert old["status"] == "unverified" and old["resolution"]["status"] == "verified"
    old["status"] = "pending"
    with pytest.raises(ValueError, match="not proven"):
        api["reconcile_legacy"](history, "example", "RELEASE", {"remotePluginId": "plugins_existing", "shareUrl": ""}, {**after, "artifactSha256": "a" * 64})


def test_record_reconciles_only_exact_accepted_wrapper_differences(capsys):
    import copy, hashlib, json, runpy
    from unittest.mock import patch
    api = runpy.run_path(str(PLUGIN_SYNC_ROOT / "scripts/plugin_sync.py"))
    encode = lambda value: json.dumps(value, ensure_ascii=False)
    sha = lambda text: hashlib.sha256(text.encode()).hexdigest()
    source = {"name": "example", "version": "1.3.2", "author": {"name": "Upstream", "url": "https://example.test"},
              "interface": {"developerName": "Upstream"}, "skills": "./skills"}
    observed = copy.deepcopy(source)
    observed["author"].update(name="Account", email="owner@example.test")
    observed["interface"]["developerName"] = "Account"
    source_raw, observed_raw = encode(source), encode(observed)
    path = ".codex-plugin/plugin.json"
    target = {path: sha(source_raw), "LICENSE": sha("license"), "skills/entry/SKILL.md": sha("skill")}
    snapshot = {"packageName": "example", "version": "1.3.2", "sha256": "a" * 64, "artifact": "example.zip", "pluginPath": "/prepared/example"}
    plan = api["prepare_plan"](snapshot, None, {}, target, inventory_complete=True, personal_context=True, owned_plugins=[])
    receipt = {"status": "created", "plugin_id": "plugins_created", "release_id": "release_current", "version": "1.3.2", "scope": "USER", "discoverability": "PRIVATE"}
    readback = {"name": "example", "plugin_id": receipt["plugin_id"], "current_release_id": receipt["release_id"], "version": "1.3.2", "scope": "USER", "discoverability": "PRIVATE", "complete": True,
                "files": {**target, path: sha(observed_raw)}}
    state = {}; api["transition"](state, plan); api["transition"](state, plan, receipt=receipt, readback=readback)
    assert state["operations"][plan["operationId"]]["status"] == "unverified"
    proof = {"operationId": plan["operationId"], "planSha256": plan["planSha256"], "archiveSha256": plan["sha256"],
             "plugin_id": receipt["plugin_id"], "release_id": receipt["release_id"], "version": "1.3.2",
             "sourceManifest": source_raw, "observedManifest": observed_raw,
             "acceptance": {"accepted": True, "reference": "explicit user decision for this operation"},
             "owned": {"plugins": [{**readback}], "next_cursor": None},
             "changes": [{"path": "/author/name", "action": "replace", "before": {"present": True, "value": "Upstream"}, "after": {"present": True, "value": "Account"}},
                         {"path": "/author/email", "action": "add", "before": {"present": False}, "after": {"present": True, "value": "owner@example.test"}},
                         {"path": "/interface/developerName", "action": "replace", "before": {"present": True, "value": "Upstream"}, "after": {"present": True, "value": "Account"}}]}
    def record(evidence, current=readback):
        saved = []; fixtures = {"plan": plan, "receipt": receipt, "readback": current}
        args = ["record", "--state", "state", "--plan", "plan", "--receipt", "receipt", "--readback", "readback"]
        if evidence is not None: args += ["--accepted-metadata", "proof"]
        with patch.object(Path, "exists", return_value=True), patch.object(Path, "read_bytes", return_value=encode(state).encode()), \
             patch.object(Path, "read_text", return_value=encode(evidence)), \
             patch.dict(api["main"].__globals__, {"read_json": lambda p: copy.deepcopy(fixtures[p]), "atomic_json": lambda p, value, old: saved.append(copy.deepcopy(value))}):
            code = api["main"](args)
        capsys.readouterr()
        return code, saved
    code, saved = record(proof)
    assert code == 0 and len(saved) == 1
    operation = saved[0]["operations"][plan["operationId"]]
    assert operation["status"] == "verified" and operation["verificationMethod"] == "accepted_wrapper_metadata"
    assert operation["plan"] == plan and operation["receipt"] == receipt
    assert saved[0]["plugins"]["example"]["managedFiles"] == readback["files"]
    assert saved[0]["plugins"]["example"]["sourceFiles"] == target
    current = {k: v for k, v in readback.items() if k not in ("files", "complete")}
    unchanged = api["prepare_plan"](snapshot, current, readback["files"], target,
        inventory_complete=True, verified_operation=operation)
    assert unchanged["status"] == "unchanged" and unchanged["tool"] is None
    with __import__("pytest").raises(ValueError, match="same version"):
        api["prepare_plan"](snapshot, {**current, "current_release_id": "different_release"}, readback["files"], target,
            inventory_complete=True, verified_operation=operation)
    with __import__("pytest").raises(ValueError, match="same version"):
        api["prepare_plan"]({**snapshot, "sha256": "f" * 64}, current, readback["files"], target,
            inventory_complete=True, verified_operation=operation)
    with __import__("pytest").raises(ValueError, match="no matching"):
        api["transition"]({}, plan, accepted_metadata={})
    with patch.object(Path, "read_text", return_value="null"):
        assert api["main"](["record", "--state", "state", "--plan", "plan", "--accepted-metadata", "proof", "--readback", "readback"]) == 1
    with patch.object(Path, "read_text", return_value="{}"):
        assert api["main"](["record", "--state", "state", "--plan", "plan", "--accepted-metadata", "proof"]) == 1
    assert record(None)[1][0]["operations"][plan["operationId"]]["status"] == "unverified"
    for bad in ({**proof, "release_id": "wrong"}, {**proof, "changes": []}, {**proof, "sourceManifest": source_raw + "\n"}):
        assert record(bad) == (1, [])
    modified = {**readback, "files": {**readback["files"], "LICENSE": sha("tampered")}}
    assert record(proof, modified) == (1, [])
    for altered in (encode({**observed, "description": "unapproved"}), observed_raw[:-1] + ',"version":"1.3.2"}'):
        bad = {**proof, "observedManifest": altered}
        assert record(bad, {**readback, "files": {**readback["files"], path: sha(altered)}}) == (1, [])
    with __import__("pytest").raises(ValueError, match="already exists"):
        api["transition"](saved[0], plan)


def skill_api():
    return runpy.run_path(str(PLUGIN_SYNC_ROOT / "scripts/plugin_sync.py"))


def test_global_skill_roots_follow_actual_packages():
    api = skill_api()
    root = Path.cwd() / "sample"
    files = {"skills/" + n + "/SKILL.md": f"---\nname: {n.split('/')[-1]}\n---\nInfo".encode()
             for n in ("a", "b", "nested/c")}
    result = api["skill_roots"](root, files, "./skills")
    assert result == {str(root / "skills"): ["a", "b"], str(root / "skills/nested"): ["c"]}
    files["skills/other/a/SKILL.md"] = files["skills/a/SKILL.md"]
    with pytest.raises(ValueError, match="duplicate"):
        api["skill_roots"](root, files, "./skills")


def test_global_development_sources_follow_market_and_proof():
    api = skill_api()
    project = PLUGIN_SYNC_ROOT.parents[3]
    market = json.loads((project / ".agents/plugins/marketplace.json").read_text())
    roots = api["development_roots"](project, market)
    assert len(roots) == 9
    assert roots["plugin-sync"] == project / "plugins/plugin-sync"
    assert roots["my-spec"] == project / ".local/dev-plugin-packages/my-spec"
    market["plugins"][0]["source"]["path"] = "./plugins/other"
    with pytest.raises(ValueError, match="source"):
        api["development_roots"](project, market)


def test_development_package_rejects_removed_or_changed_resources():
    api = skill_api()
    root = PLUGIN_SYNC_ROOT.parents[1]
    files = api["package_files"](root)
    package = api["package_record"](root, "plugin-sync", files)
    assert package["roots"] == {str(root / "skills"): ["plugin-sync"]}
    missing = dict(files)
    del missing["skills/plugin-sync/references/check.md"]
    with pytest.raises(ValueError, match="content"):
        api["package_record"](root, "plugin-sync", missing, package["files"])


def test_private_package_checks_original_files_and_authorized_adaptations():
    api = skill_api()
    name = "skills/group/example/SKILL.md"
    data = {name: b"---\nname: example\n---\nbody", "LICENSE": b"license"}
    upstream = dict(repository="owner/repo", version="1.0.0", archiveSha256="a"*64, commit="b"*40,
                    adaptations=[], originalFiles=api["hashes"](data),
                    license={"path": "LICENSE", "sha256": api["hashes"](data)["LICENSE"]})
    config = dict(upstream, skills=["./skills/group/example"])
    files = {**data, ".codex-plugin/plugin.json": b"{}"}
    api["verify_private_files"](files, upstream, config)
    for key in (name, "LICENSE"):
        with pytest.raises(ValueError):
            api["verify_private_files"]({**files, key: b"altered"}, upstream, config)
    with pytest.raises(ValueError):
        api["verify_private_files"](files, dict(upstream, repository="other/repo"), config)


def test_global_entries_preserve_users_and_reject_takeover():
    api = skill_api()
    root = str(Path.cwd() / "roots")
    package = {"roots": {root: ["a", "b"]}}
    user = {"path": "mine", "custom": 1}
    cfg = {"other": True, "entries": [user]}
    result = api["merge_skills"](cfg, {"one": package}, set())
    assert result == {"other": True, "entries": [user, {"path": root}]}
    assert cfg["entries"] == [user]
    other = {"roots": {str(Path.cwd() / "other"): ["a"]}}
    with pytest.raises(ValueError, match="duplicate skill: a"):
        api["merge_skills"](cfg, {"one": package, "two": other}, set())
    for config, sources, occupied in [(result, {"one": package}, set()),
                                     (cfg, {"one": package}, {"a"}),
                                     (cfg, {"one": package, "two": package}, set())]:
        with pytest.raises(ValueError):
            api["merge_skills"](config, sources, occupied)


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("failure", ["", "record", "readback", "interrupt", "after-final", "verify", "final"])
def test_first_enable_transaction(monkeypatch, existing, failure):
    state, config = Path("record"), Path("config")
    data = {state: b'{"plugins":{"saved":true}}'}
    if existing:
        data[config] = b'{"entries":[],"custom":1}'
    before = dict(data)
    writes = []
    def replace(path, original, target, before_publish=None, *, expected_id=None):
        if before_publish:
            before_publish([1,2])
        assert data.get(path) == original
        if len(writes) == 2 and failure == "record":
            writes.append("fault")
            raise OSError("record")
        final = path == state and target and b'"status": "verified"' in target
        if failure == "final" and final:
            raise OSError("final")
        if failure == "interrupt" and "restart" not in writes and final:
            raise KeyboardInterrupt()
        writes.append(path)
        if target is None:
            data.pop(path, None)
        else:
            data[path] = target
        if failure == "after-final" and final:
            raise KeyboardInterrupt()
    def read(path):
        if len(writes) == 3 and failure == "readback" and path == config:
            writes.append("fault")
            return b"{}"
        return data.get(path)
    def run(apply=True):
        sync = skill_api()["enable_skills"]
        monkeypatch.setitem(sync.__globals__, "file_identity", lambda p:[1,2])
        monkeypatch.setitem(sync.__globals__, "replace_bytes", replace)
        monkeypatch.setitem(sync.__globals__, "read_optional", read)
        def verify():
            record = json.loads(data[state])["skills"]["antigravity"]["config"]
            assert record["original"] == (before[config].decode() if existing else None)
            if writes.count(state) < 3:
                assert record["status"] != "verified"
            if failure == "verify":
                raise ValueError("verification failed")
        return sync(state, config, {"a": {"roots": {"root": ["example"]}}}, set(), apply, verify)
    assert run(False) == "planned"
    assert not writes
    if failure in ("record", "readback", "verify", "final"):
        with pytest.raises((ValueError, OSError)):
            run()
        assert data == before
        return
    if failure in ("interrupt", "after-final"):
        with pytest.raises(KeyboardInterrupt):
            run()
        writes.append("restart")
        assert run(False) == ("checked" if failure == "after-final" else "pending")
    assert run() == ("unchanged" if failure == "after-final" else "applied")
    assert json.loads(data[config])["entries"] == [{"path":"root"}]
    assert json.loads(data[state])["plugins"]["saved"]
    assert json.loads(data[state])["skills"]["antigravity"]["config"]["original"] == (
        before[config].decode() if existing else None)
    assert writes.count(config) == 1
    count = len(writes)
    assert run(False) == "checked"
    assert run() == "unchanged"
    assert len(writes) == count


def test_first_enable_cli_blocks_missing_release_evidence(capsys, monkeypatch):
    main = skill_api()["main"]
    project = PLUGIN_SYNC_ROOT.parents[3]
    monkeypatch.setattr(Path, "home", lambda: project / "test-home")
    monkeypatch.setitem(main.__globals__, "MAIN_PROJECT", project)
    monkeypatch.setitem(main.__globals__, "development_packages", lambda: {})
    monkeypatch.setitem(main.__globals__, "read_optional", lambda path: None)
    monkeypatch.setitem(main.__globals__, "read_json", lambda path: pytest.fail(f"unexpected read: {path}"))
    assert main(["skills", "--client", "antigravity", "--state", str(Path.cwd() / "test-record.json")]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "blocked" and "bundle" in result["error"]
    assert result["config"] == str(project / "test-home/.gemini/config/skills.json")


def test_failed_first_enable_retracts_only_new_private_package(monkeypatch):
    api = skill_api()
    root = Path.cwd() / "owned"
    files = {"LICENSE": b"license"}
    events = []
    def fail(**kwargs):
        raise OSError("write failed")
    method = api["apply_first_enable"]
    def create(root, files, track):
        track(root, files, [1,2])
        return True
    monkeypatch.setitem(method.__globals__, "file_identity", lambda p:[1,2])
    monkeypatch.setitem(method.__globals__, "install_private", create)
    monkeypatch.setitem(method.__globals__, "package_files", lambda path: files)
    monkeypatch.setitem(method.__globals__, "read_optional", lambda path: None)
    monkeypatch.setattr(Path, "unlink", lambda path: events.append(path))
    monkeypatch.setattr(Path, "read_bytes", lambda path: b"license")
    monkeypatch.setattr(Path, "rmdir", lambda path: events.append(path))
    with pytest.raises(OSError):
        method(root, files, Path("state"), Path("config"), None, None, fail)
    assert events == [root / "LICENSE", root]
    events.clear()
    monkeypatch.setattr(Path, "exists", lambda p:True)
    monkeypatch.setitem(method.__globals__, "install_private", lambda *args, **kwargs: False)
    with pytest.raises(OSError):
        method(root, files, Path("state"), Path("config"), None, None, fail)
    assert not events


@pytest.mark.parametrize("same", [True, False])
def test_failed_write_never_retracts_competing_configuration(monkeypatch, same):
    sync = skill_api()["enable_skills"]
    state, config = Path("record"), Path("config")
    data, attempts = {}, []

    def replace(path, original, target, before_publish=None, *, expected_id=None):
        if before_publish:
            before_publish([1,2])
        if path == config:
            attempts.append(target)
            if len(attempts) == 1:
                data[path] = target if same else b'{"other":1}'
                raise ValueError("concurrent write")
        if target is not None:
            data[path] = target
        else:
            data.pop(path, None)

    monkeypatch.setitem(sync.__globals__, "file_identity", lambda p:[1,2])
    monkeypatch.setitem(sync.__globals__, "read_optional", data.get)
    monkeypatch.setitem(sync.__globals__, "replace_bytes", replace)
    with pytest.raises(ValueError):
        sync(state, config, {"a": {"roots": {"root": ["example"]}}}, set(), True, lambda: None)
    assert len(attempts) == 1
    assert data[config] == (attempts[0] if same else b'{"other":1}')
    assert state not in data


@pytest.mark.parametrize("missing", ["package", "skills/plugin-sync/references/check.md"])
def test_first_development_inventory_reports_missing_path(monkeypatch, missing):
    api = skill_api()
    project = PLUGIN_SYNC_ROOT.parents[3]
    root = project / "plugins/plugin-sync"
    files = api["package_files"](root)
    tracked = "\0".join(f"plugins/plugin-sync/{name}" for name in files)
    if missing == "package":
        files.clear()
    else:
        del files[missing]
    calls = []
    def git(command, *args):
        calls.append(command)
        return {"rev-parse": str(project), "remote": "https://github.com/liuli195/my-agent-skills",
                "status": "", "ls-files": tracked}[command]
    fn = api["development_packages"]
    for key, value in {"MAIN_PROJECT": project, "source_git": git, "package_files": lambda path: files,
                       "development_roots": lambda *_: {"plugin-sync": root}}.items():
        monkeypatch.setitem(fn.__globals__, key, value)
    with pytest.raises(ValueError) as error:
        fn()
    assert "ls-files" in calls
    assert str(root if missing == "package" else root / missing) in str(error.value)


def test_configuration_changed_during_verification_is_preserved(monkeypatch):
    sync = skill_api()["enable_skills"]
    state, config = Path("record"), Path("config")
    data = {}
    def replace(path, original, target, before_publish=None, *, expected_id=None):
        if before_publish:
            before_publish([1,2])
        assert data.get(path) == original
        data[path] = target
    def concurrent_edit():
        data[config] = b'{"user": true}'
    monkeypatch.setitem(sync.__globals__, "file_identity", lambda p:[1,2])
    monkeypatch.setitem(sync.__globals__, "read_optional", data.get)
    monkeypatch.setitem(sync.__globals__, "replace_bytes", replace)
    with pytest.raises(ValueError, match="config: concurrent change"):
        sync(state, config, {"a": {"roots": {"root": ["example"]}}}, set(), True, concurrent_edit)
    assert data[config] == b'{"user": true}'
    record = json.loads(data[state])["skills"]["antigravity"]["config"]
    assert record["status"] == "written" and record["original"] is None
    with pytest.raises(ValueError, match="cannot prove ownership"):
        sync(state, config, {"a": {"roots": {"root": ["example"]}}}, set(), True, lambda: None)


def test_archive_and_installed_file_order_produce_identical_receipts():
    api = skill_api()
    files = {"LICENSE": b"license", ".codex-plugin/plugin.json": b"{}"}
    inventory = api["hashes"]
    assert api["json_bytes"](inventory(files)) == api["json_bytes"](inventory(dict(reversed(files.items()))))


@pytest.mark.parametrize("fault", ["same", "rejected", "record"])
def test_failed_pending_retry_keeps_entry_snapshot(monkeypatch, fault):
    state, config = Path("state"), Path("config")
    data = {state: b'{"other":1}'}
    writes = []
    sync = skill_api()["enable_skills"]
    def write(path, old, new, before_publish=None, *, expected_id=None):
        if before_publish:
            before_publish([1,2])
        assert data.get(path) == old
        if path == config and not writes:
            raise KeyboardInterrupt()
        if path == config and new is not None and fault != "record":
            if fault == "same":
                data[path] = new
            raise OSError("config rejected")
        if path == state and new and b'"status": "written"' in new:
            raise OSError("record rejected")
        if new is None:
            data.pop(path)
        else:
            data[path] = new

    monkeypatch.setitem(sync.__globals__, "file_identity", lambda p:[1,2])
    monkeypatch.setitem(sync.__globals__, "read_optional", data.get)
    monkeypatch.setitem(sync.__globals__, "replace_bytes", write)
    def run():
        return sync(state, config, {"a": {"roots": {"root": ["example"]}}}, set(), True, lambda: None)
    with pytest.raises(KeyboardInterrupt):
        run()
    pending = data[state]
    writes.append("retry")
    with pytest.raises(OSError, match="rejected"):
        run()
    assert data[state] == pending
    if fault == "same":
        assert json.loads(data[config])["entries"] == [{"path": "root"}]
    else:
        assert config not in data


@pytest.fixture
def isolated_skill_command(monkeypatch, capsys):
    main = skill_api()["main"]
    env = main.__globals__
    from contextlib import nullcontext
    monkeypatch.setitem(env, "skills_lock", nullcontext)
    monkeypatch.setitem(env, "write_lock", nullcontext)
    project = PLUGIN_SYNC_ROOT.parents[3]
    home = project / "fake-user"
    state, config = home / "state.json", home / ".gemini/config/skills.json"
    root = str(project / "skills")
    package = {"path": str(project), "source": "refs/tags/v1", "version": "1.0.0",
               "snapshot": {"sourceCommit": "commit"}, "roots": {root: ["example"]}}
    approved = {"name": "private"}
    data, writes = {}, []
    monkeypatch.setattr(Path, "home", lambda: home)
    def replace(path, old, new, before_publish=None, *, expected_id=None):
        if before_publish:
            before_publish([1,2])
        assert data.get(path) == old
        writes.append(path)
        data[path] = new
    for key, value in {
        "file_identity":lambda p:[1,2], "MAIN_PROJECT": project, "read_optional": data.get, "replace_bytes": replace,
        "development_packages": lambda: {}, "package_files": lambda path: {},
        "read_json": lambda path: {"sources": [approved]},
        "read_private_bundle": lambda *args: (package, {}),
        "source_git": lambda cmd, *_: "commit" if cmd == "rev-parse" else json.dumps({"sources": [approved]}),
    }.items():
        monkeypatch.setitem(env, key, value)

    def run(apply=False):
        args = ["skills", "--client", "antigravity", "--state", str(state),
                "--bundle", "fixture.tar", "--evidence", "sample.json"]
        code = main(args + (["--apply"] if apply else []))
        return code, json.loads(capsys.readouterr().out)
    return run, env, data, writes, state, config, root


@pytest.mark.parametrize("phase", ["pending", "written"])
def test_interrupted_check_reports_exact_remaining_work(isolated_skill_command, phase):
    run, env, data, writes, state, config, root = isolated_skill_command
    replace = env["replace_bytes"]
    def interrupt(path, old, new, **kwargs):
        replace(path, old, new, **kwargs)
        if path == state and json.loads(new)["skills"]["antigravity"][str(config)]["status"] == phase:
            raise KeyboardInterrupt()
    env["replace_bytes"] = interrupt
    with pytest.raises(KeyboardInterrupt):
        run(True)
    before = dict(data)
    code, report = run()
    assert code == 1 and report["status"] == "pending"
    assert report["phase"] == phase and report["reason"]
    assert report["add"] == ([root] if phase == "pending" else [])
    assert data == before
    env["replace_bytes"] = replace
    assert run(True)[1]["status"] == "applied"
    assert writes.count(config) == 1


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("when", ["source", "verification"])
def test_verified_recheck_stops_if_both_inputs_disappear(isolated_skill_command, apply, when):
    run, env, data, writes, state, config, root = isolated_skill_command
    assert run(True)[1]["status"] == "applied"
    writes.clear()
    calls = []
    def inventory():
        calls.append(1)
        if len(calls) == (1 if when == "source" else 2):
            data.clear()
        return {}
    env["development_packages"] = inventory
    code, report = run(apply)
    assert code == 1 and report["status"] == "blocked"
    assert str(state) in report["error"] or str(config) in report["error"]
    assert not data and not writes


def test_select_mixed_sources_and_keep_user_positions():
    api = skill_api()
    names = {"x", "y", "plugin-sync"}
    parse = api["switch_selection"]
    assert list(parse(["plugin-sync=dev", "y=release", "x=dev"], names)) == ["y", "x", "plugin-sync"]
    for bad in (["x=dev", "x=release"], ["x=dev", "x=dev"], ["private=dev"], ["other=release"]):
        with pytest.raises(ValueError):
            parse(bad, names)
    old = {"x": {"roots": {"old": ["a"]}}, "y": {"roots": {"same": ["b"]}}}
    new = {**old, "x": {"roots": {"new": ["a"], "extra": ["c"]}}}
    owned = [{"path": "old"}, {"path": "same"}]
    user = {"path": "user", "options": [1]}
    cfg = {"keep": True, "entries": [owned[0], user, owned[1]]}
    updated = api["switch_entries"](cfg, owned, old, new, set())
    assert updated == {"keep": True, "entries": [{"path": "new"}, {"path": "extra"}, user, owned[1]]}
    for altered in ([user], [dict(owned[0], custom=True), owned[1]], owned + owned):
        with pytest.raises(ValueError):
            api["switch_entries"]({"entries": altered}, owned, old, new, set())
    with pytest.raises(ValueError, match="duplicate"):
        api["switch_entries"](cfg, owned, old, new, {"c"})


def test_release_content_and_drift_are_checked_even_at_same_version():
    api = skill_api()
    old = {"source": "refs/tags/v1", "version": "1.0.0", "files": {"resource": "old"},
           "path": str(Path.cwd() / "old"), "modes": {}}
    new = dict(old, path="new", files={"resource": "other"})
    with pytest.raises(ValueError, match="same version"):
        api["release_update"](old, new)
    assert api["release_update"](old, dict(new, version="1.0.1"))["path"] == "new"
    assert api["release_update"](old, dict(old, path="repacked")) == old


def test_release_archive_checks_decompressed_bytes_and_execution_bits():
    import io, zipfile, hashlib
    api = skill_api()
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        info = zipfile.ZipInfo("bin/run")
        info.create_system = 3
        info.external_attr = 0o100755 << 16
        archive.writestr(info, b"run")
    key = "sample-" + "1"*20
    payload = out.getvalue()
    snap = {"packageName": "sample", "artifact": key+".zip", "inputVersion":"1"*64, "pluginPath":"/ci/"+key,
            "sizeBytes":len(payload), "sha256":hashlib.sha256(payload).hexdigest()}
    items = {key+".zip": (payload, 0), key+"/bin/run": (b"run", 0o755)}
    assert api["archive_files"](items, snap, float("inf")) == ({"bin/run": b"run"}, {"bin/run": 0o111})
    for bad in [(b"bad", 0o755), (b"run", 0o644)]:
        with pytest.raises(ValueError):
            api["archive_files"]({**items, key+"/bin/run": bad}, snap, float("inf"))


@pytest.mark.parametrize("fault", ["ok", "record", "new", "lost", "concurrent", "interrupt"])
def test_switch_transaction_checks_restored_packages_and_protects_edits(monkeypatch, fault):
    api = skill_api()
    switch = api["switch_transaction"]
    state, config = Path("record"), Path("config")
    old, target = b'{"user":1}', b'{"user":1,"entries":[]}'
    raw = api["with_record"]({"existing":True}, config, {"status":"verified","packages":{}})
    data = {state:raw, config:old}
    checked = []
    def replace(path, original, value, before_publish=None, *, expected_id=None):
        assert data[path] == original
        if path == state and fault == "record" and value == b'{"final":true}':
            raise OSError("record write failed")
        if before_publish:
            before_publish([1, 2])
        data[path] = value
        if path == config and value == target and fault == "interrupt":
            raise KeyboardInterrupt()
    def check_old():
        checked.append("old")
        if fault == "lost" and "new" in checked:
            raise ValueError("old SKILL.md missing")
    def check_new():
        checked.append("new")
        if fault == "concurrent":
            data[config] = b'{"user":2}'
        if fault in ("new", "lost", "concurrent"):
            raise ValueError("new resource missing")
    for key, val in {"replace_bytes": replace, "read_optional": data.get, "file_identity": lambda path:[1,2]}.items():
        monkeypatch.setitem(switch.__globals__, key, val)
    def run():
        switch(state, config, raw, old, b'{"final":true}', target, check_old, check_new)
    if fault == "ok":
        run()
        assert data == {state:b'{"final":true}', config:target}
        assert checked == ["old", "old", "new", "old"]
    elif fault == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            run()
        journal = api["client_record"](json.loads(data[state]), config)
        api["rollback_switch"](state, config, data[state], journal, check_old)
        assert data == {state:raw, config:old}
    else:
        with pytest.raises(ValueError, match="not restored" if fault in ("lost","concurrent") else "restored and verified"):
            run()
        if fault == "lost":
            assert data[config] == target
        elif fault == "concurrent":
            assert data[config] == b'{"user":2}'
        else:
            assert data[config] == old and checked[-1] == "old"
            if fault != "lost":
                assert data[state] == raw


@pytest.mark.parametrize("issue", ["missing", "changed", "proof", "approved"])
def test_switch_development_drift_requires_selected_refresh(monkeypatch, issue):
    api = skill_api()
    package = {"path":"root", "files":{"SKILL.md":"old"}, "commit":"before",
               "source":"x@" + api["DEV_MARKET"], "version":"1.0.0", "roots":{"root":["x"]}}
    live = dict(package, files={} if issue=="missing" else {"SKILL.md":"new"})
    monkeypatch.setitem(api["verify_packages"].__globals__, "development_packages", lambda selected: {"x":live})
    if issue=="approved":
        assert api["verify_packages"]({"x": package}, Path.cwd(), {"x"})["x"] == live
    else:
        with pytest.raises(ValueError, match="SKILL.md"):
            api["verify_packages"]({"x": package}, Path.cwd(), {"y"} if issue=="proof" else set())


def test_real_old_resources_required_even_if_path_exists(monkeypatch):
    api = skill_api()
    root = Path.cwd() / "fake"
    pkg = {"path":str(root / "a" / ("a"*64)), "version":"1.0.0", "files":{"assets/template":"old"},
           "source":"refs/tags/v1", "snapshot":{"sha256":"a"*64}}
    monkeypatch.setitem(api["verify_packages"].__globals__, "package_files", lambda path:{})
    with pytest.raises(ValueError, match="template"):
        api["verify_packages"]({"a":pkg}, root)


def test_mixed_command_preserves_unselected_and_rejects_lost_ownership(monkeypatch, capsys):
    main = skill_api()["main"]
    env = main.__globals__
    from contextlib import nullcontext
    monkeypatch.setitem(env, "skills_lock", nullcontext)
    monkeypatch.setitem(env, "write_lock", nullcontext)
    project = PLUGIN_SYNC_ROOT.parents[3]
    home = project / "test-profile"
    monkeypatch.setattr(Path, "home", lambda: home)
    state = home / "record.json"
    config = home / ".gemini/config/skills.json"
    old = {f"p{i}": {"path": str(project / f"p{i}"), "source": f"p{i}@dev", "version":"1.0.0",
                       "roots":{str(project / f"p{i}/skills"):[f"a{i}"]}} for i in range(9)}
    old["private"] = dict(old["p1"], approved={}, roots={str(project / "private"):["private"]})
    owned = env["merge_skills"]({}, old, set())["entries"]
    saved = {"status":"verified", "packages":old, "entries":owned, "original":None}
    data = {state:env["with_record"]({},config,saved), config:env["json_bytes"]({"entries":owned})}
    def replace(path, original, new, before_publish=None, *, expected_id=None):
        assert data[path] == original
        if before_publish:
            before_publish([2,3])
        data[path] = new
    new = dict(old["p1"], path=str(home/"release"), source="refs/tags/v1", roots={str(home/"release/skills"):["a1"]},
               snapshot={"packageName":"p1"}, modes={}, files={})
    for key, value in {"read_optional":data.get, "replace_bytes":replace, "MAIN_PROJECT":project,
                       "development_packages":lambda *args:dict(old), "read_json":lambda _: {},
                       "verify_packages":lambda pkg,*a:dict(pkg), "user_skills":lambda *_:set(),
                       "release_candidates":lambda *a:{"p1":(new,{})},
                       "install_private":lambda *a:False, "file_identity":lambda p:[4,5]}.items():
        monkeypatch.setitem(env,key,value)
    args = ["skills","--client","antigravity","--state",str(state),"--select","p1=release",
            "--bundle","approved.tar","--evidence","approved.json"]
    before = dict(data)
    assert main(args) == 0 and json.loads(capsys.readouterr().out)["status"] == "planned"
    assert data == before
    assert main(args + ["--apply"]) == 0
    recorded = env["client_record"](json.loads(data[state]), config)
    assert recorded["packages"] == {**old, "p1":new}
    assert json.loads(data[config])["entries"][2:] == owned[2:]
    assert main(["skills","--client","antigravity","--state",str(state),"--select","p1=dev","--apply"]) == 0
    retired = env["client_record"](json.loads(data[state]),config)["retired"]
    assert retired[new["path"]]["retiredIdentity"] == [4,5]
    capsys.readouterr()
    new["files"] = {"resource":"different"}
    before = dict(data)
    assert main(args + ["--apply"]) == 1
    assert "same version with different content" in json.loads(capsys.readouterr().out)["error"]
    assert data == before
    data[config] = b'{"entries":[]}'
    before = dict(data)
    assert main(args + ["--apply"]) == 1
    assert data == before


@pytest.mark.parametrize("condition", ["user", "active", "unapproved", "changed", "other-client", "stale", "record-read", "config-read", "not-deleted", "swapped", "missing-id", "busy", "preflight-read", "swap-file", "swap-folder", "ok"])
def test_cleanup_only_unused_retired_release(monkeypatch, condition):
    api = skill_api()
    cleanup = api["cleanup_release"]
    from types import SimpleNamespace
    import hashlib
    base = Path.cwd() / "unused-test"
    root = base / "x" / ("a"*64)
    state, config = Path("record"), Path("config")
    files = {"first": b"keep", "dir/resource": b"approved"}
    pkg = {"path":str(root), "source":"refs/tags/v1", "files":api["hashes"](files),
           "snapshot":{"sha256":"a"*64,"packageName":"x"}}
    if condition != "missing-id":
        pkg["retiredIdentity"] = [1,2]
    saved = {"status":"verified","packages":{"x":pkg} if condition=="active" else {},
             "retired":{str(root):pkg}}
    old = {"skills":{"other":{"elsewhere":{"packages":{"x":pkg}}}}} if condition=="other-client" else {}
    raw = api["with_record"](old, config, saved)
    cfg = api["json_bytes"]({"entries":[{"path":str(root/"skills")}] if condition=="user" else []})
    args = SimpleNamespace(cleanup=str(root), unused_proof="proof", apply=True, select=None,
                           bundle=None, refresh=False, evidence=None)
    proof = {"path":str(root), "sha256":"a"*64, "unused":True, "approved":condition!="unapproved",
             "configSha256":hashlib.sha256(cfg).hexdigest()}
    data = {state:raw, config:cfg}
    removed = []
    identity = [1,2]
    ids = {root:identity, root/"first":[1,3], root/"dir":[1,4], root/"dir/resource":[1,5]}
    writes = []
    def store(p, old, new):
        writes.append(p)
        if condition == "busy":
            raise ValueError("record busy")
        if condition == "preflight-read" and old == new:
            data[p] = b'{"other":"modified"}'
            return
        data[p] = old if condition == "record-read" else new
        if condition == "config-read" and old != new:
            assert removed == [(root,[1,2])]
            data[config] = b"changed"
        if condition in ("swap-file","swap-folder") and old == new:
            ids[root/("dir/resource" if condition=="swap-file" else "dir")] = [2,7]
    def verify(*args):
        if condition == "stale":
            proof["unused"] = False
        if condition=="changed":
            raise ValueError("changed")
    real_remove = cleanup.__globals__["remove_known_files"]
    for k,v in {"read_optional":data.get,"read_json":lambda _:proof,"verify_packages":verify,
                "file_identity":lambda p:ids[p].copy(),"package_files":lambda _:files,
                "remove_known_files":lambda p,_,identities:removed.append((p,identities[p])),
                "replace_bytes":store}.items():
        monkeypatch.setitem(cleanup.__globals__,k,v)
    monkeypatch.setattr(Path,"exists",lambda p: condition=="not-deleted" if p==root else False)
    if condition in ("swap-file","swap-folder"):
        monkeypatch.setitem(cleanup.__globals__,"remove_known_files",real_remove)
        monkeypatch.setattr(Path,"read_bytes",lambda p:files[p.relative_to(root).as_posix()])
        monkeypatch.setattr(Path,"unlink",lambda p:removed.append(p))
        monkeypatch.setattr(Path,"rmdir",lambda p:removed.append(p))
        with pytest.raises(ValueError,match="member changed"):
            cleanup(args,base,state,config,raw,cfg,saved)
        assert writes == [state] and not removed and data == {state:raw,config:cfg}
        return
    if condition in ("missing-id","swapped","busy"):
        args.apply = False
        if condition == "missing-id":
            with pytest.raises(ValueError):
                cleanup(args,base,state,config,raw,cfg,saved)
        else:
            assert cleanup(args,base,state,config,raw,cfg,saved)==0
        assert not writes and not removed
        if condition == "swapped":
            identity[1] = 3
            with pytest.raises(ValueError):
                cleanup(args,base,state,config,raw,cfg,saved)
        args.apply = True
    if condition=="ok":
        assert cleanup(args,base,state,config,raw,cfg,saved)==0
        assert removed==[(root,[1,2])]
    else:
        with pytest.raises(ValueError):
            cleanup(args,base,state,config,raw,cfg,saved)
        if condition == "config-read":
            assert writes==[state,state] and data[config]==b"changed"
            assert not api["client_record"](json.loads(data[state]),config)["retired"]
        if condition not in ("record-read","config-read","not-deleted"):
            assert not removed


def test_failed_fresh_check_preserves_recovery_record_if_old_resource_lost(monkeypatch):
    api = skill_api()
    switch = api["switch_transaction"]
    state, config = Path("state"), Path("config")
    data = {state:api["with_record"]({},config,{"status":"verified"}),config:b"{}"}
    def replace(path, original, new, before_publish=None, *, expected_id=None):
        assert data[path] == original
        if before_publish:
            before_publish([1,2])
        data[path] = new
    def failed():
        raise ValueError("lost old resource")
    for key, value in {"read_optional":data.get, "replace_bytes":replace, "file_identity":lambda p:[1,2]}.items():
        monkeypatch.setitem(switch.__globals__,key,value)
    with pytest.raises(ValueError, match="new process failed.*not restored.*lost old resource"):
        switch(state, config, data[state], b"{}", b'{"new":true}', b'{"config":true}',
               lambda:None, lambda:None, before_commit=lambda: (_ for _ in ()).throw(ValueError("new process failed")), check_restored=failed)
    assert api["client_record"](json.loads(data[state]), config)["status"] == "switching"


def test_interrupted_switch_does_not_replace_another_writers_identical_config(monkeypatch):
    api = skill_api()
    fn = api["rollback_switch"]
    state, config = Path("record"), Path("config")
    data = {state:b"{}",config:b'{"target":true}'}
    journal = {"target":data[config].decode(),"priorState":"{}","original":"{}","publishedId":[1,2]}
    journal.update(status="switching",priorState=api["with_record"]({}, config, {"status":"verified"}).decode())
    journal["created"] = []
    journal["journalSha256"] = api["journal_digest"](journal)
    data[state] = api["with_record"]({},config,journal)
    for key, value in {"read_optional":data.get, "replace_bytes":lambda *args:pytest.fail("unexpected write"),
                       "file_identity":lambda p:[2,3]}.items():
        monkeypatch.setitem(fn.__globals__,key,value)
    with pytest.raises(ValueError, match="cannot prove ownership"):
        fn(state,config,data[state],journal,lambda:None)

def test_self_switch_stays_pending_until_child_passes(monkeypatch):
    api = skill_api()
    fn = api["switch_transaction"]
    state, cfg = Path("record"), Path("cfg")
    data = {state:b"{}", cfg:b"{}"}
    def replace(path, old, value, before_publish=None, *, expected_id=None):
        if before_publish:
            before_publish([1,2])
        data[path] = value
    def interrupt():
        raise KeyboardInterrupt()
    for k,v in {"read_optional":data.get, "replace_bytes":replace}.items():
        monkeypatch.setitem(fn.__globals__,k,v)
    with pytest.raises(KeyboardInterrupt):
        fn(state,cfg,b"{}",b"{}",b'{"verified":true}',b'{"target":true}',lambda:None,lambda:None,
           before_commit=interrupt)
    assert api["client_record"](json.loads(data[state]),cfg)["status"] == "switching"


@pytest.mark.parametrize("replaced", [False, True])
def test_rollback_removes_only_published_packages(monkeypatch, replaced):
    api = skill_api()
    fn = api["rollback_switch"]
    state, cfg = Path("record"), Path("cfg")
    data = {state:b'{"pending":true}',cfg:b'{"entries":[]}'}
    base = Path.cwd() / "fake"
    root = base / "x" / ("a"*64)
    files = {"resource":b"ok"}
    removed = []
    journal = {"priorState":"{}", "original":data[cfg].decode(), "target":"{}",
               "created":[{"path":str(root),"identity":[1,2],"files":api["hashes"](files)}]}
    journal.update(status="switching",priorState=api["with_record"]({}, cfg, {"status":"verified","packages":{}}).decode())
    journal["publishedId"] = None
    journal["journalSha256"] = api["journal_digest"](journal)
    pending = data[state] = api["with_record"]({},cfg,journal)
    def remove(path,contents,identities):
        assert identities[path/"resource"] == [1,2]
        removed.append((path,identities[path]))
    for k,v in {"read_optional":data.get,"replace_bytes":lambda p,o,n:data.update({p:n}),
                "file_identity":lambda p:[1,3 if replaced else 2], "package_files":lambda p:files,
                "remove_known_files":remove}.items():
        monkeypatch.setitem(fn.__globals__,k,v)
    monkeypatch.setattr(Path,"exists",lambda p:p==root and not removed)
    if replaced:
        with pytest.raises(ValueError,match="changed recovery inputs"):
            fn(state,cfg,data[state],journal,lambda:None,base=base)
        assert not removed and data[state] == pending
    else:
        fn(state,cfg,data[state],journal,lambda:None,base=base)
        assert removed == [(root,[1,2])]


@pytest.mark.parametrize("fault", ["tail", "shared", "ok"])
def test_tagged_inputs_and_shared_resource(monkeypatch, fault):
    import hashlib
    api = skill_api()
    record = {"releaseInputs":["plugins/x","plugins/tool-lifecycle/python/management.py"],
              "releaseShape":"npm"}
    snap = {"packageName":"x","releaseRef":"refs/tags/v1","metadataSource":{"repository":"repo"}}
    inputs = {"plugins/tool-lifecycle/pack.py":(420,b"pack"),
              "plugins/tool-lifecycle/python/management.py":(420,b"shared"),
              "plugins/x/python/management.py":(493,b"stub")}
    digest = hashlib.sha256(json.dumps(dict(record,snapshotRepository="repo",snapshotAccountMode="RELEASE",
                                            snapshotReleaseRef=snap["releaseRef"]),sort_keys=True).encode())
    digest.update(b"pack")
    for path in sorted(inputs)[1:]:
        digest.update(path.encode()+b"\x00"+str(inputs[path][0]).encode()+b"\x00"+inputs[path][1]+b"\x00")
    snap["inputVersion"] = digest.hexdigest()
    if fault=="tail":
        snap["inputVersion"] = snap["inputVersion"][:20]+"0"*44
    files = {"python/management.py":b"wrong" if fault=="shared" else b"shared"}
    if fault=="ok":
        assert api["check_tag_inputs"](record,snap,inputs,files) == {}
    else:
        with pytest.raises(ValueError,match="inputVersion" if fault=="tail" else "management.py"):
            api["check_tag_inputs"](record,snap,inputs,files)


def test_apply_lock_conflict_prevents_read_or_write(monkeypatch,capsys):
    main = skill_api()["main"]
    monkeypatch.setattr(Path, "home", lambda: Path.cwd() / "fake")
    def busy(*args):
        raise ValueError("busy")
    monkeypatch.setitem(main.__globals__, "skills_lock", busy)
    monkeypatch.setitem(main.__globals__, "read_optional", lambda p:pytest.fail("read before lock"))
    assert main(["skills","--client","antigravity","--state",str(Path.cwd()/"record"),"--apply"])==1
    assert "busy" in capsys.readouterr().out

def test_child_executes_selected_tool(monkeypatch):
    import subprocess
    from types import SimpleNamespace
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=b'{"status":"checked"}')
    monkeypatch.setattr(subprocess, "run", run)
    package = Path.cwd() / "selected-package"
    skill_api()["fresh_check"](Path("record"), {"path":str(package)}, b"target")
    assert Path(calls[0][2]) == package / "skills/plugin-sync/scripts/plugin_sync.py"
    assert "--verify-switch" in calls[0] and "--apply" not in calls[0]

def test_interrupted_rollback_keeps_new_account_receipt(monkeypatch):
    api = skill_api()
    state, cfg = Path("state"), Path("config")
    plan = {"tool":"update_plugin", "operationId":"example", "version":"1.0.0",
            "params":{"plugin_id":"plugins_example"}}
    plan["planSha256"] = api["plan_digest"](plan)
    prior = {"status":"verified", "packages":{}}
    record = json.loads(api["with_record"]({}, cfg, prior))
    api["transition"](record, plan)
    journal = {"priorState":api["with_record"]({},cfg,prior).decode(), "status":"switching",
               "original":"{}", "target":"{}", "created":[]}
    journal["publishedId"] = None
    journal["journalSha256"] = api["journal_digest"](journal)
    current = json.loads(api["with_record"](record, cfg, journal))
    api["transition"](current, plan, receipt={"status":"updated","plugin_id":"plugins_example",
                                             "release_id":"release_new","scope":"USER",
                                             "discoverability":"PRIVATE","version":"1.0.0"})
    current["skills"]["other"] = {"elsewhere":{"status":"verified","packages":{}}}
    data = {state:api["json_bytes"](current), cfg:b"{}"}
    fn = api["rollback_switch"]
    monkeypatch.setitem(fn.__globals__, "read_optional", data.get)
    monkeypatch.setitem(fn.__globals__, "replace_bytes", lambda p,o,n:data.update({p:n}))
    before = dict(data)
    with pytest.raises(ValueError, match="cannot prove switch ownership"):
        fn(state,cfg,data[state],dict(journal, publishedId=[1,2]),lambda:None)
    assert data == before
    fn(state,cfg,data[state],journal,lambda:None)
    assert json.loads(data[state]) == json.loads(api["with_record"](current,cfg,prior))


@pytest.mark.parametrize("replace_kind", ["config", "private"])
@pytest.mark.parametrize("failure", ["resume", "registration"])
def test_first_enable_same_bytes_replacement(isolated_skill_command, replace_kind, failure):
    run, env, data, writes, state, config, _ = isolated_skill_command
    private = env["MAIN_PROJECT"]
    ids = {config:[1,2], private:[1,3]}
    env["file_identity"] = ids.__getitem__
    store = env["replace_bytes"]
    def replace(path,old,new,*args,**kwargs):
        if path == state and new and b'"status": "verified"' in new:
            ids[config if replace_kind=="config" else private] = [1,4]
            if failure == "resume":
                raise KeyboardInterrupt()
            raise OSError("registration failed")
        return store(path,old,new,*args,**kwargs)
    env["replace_bytes"] = replace
    if failure == "resume":
        with pytest.raises(KeyboardInterrupt):
            run(True)
        env["replace_bytes"] = store
        before = dict(data)
        code, report = run(True)
        assert data == before
    else:
        code, report = run(True)
    assert code == 1 and "ownership" in report["error"]
    assert json.loads(data[config])["entries"]
    assert env["client_record"](json.loads(data[state]),config)["status"] == "written"


@pytest.mark.parametrize("loss", ["prepare", "commit"])
def test_old_release_lost_before_publish_or_commit(monkeypatch, loss):
    api = skill_api()
    fn = api["switch_transaction"]
    state, cfg = Path("record"), Path("config")
    data = {state:api["with_record"]({},cfg,{"status":"verified"}),cfg:b"{}"}
    gone = False
    def replace(path, old, value, before_publish=None, *, expected_id=None):
        if before_publish:
            before_publish([1,2])
        data[path] = value
    def check_old():
        if gone:
            raise ValueError("old release missing")
    def lose_old():
        nonlocal gone
        gone = True
    def prepare(root, files, modes, track):
        track(root, files, [1,3])
        if loss == "prepare":
            lose_old()
    for k,v in {"read_optional":data.get,"replace_bytes":replace,"install_private":prepare}.items():
        monkeypatch.setitem(fn.__globals__,k,v)
    target = b'{"target":true}'
    with pytest.raises(ValueError,match="old release missing"):
        fn(state,cfg,data[state],b"{}",b'{"verified":true}',target,check_old,lambda:None,
           installs=[(Path("new"),{}, {})], base=Path("base"),
           before_commit=lose_old if loss=="commit" else None)
    assert data[cfg] == (b"{}" if loss=="prepare" else target)
    assert api["client_record"](json.loads(data[state]),cfg)["status"] == "switching"


@pytest.mark.parametrize("zip_mode,expanded_mode,side", [
    (0o644,0o644,"archive"), (0o644,0o755,"archive"), (0o755,0o644,"expanded"),
])
def test_tag_requires_launcher_executable_even_if_both_copies_lost_it(monkeypatch, zip_mode, expanded_mode, side):
    import hashlib, io, zipfile
    api = skill_api()
    record = {"releaseInputs":["plugins/x"]}
    ref = "refs/tags/v1"
    manifest = b'{"name":"x","version":"1.0.0"}'
    source = {"plugins/tool-lifecycle/pack.py":(420,b"pack"),"plugins/x/bin/run":(493,b"run"),
              "plugins/x/.claude-plugin/plugin.json":(420,manifest)}
    digest = hashlib.sha256(json.dumps(dict(record,snapshotRepository="repo",snapshotAccountMode="RELEASE",
                                            snapshotReleaseRef=ref),sort_keys=True).encode())
    digest.update(b"packplugins/x/.claude-plugin/plugin.json\x00420\x00"+manifest+b"\x00plugins/x/bin/run\x00493\x00run\x00")
    stem = "x-" + digest.hexdigest()[:20]
    out = io.BytesIO()
    with zipfile.ZipFile(out,"w") as archive:
        info = zipfile.ZipInfo("bin/run")
        info.external_attr = (0o100000 | zip_mode) << 16
        archive.writestr(info,b"run")
        archive.writestr(".claude-plugin/plugin.json",manifest)
    payload = out.getvalue()
    snap = {"packageName":"x","releaseRef":ref,"metadataSource":{"repository":"repo"},
            "inputVersion":digest.hexdigest(),"artifact":stem+".zip","pluginPath":stem,
            "version":"1.0.0","sourceCommit":"commit","sha256":hashlib.sha256(payload).hexdigest(),"sizeBytes":len(payload)}
    items = {"snapshots.json":(b"{}",0),stem+".zip":(payload,0),stem+"/bin/run":(b"run",expanded_mode),
             stem+"/.claude-plugin/plugin.json":(manifest,0o644)}
    fn = api["release_candidates"]
    for key,value in {"unpack_delivery_bundle":lambda *a:items,"snapshot_header":lambda *a:snap,
                      "check_release":lambda *a:None,"source_git":lambda *a:"commit",
                      "tagged_inputs":lambda *a:({"x":record},source),"package_record":lambda *a:{}}.items():
        monkeypatch.setitem(fn.__globals__,key,value)
    with pytest.raises(ValueError,match=side+" execution permissions.*bin/run"):
        fn(["x"],None,{"release":{},"expectedSha256":{"x":snap["sha256"]}},Path("packages"))

def test_replaced_new_private_directory_is_not_retracted(monkeypatch):
    fn = skill_api()["apply_first_enable"]
    removed = []
    identity = [1,2]
    def install(root, files, modes=None, track=None):
        if track:
            track(root,files,identity.copy())
        return True
    def fail(**kwargs):
        identity[1] = 3
        raise OSError("registration failed")
    for key, value in {"install_private":install,"package_files":lambda p:{},
                       "file_identity":lambda p:identity.copy(),"read_optional":lambda p:None,
                       "remove_known_files":lambda *a:removed.append(a)}.items():
        monkeypatch.setitem(fn.__globals__,key,value)
    with pytest.raises(ValueError,match="retained"):
        fn(Path("package"),{},Path("state"),Path("config"),None,None,fail)
    assert not removed


@pytest.mark.parametrize("failure", ["second-package", "publish"])
def test_switch_journal_failure_uses_last_saved_batch(monkeypatch, failure):
    api = skill_api()
    fn = api["switch_transaction"]
    state, cfg = Path("state"), Path("config")
    base = Path.cwd() / "packages"
    original = b'{"entries":[]}'
    raw = api["with_record"]({"other":1}, cfg, {"status":"verified","packages":{}})
    data = {state:raw, cfg:original}
    installed = {}
    files = {"resource":b"ok"}
    roots = [base/name/("a"*64) for name in ("one","two")]
    def install(root, content, modes, track):
        track(root, content, [1,2])
        installed[root] = content
    def replace(path, old, new, before_publish=None, **kwargs):
        assert data[path] == old
        if before_publish:
            before_publish([2,3])
        if path == state and new != raw:
            journal = api["client_record"](json.loads(new),cfg)
            import hashlib
            fields = {k:v for k,v in journal.items() if k != "journalSha256"}
            assert journal["journalSha256"] == hashlib.sha256(
                json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if (failure == "second-package" and len(journal["created"])==2) or journal["publishedId"]:
                raise OSError("cannot save pending record")
        data[path] = new
    for k,v in {"read_optional":data.get, "replace_bytes":replace, "install_private":install,
                "package_files":installed.__getitem__, "file_identity":lambda p:[1,2],
                "remove_known_files":lambda p,f,identity:installed.pop(p)}.items():
        monkeypatch.setitem(fn.__globals__,k,v)
    monkeypatch.setattr(Path,"exists",lambda p:p in installed)
    with pytest.raises(ValueError,match="cannot save pending record.*restored and verified"):
        fn(state,cfg,raw,original,b"{}",b'{"changed":true}',lambda:None,lambda:None,
           base=base,installs=[(root,files,{}) for root in roots])
    assert not installed and data == {state:raw,cfg:original}


@pytest.mark.parametrize("apply", [False,True])
def test_interrupted_switch_rejects_unknown_journal_fields(isolated_skill_command, apply, capsys):
    run, env, data, writes, state, cfg, _ = isolated_skill_command
    prior = env["with_record"]({},cfg,{"status":"verified","packages":{},"entries":[]})
    journal = {"status":"switching","priorState":prior.decode(),"created":[],"publishedId":None,
               "original":'{"entries":[]}',"target":"{}","unknown":"user edit"}
    journal["journalSha256"] = env["journal_digest"](journal)
    data[state] = env["with_record"]({"operations":{"receipt":"saved"}},cfg,journal)
    data[cfg] = journal["original"].encode()
    before = dict(data)
    env["verify_packages"] = lambda *a:None
    args = ["skills","--client","antigravity","--state",str(state)]
    assert env["main"](args + (["--apply"] if apply else [])) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert not writes and data == before


def test_pending_retry_rebinds_restored_configuration_identity(monkeypatch):
    api = skill_api()
    fn = api["enable_skills"]
    state, cfg = Path("state"), Path("config")
    original = b'{"user":1}'
    data = {state:b'{"other":1}',cfg:original}
    ids = {cfg:[1,1]}
    stage = "interrupt"
    def replace(path, old, new, before_publish=None, **kwargs):
        assert data[path] == old
        if path == cfg:
            if stage == "interrupt":
                raise KeyboardInterrupt()
            identity = [1,ids[cfg][1]+1]
            if before_publish:
                before_publish(identity)
            ids[cfg] = identity
        if path == state and stage == "reject" and b'"status": "written"' in new:
            raise OSError("record rejected")
        data[path] = new
    for key,value in {"read_optional":data.get,"replace_bytes":replace,"file_identity":ids.__getitem__}.items():
        monkeypatch.setitem(fn.__globals__,key,value)
    def run():
        return fn(state,cfg,{"a":{"roots":{"root":["a"]}}},set(),True,lambda:None)
    with pytest.raises(KeyboardInterrupt):
        run()
    prior = json.loads(data[state])
    stage = "reject"
    with pytest.raises(OSError,match="record rejected"):
        run()
    assert data[cfg] == original and ids[cfg] == [1,3]
    api["client_record"](prior,cfg)["configId"] = [1,3]
    assert json.loads(data[state]) == prior
    stage = "retry"
    assert run() == "applied" and run() == "unchanged"


@pytest.mark.parametrize("target", [None,b'{"existing":true}'])
def test_rollback_rechecks_identity_immediately_before_mutation(monkeypatch,target):
    import io
    from contextlib import nullcontext
    api = skill_api()
    fn = api["replace_bytes"]
    cfg = Path("cfg")
    state = Path("record")
    data = {} if target is None else {cfg:target}
    identity = {cfg:[1,1]}
    touched = []
    temporary = io.BytesIO()
    temporary.name = "temp"
    def read(path):
        if target is None:
            identity[cfg] = [1,3]
        return data[path]
    def write(path,old,new,**kwargs):
        if path == cfg and new == target:
            return fn(path,old,new,**kwargs)
        if path == cfg:
            kwargs["before_publish"]([1,2])
            identity[cfg] = [1,2]
        if path == state and new and b'"status": "written"' in new:
            raise OSError("registration failed")
        data[path] = new
    monkeypatch.setattr(Path,"mkdir",lambda *a,**kw:None)
    monkeypatch.setattr(Path,"open",lambda *a,**kw:nullcontext())
    monkeypatch.setattr(Path,"exists",lambda p:True)
    monkeypatch.setattr(Path,"read_bytes",read)
    monkeypatch.setattr(Path,"unlink",lambda p:touched.append(p))
    monkeypatch.setattr(Path,"replace",lambda p,q:touched.append(q))
    monkeypatch.setattr(temporary,"fileno",lambda:1)
    monkeypatch.setattr(api["tempfile"],"NamedTemporaryFile",lambda **kw:temporary)
    def reread(path):
        # Simulate the same bytes arriving after the temporary file has been prepared.
        if path == cfg and temporary.closed:
            identity[cfg] = [1,3]
        return data.get(path)
    monkeypatch.setattr(api["os"],"fsync",lambda fd:None)
    monkeypatch.setitem(fn.__globals__,"file_identity",lambda p:identity.get(p,[1,4]))
    monkeypatch.setitem(fn.__globals__,"read_optional",reread)
    monkeypatch.setitem(fn.__globals__,"replace_bytes",write)
    with pytest.raises(ValueError, match="ownership"):
        api["enable_skills"](state,cfg,{"a":{"roots":{"root":["a"]}}},set(),True,lambda:None)
    assert cfg not in touched and identity[cfg] == [1,3]


@pytest.mark.parametrize("edit", ["original", "missing", "receipt"])
@pytest.mark.parametrize("apply", [False, True])
def test_interrupted_switch_validates_only_its_own_journal(isolated_skill_command, capsys, edit, apply):
    _, env, data, writes, state, cfg, _ = isolated_skill_command
    prior = {"status":"verified","packages":{},"entries":[]}
    raw = env["with_record"]({"operations":{"existing":"account-data"}},cfg,prior)
    original = b'{"entries":[],"theme":"blue"}'
    target = b'{"entries":[{"path":"new"}],"theme":"blue"}'
    data.update({state:raw,cfg:original})
    def interrupt():
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        env["switch_transaction"](state,cfg,raw,original,raw,target,lambda:None,interrupt)
    assert data[cfg] == target
    current = json.loads(data[state])
    journal = env["client_record"](current,cfg)
    if edit == "original":
        journal["original"] = journal["original"].replace("blue","gold")
    elif edit == "missing":
        journal.pop("journalSha256",None)
    else:
        current["operations"]["new"] = {"receipt":"saved"}
        current["skills"]["other"] = {"elsewhere":{"status":"verified","packages":{}}}
        current["skills"]["antigravity"]["elsewhere"] = {"status":"verified","packages":{}}
        current["skills"]["antigravity"][str(cfg)] = dict(reversed(journal.items()))
    data[state] = env["json_bytes"](current)
    before = dict(data)
    writes.clear()
    env["verify_packages"] = lambda *a:None
    args = ["skills","--client","antigravity","--state",str(state)]
    code = env["main"](args + (["--apply"] if apply else []))
    result = json.loads(capsys.readouterr().out)
    if edit != "receipt":
        assert data == before and not writes
        assert code == 1 and result["status"] == "blocked" and "journal" in result["error"]
    elif apply:
        assert code == 0 and result["status"] == "restored"
        assert data == {state:env["with_record"](current,cfg,prior),cfg:original}
    else:
        assert code == 1 and result["status"] == "pending" and data == before and not writes
    assert "account-data" not in journal["priorState"]


@pytest.mark.parametrize("swap", ["scan","file","folder","first-scan-member"])
def test_first_cleanup_stops_on_identical_directory_swap(monkeypatch, swap):
    api = skill_api()
    fn = api["apply_first_enable"]
    root = Path.cwd() / "owned"
    identity = [1,2]
    files = {"nested/a":b"a", "nested/b":b"b"}
    scans, removed = [], []
    def install(path, contents, track):
        track(path,contents,identity.copy())
        return True
    def member_id(path):
        if scans and swap=="first-scan-member" and path==root/"nested":
            return [1,3]
        return identity.copy()
    def inventory(path):
        scans.append(path)
        if len(scans)==2 and swap=="scan":
            identity[1] = 3
        return files
    def read(path):
        if swap=="file" and path.name=="b":
            identity[1] = 3
        return files[path.relative_to(root).as_posix()]
    def remove(path):
        removed.append((identity[1],path))
        if swap=="folder" and path.name=="b":
            identity[1] = 3
    def fail(**kwargs):
        raise OSError("registration failed")
    for key,value in {"install_private":install,"package_files":inventory,
                      "file_identity":member_id,"read_optional":lambda p:None}.items():
        monkeypatch.setitem(fn.__globals__,key,value)
    monkeypatch.setattr(Path,"exists",lambda p:False)
    monkeypatch.setattr(Path,"read_bytes",read)
    monkeypatch.setattr(Path,"unlink",remove)
    monkeypatch.setattr(Path,"rmdir",remove)
    with pytest.raises(ValueError,match="retained"):
        fn(root,files,Path("state"),Path("cfg"),None,None,fail)
    assert len(scans)==2 and not any(owner==3 for owner,_ in removed)
    if swap=="first-scan-member":
        assert not removed


@pytest.mark.parametrize("busy_at", ["lock","replace"])
def test_busy_record_blocks_pending_retry_before_config(isolated_skill_command, busy_at):
    run, env, data, writes, state, cfg, _ = isolated_skill_command
    data[cfg] = b'{"entries":[],"custom":true}'
    replace = env["replace_bytes"]
    def interrupt(path,old,new,**kwargs):
        if path==cfg:
            raise KeyboardInterrupt()
        replace(path,old,new,**kwargs)
    env["replace_bytes"] = interrupt
    with pytest.raises(KeyboardInterrupt):
        run(True)
    env["replace_bytes"] = replace
    before = dict(data)
    writes.clear()
    def busy(path):
        assert path == state
        raise OSError("record in use")
    available = env["write_lock"]
    def deny_replace(path,old,new,**kwargs):
        if path==state:
            raise OSError("record in use")
        replace(path,old,new,**kwargs)
    if busy_at == "lock":
        env["write_lock"] = busy
    else:
        env["replace_bytes"] = deny_replace
    code, report = run(True)
    assert code==1 and "record in use" in report["error"]
    assert not writes and data==before
    env["write_lock"] = available
    env["replace_bytes"] = replace
    assert run(True)[1]["status"] == "applied"
    assert run(True)[1]["status"] == "unchanged"
    assert writes.count(cfg)==1 and json.loads(data[cfg])["custom"] is True


def test_account_and_skills_share_record_lease(isolated_skill_command):
    from contextlib import contextmanager
    run, env, data, writes, state, cfg, _ = isolated_skill_command
    held = set()
    @contextmanager
    def lock(path):
        if path in held:
            raise ValueError("record in use")
        held.add(path)
        try:
            yield
        finally:
            held.remove(path)
    replace = env["replace_bytes"]
    def write(path,old,new,**kwargs):
        if path==cfg:
            assert state in held and cfg in held
            with pytest.raises(ValueError,match="record in use"):
                env["atomic_json"](state,{"receipt":True},data[state])
        replace(path,old,new,**kwargs)
    env.update(write_lock=lock,replace_bytes=write)
    assert run(True)[0]==0
    assert not held
    env["atomic_json"](state,{"receipt":True},data[state])
    assert json.loads(data[state])=={"receipt":True}

def test_legacy_lock_is_preserved_without_writing(monkeypatch):
    from contextlib import nullcontext
    fn = skill_api()["atomic_json"]
    state = Path.cwd()/"record"
    legacy = state.with_name(state.name+".lock")
    monkeypatch.setitem(fn.__globals__, "exclusive_lock", lambda path:nullcontext())
    monkeypatch.setitem(fn.__globals__, "replace_bytes", lambda *a:pytest.fail("unexpected write"))
    monkeypatch.setattr(Path, "exists", lambda path:path==legacy)
    monkeypatch.setattr(Path, "unlink", lambda path:pytest.fail("unexpected lock removal"))
    with pytest.raises(ValueError,match="legacy lock"):
        fn(state,{"new":True})

@pytest.mark.parametrize("swap", ["file","subdirectory","link","junction","empty-folder"])
def test_cleanup_protects_replaced_members_under_unchanged_root(monkeypatch,swap):
    api = skill_api()
    fn = api["remove_known_files"]
    root = Path.cwd() / "release"
    nested = root / "a" / "b"
    target = nested / "second"
    files = {"first":b"1", "a/b/second":b"2"}
    ids = {root:[1,1], root/"first":[1,2], root/"a":[1,3], nested:[1,4], target:[1,5]}
    links = set()
    removed = []
    def remove(path):
        removed.append(path)
        if path==root/"first":
            if swap=="file":
                ids[target]=[2,5]
            if swap=="subdirectory":
                ids[root/"a"]=[2,3]
            if swap in ("link","junction"):
                links.add(root/"a")
        if path==target and swap=="empty-folder":
            ids[nested]=[2,4]
    monkeypatch.setitem(fn.__globals__,"file_identity",ids.__getitem__)
    monkeypatch.setitem(fn.__globals__,"package_files",lambda path:files)
    monkeypatch.setattr(Path,"is_symlink",lambda p:swap=="link" and p in links)
    monkeypatch.setattr(Path,"is_junction",lambda p:swap=="junction" and p in links)
    monkeypatch.setattr(Path,"read_bytes",lambda p:files[p.relative_to(root).as_posix()])
    monkeypatch.setattr(Path,"unlink",remove)
    monkeypatch.setattr(Path,"rmdir",remove)
    with pytest.raises(ValueError,match="changed|redirected"):
        fn(root,files,api["cleanup_identities"](root,files,ids[root]))
    assert removed==[root/"first"]+([target] if swap=="empty-folder" else [])


@pytest.mark.parametrize("busy_at", ["replace", "readback"])
def test_interrupted_recovery_checks_record_before_configuration(isolated_skill_command, capsys, busy_at):
    _, env, data, writes, state, cfg, _ = isolated_skill_command
    prior = {"status":"verified","packages":{},"entries":[]}
    raw = env["with_record"]({"operations":{"saved":True}},cfg,prior)
    original, target = b'{"entries":[]}',b'{"entries":[{"path":"target"}]}'
    data.update({state:raw,cfg:original})
    def stop():
        raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        env["switch_transaction"](state,cfg,raw,original,raw,target,lambda:None,stop)
    before = dict(data)
    writes.clear()
    replace = env["replace_bytes"]
    def busy(path,old,new,**kw):
        if path==state:
            if busy_at=="readback":
                data[state] = b'{"other":"modified"}'
                return
            raise OSError("record busy")
        replace(path,old,new,**kw)
    env.update(replace_bytes=busy,verify_packages=lambda *a:None)
    args = ["skills","--client","antigravity","--state",str(state)]
    assert env["main"](args)==1 and json.loads(capsys.readouterr().out)["status"]=="pending"
    assert not writes
    assert env["main"](args+["--apply"])==1
    error = json.loads(capsys.readouterr().out)["error"]
    assert not writes and data[cfg]==target
    if busy_at=="readback":
        assert "record changed" in error and data[state]==b'{"other":"modified"}'
        return
    assert "record busy" in error and data==before
    env["replace_bytes"]=replace
    assert env["main"](args+["--apply"])==0
    assert data=={state:raw,cfg:original}


@pytest.mark.parametrize("fault", ["file", "directory", "busy"])
def test_recovery_binds_whole_batch_before_record_probe(isolated_skill_command, monkeypatch, capsys, fault):
    _, env, data, writes, state, cfg, _ = isolated_skill_command
    base = cfg.parents[1] / "plugin-sync/packages"
    # The first package installed is the last one removed.
    roots = [base/name/("a"*64) for name in ("one","two")]
    files = {"nested/asset":b"keep"}
    prior = {"status":"verified","packages":{},"entries":[]}
    raw = env["with_record"]({"operations":{"receipt":"saved"}},cfg,prior)
    original = b'{"entries":[],"user":true}'
    target = b'{"entries":[{"path":"target"}],"user":true}'
    data.update({state:raw,cfg:original})
    ids = {cfg:[1,2]}
    live = set()
    deleted = []
    def install(root, contents, modes, track):
        for path in (root,root/"nested",root/"nested/asset"):
            ids[path] = [1,len(ids)+2]
        track(root,contents,ids[root])
        live.add(root)
    def stop():
        raise KeyboardInterrupt()
    env.update(install_private=install, verify_packages=lambda *a:None,
               package_files=lambda p:files, file_identity=ids.__getitem__)
    monkeypatch.setattr(Path,"exists",lambda p:p in live)
    monkeypatch.setattr(Path,"read_bytes",lambda p:b"keep")
    monkeypatch.setattr(Path,"unlink",lambda p:deleted.append(p))
    def rmdir(path):
        deleted.append(path)
        live.discard(path)
    monkeypatch.setattr(Path,"rmdir",rmdir)
    with pytest.raises(KeyboardInterrupt):
        env["switch_transaction"](state,cfg,raw,original,raw,target,lambda:None,lambda:None,
                                  before_commit=stop,base=base,installs=[(p,files,{}) for p in roots])
    before = dict(data)
    writes.clear()
    replace = env["replace_bytes"]
    def probe(path,old,new,**kwargs):
        if path==state and old==new:
            if fault=="busy":
                raise OSError("record busy")
            member = roots[0]/("nested/asset" if fault=="file" else "nested")
            ids[member] = [2,100]
        replace(path,old,new,**kwargs)
    env["replace_bytes"] = probe
    args = ["skills","--client","antigravity","--state",str(state),"--apply"]
    code = env["main"](args)
    report = json.loads(capsys.readouterr().out)
    assert not deleted and data==before and live==set(roots) and cfg not in writes
    assert code==1 and report["status"]=="blocked"
    if fault=="busy":
        assert "record busy" in report["error"]
        env["replace_bytes"] = replace
        assert env["main"](args)==0
        assert not live and data=={state:raw,cfg:original}
    else:
        assert "member changed" in report["error"]

@pytest.mark.parametrize("case", ["different", "wrong-tag", "missing", "bad-proof", "downgrade"])
def test_private_release_upgrade(isolated_skill_command, capsys, case):
    _, env, data, writes, state, config, _ = isolated_skill_command
    main = env["main"]
    base = config.parents[1] / "plugin-sync/packages"
    name = "example-private"
    old = {f"p{i}": {"path":str(base / str(i)), "roots":{str(base / str(i)):[str(i)]},
                      "version":"1.0.0", "source":"dev"} for i in range(9)}
    def package(tag, version, count):
        root = base / name / tag
        approved = {"name":name, "version":"1.3.2", "adaptations":list(range(count))}
        if count == 8:
            approved["packageVersion"] = version
        return dict(path=str(root), roots={str(root/"skills"):["one"]}, approved=approved,
                    version=version, source="refs/tags/"+tag, release={"tagName":tag},
                    snapshot={"packageName":name,"sourceCommit":tag,"sha256":tag},
                    files={"skills/one/tool.py":tag}, modes={})
    prior = package("v2.9.8", "1.3.2", 6)
    old[name] = {k:v for k,v in prior.items() if k != "modes"}
    new = package("v2.9.9", {"different":"1.3.2","downgrade":"1.3.1"}.get(case,"1.3.3"), 8)
    owned = env["merge_skills"]({},old,set())["entries"]
    saved = dict(status="verified",packages=old,entries=owned,privateId=[1,2])
    data[state] = env["with_record"]({},config,saved)
    data[config] = env["json_bytes"]({"entries":owned,"theme":"green"})
    before = dict(data)
    def read(bundle, evidence, approved, target):
        if bundle == Path("old.tar"):
            assert approved == prior["approved"] and evidence["expectedSha256"] == "v2.9.8"
            return (dict(prior, files={}) if case == "bad-proof" else prior), {}
        assert approved == new["approved"]
        return new, {}
    def source(cmd, ref):
        item = prior if "v2.9.8" in ref else new
        if cmd == "rev-parse":
            return item["snapshot"]["sourceCommit"]
        return json.dumps({"sources":[new["approved"] if case == "wrong-tag" else item["approved"]]})
    env.update(read_private_bundle=read, source_git=source, verify_packages=lambda pkgs,*a:dict(pkgs),
               read_json=lambda path:{"sources":[new["approved"]],"expectedSha256":{name:"v2.9.9"},
                                      "release":new["release"]},
               user_skills=lambda *a:set(),install_private=lambda *a:False)
    args = ["skills","--client","antigravity","--state",str(state),"--select",name+"=release",
            "--bundle","new.tar","--evidence","new.json"]
    assert main([*args[:5],"--select",name+"=dev"]) == 1
    capsys.readouterr()
    if case != "missing":
        args += ["--previous-bundle","old.tar"]
    assert main(args+["--apply"]) == 1
    error = json.loads(capsys.readouterr().out)["error"]
    assert {"different":"same version with different content", "wrong-tag":"approved private source mismatch",
            "missing":"permission proof", "bad-proof":"proof mismatch", "downgrade":"downgrade"}[case] in error
    assert not writes and data == before
