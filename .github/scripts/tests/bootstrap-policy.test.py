# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
"""Offline full bootstrap executions. The only gh executable is a local stateful fake."""
import base64
import hashlib
import json
import os
from functools import cache
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
BOOTSTRAP_SCRIPT = '.github/scripts/bootstrap-common-workflows.sh'
SOURCE = (ROOT / BOOTSTRAP_SCRIPT).read_text()
POLICY = '.github/workflows/verify-pull-request-policy.yml'
RETIRED_APPROVER = '.github/workflows/auto-approve-publish-deployments.yml'
LEGACY = ['.github/workflows/' + name + '.yml' for name in
          ['verify-release-notes', 'verify-semver-label', 'verify-no-work-records']]
PAYLOADS = dict(re.findall(r'BOOTSTRAPPED_FILES\["([^"]+)"\]="([^"]+)"', SOURCE))
LABELS = [
    {'name': 'major', 'color': 'bfdadc', 'description': 'Breaking change: merging releases a new major version'},
    {'name': 'minor', 'color': 'e5db36', 'description': 'New functionality: merging releases a new minor version'},
    {'name': 'patch', 'color': 'ace006', 'description': 'Fix: merging releases a new patch version'},
    {'name': 'no-release', 'color': 'ededed', 'description': 'Merging publishes no package, image, release, or deployment'},
]


def blob(data):
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()


@cache
def historical_bootstrap_payloads():
    history = subprocess.check_output(['git', 'log', '-p', 'HEAD', '--', BOOTSTRAP_SCRIPT], cwd=ROOT, text=True)
    payloads = {}
    for path, value in re.findall(r'^[ +\-]?BOOTSTRAPPED_FILES\["([^"]+)"\]="([^"]+)"', history, re.M):
        payloads.setdefault(path, set()).add(base64.b64decode(value))
    return payloads


# State-file fake implements GitHub's blob/tree/commit/ref operations, without network.
FAKE = r'''#!/usr/bin/env python3
import base64, hashlib, json, os, sys
from pathlib import Path
p = Path(os.environ['STUB_STATE'])
s = json.loads(p.read_text())
a = sys.argv[1:]
s['calls'].append(a)
method = a[a.index('-X')+1] if '-X' in a else 'GET'
endpoint = next(x for x in a if x.startswith('repos/'))
fields = dict(a[i+1].split('=',1) for i,x in enumerate(a) if x in ['-f','-F'])
body = json.load(sys.stdin) if '--input' in a else {}
error = None
result = None
def oid(x):
    return hashlib.sha1(json.dumps(x,sort_keys=True).encode()).hexdigest()
def tree_id(entries):
    sha = oid(entries)
    s['trees'][sha] = entries
    return sha
workflows = 'repos/Cratis/Workflows/'
assert os.environ['GH_TOKEN'] == ('job-token-fixture' if endpoint.startswith(workflows) else 'pat-fixture')
if method == 'POST' and endpoint.startswith(workflows + 'statuses/'):
    statuses = s['statuses'].setdefault(endpoint.split('/')[-1], [])
    status_id = 1 + max((status['id'] for entries in s['statuses'].values() for status in entries), default=0)
    statuses.insert(0, dict(fields, id=status_id, created_at='2026-01-01T00:00:00Z'))
    result = statuses[0]
elif method == 'GET' and endpoint.startswith(workflows + 'commits/') and endpoint.endswith('/statuses'):
    result = [s['statuses'].get(endpoint.split('/')[-2], [])]
elif method == 'GET' and endpoint.startswith(workflows + 'actions/workflows/'):
    result = {'workflow_runs': s['recent_runs']}
elif method == 'GET' and '/compare/' in endpoint:
    sha, branch = endpoint.split('/compare/')[1].split('...')
    assert branch == 'main'
    if sha == s['head']:
        result = {'status': 'identical'}
    elif sha not in s['commits']:
        error = 'Not Found (HTTP 404)'
    else:
        head = s['head']
        while head and head != sha:
            head = next(iter(s['commits'][head].get('parents', [])), None)
        result = {'status': 'ahead' if head else 'diverged'}
elif method == 'GET' and '/actions/runs?' in endpoint:
    # The canary wait: this repository's commit starts no workflow runs.
    result = {'total_count':0,'workflow_runs':[]}
elif method == 'GET' and endpoint.count('/') == 2:
    result = {'default_branch':'main','permissions':{'push':True},'private':s.get('private',False)}
    if s.get('fail_visibility') and '.private' in a: error = 'HTTP 503 repository read failed'
elif method == 'GET' and '/labels?' in endpoint:
    pages = s.get('label_pages', [s.get('labels', [])])
    result = [label for page in (pages if '--paginate' in a else pages[:1]) for label in page]
    if s.get('fail_labels'): error = 'HTTP 503 labels read failed'
elif method == 'POST' and endpoint.endswith('/labels'):
    failure = s.get('label_errors', {}).get(fields['name'])
    if failure:
        status, code = failure
        result = {'message':'Validation Failed','errors':[{'resource':'Label','field':'name','code':code}]}
        error = 'gh: Validation Failed (HTTP '+str(status)+')'
        if status == 422 and code == 'already_exists':
            s.setdefault('labels', []).append({**fields, 'color':'123456','description':'Concurrent label'})
    else:
        s.setdefault('labels', []).append(fields)
        result = fields
elif '/git/ref/heads/' in endpoint:
    result = {'ref':'refs/heads/main', 'object':{'type':'commit', 'sha':s['head']}}
elif method == 'GET' and '/git/commits/' in endpoint:
    result = s['commits'][endpoint.split('/')[-1]]
elif method == 'GET' and '/git/trees/' in endpoint:
    sha = endpoint.split('/')[-1].split('?')[0]
    if s.get('truncated_recursive') and '?recursive=1' in endpoint and sha != 'c'*40:
        result = {'tree':[], 'truncated':True}
    elif s.get('truncated_recursive') and sha == 'b'*40:
        result = {'tree':[{'path':'.github','type':'tree','sha':'c'*40,'mode':'040000'}], 'truncated':False}
    elif s.get('truncated_recursive') and sha == 'c'*40:
        result = {'tree':[dict(e, path=e['path'][len('.github/'):]) for e in s['trees']['b'*40] if e['path'].startswith('.github/')], 'truncated':False}
    else:
        result = {'tree':s['trees'][sha], 'truncated':s.get('truncated',False)}
elif method == 'GET' and '/git/blobs/' in endpoint:
    sha = endpoint.split('/')[-1]
    if s.get('fail_discovery') or sha in s.get('fail_blobs', []): error = 'HTTP 503 discovery failed'
    else: result = {'content':s['blobs'][sha]}
elif method == 'POST' and endpoint.endswith('/git/blobs'):
    data = base64.b64decode(fields['content'])
    if s.get('fail_policy') and b'name: Verify Pull Request Policy' in data:
        error = 'HTTP 503 replacement failed'
    else:
        sha = hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()
        s['blobs'][sha] = fields['content']
        result = {'sha':sha}
elif method == 'POST' and endpoint.endswith('/git/trees'):
    entries = {e['path']:e for e in s['trees'][body['base_tree']]}
    for e in body['tree']:
        if e['sha'] is None: entries.pop(e['path'],None)
        else: entries[e['path']] = e
    s['tree_writes'].append(body)
    result = {'sha':tree_id(list(entries.values()))}
elif method == 'POST' and endpoint.endswith('/git/commits'):
    sha = oid(body)
    s['commits'][sha] = {'tree':{'sha':body['tree']},'parents':body['parents']}
    result = {'sha':sha}
elif method == 'PATCH' and '/git/refs/heads/' in endpoint:
    s['patches'] += 1
    assert fields['force'] == 'false'
    if s.get('race') and s['patches'] == 1:
        # Simulate a concurrent customized wrapper: fresh-head retry must preserve it.
        old_tree = s['trees'][s['commits'][s['head']]['tree']['sha']]
        entries = [e for e in old_tree if e['path'] != '.github/workflows/verify-release-notes.yml']
        data = b'name: Custom concurrent notes\n'
        sha = hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()
        s['blobs'][sha] = base64.b64encode(data).decode()
        entries.append({'path':'.github/workflows/verify-release-notes.yml','type':'blob','mode':'100644','sha':sha})
        fresh_tree = tree_id(entries)
        s['head'] = 'c'*40
        s['commits'][s['head']] = {'tree':{'sha':fresh_tree}}
        error = 'Update is not a fast forward (HTTP 422)'
    elif s.get('always_race'):
        error = 'Update is not a fast forward (HTTP 422)'
    elif s['commits'][fields['sha']]['parents'] != [s['head']]:
        error = 'Update is not a fast forward (HTTP 422)'
    else:
        s['head'] = fields['sha']
        result = {'ref':'refs/heads/main', 'object':{'type':'commit', 'sha':s['head']}}
else:
    error = 'UNEXPECTED API CALL '+repr(a)
p.write_text(json.dumps(s))
if error:
    if result is not None: print(json.dumps(result))
    print(error,file=sys.stderr)
    sys.exit(1)
if '--jq' in a:
    q = a[a.index('--jq')+1]
    if q == '.permissions.push // false': print('true')
    elif q == '.default_branch | select(type == "string" and length > 0)': print(result['default_branch'])
    elif q == '.private': print('true' if result['private'] else 'false')
    elif q == '.content': print(result['content'])
    elif q == '.[].name | ascii_downcase':
        for label in result: print(label['name'].lower())
    else: raise Exception(q)
else:
    print(json.dumps(result))
'''


class BootstrapPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='bootstrap-policy-')
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.state_file = self.directory / 'state.json'
        gh = self.directory / 'gh'
        gh.write_text(FAKE)
        gh.chmod(0o755)
        (self.directory / 'repos.json').write_text('["Example"]')
        self.env = {**os.environ, 'PATH': str(self.directory) + os.pathsep + os.environ['PATH'],
                    'STUB_STATE': str(self.state_file), 'REPOS_FILE': str(self.directory / 'repos.json'),
                    'GH_TOKEN': 'pat-fixture', 'STATUS_TOKEN': 'job-token-fixture',
                    'WORKFLOWS_SHA': 'd'*40, 'WORKFLOWS_RUN_ID': '123',
                    'GITHUB_WORKSPACE': str(self.directory), 'REPOS_IGNORE': '[]', 'TMPDIR': str(self.directory),
                    'SLEEP_CMD': 'true', 'CANARY_SETTLE_SECONDS': '0'}

    def initialize(self, files=None, **options):
        files = files if files is not None else {path: base64.b64decode(PAYLOADS[path]).decode() for path in LEGACY}
        blobs = {}
        entries = []
        for path, content in files.items():
            sha = blob(content)
            blobs[sha] = base64.b64encode(content.encode()).decode()
            entries.append({'path': path, 'sha': sha, 'mode': '100644', 'type': 'blob'})
        state = {'blobs': blobs, 'head': 'a'*40, 'commits': {'a'*40: {'tree': {'sha': 'b'*40}}},
                 'trees': {'b'*40: entries}, 'calls': [], 'tree_writes': [], 'patches': 0,
                 'statuses': {}, 'recent_runs': [], **options}
        self.state_file.write_text(json.dumps(state))

    def run_bootstrap(self, expected=0):
        result = subprocess.run(['bash', str(ROOT / '.github/scripts/bootstrap-common-workflows.sh')],
                                cwd=ROOT, env=self.env, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.state = json.loads(self.state_file.read_text())
        return result.stdout + result.stderr

    def files(self):
        tree = self.state['trees'][self.state['commits'][self.state['head']]['tree']['sha']]
        return {e['path']: base64.b64decode(self.state['blobs'][e['sha']]).decode() for e in tree}

    def test_atomic_replacement_deletion_and_idempotent_release_continuity(self):
        self.initialize()
        self.run_bootstrap()
        self.assertEqual(len(self.state['tree_writes']), 1)
        entries = self.state['tree_writes'][0]['tree']
        self.assertIn(POLICY, [e['path'] for e in entries if e['sha']])
        self.assertEqual(set(LEGACY), {e['path'] for e in entries if e['sha'] is None})
        wrapper = self.files()[POLICY]
        self.assertIn('release-intent: true', wrapper)
        self.assertNotIn('dependabot-labels', wrapper)
        self.assertNotIn('normalize-dependabot-labels', wrapper)
        self.assertNotIn('needs:', wrapper)
        self.assertNotIn('    if: ${{ !cancelled() }}', wrapper)
        self.assertNotIn('pull-requests: write', wrapper)
        self.run_bootstrap()
        self.assertEqual(len(self.state['tree_writes']), 1)
        self.assertEqual(self.files()[POLICY], wrapper)
        self.assertEqual(self.state['patches'], 1)

    def test_customized_legacy_wrapper_is_preserved_and_logged(self):
        files = {p: base64.b64decode(PAYLOADS[p]).decode() for p in LEGACY}
        files[LEGACY[0]] = 'name: My custom notes\n'
        self.initialize(files)
        out = self.run_bootstrap()
        self.assertEqual(self.files()[LEGACY[0]], files[LEGACY[0]])
        self.assertIn('Keeping customized ' + LEGACY[0], out)

    def test_retired_approver_is_removed_only_for_known_copies(self):
        stock = sorted(historical_bootstrap_payloads()[RETIRED_APPROVER])
        customized = stock[0].decode() + '\n# Repository customization\n'
        cases = [(blob(payload), payload.decode(), None) for payload in stock]
        cases.extend([('customized', customized, customized), ('absent', None, None)])
        for case, installed, expected in cases:
            with self.subTest(case=case):
                self.initialize({RETIRED_APPROVER: installed} if installed is not None else {})
                self.run_bootstrap()
                self.assertEqual(self.files().get(RETIRED_APPROVER), expected)

    def test_failed_replacement_creates_no_tree_commit_or_ref_update(self):
        self.initialize(fail_policy=True)
        self.run_bootstrap(expected=1)
        self.assertEqual(self.state['tree_writes'], [])
        self.assertEqual(self.state['patches'], 0)
        self.assertEqual(self.state['head'], 'a'*40)

    def test_failed_discovery_or_truncated_tree_is_not_a_nonreleasing_repository(self):
        for option in ['fail_discovery', 'truncated']:
            with self.subTest(option=option):
                self.initialize({'.github/workflows/publish.yml': 'uses: Cratis/release-action@v1\n'}, **{option: True})
                self.run_bootstrap(expected=1)
                self.assertEqual(self.state['tree_writes'], [])
                self.assertEqual(self.state['patches'], 0)

    def test_a_truncated_recursive_tree_is_read_through_its_github_directory(self):
        self.initialize({'.github/workflows/publish.yml': 'uses: Cratis/release-action@v1\n'}, truncated_recursive=True)
        self.run_bootstrap()
        self.assertTrue(self.state['tree_writes'])

    def test_nonreleasing_and_arc_kotlin_callers_do_not_require_intent(self):
        for repo, files in [('Example', {}), ('Arc.Kotlin', {LEGACY[1]: base64.b64decode(PAYLOADS[LEGACY[1]]).decode()})]:
            with self.subTest(repo=repo):
                (self.directory / 'repos.json').write_text(json.dumps([repo]))
                self.initialize(files)
                self.run_bootstrap()
                wrapper = self.files()[POLICY]
                self.assertIn('release-intent: false', wrapper)
                self.assertNotIn('dependabot-labels:', wrapper)
                self.assertNotIn('needs:', wrapper)
                self.assertNotIn('    if: ${{ !cancelled() }}', wrapper)
                if repo == 'Arc.Kotlin': self.assertIn(LEGACY[1], self.files())

    def test_non_fast_forward_retries_once_from_fresh_head_and_rechecks_customizations(self):
        self.initialize(race=True)
        out = self.run_bootstrap()
        self.assertIn('retrying once from fresh HEAD', out)
        self.assertEqual(self.state['patches'], 2)
        self.assertEqual(self.files()[LEGACY[0]], 'name: Custom concurrent notes\n')
        self.assertEqual(self.state['commits'][self.state['head']]['parents'], ['c'*40])
        self.initialize(always_race=True)
        self.run_bootstrap(expected=1)
        self.assertEqual(self.state['patches'], 2)

    def test_wrapper_decodes_to_the_exact_rendered_caller(self):
        self.initialize()
        self.run_bootstrap()
        expected = '''name: Verify Pull Request Policy

on:
  pull_request:
    types: [opened, edited, reopened, synchronize, labeled, unlabeled, ready_for_review]
  push:
    branches: [main]

concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}
  cancel-in-progress: true

permissions:
  contents: read
  pull-requests: read

jobs:
  policy:
    uses: Cratis/Workflows/.github/workflows/verify-pull-request-policy.yml@main
    with:
      runs-on: ${{ vars.RUNNER_GATE || 'ubuntu-latest' }}
      release-intent: true
'''
        self.assertEqual(self.files()[POLICY], expected)
        self.initialize({})
        self.run_bootstrap()
        nonreleasing = expected.replace('release-intent: true', 'release-intent: false')
        self.assertEqual(self.files()[POLICY], nonreleasing)
        readme = (ROOT / 'README.md').read_text().split('## Verifying release intent and release notes', 1)[1]
        sample = re.search(r'```yaml\n(.*?)```', readme, re.S)[1].replace(' # A repository that does not release', '')
        self.assertTrue(nonreleasing.endswith(sample))
        if shutil.which('actionlint'):
            caller = self.directory / 'caller.yml'
            for content in [expected, nonreleasing]:
                caller.write_text(content)
                subprocess.run(['actionlint', str(caller)], check=True, capture_output=True)

    def test_private_repository_runs_the_policy_jobs_on_the_small_self_hosted_runners(self):
        self.initialize(private=True)
        self.run_bootstrap()
        caller = self.files()[POLICY]
        self.assertEqual(caller.count("runs-on: ${{ vars.RUNNER_GATE || 'cratis-arc-small' }}"), 1)
        self.assertNotIn('ubuntu-latest', caller)

    def test_public_repository_never_routes_pull_request_jobs_to_self_hosted_runners(self):
        self.initialize()
        self.run_bootstrap()
        caller = self.files()[POLICY]
        self.assertIn("runs-on: ${{ vars.RUNNER_GATE || 'ubuntu-latest' }}", caller)
        self.assertNotIn('cratis-arc', caller)

    def test_unknown_visibility_skips_the_repository(self):
        self.initialize(fail_visibility=True)
        self.run_bootstrap(expected=1)
        self.assertEqual(self.state['tree_writes'], [])
        self.assertEqual(self.state['patches'], 0)

    def label_calls(self):
        return [call for call in self.state['calls'] if any('/labels' in arg for arg in call)]

    def label_posts(self):
        calls = self.label_calls()
        self.assertFalse(any(method in call for call in calls for method in ['PATCH', 'DELETE']), calls)
        return [dict(call[i+1].split('=', 1) for i, arg in enumerate(call) if arg == '-f')
                for call in calls if 'POST' in call]

    def test_releasing_repository_creates_only_missing_labels_even_without_workflow_changes(self):
        self.initialize(labels=[LABELS[0], LABELS[2]])
        out = self.run_bootstrap()
        self.assertEqual(self.label_posts(), [LABELS[1], LABELS[3]])
        self.assertEqual(out.count('Created release-intent label '), 2)
        self.assertEqual(out.count('All four release-intent labels exist'), 1)
        self.state['labels'] = [LABELS[0]]
        self.state['calls'] = []
        self.state_file.write_text(json.dumps(self.state))
        out = self.run_bootstrap()
        self.assertEqual(self.label_posts(), LABELS[1:])
        self.assertIn('No changes needed', out)
        self.assertEqual(len(self.state['tree_writes']), 1)
        self.assertEqual(self.state['patches'], 1)

    def test_existing_labels_are_preserved_case_insensitively(self):
        labels = [{**label, 'name': label['name'].capitalize(), 'color': '123456',
                   'description': 'Repository-owned label'} for label in LABELS]
        self.initialize(labels=labels)
        out = self.run_bootstrap()
        self.assertEqual(self.label_posts(), [])
        self.assertEqual(self.state['labels'], labels)
        self.assertNotIn('Created release-intent label ', out)
        self.assertEqual(out.count('All four release-intent labels exist'), 1)

    def test_nonreleasing_repositories_make_no_label_api_calls(self):
        for repo, files in [('Example', {}), ('Arc.Kotlin', {LEGACY[1]: base64.b64decode(PAYLOADS[LEGACY[1]]).decode()})]:
            with self.subTest(repo=repo):
                (self.directory / 'repos.json').write_text(json.dumps([repo]))
                self.initialize(files)
                self.run_bootstrap()
                self.assertEqual(self.label_calls(), [])

    def test_label_read_failure_fails_the_repository_without_creating_anything(self):
        self.initialize(labels=[LABELS[0]], fail_labels=True)
        out = self.run_bootstrap(expected=1)
        self.assertIn('⚠ Could not read release-intent labels for Example, skipping', out)
        self.assertEqual(len(self.label_calls()), 1)
        self.assertEqual(self.label_posts(), [])
        self.assertEqual(self.state['labels'], [LABELS[0]])
        self.assertEqual(self.state['tree_writes'], [])
        self.assertEqual(self.state['patches'], 0)

    def test_only_http_422_already_exists_is_tolerated_on_label_creation(self):
        for status, code, expected in [(422, 'already_exists', 0), (422, 'invalid', 1),
                                       (403, 'already_exists', 1), (503, 'unavailable', 1)]:
            with self.subTest(status=status, code=code):
                self.initialize(labels=LABELS[:3], label_errors={'no-release': [status, code]})
                out = self.run_bootstrap(expected=expected)
                self.assertEqual(self.label_posts(), [LABELS[3]])
                self.assertNotIn('Created release-intent label ', out)
                if expected == 0:
                    self.assertIn('All four release-intent labels exist', out)
                    self.assertEqual(self.state['labels'][-1]['description'], 'Concurrent label')
                else:
                    self.assertIn('⚠ Could not create release-intent label no-release in Example, skipping', out)
                    self.assertNotIn('All four release-intent labels exist', out)
                    self.assertEqual(self.state['tree_writes'], [])
                    self.assertEqual(self.state['patches'], 0)

    def test_label_discovery_reads_both_pages_before_creating_labels(self):
        first_page = [{'name': 'unrelated-'+str(i)} for i in range(98)] + LABELS[:2]
        self.initialize(label_pages=[first_page, LABELS[2:]])
        self.run_bootstrap()
        self.assertEqual(self.label_posts(), [])
        calls = self.label_calls()
        self.assertEqual(len(calls), 1)
        self.assertIn('--paginate', calls[0])
        self.assertIn('repos/Cratis/Example/labels?per_page=100', calls[0])

    def test_local_caller_gets_the_reusable_variant(self):
        files = {p: base64.b64decode(PAYLOADS[p]).decode() for p in LEGACY}
        files['.github/workflows/pull-requests.yml'] = (
            'jobs:\n  policy:\n    uses: ./.github/workflows/verify-pull-request-policy.yml\n')
        self.initialize(files, private=True)
        self.run_bootstrap()
        wrapper = self.files()[POLICY]
        self.assertIn('  workflow_call:\n', wrapper)
        self.assertNotIn('pull_request:', wrapper.replace('pull_request.number', '').replace('pull-requests', ''))
        self.assertIn('  push:\n    branches: [main]', wrapper)
        self.assertIn("format('{0}-{1}', github.event.pull_request.number, github.run_id)", wrapper)
        self.assertIn("vars.RUNNER_GATE || 'cratis-arc-small'", wrapper)
        self.assertIn('release-intent: true', wrapper)
        self.assertNotIn('__', wrapper)

    def test_repository_without_local_caller_keeps_the_standalone_wrapper(self):
        self.initialize()
        self.run_bootstrap()
        wrapper = self.files()[POLICY]
        self.assertIn('  pull_request:\n', wrapper)
        self.assertNotIn('workflow_call', wrapper)

    def test_unreadable_workflow_leaves_the_repository_untouched(self):
        files = {p: base64.b64decode(PAYLOADS[p]).decode() for p in LEGACY}
        other = '.github/workflows/pull-requests.yml'
        files[other] = 'jobs: {}\n'
        self.initialize(files, fail_blobs=[blob(files[other])])
        out = self.run_bootstrap(expected=1)
        self.assertIn('could not tell whether a local workflow calls ' + POLICY, out)
        self.assertEqual(self.state['tree_writes'], [])
        self.assertEqual(self.state['patches'], 0)
        self.assertEqual(self.state['head'], 'a'*40)
        for path in LEGACY:
            self.assertIn(path, self.files())

    def test_known_hash_table_covers_every_historical_payload_per_path(self):
        historical = historical_bootstrap_payloads()
        recorded = dict(re.findall(r'LEGACY_WRAPPER_HASHES\["([^"]+)"\]="([^"]+)"', SOURCE))
        for path in [*LEGACY, RETIRED_APPROVER]:
            with self.subTest(path=path):
                self.assertIn(path, historical)
                self.assertIn(path, recorded)
                self.assertEqual(set(recorded[path].split()), {blob(payload) for payload in historical[path]})


if __name__ == '__main__':
    unittest.main(verbosity=2)
