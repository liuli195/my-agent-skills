"""Minimal real-workspace smoke, plus the Windows junction adapter."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import runpy
import subprocess
import sys
import tarfile
import zipfile
from unittest.mock import patch

import pytest
import yaml

from tests.test_build_and_verify_plugin import (
    REPO_ROOT, command_that_logs, git, run_build_and_verify_subprocess,
    write_runner_config,
)
from tests.test_setup_worktree_script import normalize_powershell_output

SCRIPT = REPO_ROOT / "scripts/setup-worktree.ps1"
PACK = REPO_ROOT / "plugins/tool-lifecycle/pack.py"


def snapshot_source(tmp_path, *, release_ref=None, executable_probe=None):
    project = tmp_path / "source"
    shutil.copytree(REPO_ROOT / "plugins", project / "plugins",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    # Detect accidental injection from the packer's own checkout instead of --project.
    shared = project / "plugins/tool-lifecycle/python/management.py"
    shared.write_text(shared.read_text() + "\n# Isolated snapshot source\n")
    if executable_probe and os.name != "nt":
        (project / executable_probe).chmod(0o755)
    for arguments in (("init", "-q"), ("add", "plugins"),
                      ("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                       "commit", "-qm", "snapshot source")):
        subprocess.run(["git", "-C", str(project), *arguments], check=True, capture_output=True)
    if release_ref:
        # Fixture-only tag: this does not verify a real hosted release.
        subprocess.run(["git", "-C", str(project), "tag", release_ref], check=True, capture_output=True)
    origin = subprocess.run(["git", "-C", str(REPO_ROOT), "remote", "get-url", "origin"],
                            check=True, text=True, capture_output=True).stdout.strip()
    subprocess.run(["git", "-C", str(project), "remote", "add", "origin", origin],
                   check=True, capture_output=True)
    return project


def run_snapshots(project, output, *arguments):
    return subprocess.run([sys.executable, str(PACK), "snapshots", str(output),
                           "--project", str(project), *arguments], text=True, capture_output=True)


class TestWorkspace:
    def test_private_upgrade_real_archives(self, tmp_path, monkeypatch, capsys):
        main = runpy.run_path(str(REPO_ROOT / "plugins/plugin-sync/skills/plugin-sync/scripts/plugin_sync.py"))["main"]
        env = main.__globals__
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        project = snapshot_source(tmp_path)
        env["MAIN_PROJECT"] = project
        git(project, "remote", "set-url", "origin", "https://github.com/liuli195/my-agent-skills.git").check_returncode()
        shutil.copytree(REPO_ROOT/".agents/plugins", project/".agents/plugins")
        shutil.copy(REPO_ROOT/".gitignore", project)
        config_path = project/".release-flow/private-sources.json"
        config_path.parent.mkdir()
        def commit_source(source, tag):
            config_path.write_text(json.dumps({"version":1,"sources":[source]}))
            git(project, "add", ".").check_returncode()
            git(project, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                "commit", "--allow-empty", "-qm", tag).check_returncode()
            return env["source_git"]("rev-parse", "HEAD")
        approved, = json.loads((REPO_ROOT / ".release-flow/private-sources.json").read_bytes())["sources"]
        name = approved["name"]
        adapt = runpy.run_path(str(PACK.with_name("private_sources.py")))["adapt_boolean"]
        resource = approved["skills"][0][2:]+"/resource.txt"
        original = {"LICENSE": b"test", resource: b"usable"}
        for path in approved["skills"]:
            root = path[2:]
            original[root+"/SKILL.md"] = (
                f"---\nname: {Path(root).name}\ndisable-model-invocation: true\n---\nbody").encode()
            original[root+"/agents/openai.yaml"] = b"policy:\n  allow_implicit_invocation: false\n"
        approved["license"] = {"path":"LICENSE","sha256":env["hashes"](original)["LICENSE"]}
        raw = tmp_path/(name+".zip")
        with zipfile.ZipFile(raw,"w") as archive:
            meta = dict(version=approved["version"],skills=approved["skills"],author={"name":"Test"},description="Test")
            for key,value in {**original,approved["manifest"]:json.dumps(meta).encode()}.items():
                archive.writestr(approved["archivePrefix"]+key,value)
        approved["archiveSha256"] = hashlib.sha256(raw.read_bytes()).hexdigest()
        legacy = dict(approved, adaptations=approved["adaptations"][:6])
        legacy.pop("packageVersion")

        def legacy_bundle(tag, source):
            commit = commit_source(source, tag)
            git(project, "tag", tag).check_returncode()
            rules = source["adaptations"]
            version = source.get("packageVersion", source["version"])
            files = dict(original)
            for rule in rules:
                files[rule["path"]] = adapt(files[rule["path"]], rule)
            files[".codex-plugin/plugin.json"] = json.dumps(dict(name=name, skills="./skills", version=version)).encode()
            upstream = dict(source, originalFiles=env["hashes"](original))
            identity = hashlib.sha256(json.dumps(upstream,sort_keys=True).encode()).hexdigest()
            stem = name+"-"+identity[:20]
            payload = io.BytesIO()
            with zipfile.ZipFile(payload,"w") as archive:
                for key, value in files.items():
                    archive.writestr(key,value)
            digest = hashlib.sha256(payload.getvalue()).hexdigest()
            repo = "liuli195/my-agent-skills"
            snap = dict(packageName=name,version=version,sha256=digest,inputVersion=identity,
                        artifact=stem+".zip",pluginPath=stem,sizeBytes=len(payload.getvalue()),
                        accountMode="RELEASE",sourceDirty=False,sourceCommit=commit,upstream=upstream,
                        metadataSource={"repository":repo},releaseRef="refs/tags/"+tag)
            items = {stem+"/"+k:v for k,v in files.items()}
            items[stem+".zip"] = payload.getvalue()
            items["snapshots.json"] = json.dumps({"version":1,"plugins":{name:snap}}).encode()
            path = tmp_path/(tag+".tar")
            with tarfile.open(path,"w") as archive:
                for key,value in items.items():
                    info = tarfile.TarInfo(key)
                    info.size = len(value)
                    archive.addfile(info,io.BytesIO(value))
            release = dict(repository=repo,tagName=tag,tagCommit=commit,isDraft=False,isPrerelease=False,publishedAt="now")
            return path, dict(release=release,expectedSha256=digest)

        old, proof = legacy_bundle("v2.9.8",legacy)
        private = runpy.run_path(str(PACK.with_name("private_sources.py")))
        # Local tags and channel are real. Only hosted API responses and upstream
        # download are substituted. The old CLI must recover without extra flags.
        git(project, "remote", "set-url", "origin", str(project)).check_returncode()
        real_run = subprocess.run
        def package(source,tag,previous,baseline):
            commit = commit_source(source,tag)
            git(project, "update-ref", "refs/heads/marketplace", "refs/tags/"+previous).check_returncode()
            payload = io.BytesIO()
            with zipfile.ZipFile(payload,"w") as archive:
                archive.write(baseline,"dot-release-packages.tar")
            checksum = "sha256:"+hashlib.sha256(payload.getvalue()).hexdigest()
            artifact = dict(name="dot-release-packages",expired=False,id=1,digest=checksum,workflow_run={"id":2})
            # Run 1 published the release but failed its upload. Run 2 is a
            # later dispatch on main; its head is not the orphan tag commit.
            runs = [dict(id=2,head_sha="a"*40,updated_at="2026-01-01T00:10:00Z")]
            if previous == "v2.9.9":
                unrelated = io.BytesIO()
                with zipfile.ZipFile(unrelated,"w") as archive:
                    archive.write(old,"dot-release-packages.tar")
                other = dict(artifact,id=3,workflow_run={"id":3},
                             digest="sha256:"+hashlib.sha256(unrelated.getvalue()).hexdigest())
                runs.insert(0,dict(id=3,head_sha="b"*40,updated_at="2026-01-01T00:15:00Z"))
            releases = [dict(tag_name=previous,published_at="2026-01-01T00:00:00Z",draft=False,prerelease=False)]
            uploads = {}
            downloads = []
            def hosted(command,**kwargs):
                if command[0] != "gh":
                    return real_run(command,**kwargs)
                assert command[1]=="api"
                endpoint = command[2].split("my-agent-skills/")[1]
                if endpoint.startswith("actions/workflows/"):
                    assert "status=success" in endpoint
                    assert "created=" not in endpoint
                    page = int(endpoint.split("&page=")[1])
                    response = {"workflow_runs":runs[page-1:page],"total_count":len(runs)}
                elif endpoint.startswith("actions/runs/") and int(endpoint.split("/")[2]) in uploads:
                    run_id = int(endpoint.split("/")[2])
                    current = dict(artifact,id=run_id,workflow_run={"id":run_id},
                                   digest="sha256:"+hashlib.sha256(uploads[run_id]).hexdigest())
                    response = {"artifacts":[current],"total_count":1}
                elif endpoint.startswith("actions/artifacts/") and int(endpoint.split("/")[2]) in uploads:
                    run_id = int(endpoint.split("/")[2])
                    downloads.append(run_id)
                    return subprocess.CompletedProcess(command,0,stdout=uploads[run_id])
                elif endpoint == "actions/runs/3/artifacts":
                    response = {"artifacts":[other],"total_count":1}
                elif endpoint == "actions/artifacts/3/zip":
                    return subprocess.CompletedProcess(command,0,stdout=unrelated.getvalue())
                elif endpoint == "actions/artifacts/1/zip":
                    return subprocess.CompletedProcess(command,0,stdout=payload.getvalue())
                else:
                    response = {"releases?per_page=100":releases,"releases/latest":releases[0],
                                "actions/runs/2/artifacts":{"artifacts":[artifact],"total_count":1}}[endpoint]
                return subprocess.CompletedProcess(command,0,stdout=json.dumps(response).encode())

            def check():
                with contextlib.redirect_stdout(io.StringIO()) as capture:
                    private["main"](["--project",str(project),"--check-tag",tag])
                return capture.getvalue().strip()

            with patch.object(subprocess,"run",hosted), patch("urllib.request.urlopen",side_effect=lambda *a,**kw:raw.open("rb")):
                if source != approved:
                    check()  # Reject before creating a tag or packaging.
                    pytest.fail("invalid private package version accepted")
                if tag == "v2.9.10":
                    with patch.dict(artifact,expired=True), pytest.raises(ValueError,match="missing previous formal"):
                        check()  # The valid 2.9.8 archive cannot substitute for missing 2.9.9.
                    with patch.dict(artifact,workflow_run={"id":3}), pytest.raises(ValueError,match="owner"):
                        check()
                    with patch.dict(other,id=1,digest=checksum), pytest.raises(ValueError,match="ambiguous previous"):
                        check()
                    # Authentic archive checksum but the claimed tag belongs to a different commit.
                    forged = io.BytesIO()
                    with zipfile.ZipFile(forged,"w") as archive:
                        archive.writestr("dot-release-packages.tar",old.read_bytes().replace(b"refs/tags/v2.9.8",b"refs/tags/v2.9.9"))
                    original_archive, unrelated = unrelated, forged
                    with patch.dict(other,digest="sha256:"+hashlib.sha256(forged.getvalue()).hexdigest()), \
                            pytest.raises(ValueError,match="tag and commit disagree"):
                        check()
                    unrelated = original_archive
                    # Prove the new archive can be used as the next baseline
                    # without building and installing another identical package.
                    assert check()
                    return
                artifact.pop("digest")
                with pytest.raises(ValueError,match="missing previous artifact digest"):
                    check()
                artifact["digest"] = "sha256:"+"0"*64
                with pytest.raises(ValueError,match="digest mismatch"):
                    check()
                artifact["digest"] = checksum
                pin = check()
                git(project,"tag",tag).check_returncode()
                git(project,"update-ref","refs/heads/marketplace",commit).check_returncode()
                assert check() == pin  # Tag pushed, release not created.
                releases.insert(0,dict(releases[0],tag_name=tag,published_at="2026-01-02T00:00:00Z"))
                assert check() == pin  # Release completed, upload failed.
                out = tmp_path/tag
                with patch.dict(os.environ,GITHUB_ACTIONS="true",GITHUB_REPOSITORY="liuli195/my-agent-skills"):
                    result = run_snapshots(project,out,"--account-mode","RELEASE","--release-ref",tag)
                assert result.returncode == 0, result.stdout + result.stderr
                command = ["--project",str(project),"--output",str(out)]
                with pytest.raises(ValueError,match="evidence changed"):
                    private["main"]([*command,"--expected-check","0"*64])
                assert not list(out.glob(name+"-*"))
                private["main"]([*command,"--expected-check",pin])
            path = tmp_path/(tag+".tar")
            with tarfile.open(path,"w") as archive:
                archive.add(out,arcname=".")
            if tag == "v2.9.9":
                workflow = yaml.safe_load((REPO_ROOT/".github/workflows/release.yml").read_text())
                steps = {s["name"]:s for s in workflow["jobs"]["publish"]["steps"]}
                pin_step = steps["Pin previous formal private packages"]
                upload = steps["Upload complete dot release packages"]
                assert '--archive-output "$GITHUB_OUTPUT"' in pin_step["run"]
                assert upload["if"].endswith(f" && steps.{pin_step['id']}.outputs.archive == 'missing'")
                with patch.object(subprocess,"run",hosted), patch("urllib.request.urlopen",side_effect=lambda *a,**kw:raw.open("rb")):
                    for run_id, expected in ((4,"missing"),(5,"reuse")):
                        output = tmp_path/str(run_id)
                        with contextlib.redirect_stdout(io.StringIO()) as capture:
                            private["main"](["--project",str(project),"--check-tag",tag,"--archive-output",str(output)])
                        assert capture.getvalue().strip() == pin
                        decision = output.read_text().strip()
                        assert decision == "archive="+expected
                        if decision != "archive=missing":
                            continue
                        data = io.BytesIO()
                        with zipfile.ZipFile(data,"w") as archive:
                            archive.write(path,"dot-release-packages.tar")
                        uploads[run_id] = data.getvalue()
                        runs.insert(0,dict(id=run_id,updated_at="2026-01-02T00:10:00Z"))
                    assert (list(uploads),downloads) == ([4],[4])
                    private["main"](["--project",str(project),"--check-tag","v2.9.10"])
                    uploads[5] = uploads[4]
                    runs.insert(0,dict(runs[0],id=5))
                    with pytest.raises(ValueError,match="ambiguous current formal archive"):
                        check()
            snap = json.loads((out/"snapshots.json").read_bytes())["plugins"][name]
            return path, dict(release=dict(proof["release"],tagName=tag,tagCommit=commit),expectedSha256=snap["sha256"])

        new, evidence = package(approved,"v2.9.9","v2.9.8",old)
        with pytest.raises(ValueError,match="explicit private package"):
            package(legacy,"v2.9.12","v2.9.9",new)
        with pytest.raises(ValueError,match="requires a higher version"):
            package(dict(approved,adaptations=legacy["adaptations"]),"v2.9.11","v2.9.9",new)
        assert not git(project,"tag","--list","v2.9.1[12]").stdout
        package(approved,"v2.9.10","v2.9.9",new)
        git(project, "remote", "set-url", "origin", "https://github.com/liuli195/my-agent-skills.git").check_returncode()
        base = tmp_path/".gemini/plugin-sync/packages"
        prior, files = env["read_private_bundle"](old,proof,legacy,base)
        prior.pop("modes")
        root = Path(prior["path"])
        env["install_private"](root,files)
        runpy.run_path(str(PACK))["development_packages"](project)
        development = env["development_packages"]
        own = development()
        assert len(own) == 9
        # Only the private installation changes. Reuse the verified development
        # inventory during the switches, then re-read all nine from disk.
        def unchanged_development(selected):
            assert selected == set(own)
            return own
        monkeypatch.setitem(env, "development_packages", unchanged_development)
        packages = {**own,name:prior}
        owned = env["merge_skills"]({},packages,set())["entries"]
        state, config = tmp_path/"state.json", tmp_path/".gemini/config/skills.json"
        config.parent.mkdir()
        config.write_bytes(env["json_bytes"]({"entries":owned,"theme":"green"}))
        state.write_bytes(env["with_record"]({},config,dict(status="verified",packages=packages,entries=owned)))
        digest = evidence["expectedSha256"]
        evidence["expectedSha256"] = {name:digest}
        evidence_path = tmp_path/"proof.json"
        evidence_path.write_text(json.dumps(evidence))
        args = ["skills","--client","antigravity","--state",str(state),"--select",name+"=release",
                "--bundle",str(new),"--evidence",str(evidence_path),"--previous-bundle",str(old)]
        before = state.read_bytes(), config.read_bytes()
        assert main(args) == 0, capsys.readouterr().out
        assert before == (state.read_bytes(),config.read_bytes())
        verify = env["verify_packages"]
        def fault(pkgs,*rest):
            result = verify(pkgs,*rest)
            if config.read_bytes()!=before[1] and pkgs[name]["version"]=="1.3.3":
                raise ValueError("injected after switch")
            return result
        env["verify_packages"] = fault
        assert main(args+["--apply"]) == 1
        assert "old sources restored and verified" in capsys.readouterr().out
        assert before == (state.read_bytes(),config.read_bytes()) and not (base/name/digest).exists()
        assert (root/resource).read_bytes() == b"usable"
        env["verify_packages"] = verify
        assert main(args+["--apply"]) == 0, capsys.readouterr().out
        active = env["client_record"](json.loads(state.read_bytes()),config)["packages"]
        assert active.pop(name)["version"] == "1.3.3" and active == own
        assert json.loads(config.read_bytes())["theme"]=="green"
        assert (base/name/digest/resource).read_bytes() == b"usable"
        with patch.dict(env,replace_bytes=lambda *a,**kw:pytest.fail("unexpected write")):
            assert main(args[:-2]+["--apply"]) == 0, capsys.readouterr().out
        assert development() == own

    def test_apply_personal_roles_across_projects(self, tmp_path):
        bundle = tmp_path / "bundle"
        packed = run_snapshots(REPO_ROOT, bundle)
        assert packed.returncode == 0, packed.stderr
        installed = tmp_path / "installed"
        with zipfile.ZipFile(next(bundle.glob("subagent-policy-*.zip"))) as archive:
            archive.extractall(installed)
        script = installed / "skills/subagent-policy/scripts/apply_roles.py"
        home = tmp_path / "user"
        agents = tmp_path / "custom-codex" / "agents"
        env = os.environ | {"USERPROFILE": str(home), "HOME": str(home), "CODEX_HOME": str(agents.parent)}
        project = tmp_path / "another-project"
        project.mkdir()

        def apply(cwd, *args):
            return subprocess.run([sys.executable, str(script), *args], cwd=cwd, env=env,
                                  capture_output=True, text=True)

        assert apply(project).returncode == 0
        config = home / ".agents/subagent-policy/roles.toml"
        original = config.read_text()
        role = agents / "explorer.toml"
        before = role.read_bytes().replace(b'model = "gpt-6.1-terra"', br'"\u006dodel" = """gpt-6.1-terra"""') + b"\n# custom comment\n"
        role.write_bytes(before)
        config.write_text(original.replace("gpt-6.1-terra", "gpt-6.2-sol"))
        assert apply(tmp_path, "--check").returncode == 1
        assert apply(tmp_path).returncode == 0
        assert role.read_bytes() == before.replace(b'"""gpt-6.1-terra"""', b'"gpt-6.2-sol"')
        assert apply(project, "--check").returncode == 0
        snapshots = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in agents.glob("*.toml")}
        assert apply(project).returncode == 0
        config.write_text(original.replace("[architect]", "[invalid]"))
        assert apply(project).returncode != 0
        assert all((p.read_bytes(), p.stat().st_mtime_ns) == state for p, state in snapshots.items())

        # Fail the second replacement after one role has already changed.
        config.write_text(original.replace('medium', 'high'))
        fault = """
import os, runpy, sys
replace = os.replace
def fail_second(source, target):
    if target.name == "implementer.toml":
        raise OSError("simulated replacement failure")
    replace(source, target)
os.replace = fail_second
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        failed = subprocess.run([sys.executable, "-c", fault, str(script)], cwd=project,
                                env=env, capture_output=True)
        assert failed.returncode != 0 and b"simulated replacement failure" in failed.stderr
        assert all(p.read_bytes() == state[0] for p, state in snapshots.items())

    def test_development_market_tools_run_from_independent_installations(self, tmp_path):
        project = snapshot_source(tmp_path)
        for relative in ("scripts/local_plugin_build.py", ".agents/plugins/marketplace.json",
                         ".claude-plugin/marketplace.json", ".release-flow/projection.yaml"):
            destination = project / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO_ROOT / relative, destination)
        # An unpublished implementation is usable locally, but cannot claim a trusted PR identity.
        shared = project / "plugins/tool-lifecycle/python/management.py"
        shared.write_text(shared.read_text() + "\n# Unpublished development edit\n")
        result = subprocess.run([sys.executable, str(project / "scripts/local_plugin_build.py")],
                                cwd=project, text=True, capture_output=True)
        assert result.returncode == 0, result.stdout + result.stderr
        market = json.loads((project / ".agents/plugins/marketplace.json").read_text())
        entry = next(p for p in market["plugins"] if p["name"] == "my-spec")
        package = project / entry["source"]["path"]
        installed = tmp_path / "native-cache"
        shutil.copytree(package, installed)
        specs = tmp_path / "specs"
        specs.mkdir()
        result = subprocess.run(["node", str(installed / "bin/myspec.js"), "validate-main", str(specs)],
                                cwd=tmp_path, text=True, capture_output=True)
        assert result.returncode == 0, result.stdout + result.stderr
        result = subprocess.run(["node", str(installed / "bin/myspec.js"), "doctor", "--running"],
                                cwd=tmp_path, text=True, capture_output=True)
        assert result.returncode == 0, result.stdout + result.stderr
        report = json.loads(result.stdout)
        assert report["mode"] == "dev" and "sourceCommit" not in report["toolchain"]
        assert Path(report["runtime"]["packageRoot"]) == installed
        assert "dirty_closure" in report["toolchain"]["identityError"]
        # Test the existing public diagnostic with local Git operations real and only the remote read controlled.
        import importlib.util
        from types import SimpleNamespace
        loader = importlib.util.spec_from_file_location("installed_dev_management", installed / "python/management.py")
        management = importlib.util.module_from_spec(loader)
        sys.modules[loader.name] = management
        loader.loader.exec_module(management)
        subprocess.run(["git", "-C", str(project), "add", "plugins"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(project), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit", "-qm", "development change"], check=True, capture_output=True)
        commit = subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], text=True).strip()
        real_run = subprocess.run
        def controlled_remote(command, *args, **kwargs):
            if "ls-remote" in command:
                return subprocess.CompletedProcess(command, 0, commit + "\trefs/heads/main\n", "")
            return real_run(command, *args, **kwargs)
        with patch.object(subprocess, "run", side_effect=controlled_remote):
            trusted = management.run_management(SimpleNamespace(command="doctor", running=True))
        assert trusted["toolchain"]["mode"] == "dev"
        assert trusted["toolchain"]["sourceCommit"] == commit
        assert trusted["toolchain"]["packageDirectory"] == "plugins/my-spec"
        assert "packageVersion" not in trusted["toolchain"]
        # Removing evidence or modifying content must not downgrade development into a release identity.
        proof = installed / ".development-package.json"
        original = proof.read_bytes()
        proof.unlink()
        refused = management.run_management(SimpleNamespace(command="doctor", running=True))
        assert refused["mode"] == "dev" and "sourceCommit" not in refused["toolchain"]
        proof.write_bytes(original)
        (installed / "skills/my-spec/SKILL.md").write_text("tampered")
        refused = management.run_management(SimpleNamespace(command="doctor", running=True))
        assert "content_changed" in refused["toolchain"]["identityError"]
        old_package = (package / "python/management.py").read_bytes()
        cloud_manifest = project / "plugins/my-spec/.codex-plugin/plugin.json"
        original_manifest = cloud_manifest.read_bytes()
        invalid = json.loads(original_manifest)
        invalid["name"] = "invalid-source"
        cloud_manifest.write_text(json.dumps(invalid))
        failed = subprocess.run([sys.executable, str(project / "scripts/local_plugin_build.py")],
                                cwd=project, text=True, capture_output=True)
        assert failed.returncode != 0 and (package / "python/management.py").read_bytes() == old_package
        cloud_manifest.write_bytes(original_manifest)
        original_shared = shared.read_bytes()
        shared.unlink()
        failed = subprocess.run([sys.executable, str(project / "scripts/local_plugin_build.py")],
                                cwd=project, text=True, capture_output=True)
        assert failed.returncode != 0 and (package / "python/management.py").read_bytes() == old_package
        other = next(p for p in market["plugins"] if p["name"] == "build-and-verify")
        other_cache = tmp_path / "other-native-cache"
        shutil.copytree(project / other["source"]["path"], other_cache)
        empty_project = tmp_path / "consumer"
        empty_project.mkdir()
        result = subprocess.run(["node", str(other_cache / "bin/build-and-verify.js"), "init", "--project", str(empty_project)],
                                text=True, capture_output=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (empty_project / ".build-and-verify/config.json").is_file()
        shared.write_bytes(original_shared)
        loader = importlib.util.spec_from_file_location("installed_market_build", project / "scripts/local_plugin_build.py")
        builder = importlib.util.module_from_spec(loader)
        loader.loader.exec_module(builder)
        original_replace = Path.replace
        output = project / ".local/dev-plugin-packages"
        def locked_switch(path, target):
            if Path(target) == output and (path.name == "packages" or path.name.endswith("-recovery")):
                raise OSError("simulated occupied directory")
            return original_replace(path, target)
        errors = io.StringIO()
        with patch.object(Path, "replace", locked_switch), contextlib.redirect_stderr(errors):
            assert builder.main(["build"]) == 1
        retained = list(output.parent.glob(".dev-plugin-packages-*-recovery"))
        assert len(retained) == 1 and "retained=" in errors.getvalue()
        assert (retained[0] / "my-spec/python/management.py").read_bytes() == old_package
        retained[0].rename(output)
        # Runtime commands do not need the source used only for provenance authentication.
        assert project.resolve().is_relative_to(tmp_path.resolve())
        project.rename(tmp_path / "unavailable-source")
        result = subprocess.run(["node", str(installed / "bin/myspec.js"), "validate-main", str(specs)],
                                cwd=tmp_path, text=True, capture_output=True)
        assert result.returncode == 0, result.stdout + result.stderr

    def test_release_snapshots_save_through_real_mapping_and_shared_lock(self, tmp_path):
        probe = "skills/plugin-sync/references/check.md"
        project = snapshot_source(tmp_path, release_ref="v1.0.0", executable_probe="plugins/plugin-sync/" + probe)
        output = tmp_path / "RELEASE"
        result = run_snapshots(project, output, "--account-mode", "RELEASE", "--release-ref", "v1.0.0")
        assert result.returncode == 0, result.stdout + result.stderr
        snapshots = json.loads((output / "snapshots.json").read_text())["plugins"]
        assert len(snapshots) == 9
        commit = subprocess.run(["git", "-C", str(project), "rev-parse", "refs/tags/v1.0.0^{commit}"],
                                check=True, text=True, capture_output=True).stdout.strip()
        shared = (project / "plugins/tool-lifecycle/python/management.py").read_bytes()
        for name, record in snapshots.items():
            package = Path(record["pluginPath"])
            assert record["accountMode"] == "RELEASE" and record["packageName"] == name
            assert record["releaseRef"] == "refs/tags/v1.0.0"
            assert record["sourceCommit"] == commit and record["sourceDirty"] is False
            artifact = output / record["artifact"]
            assert hashlib.sha256(artifact.read_bytes()).hexdigest() == record["sha256"]
            with zipfile.ZipFile(artifact) as archive:
                cloud = json.loads(archive.read(".codex-plugin/plugin.json"))
                assert cloud["name"] == name and cloud["interface"]["displayName"] == name
                assert json.loads(archive.read(".claude-plugin/plugin.json"))["version"] == record["version"]
                assert any(path.endswith("/SKILL.md") for path in archive.namelist())
                source = project / "plugins" / name
                expected = {path.relative_to(source).as_posix(): path for path in source.rglob("*")
                            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"}
                if name in {"my-spec", "build-and-verify"}:
                    for marketplace in (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json"):
                        expected.pop(marketplace)
                assert set(archive.namelist()) == set(expected)
                directory = {path.relative_to(package).as_posix(): path for path in package.rglob("*") if path.is_file()}
                assert set(directory) == set(expected)
                for relative, original in expected.items():
                    assert archive.read(relative) == directory[relative].read_bytes()
                    if relative != ".codex-plugin/plugin.json" and not (
                            name in {"my-spec", "build-and-verify"} and relative == "python/management.py"):
                        assert archive.read(relative) == original.read_bytes()
                if (package / "package.json").exists():
                    assert archive.read("python/management.py") == shared
                    for marketplace in (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json"):
                        assert (project / "plugins" / name / marketplace).is_file()
                        assert marketplace not in archive.namelist()
                        assert not (package / marketplace).exists()
        # The one packaged runtime route exercises its included templates, not source assets.
        release = Path(snapshots["release-flow"]["pluginPath"]) / "skills/release-flow/scripts/release_flow.py"
        target = tmp_path / "runtime-project"
        for arguments in (("setup", "--authorize-project-files"), ("validate",)):
            runtime = subprocess.run([sys.executable, str(release), *arguments, "--project", str(target)],
                                     text=True, capture_output=True)
            assert runtime.returncode == 0, runtime.stdout + runtime.stderr
        # Ordinary operations run their selected complete package, even without a global tool install.
        node = shutil.which("node")
        assert node
        runtime_env = {**os.environ, "NPM_CONFIG_PREFIX": str(tmp_path / "no-global-tools"),
                       "MYSPEC_PYTHON": sys.executable, "BUILD_AND_VERIFY_PYTHON": sys.executable}
        for key, binary in (("my-spec", "myspec"), ("build-and-verify", "build-and-verify")):
            package = Path(snapshots[key]["pluginPath"])
            diagnosed = subprocess.run([node, str(package / "bin" / (binary + ".js")), "doctor", "--running"],
                                      env=runtime_env, text=True, capture_output=True)
            assert diagnosed.returncode == 0, diagnosed.stdout + diagnosed.stderr
            report = json.loads(diagnosed.stdout)
            assert Path(report["runtime"]["packageRoot"]).resolve() == package.resolve()
            assert report["runtime"]["implementationIdentity"].startswith("sha256:")
            assert "npm" not in report
        tool_work = tmp_path / "package-spec-state"
        selected = Path(snapshots["my-spec"]["pluginPath"]) / "bin/myspec.js"
        initialized = subprocess.run([node, str(selected), "state-init", str(tool_work), "add", "specs", "input"],
                                     env=runtime_env, text=True, capture_output=True)
        assert initialized.returncode == 0, initialized.stdout + initialized.stderr
        assert json.loads((tool_work / "current/state.json").read_text())["implementationIdentity"].startswith("sha256:")
        # Keep one real source-provenance rejection, without rebuilding another fixture.
        note = project / "dirty-note.txt"
        note.write_text("uncommitted source")
        rejected = run_snapshots(project, output, "--account-mode", "RELEASE", "--release-ref", "v1.0.0")
        assert rejected.returncode != 0 and "snapshot_release_source_unverified" in rejected.stderr
        note.unlink()
        bundle = tmp_path / "dot-release-packages.tar"
        with tarfile.open(bundle, "w") as transport:
            transport.add(output, arcname=".")
        bundle.chmod(0o644)
        shutil.rmtree(output)
        delivery = tmp_path / "deliveries"
        delivery.mkdir()
        entry = runpy.run_path(str(REPO_ROOT / "plugins/plugin-sync/skills/plugin-sync/scripts/plugin_sync.py"))
        manifest = entry["unpack_delivery_bundle"](bundle, delivery, __import__("time").monotonic() + 30)
        checked = entry["verified_snapshot"](str(manifest), "plugin-sync", snapshots["plugin-sync"]["sha256"],
                                            "RELEASE", __import__("time").monotonic() + 30)
        assert checked["packageName"] == "plugin-sync" and checked["sourceCommit"] == commit
        assert Path(checked["pluginPath"]).is_dir()
        # Exercise the shipped offline CLI, without calling a real account tool.
        evidence = tmp_path / "official-read-fixture.json"
        evidence.write_text(json.dumps({"release": {"repository": checked["metadataSource"]["repository"],
            "tagName": "v1.0.0", "tagCommit": commit, "publishedAt": "2026-11-06T00:00:00Z",
            "isDraft": False, "isPrerelease": False}, "owned": {"plugins": [], "next_cursor": None},
            "current": None, "complete": True}))
        plan = tmp_path / "creator-plan.json"
        sync = REPO_ROOT / "plugins/plugin-sync/skills/plugin-sync/scripts/plugin_sync.py"
        prepared = subprocess.run([sys.executable, str(sync), "prepare", "--bundle", str(bundle),
            "--delivery-dir", str(tmp_path / "prepared"), "--plugin", "plugin-sync",
            "--expected-sha256", checked["sha256"], "--evidence", str(evidence), "--output", str(plan)],
            text=True, capture_output=True)
        assert prepared.returncode == 0, prepared.stdout + prepared.stderr
        planned = json.loads(plan.read_text())
        assert planned["tool"] == "create_plugin" and planned["accountWrites"] == 0
        state = tmp_path / "creator-state.json"
        args = [sys.executable, str(sync), "record", "--state", str(state), "--plan", str(plan)]
        started = subprocess.run(args, text=True, capture_output=True)
        assert started.returncode == 0, started.stdout + started.stderr
        repeated = subprocess.run(args, text=True, capture_output=True)
        assert repeated.returncode != 0 and "already exists" in repeated.stdout
        assert json.loads(state.read_text())["operations"][planned["operationId"]]["status"] == "pending"
        assert not state.with_name(state.name + ".lock").exists()

    def test_public_baseline_execution_cache_and_git_visible_inputs(self, tmp_path):
        primary = tmp_path / "primary"
        primary.mkdir()

        def checked_git(project, *arguments):
            result = git(project, *arguments)
            assert result.returncode == 0, result.stdout + result.stderr
            return result.stdout.strip()

        checked_git(primary, "init", "-q")
        checked_git(primary, "config", "user.name", "Test")
        checked_git(primary, "config", "user.email", "test@example.invalid")
        initialized = run_build_and_verify_subprocess("init", "--project", str(primary))
        assert initialized.returncode == 0, initialized.stdout + initialized.stderr
        (primary / ".gitignore").write_text("src/ignored.txt\n/run.log\n", encoding="utf-8")
        (primary / "src").mkdir()
        (primary / "src/app.py").write_text("base\n", encoding="utf-8")
        (primary / "GUARD").mkdir()
        (primary / "GUARD/a.txt").write_text("first\n", encoding="utf-8")
        guard = "guard" if (primary / "guard").is_dir() else "GUARD"
        write_runner_config(primary, verify_checks=[
            {"id": "source", "command": command_that_logs("source"),
             "paths": ["src/**", guard + "/"], "inputs": ["src", guard]},
            {"id": "base-only", "command": command_that_logs("base-only"),
             "paths": ["base-only.txt"]},
        ])
        checked_git(primary, "add", ".")
        checked_git(primary, "commit", "-qm", "base")
        baseline = checked_git(primary, "branch", "--show-current")
        project = tmp_path / "worktree"
        checked_git(primary, "worktree", "add", "-b", "smoke", str(project), "HEAD")
        # The base advances independently: a two-point diff would select base-only.
        (primary / "base-only.txt").write_text("only on base\n", encoding="utf-8")
        checked_git(primary, "add", "base-only.txt")
        checked_git(primary, "commit", "-qm", "advance base")
        source = project / "src/app.py"
        source.write_text("changed\n", encoding="utf-8")
        checked_git(project, "add", "src/app.py")
        checked_git(project, "commit", "-qm", "change source")

        def verify():
            result = run_build_and_verify_subprocess(
                "verify", "--project", str(project), "--base", baseline,
            )
            assert result.returncode == 0, result.stdout + result.stderr
            assert "checked: source" in result.stdout
            assert "base-only" not in result.stdout
            return result.stdout

        assert "status: passed" in verify()
        (project / "src/ignored.txt").write_text("ignored change\n", encoding="utf-8")
        assert "cache-hit: source" in verify()
        source.write_text("visible change\n", encoding="utf-8")
        checked_git(project, "add", "src/app.py")
        checked_git(project, "commit", "-qm", "change visible input")
        assert "cache-hit:" not in verify()
        (project / "GUARD/a.txt").write_text("other\n", encoding="utf-8")
        checked_git(project, "add", "GUARD/a.txt")
        checked_git(project, "commit", "-qm", "same size directory edit")
        assert "cache-hit:" not in verify()
        assert (project / "run.log").read_text().splitlines() == [
            "source", "source", "source",
        ]

    @pytest.mark.skipif(os.name != "nt", reason="Windows junction behavior")
    def test_setup_worktree_script_links_shared_node_dependencies(self,
        tmp_path: Path
    ) -> None:
        shell = shutil.which("powershell") or shutil.which("pwsh")
        if not shell:
            pytest.skip("PowerShell executable is required")

        project = tmp_path / "project"
        project.mkdir()
        (project / "scripts").mkdir()
        shutil.copy2(SCRIPT, project / "scripts" / SCRIPT.name)
        shutil.copy2(REPO_ROOT / "package.json", project / "package.json")
        shutil.copy2(REPO_ROOT / "package-lock.json", project / "package-lock.json")
        shutil.copy2(REPO_ROOT / "requirements-dev.txt", project / "requirements-dev.txt")
        nested = Path("plugins/data-store/skills/data-store/requirements.txt")
        (project / nested).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / nested, project / nested)

        def run(*args: str, cwd: Path = project) -> subprocess.CompletedProcess[str]:
            return subprocess.run(args, cwd=cwd, text=True, capture_output=True, check=True)

        run("git", "init")
        run("git", "config", "user.email", "test@example.invalid")
        run("git", "config", "user.name", "Test")
        run("git", "add", ".")
        run("git", "commit", "-m", "fixture")

        shared_node_modules = project / "node_modules"
        worktree = project / ".worktrees/test"
        run("git", "worktree", "add", "--detach", str(worktree), "HEAD")
        shared_venv = project / ".venv"
        shared_python = shared_venv / "Scripts/python.exe"
        requirements = (project / "requirements-dev.txt").read_text(encoding="utf-8").replace("\r\n", "\n")
        fingerprint = hashlib.sha256(requirements.encode()).hexdigest().upper()

        npm_marker = project / "npm-called"
        py_marker = project / "py-called"
        fake_bin = project / "fake-bin"
        fake_bin.mkdir()
        (fake_bin / "npm.cmd").write_text(
            f'@echo called>>"{npm_marker}"\n@exit /b 99\n', encoding="utf-8"
        )
        (fake_bin / "py.cmd").write_text(
            f'@echo called>>"{py_marker}"\n@exit /b 99\n', encoding="utf-8"
        )
        env = os.environ | {"PATH": str(fake_bin) + os.pathsep + os.environ["PATH"]}
        command = [shell, "-NoProfile", "-File", str(worktree / "scripts/setup-worktree.ps1")]

        def setup(*, check: bool = False) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                command,
                cwd=worktree,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                check=check,
            )

        shared_node_modules.mkdir()
        node_fingerprint = "\n".join(
            f"{hashlib.sha256((project / manifest).read_text(encoding='utf-8').replace(chr(13) + chr(10), chr(10)).encode()).hexdigest().upper()} {manifest}"
            for manifest in ("package.json", "package-lock.json")
        )
        (shared_node_modules / ".package-lock.sha256").write_text(node_fingerprint + "\n", encoding="ascii")
        shared_python.parent.mkdir(parents=True)
        shared_python.touch()
        (shared_venv / ".requirements.sha256").write_text(
            f"{fingerprint} requirements-dev.txt\n" + hashlib.sha256((project / nested).read_text().replace("\r\n", "\n").encode()).hexdigest().upper() + f" {nested.as_posix()}\n", encoding="ascii"
        )
        setup(check=True)

        link = worktree / "node_modules"
        assert link.is_junction()
        assert link.resolve() == shared_node_modules.resolve()
        venv_link = worktree / ".venv"
        assert venv_link.is_junction()
        assert venv_link.resolve() == shared_venv.resolve()
        assert not npm_marker.exists()
        assert not py_marker.exists()
