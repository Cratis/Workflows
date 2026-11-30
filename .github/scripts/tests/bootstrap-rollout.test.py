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
if f'{method} {endpoint}' in s.get('api_errors', {}):
    error = s['api_errors'][f'{method} {endpoint}']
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
    commit = r['commits'][sha]
    result = dict(commit, sha=sha, parents=[{'sha': parent} for parent in commit.get('parents', [])])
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
elif method == 'GET' and endpoint.endswith('/pulls'):
    branch = fields['head'].removeprefix('Cratis:')
    assert fields['state'] == 'open' and '--paginate' in a and '--slurp' in a
    result = [[pr for pr in r.get('pulls', []) if pr['head']['ref'] == branch and pr['state'] == 'open']]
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
        result = {'message':rejection.get('message', '')}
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
                    'GITHUB_WORKSPACE': str(self.directory), 'REPOS_IGNORE': '[]', 'TMPDIR': str(self.directory),
                    'SLEEP_CMD': str(self.directory / 'sleeper'), 'CANARY_POLL_SECONDS': str(POLL),
                    'STAGGER_SECONDS': str(STAGGER), 'CANARY_SETTLE_SECONDS': str(SETTLE),
                    'CANARY_TIMEOUT_SECONDS': str(TIMEOUT)}

    def initialize(self, names, runs=None, up_to_date=(), actions_unreadable=()):
        repos = {name: {'head': 'a'*40, 'commits': {'a'*40: {'tree': {'sha': 'b'*40}, 'message': 'Initial'}},
                        'trees': {'b'*40: []}, 'blobs': {}} for name in names}
        self.state_file.write_text(json.dumps({'repos': repos, 'runs': {}, 'run_reads': {}, 'calls': [],
                                               'events': []}))
        if up_to_date:
            # Bring these repositories up to date with a real run, then forget that run.
            self.run_bootstrap(list(up_to_date), CANARY_SETTLE_SECONDS='0')
            state = json.loads(self.state_file.read_text())
            state.update({'runs': {}, 'run_reads': {}, 'calls': [], 'events': []})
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

    def reject_push(self, error, message='', **repo_state):
        state = json.loads(self.state_file.read_text())
        state['repos']['Alpha'].update(repo_state, push_errors=[{'error': error, 'message': message}])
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

    def test_collision_preserves_independent_proposal_and_reconciles_the_alternate(self):
        self.initialize(['Alpha'])
        fixed = 'bootstrap/common-workflows'
        target = {'full_name': 'Cratis/Alpha'}
        independent = 'c' * 40
        existing = {'number': 13, 'html_url': 'https://github.com/Cratis/Alpha/pull/13', 'state': 'open',
                    'base': {'ref': 'main', 'repo': target}, 'head': {'ref': fixed, 'sha': independent, 'repo': target}}
        self.reject_push('gh: Repository rule violations (HTTP 422)', proposal_heads={fixed: independent}, pulls=[existing])
        state = json.loads(self.state_file.read_text())
        state['repos']['Alpha']['commits'][independent] = {'tree': {'sha': 'b' * 40}, 'parents': ['a' * 40]}
        self.state_file.write_text(json.dumps(state))
        for iteration in range(2):
            with self.subTest(iteration=iteration):
                self.reject_push('gh: Repository rule violations (HTTP 422)')
                out = self.run_bootstrap(['Alpha'])
                repo = self.state['repos']['Alpha']
                self.assertEqual(repo['proposal_heads'][fixed], independent)
                self.assertEqual(len(repo['proposal_heads']), 2)
                self.assertEqual(len(repo['pulls']), 2)
                self.assertEqual(repo['pulls'][0], existing)
                candidate = repo['pulls'][1]
                alternate = candidate['head']['ref']
                self.assertTrue(alternate.startswith(fixed + '-'))
                commit = repo['commits'][repo['proposal_heads'][alternate]]
                self.assertEqual(candidate['head']['sha'], repo['proposal_heads'][alternate])
                self.assertEqual(candidate['base']['ref'], 'main')
                self.assertEqual(commit['parents'], [repo['head']])
                self.assertFalse(any('force=true' in call for call in self.state['calls']))
                self.assertIn('pull requests opened/updated: 1', out)
                self.assertEqual(repo['pr_labels'], ['no-release'])
        # A reserved alternate branch can also recover a previously interrupted PR creation.
        repo['pulls'].pop()
        self.state_file.write_text(json.dumps(self.state))
        self.reject_push('gh: Repository rule violations (HTTP 422)')
        self.run_bootstrap(['Alpha'])
        self.assertEqual(self.state['repos']['Alpha']['pulls'][1]['head'], candidate['head'])

    def test_failed_fixed_proposal_inspection_does_not_create_an_alternate(self):
        self.initialize(['Alpha'])
        self.reject_push('gh: Repository rule violations (HTTP 422)')
        self.run_bootstrap(['Alpha'])
        fixed = 'bootstrap/common-workflows'
        original = self.state['repos']['Alpha']
        tip = original['proposal_heads'][fixed]
        baseline = json.dumps(self.state)
        for condition in ('ref-503', 'commit-503', 'invalid-commit'):
            with self.subTest(condition=condition):
                state = json.loads(baseline)
                state['calls'] = []
                if condition == 'invalid-commit':
                    state['repos']['Alpha']['commits'][tip]['tree'] = {'sha': 'invalid'}
                else:
                    endpoint = f'git/ref/heads/{fixed}' if condition == 'ref-503' else f'git/commits/{tip}'
                    state['api_errors'] = {f'GET repos/Cratis/Alpha/{endpoint}': 'gh: Unavailable (HTTP 503)'}
                self.state_file.write_text(json.dumps(state))
                self.reject_push('gh: Repository rule violations (HTTP 422)')
                self.run_bootstrap(['Alpha'], expected=1)
                repo = self.state['repos']['Alpha']
                self.assertEqual(repo['proposal_heads'], {fixed: tip})
                self.assertEqual(repo['pulls'], original['pulls'])
                creates = [call for call in self.touched('Alpha') if '-X' in call and 'POST' in call
                           and any(path.endswith(('/git/refs', '/pulls')) for path in call)]
                self.assertEqual(len(creates), 1)
                self.assertIn(f'ref=refs/heads/{fixed}', creates[0])

    def test_unexpected_alternate_collision_leaves_both_branches_unchanged(self):
        self.initialize(['Alpha'])
        fixed = 'bootstrap/common-workflows'
        self.reject_push('gh: Repository rule violations (HTTP 422)', proposal_heads={fixed: 'c' * 40})
        state = json.loads(self.state_file.read_text())
        state['repos']['Alpha']['commits']['c' * 40] = {'tree': {'sha': 'b' * 40}, 'parents': ['a' * 40]}
        self.state_file.write_text(json.dumps(state))
        self.run_bootstrap(['Alpha'])
        repo = self.state['repos']['Alpha']
        alternate = repo['pulls'][0]['head']['ref']
        repo['proposal_heads'][alternate] = 'c' * 40
        self.state_file.write_text(json.dumps(self.state))
        self.reject_push('gh: Repository rule violations (HTTP 422)')
        self.run_bootstrap(['Alpha'], expected=1)
        repo = self.state['repos']['Alpha']
        self.assertEqual(repo['proposal_heads'], {fixed: 'c' * 40, alternate: 'c' * 40})
        self.assertEqual(len(repo['pulls']), 1)
        self.assertFalse(any('force=true' in call for call in self.state['calls']))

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
        for endpoint, method in [('git/refs', 'POST'), ('pulls', 'GET'), ('pulls', 'POST'),
                                 ('labels', 'POST'), ('issues/42/labels', 'POST')]:
            with self.subTest(endpoint=endpoint, method=method):
                self.initialize(['Alpha'])
                self.reject_push('gh: protected branch (HTTP 422)')
                state = json.loads(self.state_file.read_text())
                state['api_errors'] = {f'{method} repos/Cratis/Alpha/{endpoint}': 'gh: API unavailable (HTTP 503)'}
                self.state_file.write_text(json.dumps(state))
                self.run_bootstrap(['Alpha'], expected=0 if endpoint == 'labels' else 1)
                if endpoint == 'labels':
                    self.assertEqual(self.state['repos']['Alpha']['pr_labels'], ['no-release'])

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
