# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
"""Offline bootstrap rollouts over several repositories: canary first, then staggered commits without CI skip tokens
(Cratis/Workflows#163). The only gh executable is a local stateful fake; SLEEP_CMD records waits instead."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / '.github/scripts/bootstrap-common-workflows.sh'
SKIP_TOKENS = ('[skip ci]', '[ci skip]', '[no ci]', '[skip actions]', '[actions skip]')
POLL, STAGGER, SETTLE, TIMEOUT = 3, 7, 9, 30
REVISION, PREVIOUS_REVISION, RUN_ID = 'c'*40, 'd'*40, '123'
CONTEXT = 'bootstrap-common-workflows/canary'
RECENT_RUNS = 'repos/Cratis/Workflows/actions/workflows/bootstrap-common-workflows.yml/runs?branch=main&per_page=20'

# Per-repository blob/tree/commit/ref state, plus a scripted sequence of workflow-run listings per repository.
FAKE = r'''#!/usr/bin/env python3
import base64, hashlib, json, os, sys
from pathlib import Path
from urllib.parse import unquote
p = Path(os.environ['STUB_STATE'])
s = json.loads(p.read_text())
a = sys.argv[1:]
method = a[a.index('-X')+1] if '-X' in a else 'GET'
endpoint = next(x for x in a if x.startswith('repos/'))
name = endpoint.split('/')[2]
s['calls'].append([name] + a)
r = s['repos'][name]
fields = dict(a[i+1].split('=',1) for i,x in enumerate(a) if x in ['-f','-F'])
body = json.load(sys.stdin) if '--input' in a else {}
error = None
result = None
def ref(branch, sha, **overrides):
    return dict({'ref': 'refs/heads/' + branch, 'object': {'type': 'commit', 'sha': sha}}, **overrides)

def pull(number, branch, base, sha):
    repo = {'full_name': 'Cratis/' + name}
    return {'number': number, 'state': 'open', 'html_url': f'https://github.com/Cratis/{name}/pull/{number}',
            'head': {'ref': branch, 'sha': sha, 'repo': repo}, 'base': {'ref': base, 'repo': repo}}

def oid(x):
    return hashlib.sha1(json.dumps([name, x],sort_keys=True).encode()).hexdigest()

def ancestors(sha):
    seen, parents = set(), [sha]
    while parents:
        tip = parents.pop()
        if tip not in seen:
            seen.add(tip)
            parents.extend(r['commits'][tip].get('parents', []))
    return seen

assert os.environ['GH_TOKEN'] == ('job-token-fixture' if name == 'Workflows' else 'pat-fixture')
if f'{method} {endpoint}' in s.get('api_errors', {}):
    error = s['api_errors'][f'{method} {endpoint}']
elif name == 'Workflows' and method == 'POST' and '/statuses/' in endpoint:
    assert fields['context'] == 'bootstrap-common-workflows/canary'
    canary, sha = fields['target_url'].removeprefix('https://github.com/Cratis/').split('/commit/')
    assert fields['description'] == 'Canary Cratis/' + canary
    assert sha in s['repos'][canary]['commits']
    statuses = r['statuses'].setdefault(endpoint.split('/')[-1], [])
    status_id = 1 + max((status['id'] for entries in r['statuses'].values() for status in entries), default=0)
    statuses.insert(0, dict(fields, id=status_id, created_at='2026-01-03T00:00:00Z'))
    result = statuses[0]
elif name == 'Workflows' and method == 'GET' and endpoint.endswith('/statuses'):
    assert '--paginate' in a and '--slurp' in a
    result = [r['statuses'].get(endpoint.split('/')[-2], [])]
elif name == 'Workflows' and method == 'GET' and '/actions/workflows/' in endpoint:
    result = {'workflow_runs': r['recent_runs']}
elif method == 'GET' and '/compare/' in endpoint:
    sha, branch = endpoint.split('/compare/')[1].split('...')
    assert unquote(branch) == r.get('branch', 'main')
    head = r['head']
    if sha not in r['commits']: error = 'Not Found (HTTP 404)'
    elif sha == head: result = {'status': 'identical'}
    elif sha in ancestors(head): result = {'status': 'ahead'}
    elif head in ancestors(sha): result = {'status': 'behind'}
    else: result = {'status': 'diverged'}
elif method == 'GET' and '/actions/runs?' in endpoint and 'head_sha=' not in endpoint:
    # The pre-flight read of a canary's Actions runs.
    if name in s.get('actions_unreadable', []): error = 'HTTP 403 Resource not accessible by personal access token'
    else: result = {'total_count':0,'workflow_runs':[]}
elif method == 'GET' and '/actions/runs?' in endpoint:
    sha = endpoint.split('head_sha=')[1].split('&')[0]
    script = s['runs'].get(name, [[]])
    read = s['run_reads'].get(name, 0)
    s['run_reads'][name] = read + 1
    step = script[min(read, len(script)-1)]
    if step == 'error': error = 'HTTP 503 runs unavailable'
    else: result = {'total_count':len(step),'workflow_runs':[dict(run, head_sha=sha) for run in step]}
elif method == 'GET' and endpoint.count('/') == 2:
    result = {'default_branch':r.get('branch', 'main'),'permissions':{'push':True},'private':False}
elif '/git/ref/heads/' in endpoint:
    branch = unquote(endpoint.split('/git/ref/heads/')[1])
    if branch == r.get('branch', 'main'):
        result = ref(branch, r['head'], **r.get('read_ref_overrides', {}))
        error = r.get('read_ref_error')
    else:
        result = ref(branch, r['proposal_heads'][branch])
elif method == 'GET' and '/git/commits/' in endpoint:
    sha = endpoint.split('/')[-1]
    if sha in r['commits']:
        commit = r['commits'][sha]
        result = dict(commit, sha=sha, parents=[{'sha': parent} for parent in commit.get('parents', [])])
    else:
        error = 'Not Found (HTTP 404)'
elif method == 'GET' and '/git/trees/' in endpoint:
    result = {'tree':r['trees'][endpoint.split('/')[-1].split('?')[0]], 'truncated':False}
elif method == 'GET' and '/git/blobs/' in endpoint:
    result = {'content':r['blobs'][endpoint.split('/')[-1]]}
elif method == 'POST' and endpoint.endswith('/git/blobs'):
    data = base64.b64decode(fields['content'])
    sha = hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()
    r['blobs'][sha] = fields['content']
    result = {'sha':sha}
elif method == 'POST' and endpoint.endswith('/git/trees'):
    entries = {e['path']:e for e in r['trees'][body['base_tree']]}
    for e in body['tree']:
        if e['sha'] is None: entries.pop(e['path'],None)
        else: entries[e['path']] = e
    sha = oid(sorted(entries))
    r['trees'][sha] = list(entries.values())
    result = {'sha':sha}
elif method == 'POST' and endpoint.endswith('/git/commits'):
    sha = oid([body, len(r['commits'])])
    r['commits'][sha] = {'tree':{'sha':body['tree']},'parents':body['parents'],'message':body['message']}
    result = {'sha':sha}
elif method == 'POST' and endpoint.endswith('/git/refs'):
    branch = fields['ref'].removeprefix('refs/heads/')
    proposals = r.setdefault('proposal_heads', {})
    if branch in proposals:
        error = 'Reference already exists (HTTP 422)'
    else:
        proposals[branch] = fields['sha']
        result = ref(branch, fields['sha'])
elif method == 'POST' and endpoint.endswith('/pulls'):
    branch = fields['head']
    result = dict(pull(42, branch, fields['base'], r['proposal_heads'][branch]), title=fields['title'], body=fields['body'])
    r.setdefault('pulls', []).append(result)
elif method == 'POST' and endpoint.endswith('/labels'):
    if '/issues/' in endpoint:
        assert body == {'labels':['no-release']}
        r['pr_labels'] = body['labels']
    else:
        assert fields['name'] == 'no-release'
    result = []
elif method == 'PATCH' and '/git/refs/heads/' in endpoint:
    branch = unquote(endpoint.split('/git/refs/heads/')[1])
    assert branch == r.get('branch', 'main') and fields['force'] == 'false'
    errors = r.get('push_errors', [])
    if errors:
        rejection = errors.pop(0)
        error = rejection['error']
        if rejection.get('applied'):
            assert r['commits'][fields['sha']]['parents'] == [r['head']]
            r['head'] = fields['sha']
            s['events'].append('push ' + name)
        if rejection['message']:
            result = {'message':rejection['message']}
    elif r['commits'][fields['sha']]['parents'] != [r['head']]:
        error = 'Update is not a fast forward (HTTP 422)'
    else:
        r['head'] = fields['sha']
        s['events'].append('push ' + name)
        result = ref(branch, r['head'], **r.get('write_ref_overrides', {}))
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
    else: raise Exception(q)
else:
    print(json.dumps(result))
'''

SLEEPER = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
p = Path(os.environ['STUB_STATE'])
s = json.loads(p.read_text())
s['events'].append('sleep ' + ' '.join(sys.argv[1:]))
p.write_text(json.dumps(s))
'''


def run(status, conclusion=None, name='Build'):
    return {'name': name, 'status': status, 'conclusion': conclusion}


class BootstrapRolloutTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='bootstrap-rollout-')
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.state_file = self.directory / 'state.json'
        for name, source in [('gh', FAKE), ('sleeper', SLEEPER)]:
            path = self.directory / name
            path.write_text(source)
            path.chmod(0o755)
        environment = {k: v for k, v in os.environ.items() if not k.startswith(('CANARY_', 'STAGGER_'))}
        self.env = {**environment, 'PATH': str(self.directory) + os.pathsep + os.environ['PATH'],
                    'STUB_STATE': str(self.state_file), 'REPOS_FILE': str(self.directory / 'repos.json'),
                    'GH_TOKEN': 'pat-fixture', 'STATUS_TOKEN': 'job-token-fixture',
                    'WORKFLOWS_SHA': REVISION, 'WORKFLOWS_RUN_ID': RUN_ID,
                    'GITHUB_WORKSPACE': str(self.directory), 'REPOS_IGNORE': '[]', 'TMPDIR': str(self.directory),
                    'SLEEP_CMD': str(self.directory / 'sleeper'), 'CANARY_POLL_SECONDS': str(POLL),
                    'STAGGER_SECONDS': str(STAGGER), 'CANARY_SETTLE_SECONDS': str(SETTLE),
                    'CANARY_TIMEOUT_SECONDS': str(TIMEOUT)}

    def initialize(self, names, runs=None, up_to_date=(), actions_unreadable=()):
        repos = {name: {'head': 'a'*40, 'commits': {'a'*40: {'tree': {'sha': 'b'*40}, 'message': 'Initial'}},
                        'trees': {'b'*40: []}, 'blobs': {}} for name in names}
        repos['Workflows'] = {'statuses': {}, 'recent_runs': []}
        self.state_file.write_text(json.dumps({'repos': repos, 'runs': {}, 'run_reads': {}, 'calls': [],
                                               'events': []}))
        if up_to_date:
            # Bring these repositories up to date with a real run, then forget that run.
            self.run_bootstrap(list(up_to_date), CANARY_SETTLE_SECONDS='0')
            state = json.loads(self.state_file.read_text())
            state.update({'runs': {}, 'run_reads': {}, 'calls': [], 'events': []})
            state['repos']['Workflows']['statuses'] = {}
            self.state_file.write_text(json.dumps(state))
        state = json.loads(self.state_file.read_text())
        state['runs'] = runs or {}
        state['actions_unreadable'] = list(actions_unreadable)
        self.state_file.write_text(json.dumps(state))

    def run_bootstrap(self, names, expected=0, **env):
        (self.directory / 'repos.json').write_text(json.dumps(names))
        result = subprocess.run(['bash', str(SCRIPT)], cwd=ROOT, env={**self.env, **env}, text=True,
                                capture_output=True, timeout=120)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, expected, output)
        self.state = json.loads(self.state_file.read_text())
        return output

    def record_canary(self, revision, repo, verdict, *, sha=None, target_url=None, created_at='2026-01-01T00:00:00Z'):
        state = json.loads(self.state_file.read_text())
        sha = sha or state['repos'][repo]['head']
        workflows = state['repos']['Workflows']
        status_id = 1 + max((status['id'] for entries in workflows['statuses'].values() for status in entries), default=0)
        status = {'context': CONTEXT, 'state': verdict, 'id': status_id, 'created_at': created_at,
                  'target_url': target_url if target_url is not None else f'https://github.com/Cratis/{repo}/commit/{sha}'}
        workflows['statuses'].setdefault(revision, []).insert(0, status)
        if revision != REVISION:
            workflows['recent_runs'] = [{'id': int(RUN_ID), 'head_sha': REVISION},
                                        {'id': int(RUN_ID) - 1, 'head_sha': revision}]
        self.state_file.write_text(json.dumps(state))
        return sha

    def recent_runs(self, *runs):
        state = json.loads(self.state_file.read_text())
        state['repos']['Workflows']['recent_runs'] = runs
        self.state_file.write_text(json.dumps(state))

    def statuses(self, revision=REVISION):
        return self.state['repos']['Workflows']['statuses'].get(revision, [])

    def fail_api(self, *requests, error='Unavailable (HTTP 503)'):
        state = json.loads(self.state_file.read_text())
        state.setdefault('api_errors', {}).update(dict.fromkeys(requests, error))
        self.state_file.write_text(json.dumps(state))

    def reject_push(self, error, message='', *, applied=False, **repo_state):
        state = json.loads(self.state_file.read_text())
        state['repos']['Alpha'].update(repo_state, push_errors=[{'error': error, 'message': message, 'applied': applied}])
        self.state_file.write_text(json.dumps(state))

    def message(self, name):
        repo = self.state['repos'][name]
        return repo['commits'][repo['head']]['message']

    def touched(self, name):
        # Every call for the repository except the read-only pre-flight permission probe, which runs first.
        return [call for call in self.state['calls']
                if call[0] == name and call[-2:] != ['--jq', '.permissions.push // false']]

    def assert_canary(self, canary, others):
        for name in [canary, *others]:
            self.assertTrue(self.message(name).startswith('Bootstrap common workflows: '), self.message(name))
            for token in SKIP_TOKENS:
                self.assertNotIn(token, self.message(name).lower())

    def test_canary_is_pushed_first_and_no_commit_carries_a_ci_skip_token(self):
        self.initialize(['Alpha', 'Fundamentals', 'Beta'], runs={'Fundamentals': [
            [run('queued')],
            [run('completed', 'success'), run('completed', 'skipped', 'Docs'), run('completed', 'neutral', 'Lint')]]})
        out = self.run_bootstrap(['Alpha', 'Fundamentals', 'Beta'])
        # Green from the second read on, but a verdict needs SETTLE elapsed and two equal consecutive reads.
        self.assertEqual(self.state['events'], ['push Fundamentals'] + [f'sleep {POLL}'] * (SETTLE // POLL)
                         + [f'sleep {STAGGER}', 'push Alpha', f'sleep {STAGGER}', 'push Beta'])
        self.assert_canary('Fundamentals', ['Alpha', 'Beta'])
        self.assertEqual(self.state['run_reads'], {'Fundamentals': SETTLE // POLL + 1})
        self.assertIn('Canary Cratis/Fundamentals: 3 workflow run(s) succeeded', out)
        self.assertIn('Processed 3 repo(s), pushed 3 commit(s)', out)

    def test_canary_is_the_first_preferred_repository_that_needs_a_change(self):
        self.initialize(['Alpha', 'Fundamentals', 'Beta'])
        self.run_bootstrap(['Alpha', 'Fundamentals', 'Beta'], CANARY_PREFERENCE='Missing, Beta Fundamentals')
        self.assertEqual([e for e in self.state['events'] if e.startswith('push')],
                         ['push Beta', 'push Fundamentals', 'push Alpha'])
        self.assert_canary('Beta', ['Fundamentals', 'Alpha'])
        self.assertEqual(self.state['run_reads'], {'Beta': SETTLE // POLL + 1})

    def test_canary_falls_back_to_the_first_repository_that_needs_a_change(self):
        self.initialize(['Alpha', 'Fundamentals', 'Beta'], up_to_date=['Fundamentals'])
        self.run_bootstrap(['Alpha', 'Fundamentals', 'Beta'])
        self.assertEqual([e for e in self.state['events'] if e.startswith('push')], ['push Alpha', 'push Beta'])
        self.assert_canary('Alpha', ['Beta'])
        self.assertNotIn('[skip ci]', self.message('Fundamentals'))
        self.assertEqual(list(self.state['run_reads']), ['Alpha'])

    def test_a_failed_canary_run_stops_the_rollout_before_any_other_repository(self):
        for conclusion in ['failure', 'cancelled', 'startup_failure', 'timed_out', 'action_required']:
            with self.subTest(conclusion=conclusion):
                self.initialize(['Alpha', 'Fundamentals'], runs={'Fundamentals': [
                    [run('completed', 'success', 'Docs'), run('in_progress')],
                    [run('completed', 'success', 'Docs'), run('completed', conclusion)]]})
                out = self.run_bootstrap(['Alpha', 'Fundamentals'], expected=1)
                self.assertEqual(self.touched('Alpha'), [])
                self.assertEqual(self.state['events'], ['push Fundamentals', f'sleep {POLL}'])
                self.assertIn('Build: completed ' + conclusion, out)
                self.assertIn('::error::Canary Cratis/Fundamentals did not pass', out)

    def test_rerun_rechecks_the_red_canary_before_any_new_push(self):
        names = ['Alpha', 'Fundamentals']
        self.initialize(names, runs={'Fundamentals': [[run('completed', 'failure')]]})
        self.run_bootstrap(names, expected=1)
        sha = self.state['repos']['Fundamentals']['head']
        self.assertEqual([status['state'] for status in self.statuses()], ['failure', 'pending'])
        calls_before = len(self.state['calls'])
        out = self.run_bootstrap(names, expected=1, CANARY_PREFERENCE='Alpha')
        self.assertEqual(self.state['events'], ['push Fundamentals'])
        self.assertEqual(self.state['run_reads'], {'Fundamentals': 2})
        self.assertIn([f'repos/Cratis/Fundamentals/actions/runs?head_sha={sha}&per_page=100'],
                      [call[2:] for call in self.state['calls'][calls_before:] if call[0] == 'Fundamentals'])
        self.assertEqual(self.statuses()[0]['state'], 'failure')
        self.assertIn(f'Cratis/Fundamentals@{sha}', out)
        self.assertIn(CONTEXT, out)
        self.assertIn(REVISION, out)

    def test_recorded_canary_update_error_stops_without_replacing_record(self):
        names = ['Alpha', 'Fundamentals']
        self.initialize(names)
        sha = self.record_canary(REVISION, 'Fundamentals', 'failure')
        before = json.loads(self.state_file.read_text())['repos']['Workflows']['statuses'][REVISION]
        self.fail_api('GET repos/Cratis/Fundamentals')
        self.run_bootstrap(names, expected=1)
        self.assertFalse(self.touched('Alpha'))
        self.assertFalse(any('PATCH' in call for call in self.state['calls']))
        self.assertEqual(self.state['repos']['Fundamentals']['head'], sha)
        self.assertEqual(self.statuses(), before)

    def test_landed_red_canary_still_blocks_after_a_refusal_or_pull_request(self):
        names = ['Alpha', 'Fundamentals']
        for error, opens_pr in (('Forbidden (HTTP 403)', False), ('Required status checks (HTTP 422)', True),
                                ('Not a fast forward (HTTP 422)', False)):
            with self.subTest(error=error):
                self.initialize(names, runs={'Alpha': [[run('completed', 'failure')]]})
                sha = self.record_canary(REVISION, 'Alpha', 'failure')
                self.reject_push(error)
                self.run_bootstrap(names, expected=1)
                self.assertFalse(self.touched('Fundamentals'))
                self.assertEqual(self.state['events'], [])
                self.assertEqual(bool(self.state['repos']['Alpha'].get('pulls')), opens_pr)
                self.assertTrue(any(f'repos/Cratis/Alpha/actions/runs?head_sha={sha}&per_page=100' in call
                                    for call in self.touched('Alpha')))
                self.assertEqual(self.state['run_reads'], {'Alpha': 1})
                self.assertEqual(self.statuses()[0]['state'], 'failure')
                self.assertEqual(self.statuses()[0]['target_url'], f'https://github.com/Cratis/Alpha/commit/{sha}')

    def test_pending_pull_request_commit_never_landed_so_next_repo_becomes_canary(self):
        names = ['Alpha', 'Beta']
        self.initialize(names)
        error = 'Required status checks (HTTP 422)'
        self.reject_push(error)
        self.run_bootstrap(['Alpha'])
        alpha = self.state['repos']['Alpha']
        sha = alpha['proposal_heads']['bootstrap/common-workflows']
        self.assertEqual([(status['state'], status['target_url']) for status in self.statuses()], [
            ('pending', f'https://github.com/Cratis/Alpha/commit/{sha}'),
        ])
        self.assertNotEqual(alpha['head'], sha)
        self.assertEqual(len(alpha['pulls']), 1)

        self.reject_push(error)
        # The proposal branch already exists. Its per-repo error must not stop Beta's rollout.
        self.run_bootstrap(names, expected=1, CANARY_SETTLE_SECONDS='0')
        self.assertEqual(self.state['repos']['Alpha']['head'], alpha['head'])
        self.assertEqual(self.state['repos']['Alpha']['pulls'], alpha['pulls'])
        self.assertEqual(self.state['repos']['Alpha']['proposal_heads'], alpha['proposal_heads'])
        self.assertTrue(any(f'repos/Cratis/Alpha/compare/{sha}...main' in call for call in self.touched('Alpha')))
        self.assertEqual(self.state['events'], ['push Beta'])
        self.assertEqual(self.state['run_reads'], {'Beta': 1})
        self.assertEqual(self.statuses()[0]['state'], 'success')
        self.assertEqual(self.statuses()[0]['target_url'],
                         f'https://github.com/Cratis/Beta/commit/{self.state["repos"]["Beta"]["head"]}')

    def test_absent_or_ignored_recorded_repository_stops_rollout(self):
        for missing in (True, False):
            with self.subTest(missing=missing):
                names = ['Alpha', 'Fundamentals']
                self.initialize(names)
                self.record_canary(REVISION, 'Fundamentals', 'failure')
                out = self.run_bootstrap(['Alpha'] if missing else names, expected=1,
                                         REPOS_IGNORE='[]' if missing else '["Fundamentals"]')
                self.assertFalse(self.touched('Alpha'))
                self.assertEqual(self.state['events'], [])
                self.assertEqual([status['state'] for status in self.statuses()], ['failure'])
                self.assertIn(CONTEXT, out)

    def test_pending_or_previously_failed_canary_now_green_allows_next_push(self):
        for verdict in ('pending', 'failure'):
            with self.subTest(verdict=verdict):
                names = ['Fundamentals', 'Alpha']
                self.initialize(names, up_to_date=['Fundamentals'], runs={
                    'Fundamentals': [[run('completed', 'success')]]})
                sha = self.record_canary(REVISION, 'Fundamentals', verdict)
                self.run_bootstrap(names, CANARY_SETTLE_SECONDS='0')
                self.assertEqual(self.state['run_reads'], {'Fundamentals': 2, 'Alpha': 1})
                self.assertEqual([event for event in self.state['events'] if event.startswith('push')], ['push Alpha'])
                self.assertEqual([(status['state'], status['target_url']) for status in self.statuses()[2:]], [
                    ('success', f'https://github.com/Cratis/Fundamentals/commit/{sha}'),
                    (verdict, f'https://github.com/Cratis/Fundamentals/commit/{sha}'),
                ])

    def test_reviewed_success_override_supersedes_earlier_red_statuses_without_waiting(self):
        names = ['Fundamentals', 'Alpha']
        self.initialize(names, up_to_date=['Fundamentals'], runs={'Fundamentals': [[run('completed', 'failure')]]})
        self.record_canary(PREVIOUS_REVISION, 'Fundamentals', 'failure')
        self.record_canary(REVISION, 'Fundamentals', 'failure')
        self.record_canary(REVISION, 'Fundamentals', 'success', created_at='2026-01-02T00:00:00Z')
        self.run_bootstrap(names, CANARY_SETTLE_SECONDS='0')
        self.assertEqual(self.state['run_reads'], {'Alpha': 1})
        self.assertEqual(self.state['events'], ['push Alpha'])
        self.assertTrue(any(RECENT_RUNS in call for call in self.state['calls']))

    def test_recorded_commit_not_on_default_branch_is_dropped(self):
        names = ['Fundamentals', 'Alpha']
        self.initialize(names, up_to_date=['Fundamentals'])
        sha = self.record_canary(REVISION, 'Fundamentals', 'pending', sha='f'*40)
        self.run_bootstrap(names, CANARY_SETTLE_SECONDS='0')
        self.assertTrue(any(f'repos/Cratis/Fundamentals/compare/{sha}...main' in call for call in self.state['calls']))
        self.assertEqual(self.state['run_reads'], {'Alpha': 1})
        self.assertEqual(self.state['events'], ['push Alpha'])

    def test_compare_not_found_does_not_drop_a_record_when_its_commit_is_readable(self):
        names = ['Fundamentals', 'Alpha']
        self.initialize(names, up_to_date=['Fundamentals'])
        sha = self.record_canary(REVISION, 'Fundamentals', 'failure')
        self.fail_api(f'GET repos/Cratis/Fundamentals/compare/{sha}...main', error='Not Found (HTTP 404)')
        self.run_bootstrap(names, expected=1)
        self.assertFalse(self.touched('Alpha'))
        self.assertEqual(self.state['events'], [])
        self.assertEqual([status['state'] for status in self.statuses()], ['failure'])

    def test_recordless_queued_or_intermediate_run_does_not_hide_an_unresolved_verdict(self):
        names = ['Alpha', 'Fundamentals']
        self.initialize(names, up_to_date=['Fundamentals'], runs={'Fundamentals': [[run('completed', 'failure')]]})
        sha = self.record_canary(PREVIOUS_REVISION, 'Fundamentals', 'failure')
        before = self.state_file.read_text()
        older = {'id': int(RUN_ID) - 2, 'head_sha': PREVIOUS_REVISION, 'status': 'completed'}
        current = {'id': int(RUN_ID), 'head_sha': REVISION, 'status': 'in_progress'}
        for offset, status in ((1, 'queued'), (-1, 'completed')):
            with self.subTest(recordless_run=status):
                self.state_file.write_text(before)
                recordless = {'id': int(RUN_ID) + offset, 'head_sha': 'e'*40, 'status': status}
                runs = [recordless, current, older] if offset > 0 else [current, recordless, older]
                self.recent_runs(*runs, {**older, 'id': int(RUN_ID) - 3})
                self.run_bootstrap(names, expected=1)
                self.assertFalse(self.touched('Alpha'))
                self.assertEqual(self.state['events'], [])
                self.assertEqual(self.state['run_reads'], {'Fundamentals': 1})
                self.assertEqual(self.statuses()[0]['target_url'], f'https://github.com/Cratis/Fundamentals/commit/{sha}')
                reads = [arg for call in self.state['calls'] for arg in call if arg.endswith('/statuses')]
                self.assertCountEqual(reads, [f'repos/Cratis/Workflows/commits/{rev}/statuses'
                                              for rev in (REVISION, PREVIOUS_REVISION, 'e'*40)])

    def test_rerunning_an_older_green_revision_still_checks_the_newer_red_verdict(self):
        names = ['Alpha', 'Fundamentals']
        self.initialize(names, up_to_date=['Fundamentals'], runs={'Fundamentals': [[run('completed', 'failure')]]})
        sha = self.record_canary(PREVIOUS_REVISION, 'Fundamentals', 'failure', created_at='2026-01-02T00:00:00Z')
        # The success has a higher fixture ID but an older timestamp and a different canary.
        self.record_canary(REVISION, 'Alpha', 'success', created_at='2026-01-01T00:00:00Z')
        self.recent_runs({'id': int(RUN_ID) + 1, 'head_sha': PREVIOUS_REVISION})
        self.run_bootstrap(names, expected=1)
        self.assertFalse(self.touched('Alpha'))
        self.assertEqual(self.state['events'], [])
        self.assertEqual(self.state['run_reads'], {'Fundamentals': 1})
        self.assertEqual(self.statuses()[0]['target_url'], f'https://github.com/Cratis/Fundamentals/commit/{sha}')

    def test_new_revision_checks_the_previous_runs_unresolved_canary(self):
        names = ['Alpha', 'Fundamentals']
        self.initialize(names, up_to_date=['Fundamentals'], runs={'Fundamentals': [[run('completed', 'failure')]]})
        sha = self.record_canary(PREVIOUS_REVISION, 'Fundamentals', 'error')
        self.run_bootstrap(names, expected=1)
        self.assertEqual(self.state['events'], [])
        self.assertEqual(self.state['run_reads'], {'Fundamentals': 1})
        self.assertEqual(self.statuses()[0]['target_url'], f'https://github.com/Cratis/Fundamentals/commit/{sha}')
        self.assertEqual(self.statuses()[0]['state'], 'failure')
        self.assertEqual(self.statuses(PREVIOUS_REVISION)[0]['state'], 'error')

    def test_new_revision_that_changes_the_canary_replaces_the_old_record(self):
        names = ['Alpha', 'Fundamentals']
        self.initialize(names)
        old_sha = self.record_canary(PREVIOUS_REVISION, 'Fundamentals', 'failure')
        self.run_bootstrap(names, CANARY_PREFERENCE='Alpha', CANARY_SETTLE_SECONDS='0')
        fresh_sha = self.state['repos']['Fundamentals']['head']
        self.assertNotEqual(old_sha, fresh_sha)
        self.assertEqual(self.state['run_reads'], {'Fundamentals': 1})
        self.assertEqual([e for e in self.state['events'] if e.startswith('push')], ['push Fundamentals', 'push Alpha'])
        self.assertEqual(self.statuses()[0]['target_url'], f'https://github.com/Cratis/Fundamentals/commit/{fresh_sha}')
        self.assertEqual([status['state'] for status in self.statuses()], ['success', 'pending'])
        endpoints = [arg for call in self.state['calls'] for arg in call[2:] if arg.startswith('repos/')]
        status_write = f'repos/Cratis/Workflows/statuses/{REVISION}'
        self.assertLess(endpoints.index('repos/Cratis/Fundamentals/git/commits'), endpoints.index(status_write))
        self.assertLess(endpoints.index(status_write), endpoints.index('repos/Cratis/Fundamentals/git/refs/heads/main'))

    def test_failed_pending_write_stops_before_pat_updates_any_ref(self):
        names = ['Fundamentals', 'Alpha']
        self.initialize(names)
        self.fail_api(f'POST repos/Cratis/Workflows/statuses/{REVISION}')
        self.run_bootstrap(names, expected=1)
        self.assertFalse(any('PATCH' in call for call in self.state['calls']))
        self.assertEqual(self.state['events'], [])

    def test_failed_status_or_recent_runs_read_stops_before_any_push(self):
        for request in (f'GET repos/Cratis/Workflows/commits/{REVISION}/statuses',
                        f'GET repos/Cratis/Workflows/commits/{PREVIOUS_REVISION}/statuses', f'GET {RECENT_RUNS}'):
            with self.subTest(request=request):
                names = ['Fundamentals', 'Alpha']
                self.initialize(names)
                self.record_canary(PREVIOUS_REVISION, 'Fundamentals', 'failure')
                self.fail_api(request)
                self.run_bootstrap(names, expected=1)
                self.assertEqual(self.state['events'], [])
                self.assertFalse(any('PATCH' in call for call in self.state['calls']))

    def test_malformed_status_url_stops_before_any_push(self):
        for url in (f'https://github.com/Other/Fundamentals/commit/{"a"*40}',
                    f'https://github.com/Cratis/Fundamentals/commit/{"A"*40}',
                    f'https://github.com/Cratis/Fundamentals/commit/{"a"*40}\n'):
            with self.subTest(url=url):
                self.initialize(['Fundamentals'])
                self.record_canary(REVISION, 'Fundamentals', 'failure', target_url=url)
                self.run_bootstrap(['Fundamentals'], expected=1)
                self.assertFalse(any('PATCH' in call for call in self.state['calls']))

    def test_a_run_created_after_an_all_green_read_still_fails_the_rollout(self):
        self.initialize(['Alpha', 'Fundamentals'], runs={'Fundamentals': [
            [run('completed', 'success', 'Docs')],
            [run('completed', 'success', 'Docs'), run('completed', 'failure', 'Late')]]})
        out = self.run_bootstrap(['Alpha', 'Fundamentals'], expected=1)
        self.assertIn('Late: completed failure', out)
        self.assertEqual(self.touched('Alpha'), [])
        self.assertEqual(self.state['events'], ['push Fundamentals', f'sleep {POLL}'])

    def test_success_waits_for_two_equal_reads_after_the_settle_time(self):
        green = [run('completed', 'success')]
        both = green + [run('completed', 'skipped', 'Docs')]
        # The read at the settle time sees a new run, so the verdict waits for one more, equal read.
        self.initialize(['Fundamentals'], runs={'Fundamentals': [green, green, green, both]})
        out = self.run_bootstrap(['Fundamentals'])
        self.assertEqual(self.state['run_reads'], {'Fundamentals': SETTLE // POLL + 2})
        self.assertIn('Canary Cratis/Fundamentals: 2 workflow run(s) succeeded', out)

    def test_a_token_that_cannot_read_actions_runs_stops_before_any_push(self):
        self.initialize(['Alpha', 'Fundamentals'], actions_unreadable=['Fundamentals'])
        out = self.run_bootstrap(['Alpha', 'Fundamentals'], expected=1)
        self.assertIn('cannot read Actions runs in canary Cratis/Fundamentals; it needs the Actions: Read permission', out)
        self.assertEqual(self.state['events'], [])
        self.assertFalse([call for call in self.state['calls'] if '-X' in call and call[call.index('-X') + 1] != 'POST'])
        self.assertFalse([call for call in self.state['calls'] if any(arg.endswith(('/git/trees', '/git/commits'))
                                                                     for arg in call)])
        self.assertEqual(self.touched('Alpha'), [])

    def test_a_canary_that_does_not_complete_in_time_fails_the_rollout(self):
        self.initialize(['Alpha', 'Fundamentals'], runs={'Fundamentals': [[run('in_progress')]]})
        out = self.run_bootstrap(['Alpha', 'Fundamentals'], expected=1)
        self.assertIn(f'not complete after {TIMEOUT}s', out)
        self.assertEqual(self.touched('Alpha'), [])
        self.assertEqual(self.state['events'], ['push Fundamentals'] + [f'sleep {POLL}'] * (TIMEOUT // POLL))

    def test_unreadable_canary_runs_fail_the_rollout(self):
        self.initialize(['Alpha', 'Fundamentals'], runs={'Fundamentals': ['error']})
        out = self.run_bootstrap(['Alpha', 'Fundamentals'], expected=1)
        self.assertIn('Could not read the workflow runs of canary Cratis/Fundamentals', out)
        self.assertEqual(self.state['run_reads'], {'Fundamentals': 3})
        self.assertEqual(self.touched('Alpha'), [])

    def test_a_canary_that_starts_no_runs_proceeds_after_the_settle_time(self):
        self.initialize(['Alpha', 'Fundamentals'])
        out = self.run_bootstrap(['Alpha', 'Fundamentals'])
        self.assertIn(f'Canary Cratis/Fundamentals started no workflow runs within {SETTLE}s; proceeding', out)
        self.assertEqual(self.state['events'], ['push Fundamentals'] + [f'sleep {POLL}'] * (SETTLE // POLL)
                         + [f'sleep {STAGGER}', 'push Alpha'])
        self.assert_canary('Fundamentals', ['Alpha'])

    def test_stagger_waits_once_after_each_push_before_reading_the_next_head(self):
        names = ['Fundamentals', 'Alpha', 'Gamma', 'Beta', 'Delta']
        self.initialize(names, runs={'Fundamentals': [[run('completed', 'success')]]}, up_to_date=['Alpha', 'Gamma'])
        out = self.run_bootstrap(names)
        # Alpha takes the wait after the canary, so Gamma (also up to date) and Beta do not wait again.
        self.assertEqual(self.state['events'], ['push Fundamentals'] + [f'sleep {POLL}'] * (SETTLE // POLL)
                         + [f'sleep {STAGGER}', 'push Beta', f'sleep {STAGGER}', 'push Delta'])
        for name in ['Alpha', 'Delta']:
            self.assertIn(f'Processing Cratis/{name}...\n  Waiting {STAGGER}s after the previous push (stagger)', out)
        self.assert_canary('Fundamentals', ['Beta', 'Delta'])
        self.assertIn('Processed 5 repo(s), pushed 3 commit(s)', out)

    def test_an_up_to_date_run_pushes_nothing_and_waits_for_no_canary(self):
        self.initialize(['Fundamentals', 'Alpha'], up_to_date=['Fundamentals', 'Alpha'])
        out = self.run_bootstrap(['Fundamentals', 'Alpha'])
        self.assertEqual(self.state['events'], [])
        self.assertFalse([call for call in self.state['calls'] if any('/actions/runs' in arg for arg in call)])
        self.assertIn('Processed 2 repo(s), pushed 0 commit(s)', out)

    def test_required_checks_create_a_branch_and_pull_request_without_a_push_or_wait(self):
        self.initialize(['Alpha', 'Beta'])
        self.reject_push('gh: HTTP 422', '2 of 2 required status checks are expected.')
        out = self.run_bootstrap(['Alpha', 'Beta'])
        repo = self.state['repos']['Alpha']
        pr = repo['pulls'][0]
        commit = repo['commits'][repo['proposal_heads']['bootstrap/common-workflows']]
        self.assertEqual(repo['head'], 'a'*40)
        self.assertEqual(commit['parents'], [repo['head']])
        self.assertEqual(pr['title'], commit['message'])
        self.assertEqual(pr['head']['ref'], 'bootstrap/common-workflows')
        self.assertEqual(pr['base']['ref'], 'main')
        self.assertIn("default branch's rules require checks", pr['body'])
        for token in SKIP_TOKENS:
            self.assertNotIn(token, (pr['title'] + pr['body']).lower())
        self.assertEqual(repo['pr_labels'], ['no-release'])
        self.assertIn('Prepared pull request https://github.com/Cratis/Alpha/pull/42 in Alpha:', out)
        self.assertIn('pull requests opened/updated: 1', out)
        self.assertRegex(out, r'Summary:\s+0 failure\(s\)')
        self.assertEqual(self.state['events'], ['push Beta'] + [f'sleep {POLL}'] * (SETTLE // POLL))
        self.assertEqual(list(self.state['run_reads']), ['Beta'])

    def test_a_single_required_status_check_also_creates_a_pull_request(self):
        self.initialize(['Alpha'])
        self.reject_push("gh: Required status check 'commitlint' is expected. (HTTP 422)")
        out = self.run_bootstrap(['Alpha'])
        self.assertEqual(self.state['repos']['Alpha']['pr_labels'], ['no-release'])
        self.assertIn('pull requests opened/updated: 1', out)
        self.assertRegex(out, r'Summary:\s+0 failure\(s\)')

    def test_existing_proposal_is_untouched_and_rollout_continues(self):
        self.initialize(['Alpha', 'Beta'])
        fixed = 'bootstrap/common-workflows'
        target = {'full_name': 'Cratis/Alpha'}
        independent = 'c' * 40
        existing = {'number': 13, 'html_url': 'https://github.com/Cratis/Alpha/pull/13', 'state': 'open',
                    'base': {'ref': 'main', 'repo': target}, 'head': {'ref': fixed, 'sha': independent, 'repo': target}}
        self.reject_push('gh: Repository rule violations (HTTP 422)', proposal_heads={fixed: independent}, pulls=[existing])
        state = json.loads(self.state_file.read_text())
        independent_commit = {'tree': {'sha': 'b' * 40}, 'parents': ['a' * 40]}
        state['repos']['Alpha']['commits'][independent] = independent_commit
        self.state_file.write_text(json.dumps(state))

        out = self.run_bootstrap(['Alpha', 'Beta'], expected=1)
        alpha = self.state['repos']['Alpha']
        self.assertEqual(alpha['head'], 'a' * 40)
        self.assertEqual(alpha['proposal_heads'], {fixed: independent})
        self.assertEqual(alpha['commits'][independent], independent_commit)
        self.assertEqual(alpha['pulls'], [existing])
        calls = self.touched('Alpha')
        proposal_calls = [call for call in calls if any(
            path.endswith(('/git/refs', '/pulls', f'/git/ref/heads/{fixed}', f'/git/commits/{independent}'))
            for path in call)]
        self.assertEqual(proposal_calls, [calls[-1]])
        self.assertIn('POST', calls[-1])
        self.assertIn('repos/Cratis/Alpha/git/refs', calls[-1])
        self.assertIn(f'ref=refs/heads/{fixed}', calls[-1])
        patches = [call for call in calls if 'PATCH' in call]
        self.assertEqual(len(patches), 1)
        self.assertIn('force=false', patches[0])
        self.assertEqual(self.state['events'], ['push Beta'] + [f'sleep {POLL}'] * (SETTLE // POLL))
        self.assertEqual(list(self.state['run_reads']), ['Beta'])
        self.assertRegex(out, r'Summary:\s+1 failure\(s\)')

    def test_default_branch_endpoint_uses_encoded_segments_and_binds_readback(self):
        branch = 'release/part#1%next'
        encoded = 'release/part%231%25next'
        for condition in ('valid', 'read-ref', 'read-type', 'read-sha', 'read-error', 'patch-ref', 'patch-sha'):
            with self.subTest(condition=condition):
                names = ['Alpha', 'Beta'] if condition.startswith('patch-') else ['Alpha']
                self.initialize(names)
                state = json.loads(self.state_file.read_text())
                state['repos']['Alpha']['branch'] = branch
                repo = state['repos']['Alpha']
                if condition == 'read-error':
                    repo['read_ref_error'] = 'HTTP 503'
                elif condition == 'read-type':
                    repo['read_ref_overrides'] = {'object': {'type': 'tag', 'sha': 'a' * 40}}
                elif condition == 'read-sha':
                    repo['read_ref_overrides'] = {'object': {'type': 'commit', 'sha': 'invalid'}}
                elif condition == 'read-ref':
                    repo['read_ref_overrides'] = {'ref': 'refs/heads/other'}
                elif condition == 'patch-ref':
                    repo['write_ref_overrides'] = {'ref': 'refs/heads/other'}
                elif condition == 'patch-sha':
                    repo['write_ref_overrides'] = {'object': {'type': 'commit', 'sha': 'd' * 40}}
                self.state_file.write_text(json.dumps(state))
                self.run_bootstrap(names, expected=0 if condition == 'valid' else 1)
                self.assertTrue(any(f'repos/Cratis/Alpha/git/ref/heads/{encoded}' in call for call in self.state['calls']))
                patches = [call for call in self.state['calls'] if 'PATCH' in call]
                if condition.startswith('read-'):
                    self.assertEqual(patches, [])
                else:
                    self.assertEqual(len(patches), 1)
                    self.assertIn(f'repos/Cratis/Alpha/git/refs/heads/{encoded}', patches[0])
                    self.assertIn('force=false', patches[0])
                if condition.startswith('patch-'):
                    self.assertNotEqual(self.state['repos']['Alpha']['head'], 'a' * 40)
                    self.assertEqual(self.state['repos']['Beta']['head'], 'a' * 40)
                    self.assertEqual(self.touched('Beta'), [])
                    self.assertEqual(self.state['events'], ['push Alpha'])
                    self.assertEqual(self.state['run_reads'], {})

    def test_ambiguous_patch_error_after_push_stops_before_the_next_repository(self):
        for error, message in [('EOF', ''), ('gh: Service unavailable (HTTP 503)', 'Not a fast forward (HTTP 422)')]:
            with self.subTest(error=error):
                self.initialize(['Alpha', 'Beta'])
                self.reject_push(error, message, applied=True)
                self.run_bootstrap(['Alpha', 'Beta'], expected=1)
                patches = [call for call in self.touched('Alpha') if 'PATCH' in call]
                self.assertEqual(len(patches), 1)
                self.assertIn(f"sha={self.state['repos']['Alpha']['head']}", patches[0])
                self.assertNotEqual(self.state['repos']['Alpha']['head'], 'a' * 40)
                self.assertEqual(self.state['repos']['Beta']['head'], 'a' * 40)
                self.assertEqual(self.touched('Beta'), [])
                self.assertEqual(self.state['events'], ['push Alpha'])
                self.assertEqual(self.state['run_reads'], {})

    def test_unrelated_rejection_and_non_422_rule_errors_still_fail(self):
        for error in ['gh: Validation failed (HTTP 422)', 'gh: protected branch (HTTP 403)']:
            with self.subTest(error=error):
                self.initialize(['Alpha'])
                self.reject_push(error)
                out = self.run_bootstrap(['Alpha'], expected=1)
                self.assertIn(error, out)
                self.assertRegex(out, r'Summary:\s+1 failure\(s\)')
                self.assertIn('pull requests opened/updated: 0', out)
                self.assertNotIn('proposal_heads', self.state['repos']['Alpha'])

    def test_timeout_statuses_stop_the_whole_rollout(self):
        for error in ['gh: Request Timeout (HTTP 408)', 'gh: Client Closed Request (HTTP 499)']:
            with self.subTest(error=error):
                self.initialize(['Alpha', 'Beta'])
                self.reject_push(error)
                self.run_bootstrap(['Alpha', 'Beta'], expected=1)
                self.assertEqual(self.touched('Beta'), [])
                self.assertEqual(self.state['repos']['Beta']['head'], 'a' * 40)

    def test_a_definite_4xx_fails_only_that_repository(self):
        # The last reported status decides, even when gh printed an earlier one.
        self.initialize(['Alpha', 'Beta'])
        self.reject_push('gh: Service unavailable (HTTP 503)\ngh: Forbidden (HTTP 403)')
        out = self.run_bootstrap(['Alpha', 'Beta'], expected=1)
        self.assertRegex(out, r'Summary:\s+1 failure\(s\)')
        self.assertEqual(self.state['repos']['Alpha']['head'], 'a' * 40)
        self.assertNotEqual(self.state['repos']['Beta']['head'], 'a' * 40)

    def test_non_fast_forward_is_retried_before_considering_the_rule_fallback(self):
        self.initialize(['Alpha'])
        self.reject_push('gh: Not a fast forward; protected branch (HTTP 422)')
        out = self.run_bootstrap(['Alpha'])
        self.assertIn('Branch moved; retrying once from fresh HEAD', out)
        self.assertEqual(self.state['events'][0], 'push Alpha')
        self.assertNotIn('proposal_heads', self.state['repos']['Alpha'])
        self.assertIn('pull requests opened/updated: 0', out)
        pushes = [call for call in self.state['calls'] if 'repos/Cratis/Alpha/git/refs/heads/main' in call]
        self.assertEqual(len(pushes), 2)

    def test_fallback_api_failures_fail_the_repository_except_label_creation(self):
        for endpoint, method in [('git/refs', 'POST'), ('git/ref/heads/bootstrap/common-workflows', 'GET'),
                                 ('pulls', 'POST'), ('labels', 'POST'), ('issues/42/labels', 'POST')]:
            with self.subTest(endpoint=endpoint, method=method):
                self.initialize(['Alpha'])
                self.reject_push('gh: protected branch (HTTP 422)')
                state = json.loads(self.state_file.read_text())
                state['api_errors'] = {f'{method} repos/Cratis/Alpha/{endpoint}': 'gh: API unavailable (HTTP 503)'}
                self.state_file.write_text(json.dumps(state))
                self.run_bootstrap(['Alpha'], expected=0 if endpoint == 'labels' else 1)
                if endpoint == 'labels':
                    self.assertEqual(self.state['repos']['Alpha']['pr_labels'], ['no-release'])
                if method == 'GET':
                    repo = self.state['repos']['Alpha']
                    self.assertIn('bootstrap/common-workflows', repo['proposal_heads'])
                    self.assertFalse(repo.get('pulls'))
                    self.assertFalse(any('repos/Cratis/Alpha/pulls' in call for call in self.touched('Alpha')))

    def test_unrelated_create_validation_error_is_not_a_collision(self):
        self.initialize(['Alpha'])
        self.reject_push('gh: protected branch (HTTP 422)')
        state = json.loads(self.state_file.read_text())
        state['api_errors'] = {'POST repos/Cratis/Alpha/git/refs': 'gh: Validation failed (HTTP 422)'}
        self.state_file.write_text(json.dumps(state))
        self.run_bootstrap(['Alpha'], expected=1)
        creates = [call for call in self.state['calls'] if 'repos/Cratis/Alpha/git/refs' in call]
        self.assertEqual(len(creates), 1)
        self.assertFalse(self.state['repos']['Alpha'].get('pulls'))

    def test_a_fallback_after_a_push_does_not_reuse_the_pushed_sha_or_trigger_another_stagger(self):
        self.initialize(['Fundamentals', 'Alpha', 'Beta'])
        self.reject_push('gh: Ruleset requires status checks (HTTP 422)')
        out = self.run_bootstrap(['Fundamentals', 'Alpha', 'Beta'])
        self.assertIn('Processed 3 repo(s), pushed 2 commit(s)', out)
        self.assertIn('pull requests opened/updated: 1', out)
        self.assertEqual(self.state['events'], ['push Fundamentals'] + [f'sleep {POLL}'] * (SETTLE // POLL)
                         + [f'sleep {STAGGER}', 'push Beta'])

    def test_an_invalid_timing_setting_cannot_run(self):
        self.initialize(['Fundamentals'])
        out = self.run_bootstrap(['Fundamentals'], expected=2, STAGGER_SECONDS='soon')
        self.assertIn("STAGGER_SECONDS must be a whole number of seconds, got 'soon'", out)
        self.assertEqual(self.state['calls'], [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
