# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
"""Offline ref and source-snapshot tests for template propagation."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / '.github/scripts/propagate-pr-templates.sh'
BRANCH = 'release/templates#2%next'
ENCODED = 'release/templates%232%25next'
OLD = 'a' * 40
CURRENT = 'b' * 40
TARGET = 'c' * 40
ADVANCED = 'd' * 40
BASH = shutil.which('bash')

FAKE = r'''#!/usr/bin/env python3
import base64, hashlib, json, os, sys
from pathlib import Path
from urllib.parse import unquote

state = Path(os.environ['FIXTURE_STATE'])
s = json.loads(state.read_text())
a = sys.argv[1:]
method = a[a.index('-X') + 1] if '-X' in a else 'GET'
endpoint = next(x for x in a if x.startswith('repos/'))
fields = dict(a[i + 1].split('=', 1) for i, x in enumerate(a) if x in ('-f', '-F'))
body = json.load(sys.stdin) if '--input' in a else None
s['calls'].append([method, endpoint, fields, body])
source = 'repos/Cratis/Workflows'
target = 'repos/Cratis/Fixture'
path = '.github/pull_request_template.md'
mode = s.get('mode', '')

def sha(value):
    return hashlib.sha1(json.dumps(value, sort_keys=True).encode()).hexdigest()

def blob(data):
    return hashlib.sha1(b'blob ' + str(len(data)).encode() + b'\0' + data).hexdigest()

def ref(branch, oid):
    return {'ref': 'refs/heads/' + branch, 'object': {'type': 'commit', 'sha': oid}}

error = False
if endpoint == source:
    assert a[-2:] == ['--jq', '.default_branch | select(type == "string" and length > 0)']
    result = 'main'
elif endpoint == target:
    assert a[-2:] == ['--jq', '.default_branch | select(type == "string" and length > 0)']
    result = s['branch']
elif endpoint == source + '/git/ref/heads/main':
    result = ref('main', s['source'])
elif endpoint.startswith(target + '/git/ref/heads/'):
    assert unquote(endpoint.split('/git/ref/heads/')[1]) == s['branch']
    result = ref(s['branch'], s['target'])
    if mode == 'wrong-ref': result['ref'] = 'refs/heads/other'
    if mode == 'wrong-type': result['object']['type'] = 'tag'
    if mode == 'wrong-sha': result['object']['sha'] = 'not a commit'
    if mode == 'failed-read': error = True  # a parsable body does not override the status
elif endpoint.startswith(source + '/git/trees/'):
    oid = endpoint.split('/')[-1].split('?')[0]
    assert oid in s['source_content'] and endpoint.endswith('?recursive=1')
    result = {'truncated': False, 'tree': [{'type': 'blob', 'path': path, 'sha': blob(s['source_content'][oid].encode())}]}
elif endpoint.startswith(source + '/git/blobs/') and mode == 'source-blob-fails':
    print('{"message":"Forbidden","status":"403"}')
    sys.exit(1)
elif endpoint.startswith(source + '/git/blobs/'):
    content = next(data.encode() for data in s['source_content'].values() if blob(data.encode()) == endpoint.split('/')[-1])
    result = {'sha': blob(content), 'encoding': 'base64', 'content': base64.b64encode(content).decode()}
elif method == 'GET' and endpoint.startswith(target + '/git/commits/'):
    assert endpoint.endswith('/' + s['target'])
    result = {'tree': {'sha': s['target_tree']}}
elif method == 'GET' and endpoint.startswith(target + '/git/trees/'):
    assert endpoint.endswith('/' + s['target_tree'] + '?recursive=1')
    if mode == 'target-tree-fails':
        print('{"message":"Server Error"}')
        sys.exit(1)
    result = {'truncated': mode == 'target-tree-truncated', 'tree': s['trees'][s['target_tree']]}
elif method == 'GET' and endpoint.startswith(target + '/contents/'):
    path, _, query = endpoint[len(target + '/contents/'):].partition('?')
    assert query == 'ref=' + s['target']
    held = [entry for entry in s['trees'][s['target_tree']] if entry['path'] == path]
    if not held:
        print('{"message":"Not Found"}')
        sys.exit(1)
    result = {'sha': held[0]['sha']}
elif method == 'POST' and endpoint == target + '/git/blobs':
    data = base64.b64decode(body['content'])
    oid = blob(data)
    if mode == 'blob-mismatch': oid = '9' * 40
    s['blobs'][oid] = data.decode()
    result = {'sha': oid}
elif method == 'POST' and endpoint == target + '/git/trees':
    assert body['base_tree'] == s['target_tree']
    result = {'sha': sha(body)}
    s['trees'][result['sha']] = body['tree']
elif method == 'POST' and endpoint == target + '/git/commits':
    result = {'sha': sha(body)}
    s['commits'][result['sha']] = body
    if mode == 'source-moved': s['source'] = 'a' * 40
    if mode == 'target-moved': s['target'] = 'd' * 40
elif method == 'PATCH' and endpoint.startswith(target + '/git/refs/heads/'):
    assert unquote(endpoint.split('/git/refs/heads/')[1]) == s['branch']
    assert fields['force'] == 'false'
    if mode == 'patch-race': s['target'] = 'd' * 40
    candidate = s['commits'][fields['sha']]
    if candidate['parents'] != [s['target']]:
        error = True
        result = {'message': 'Update is not a fast forward'}
    else:
        s['target'] = fields['sha']
        s['target_tree'] = candidate['tree']
        result = ref(s['branch'], s['target'])
        if mode == 'patch-ref': result['ref'] = 'refs/heads/other'
        if mode == 'patch-sha': result['object']['sha'] = 'e' * 40
else:
    raise AssertionError((method, endpoint))
state.write_text(json.dumps(s))
print(result if isinstance(result, str) else json.dumps(result))
sys.exit(int(error))
'''


class WorkflowContract(unittest.TestCase):
    def test_only_target_jobs_share_the_target_lock(self):
        data = yaml.safe_load((ROOT / '.github/workflows/propagate-pr-templates.yml').read_text())
        self.assertNotIn('concurrency', data)
        self.assertNotIn('concurrency', data['jobs']['get-repos'])
        self.assertEqual(data['jobs']['propagate']['concurrency'], {
            'group': 'cratis-propagate-pr-templates-${{ matrix.repo }}', 'queue': 'max',
        })
        self.assertFalse(data['jobs']['propagate']['strategy']['fail-fast'])


@unittest.skipUnless(BASH and shutil.which('jq'), 'bash and jq are required')
class Propagate(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='propagate-fixture-')))
        stub = root / 'gh'
        stub.write_text(FAKE)
        stub.chmod(0o755)
        self.state_file = root / 'state.json'
        self.env = {**os.environ, 'PATH': f'{root}{os.pathsep}{os.environ["PATH"]}',
                    'FIXTURE_STATE': str(self.state_file), 'TARGET_REPO': 'Fixture', 'TMPDIR': str(root)}

    def fresh(self, mode=''):
        tree = 'f' * 40
        self.state_file.write_text(json.dumps({
            'branch': BRANCH, 'mode': mode, 'calls': [], 'source': CURRENT,
            'source_content': {OLD: 'old content\n', CURRENT: 'current content\n'},
            'target': TARGET, 'target_tree': tree, 'trees': {tree: []}, 'blobs': {}, 'commits': {},
        }))

    def run_script(self, result=0, event=CURRENT):
        execution = subprocess.run([BASH, str(SCRIPT)], cwd=ROOT, env={**self.env, 'GITHUB_SHA': event},
                                   text=True, capture_output=True)
        self.assertEqual(execution.returncode, result, execution.stdout + execution.stderr)
        self.state = json.loads(self.state_file.read_text())
        return execution.stdout + execution.stderr

    def patches(self):
        return [call for call in self.state['calls'] if call[0] == 'PATCH']

    def test_older_event_admitted_second_uses_immutable_current_source(self):
        self.fresh()
        self.run_script()
        updated = self.state['target']
        self.run_script(event=OLD)
        self.assertEqual(self.state['target'], updated)
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(set(self.state['blobs'].values()), {'current content\n'})
        tree_reads = [path for _, path, _, _ in self.state['calls'] if path.startswith('repos/Cratis/Workflows/git/trees/')]
        self.assertEqual(tree_reads, [f'repos/Cratis/Workflows/git/trees/{CURRENT}?recursive=1'] * 2)
        get_path = f'repos/Cratis/Fixture/git/ref/heads/{ENCODED}'
        self.assertEqual(sum(path == get_path for _, path, _, _ in self.state['calls']), 3)
        self.assertEqual(self.patches()[0][1], f'repos/Cratis/Fixture/git/refs/heads/{ENCODED}')
        self.assertEqual(self.patches()[0][2]['force'], 'false')

    def test_ref_mismatch_or_drift_never_retries_stale_source_or_overwrites_target(self):
        cases = {'wrong-ref': (0, TARGET), 'wrong-type': (0, TARGET), 'wrong-sha': (0, TARGET),
                 'failed-read': (0, TARGET), 'source-moved': (0, TARGET), 'target-moved': (0, ADVANCED),
                 'patch-race': (1, ADVANCED), 'patch-ref': (1, None), 'patch-sha': (1, None)}
        for mode, (count, tip) in cases.items():
            with self.subTest(mode=mode):
                self.fresh(mode)
                self.run_script(result=1)
                self.assertEqual(len(self.patches()), count)
                if count:
                    self.assertEqual(self.patches()[0][2]['force'], 'false')
                if tip:
                    self.assertEqual(self.state['target'], tip)
                else:
                    self.assertIn(self.state['target'], self.state['commits'])
                if mode.startswith('wrong') or mode == 'failed-read':
                    self.assertEqual(self.state['commits'], {})

    def test_a_truncated_target_tree_is_read_path_by_path_and_the_templates_are_still_written(self):
        self.fresh('target-tree-truncated')
        self.run_script()
        self.assertEqual(len(self.patches()), 1)
        self.assertEqual(set(self.state['blobs'].values()), {'current content\n'})

    def test_unreadable_source_blob_or_target_tree_or_mismatched_blob_writes_nothing(self):
        for mode in ['source-blob-fails', 'blob-mismatch', 'target-tree-fails']:
            with self.subTest(mode=mode):
                self.fresh(mode)
                self.run_script(result=1)
                self.assertEqual(self.patches(), [])
                self.assertEqual(self.state['commits'], {})
                self.assertEqual(self.state['target'], TARGET)


if __name__ == '__main__':
    unittest.main(verbosity=2)
