"""Private source projection: pinned archives only; never part of a public Git tree."""
from __future__ import annotations
import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import runpy
import stat
import subprocess
import tempfile
from urllib.parse import urlencode
import time
import urllib.request
import zipfile

LIMIT = 20_000_000


def digest(data):
    return hashlib.sha256(data).hexdigest()


def safe_path(value):
    p = PurePosixPath(value)
    if not p.parts or p.is_absolute() or '..' in p.parts or '\\' in value or ':' in value or p.as_posix() != value:
        raise ValueError('unsafe private source path')
    return p


def adapt_boolean(raw, rule):
    """Replace one unambiguous Boolean token, preserving every other byte."""
    field = rule['field']
    before, after = rule['before'], rule['after']
    if not field or len(field) > 2 or any(not re.fullmatch(r'[a-z_-]+', x) for x in field):
        raise ValueError('invalid Boolean field path')
    if type(before) is not bool or type(after) is not bool or before == after:
        raise ValueError('invalid Boolean adaptation')
    start, end = 0, len(raw)
    if rule['path'].endswith('/SKILL.md'):
        front = re.match(rb'---\r?\n(.*?)\r?\n---(?:\r?\n|$)', raw, re.S)
        if front is None: raise ValueError('missing skill frontmatter')
        start, end = front.span(1)
    block = raw[start:end]
    if len(field) == 2:
        parents = list(re.finditer(rb'^' + field[0].encode() + rb':[ \t]*\r?$', block, re.M))
        if len(parents) != 1: raise ValueError('ambiguous Boolean parent')
        a = parents[0].end()
        following = re.search(rb'\n[^ \t\r\n#]', block[a:])
        b = a + following.start() if following else len(block)
        start += a; block = block[a:b]
    matches = list(re.finditer(rb'^([ \t]*' + field[-1].encode() + rb':[ \t]*)(true|false)([ \t]*(?:#[^\r\n]*)?\r?)$', block, re.M))
    if len(matches) != 1 or matches[0][2].decode() != str(before).lower():
        raise ValueError('Boolean field absent, duplicated or changed')
    match = matches[0]; a, b = match.span(2)
    return raw[:start+a] + str(after).lower().encode() + raw[start+b:]


def stable(value):
    if not re.fullmatch(r'(?:0|[1-9][0-9]*)(?:[.](?:0|[1-9][0-9]*)){2}', value):
        raise ValueError('invalid stable package version')
    return tuple(map(int, value.split('.')))


def project_archive(raw, config):
    if len(raw) > LIMIT or digest(raw) != config['archiveSha256']:
        raise ValueError('private source archive digest or size mismatch')
    if not re.fullmatch('[0-9a-f]{40}', config['commit']): raise ValueError('unpinned upstream commit')
    prefix = config['archivePrefix']; safe_path(prefix.rstrip('/'))
    files = {}; total = len(raw)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for item in archive.infolist():
            safe_path(item.filename.rstrip('/'))
            if not item.filename.startswith(prefix) or item.filename == prefix: continue
            name = item.filename[len(prefix):]; safe_path(name.rstrip('/'))
            selected_roots = [x.removeprefix('./')+'/' for x in config['skills']]
            if name not in (config['manifest'], config['license']['path']) and not any(name.startswith(root) for root in selected_roots):
                continue  # Never extract unrelated upstream development files or links.
            mode = item.external_attr >> 16
            if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                raise ValueError('unsupported upstream file type')
            total += item.file_size
            if total > LIMIT: raise ValueError('private source exceeds expanded budget')
            if item.is_dir(): continue
            if name in files: raise ValueError('duplicate upstream file')
            files[name] = archive.read(item)
    upstream = json.loads(files[config['manifest']])
    skills = config['skills']
    if not skills or len(skills) != len(set(skills)) or upstream['skills'] != skills or upstream['version'] != config['version']:
        raise ValueError('upstream official set or version changed')
    roots = [safe_path(x.removeprefix('./')).as_posix() for x in skills]
    if len({PurePosixPath(x).name for x in roots}) != len(roots): raise ValueError('duplicate skill identity')
    for root in roots:
        if root+'/SKILL.md' not in files: raise ValueError('official skill missing')
    license = config['license']; safe_path(license['path'])
    if digest(files[license['path']]) != license['sha256']: raise ValueError('upstream license mismatch')
    projected = {name: data for name, data in files.items() if name == license['path'] or any(name.startswith(root+'/') for root in roots)}
    original = dict(projected); changed = set()
    for rule in config['adaptations']:
        key = (rule['path'], tuple(rule['field']))
        if key in changed or rule['path'] not in projected: raise ValueError('invalid or duplicate adaptation')
        changed.add(key); projected[rule['path']] = adapt_boolean(projected[rule['path']], rule)
    provenance = {key:config[key] for key in ('repository','commit','version','archiveSha256','license')}
    if 'packageVersion' in config:
        if stable(config['packageVersion']) <= stable(config['version']):
            raise ValueError('adapted package must advance beyond upstream')
        provenance['packageVersion'] = config['packageVersion']
    provenance['metadata'] = {key: upstream[key] for key in ('author','description')}
    provenance.update(originalFiles={k:digest(v) for k,v in original.items()}, adaptations=config['adaptations'])
    return projected, provenance


def formal_baseline(target, git, api, destination, target_commit=None, *, project, current):
    # A failed upload leaves the target published, but never makes it its own baseline.
    releases = sorted((r for r in json.loads(api('releases?per_page=100'))
                       if r['draft'] is False and r['prerelease'] is False),
                      key=lambda r: r['published_at'], reverse=True)
    if not releases or not re.fullmatch(r'v[0-9]+[.][0-9]+[.][0-9]+', target):
        raise ValueError('missing formal release history or invalid target')
    latest = json.loads(api('releases/latest'))['tag_name']
    if releases[0]['tag_name'] != latest:
        raise ValueError('inconsistent latest release')
    if latest == target:
        releases = releases[1:]
    if not releases:
        raise ValueError('missing previous formal release')
    previous = releases[0]['tag_name']
    if not re.fullmatch(r'v[0-9]+[.][0-9]+[.][0-9]+', previous) or stable(previous[1:]) >= stable(target[1:]):
        raise ValueError('invalid previous release')
    ref = 'refs/tags/' + previous
    target_ref = 'refs/tags/' + target
    channel = 'refs/heads/marketplace'
    refs = {key: oid for oid, key in (line.split() for line in
            git('ls-remote', 'origin', channel, ref, target_ref).splitlines())}
    if (ref not in refs or (latest == target and target_ref not in refs)
            or (target_commit and refs.get(target_ref) != target_commit)
            or refs.get(channel) != refs.get(target_ref, refs[ref])):
        raise ValueError('release tag and channel disagree')
    git('fetch', '--no-tags', 'origin', ref+':'+ref)
    if git('rev-parse', ref+'^{commit}') != refs[ref]:
        raise ValueError('previous formal tag changed')
    # A later dispatch can finish an earlier release. Its head is main, not
    # the published orphan commit. Only the authenticated snapshots identify it.
    sync = runpy.run_path(str(project / 'plugins/plugin-sync/skills/plugin-sync/scripts/plugin_sync.py'))
    candidate = destination.with_suffix('.candidate')
    for run in successful_runs(api):
        if run['updated_at'] < releases[0]['published_at']:
            continue
        listing = json.loads(api(f"actions/runs/{run['id']}/artifacts"))
        if len(listing['artifacts']) != listing['total_count']:
            raise ValueError('incomplete release artifact listing')
        for artifact in listing['artifacts']:
            if artifact['name'] != 'dot-release-packages' or artifact['expired'] is True:
                continue
            if artifact['expired'] is not False or artifact['workflow_run']['id'] != run['id']:
                raise ValueError('unverified release artifact owner')
            download_bundle(api, artifact, candidate)
            items = sync['unpack_delivery_bundle'](candidate, None, time.monotonic()+120)
            manifest = sync['json_object'](items['snapshots.json'][0])
            identities = {(r['releaseRef'], r['sourceCommit']) for r in manifest['plugins'].values()}
            if len(identities) != 1:
                raise ValueError('ambiguous release archive identity')
            tag_ref, commit = identities.pop()
            if tag_ref == target_ref or commit == refs.get(target_ref):
                if latest != target or (tag_ref, commit) != (target_ref, refs[target_ref]):
                    raise ValueError('current archive tag and commit disagree')
                if current.exists():
                    raise ValueError('ambiguous current formal archive')
                candidate.rename(current)
                continue
            if tag_ref != ref and commit != refs[ref]:
                continue
            if (tag_ref, commit) != (ref, refs[ref]):
                raise ValueError('previous archive tag and commit disagree')
            if destination.exists():
                raise ValueError('ambiguous previous formal archive')
            candidate.rename(destination)
    if not destination.exists():
        raise ValueError('missing previous formal archive')
    if current.exists():
        git('fetch', '--no-tags', 'origin', target_ref+':'+target_ref)
        if git('rev-parse', target_ref+'^{commit}') != refs[target_ref]:
            raise ValueError('current formal tag changed')
    return previous


def successful_runs(api):
    seen = set()
    page = 1
    while True:
        query = urlencode(dict(branch='main', event='workflow_dispatch', status='success',
                               per_page=100, page=page))
        data = json.loads(api('actions/workflows/release.yml/runs?'+query))
        for run in data['workflow_runs']:
            if run['id'] in seen:
                raise ValueError('duplicate release workflow run')
            seen.add(run['id'])
            yield run
        if len(seen) == data['total_count']:
            return
        if not data['workflow_runs'] or len(seen) > data['total_count']:
            raise ValueError('incomplete release workflow listing')
        page += 1


def download_bundle(api, artifact, destination):
    checksum = artifact.get('digest') or ''
    if not re.fullmatch('sha256:[a-f0-9]{64}', checksum):
        raise ValueError('missing previous artifact digest')
    payload = api(f"actions/artifacts/{artifact['id']}/zip")
    if 'sha256:'+digest(payload) != checksum:
        raise ValueError('previous artifact digest mismatch')
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        if (archive.namelist() != ['dot-release-packages.tar']
                or archive.infolist()[0].file_size > 500_000_000):
            raise ValueError('unexpected formal archive members')
        destination.write_bytes(archive.read('dot-release-packages.tar'))


def previous_package(project, git, tag, bundle, name):
    if not re.fullmatch(r'v[0-9]+[.][0-9]+[.][0-9]+', tag):
        raise ValueError('invalid previous tag')
    ref = 'refs/tags/' + tag
    commit = git('rev-parse', ref+'^{commit}')
    config = json.loads(git('show', commit+':.release-flow/private-sources.json'))
    approved, = [entry for entry in config['sources'] if entry['name'] == name]
    sync = runpy.run_path(str(project / 'plugins/plugin-sync/skills/plugin-sync/scripts/plugin_sync.py'))
    deadline = time.monotonic() + 120
    items = sync['unpack_delivery_bundle'](bundle, None, deadline)
    manifest = sync['json_object'](items['snapshots.json'][0])
    snapshot = sync['snapshot_header'](manifest, name, manifest['plugins'][name]['sha256'], 'RELEASE')
    if (snapshot['releaseRef'] != ref or snapshot['sourceCommit'] != commit
            or snapshot['metadataSource']['repository'] != 'liuli195/my-agent-skills'
            or snapshot['version'] != approved.get('packageVersion', approved['version'])
            or any(snapshot['upstream'].get(key) != approved.get(key) for key in
                   ('repository', 'commit', 'version', 'packageVersion', 'archiveSha256', 'license', 'adaptations'))
            or digest(json.dumps(snapshot['upstream'], sort_keys=True).encode()) != snapshot['inputVersion']):
        raise ValueError('previous private package does not match the formal tag')
    files, modes = sync['archive_files'](items, snapshot, deadline)
    meta = json.loads(files['.codex-plugin/plugin.json'])
    if meta['name'] != name or meta['version'] != snapshot['version']:
        raise ValueError('previous private manifest mismatch')
    return snapshot['version'], files, modes


def check_package_version(previous, version, files, modes):
    old_version, old_files, old_modes = previous
    if stable(version) < stable(old_version):
        raise ValueError('private package downgrade')
    if version == old_version and (files != old_files or modes != old_modes):
        raise ValueError('changed private package requires a higher version')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--output', type=Path)
    mode.add_argument('--check-tag')
    parser.add_argument('--expected-check')
    parser.add_argument('--archive-output', type=Path)
    parser.add_argument('--archive-directory', type=Path)
    args = parser.parse_args(argv)
    project = args.project.resolve()
    output = args.output.resolve() if args.output else None
    if output and (output.is_relative_to(project) or project.is_relative_to(output)):
        parser.error('private output and source tree must be disjoint')
    def git(*args):
        return subprocess.run(['git','-C',str(project),*args],check=True,capture_output=True,text=True,timeout=30).stdout.strip()
    def api(path):
        return subprocess.run(['gh','api','repos/liuli195/my-agent-skills/'+path],cwd=project,
                              check=True,capture_output=True,timeout=120).stdout
    if git('status','--porcelain'):
        raise ValueError('private projection requires clean matching formal source')
    manifest = None
    if output:
        path = output / 'snapshots.json'
        manifest = json.loads(path.read_text(encoding='utf-8'))
        records = list(manifest['plugins'].values())
        if not records: raise ValueError('formal own snapshots required first')
        source = records[0]
        if (git('rev-parse','HEAD') != source['sourceCommit']
                or git('rev-parse',source['releaseRef']+'^{commit}') != source['sourceCommit']
                or any(r.get('accountMode') != 'RELEASE' or r['sourceCommit'] != source['sourceCommit'] for r in records)):
            raise ValueError('private projection requires clean matching formal source')
        target = source['releaseRef'].removeprefix('refs/tags/')
    else:
        target = args.check_tag
    with tempfile.TemporaryDirectory() as directory:
        args.previous_bundle = Path(directory)/'previous.tar'
        args.current_bundle = Path(directory)/'current.tar'
        args.previous_tag = formal_baseline(target, git, api, args.previous_bundle,
                                            source['sourceCommit'] if output else None, project=project,
                                            current=args.current_bundle)
        return project_private(args, project, git, target, output, manifest)


def project_private(args, project, git, target, output, manifest):
    config_path = project / '.release-flow/private-sources.json'
    config = json.loads(config_path.read_text(encoding='utf-8'))
    if config['version'] != 1: raise ValueError('private sources schema mismatch')
    if not config['sources'] or target == args.previous_tag:
        raise ValueError('a distinct previous private release is required')
    proof = hashlib.sha256(json.dumps([target, args.previous_tag, git('rev-parse','refs/tags/'+args.previous_tag+'^{commit}'),
                                       digest(args.previous_bundle.read_bytes())]).encode())
    pending = {}
    for item in config['sources']:
        name = item['name']; safe_path(name)
        if '/' in name or name in pending or (output and name in manifest['plugins']): raise ValueError('private package identity conflict')
        if 'packageVersion' not in item:
            raise ValueError('explicit private package version required')
        version = item['packageVersion']
        previous = previous_package(project, git, args.previous_tag, args.previous_bundle, name)
        if args.archive_directory:
            raw = (args.archive_directory / (name+'.zip')).read_bytes()
        else:
            expected = 'https://codeload.github.com/'+item['repository']+'/zip/'+item['commit']
            if item['archiveUrl'] != expected: raise ValueError('archive URL not pinned to official source')
            with urllib.request.urlopen(expected, timeout=30) as response: raw = response.read(LIMIT+1)
        files, upstream = project_archive(raw,item)
        metadata = upstream['metadata']; author = metadata['author']; description = metadata['description']
        cloud = {'name':name,'version':version,'author':author,'description':description,'skills':'./skills',
                 'interface':{'displayName':name,'shortDescription':' '.join(description.splitlines()),
                              'longDescription':description,'developerName':author['name'],
                              'category':item['category'],'capabilities':[]}}
        runpy.run_path(str(Path(__file__).with_name('pack.py')))['_validate_cloud_metadata'](cloud)
        files['.codex-plugin/plugin.json'] = (json.dumps(cloud,ensure_ascii=False,indent=2)+'\n').encode()
        identity = digest(json.dumps(upstream,sort_keys=True).encode())
        payload = io.BytesIO()
        with zipfile.ZipFile(payload,'w',zipfile.ZIP_DEFLATED) as archive:
            for relative,data in sorted(files.items()):
                archive.writestr(relative,data)
            modes = {entry.filename: (entry.external_attr >> 16) & 0o111 for entry in archive.infolist()
                     if (entry.external_attr >> 16) & 0o111}
        check_package_version(previous, version, files, modes)
        if args.current_bundle.exists():
            current = previous_package(project, git, target, args.current_bundle, name)
            if current != (version, files, modes):
                raise ValueError('current formal archive differs from private package')
        if modes:
            raise ValueError('unexpected executable in private package')
        proof.update(json.dumps([name,identity,{k:digest(v) for k,v in files.items()},modes],sort_keys=True).encode())
        pending[name] = version, identity, files, payload, upstream
    if not output:
        if args.archive_output:
            with args.archive_output.open('a', encoding='utf-8') as stream:
                print('archive=reuse' if args.current_bundle.exists() else 'archive=missing', file=stream)
        print(proof.hexdigest())
        return 0
    if args.expected_check is not None and args.expected_check != proof.hexdigest():
        raise ValueError('private release evidence changed after preflight')
    path = output / 'snapshots.json'
    source = next(iter(manifest['plugins'].values()))
    for name, (version, identity, files, payload, upstream) in pending.items():
        filename = name+'-'+identity[:20]+'.zip'; artifact = output/filename; directory = output/artifact.stem
        if directory.exists() or artifact.exists(): raise ValueError('private output already exists; inspect before retry')
        directory.mkdir()
        for relative,data in files.items():
            destination=directory/relative; destination.parent.mkdir(parents=True,exist_ok=True); destination.write_bytes(data)
            if destination.stat().st_mode & 0o111:
                raise ValueError('unexpected executable in expanded private package')
        artifact.write_bytes(payload.getvalue())
        manifest['plugins'][name] = {**{k:source[k] for k in ('sourceCommit','sourceDirty','accountMode','releaseRef')},
            'packageName':name,'version':version,'inputVersion':identity,'artifact':filename,'sha256':digest(artifact.read_bytes()),
            'sizeBytes':artifact.stat().st_size,'pluginPath':str(directory),'metadataSource':{'repository':source['metadataSource']['repository']},'upstream':upstream}
    temporary=path.with_suffix('.private.tmp');temporary.write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');temporary.replace(path)
    print(json.dumps({'status':'packaged','manifest':str(path),'runtimeVerification':'pending'}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
