// Copyright (c) Cratis. All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { compareVersions, decodeBranch, deleteWithLease, parseTitle, planActions, run } from '../close-superseded-bump-pulls.mjs';

const repository = 'Cratis/Studio';
const options = { repository };
const bot = { login: 'github-actions[bot]', id: 41898282 };
const sha = 'a'.repeat(40);
const movedSha = 'b'.repeat(40);
const branch = 'align-versions/stage-4.1.0-scene-4.2.0-screenplay-4.3.0';
function pull(number, title, overrides = {}) {
    return { number, title, state: 'open', created_at: `2026-10-${String(number).padStart(2, '0')}T00:00:00Z`,
        base: { ref: 'main' }, head: { ref: `align-versions/bump-${number}`, repo: { full_name: repository } },
        user: { login: 'github-actions[bot]' }, labels: [], ...overrides };
}
const oldPull = () => pull(1, 'Bump Stage to 4.1.0');
const newPull = () => pull(2, 'Bump Stage to 4.2.0');

function fakeApi(pulls, failure) {
    for (const item of pulls) {
        item.head.sha ??= item.number === 1 ? sha : 'c'.repeat(40);
        item.merged ??= false;
        item.merged_at ??= null;
    }
    const writes = [];
    const comments = new Map();
    const events = new Map();
    const refs = new Map(pulls.map(item => [item.head.ref, item.head.sha]));
    const check = method => { if (method === failure) throw new Error(`API failure: ${method}`); };
    return { writes, comments, refs, events,
        async listPulls(state, ref) {
            check('listPulls');
            assert.equal(state, 'open');
            return structuredClone(pulls.filter(item => item.state === state && (!ref || item.head.ref === ref)));
        },
        *pullPages(state, ref) {
            assert.equal(state, 'closed');
            assert.ok(ref);
            yield* structuredClone(pulls.filter(item => item.state === state && item.head.ref === ref));
        },
        async listBranchHeads(prefixes) {
            return [...refs].filter(([ref]) => prefixes.some(prefix => ref.startsWith(prefix)))
                .map(([ref, sha]) => ({ ref, sha }));
        },
        async getPull(number) { check('getPull'); return structuredClone(pulls.find(item => item.number === number)); },
        async listComments(number) { check('listComments'); return comments.get(number) ?? []; },
        async listEvents(number) { check('listEvents'); return events.get(number) ?? []; },
        async comment(number, body) {
            check('comment'); writes.push(['comment', number, body.split('\n')[0]]);
            comments.set(number, [...(comments.get(number) ?? []), { body, user: bot, created_at: '2026-10-31T00:00:00Z' }]);
        },
        async close(number) {
            check('close'); writes.push(['close', number]);
            const item = pulls.find(item => item.number === number);
            item.state = 'closed';
            item.closed_at = '2026-10-31T00:00:01Z';
            events.set(number, [{ event: 'closed', actor: bot, created_at: item.closed_at }]);
        },
        async deleteBranch(ref, expected) {
            check('deleteBranch');
            if (!refs.has(ref)) return 'absent';
            if (refs.get(ref) !== expected) return 'changed';
            writes.push(['deleteBranch', ref]);
            refs.delete(ref);
            return 'deleted';
        },
    };
}

test('parses single, from/to, multi-dependency and real Cratis titles', () => {
    for (const [title, expected] of [
        ['Bump Arc to 19.1 and Chronicle to 19.2', { arc: '19.1', chronicle: '19.2' }],
        ['Bump Arc from 19.0.0 to 19.1.0 and Chronicle to 19.2.0', { arc: '19.1.0', chronicle: '19.2.0' }],
        ['Bump Cratis Screenplay to 4.128.0', { screenplay: '4.128.0' }],
        ['Bump the Stage images and packages to 4.177.2', { stage: '4.177.2' }],
        ['Bump @cratis/arc from 1.0.0 to 2.0.0-rc.2+build.1', { '@cratis/arc': '2.0.0-rc.2+build.1' }],
    ]) assert.deepEqual(parseTitle(title), expected, title);
});

test('rejects ambiguous or non-version titles rather than partially matching', () => {
    for (const title of ['Update Stage to 4.1.0', 'Bump Stage to latest', 'Bump Stage to 01.0.0',
        'Bump Stage to 4.1.0-01', 'Bump Arc to 1.0.0 and Arc to 2.0.0',
        'Bump Arc to 1.0.0 and Chronicle to latest', 'Bump Stage to 4.177.2 (extra changes)']) {
        assert.equal(parseTitle(title), null, title);
    }
});

test('decodes align-versions branches and shares dependency names with title parsing', () => {
    assert.deepEqual(decodeBranch(branch), { stage: '4.1.0', scene: '4.2.0', screenplay: '4.3.0' });
    assert.deepEqual(decodeBranch('align-versions/stage-4.1.0-rc.1-scene-4.2.0-screenplay-4.3.0'),
        { stage: '4.1.0-rc.1', scene: '4.2.0', screenplay: '4.3.0' });
    assert.equal(decodeBranch('other/' + branch), null);
    assert.equal(decodeBranch('align-versions/stage-latest-scene-1.0-screenplay-1.0'), null);
    const newer = pull(2, 'Align versions', { head: { ref: branch, repo: { full_name: repository } } });
    assert.equal(planActions([pull(1, 'Bump Cratis Screenplay to 4.2.0'), newer], options).length, 1);
});

test('compares numeric SemVer, shorthand, prereleases and build metadata', () => {
    for (const [a, b, expected] of [
        ['19.10.0', '19.2.0', 1], ['19.1', '19.1.0', 0], ['4', '4.0.0', 0],
        ['1.0.0-rc.10', '1.0.0-rc.2', 1], ['1.0.0', '1.0.0-rc.1', 1],
        ['1.0.0-1', '1.0.0-alpha', -1], ['1.0.0-alpha', '1.0.0-alpha.1', -1],
        ['1.0.0-alpha-beta', '1.0.0-alpha', 1], ['1.0.0+first', '1.0.0+second', 0],
        ['9007199254740993.0.0', '9007199254740992.0.0', 1],
    ]) assert.equal(compareVersions(a, b), expected, `${a} vs ${b}`);
    assert.throws(() => compareVersions('invalid', '1.0.0'), /Invalid version/);
});

test('requires a newer superset, no downgrades and at least one higher version', () => {
    const older = pull(1, 'Bump Arc to 19.1 and Chronicle to 19.2');
    for (const [title, count] of [
        ['Bump Arc to 19.2 and Chronicle to 19.2', 1],
        ['Bump Arc to 19.1 and Chronicle to 19.2 and Stage to 4.1.0', 0],
        ['Bump Arc to 19.1 and Chronicle to 19.3 and Stage to 4.1.0', 1],
        ['Bump Arc to 19.2', 0], ['Bump Arc to 19.2 and Chronicle to 19.1', 0],
        ['Bump Arc to 19.1.0 and Chronicle to 19.2.0', 0],
    ]) assert.equal(planActions([older, pull(2, title)], options).length, count, title);
    assert.equal(planActions([oldPull(), { ...newPull(), base: { ref: 'release' } }], options).length, 0);
    assert.equal(planActions([oldPull(), { ...newPull(), created_at: oldPull().created_at }], options).length, 0);
    assert.equal(planActions([oldPull(), { ...newPull(), created_at: 'invalid' }], options).length, 0);
});

test('retains the newest replacement, never itself, and ignores closed, keep-open and Dependabot PRs', () => {
    const actions = planActions([oldPull(), newPull(), pull(3, 'Bump Stage to 4.3.0')], options);
    assert.deepEqual(actions.map(({ number, supersededBy }) => [number, supersededBy]), [[2, 3], [1, 3]]);
    assert.equal(planActions([newPull()], options).length, 0);
    for (const overrides of [{ state: 'closed' }, { labels: [{ name: 'keep-open' }] },
        { user: { login: 'dependabot[bot]' } }, { user: { login: 'dependabot' } }]) {
        assert.equal(planActions([{ ...oldPull(), ...overrides }, newPull()], options).length, 0);
    }
    assert.equal(planActions([oldPull(), { ...newPull(), user: { login: 'dependabot[bot]' } }], options).length, 0);
});

test('unlisted human authors get an idempotent comment only, even on a matching prefix', async () => {
    const human = { ...oldPull(), user: { login: 'human' }, head: { ref: branch, repo: { full_name: repository } } };
    const replacement = pull(2, 'Align versions', {
        head: { ref: branch.replace('stage-4.1.0', 'stage-4.2.0'), repo: { full_name: repository } },
    });
    const api = fakeApi([human, replacement]);
    await run({ api, ...options, log() {} });
    await run({ api, ...options, log() {} });
    assert.deepEqual(api.writes, [['comment', 1, 'Superseded by #2']]);
    assert.equal(human.state, 'open');
});

test('closes configured bot/PAT authors and deletes only same-repo prefixed branches', async () => {
    for (const [ref, repo, deleteExpected] of [
        ['align-versions/old', repository, true], ['automation/old', repository, false],
        ['align-versions/old', 'someone/fork', false], ['align-versions/old', null, false],
    ]) {
        const older = { ...oldPull(), user: { login: 'service-account' },
            head: { ref, repo: repo ? { full_name: repo } : null } };
        const api = fakeApi([older, newPull()]);
        await run({ api, ...options, authors: 'github-actions[bot] service-account', log() {} });
        assert.deepEqual(api.writes, [['comment', 1, 'Superseded by #2'],
            ...(deleteExpected ? [['close', 1], ['deleteBranch', ref]] : [])]);
        assert.equal(older.state, deleteExpected ? 'closed' : 'open');
    }
    const older = { ...oldPull(), head: { ref: 'custom/bump', repo: { full_name: repository } } };
    const newer = { ...newPull(), head: { ref: 'custom/next', repo: { full_name: repository } } };
    assert.equal(planActions([older, newer], { ...options, branchPrefixes: 'other/ custom/' })[0].deleteBranch, 'custom/bump');
});

test('untrusted replacements trigger no actions, including stranger forks with crafted higher titles', async () => {
    for (const overrides of [
        { user: { login: 'stranger' }, head: { ref: 'align-versions/crafted', repo: { full_name: 'stranger/fork' } } },
        { user: { login: 'stranger' } },
        { head: { ref: 'align-versions/crafted', repo: { full_name: 'stranger/fork' } } },
        { head: { ref: 'untrusted/crafted', repo: { full_name: repository } } },
        { head: { ref: 'align-versions/crafted', repo: null } },
    ]) {
        const api = fakeApi([oldPull(), pull(2, 'Bump Stage to 99.0.0', overrides)]);
        assert.deepEqual(await run({ api, ...options, log() {} }), []);
        assert.deepEqual(api.writes, []);
    }
});

test('allowed authors on non-prefix branches receive only one comment from a trusted replacement', async () => {
    const older = { ...oldPull(), head: { ref: 'manual/bump', repo: { full_name: repository } } };
    const api = fakeApi([older, newPull()]);
    await run({ api, ...options, log() {} });
    await run({ api, ...options, log() {} });
    assert.deepEqual(api.writes, [['comment', 1, 'Superseded by #2']]);
    assert.equal(older.state, 'open');
});

test('empty or whitespace-only prefixes authorize no replacements or closures', async () => {
    for (const branchPrefixes of ['', '   ']) {
        const older = oldPull();
        const api = fakeApi([older, newPull()]);
        assert.deepEqual(await run({ api, ...options, branchPrefixes, log() {} }), []);
        assert.deepEqual(api.writes, []);
        assert.equal(older.state, 'open');
    }
});

test('dry-run logs the plan and makes no writes', async () => {
    const api = fakeApi([oldPull(), newPull()]);
    const logs = [];
    const actions = await run({ api, ...options, dryRun: true, log: line => logs.push(JSON.parse(line)) });
    assert.deepEqual(api.writes, []);
    assert.deepEqual(logs, actions);
    assert.equal(actions[0].number, 1);
    assert.equal(actions[0].comment, true);
});

test('every API failure propagates without continuing to later writes', async () => {
    for (const failure of ['listPulls', 'listComments', 'getPull', 'comment', 'close', 'deleteBranch']) {
        const older = { ...oldPull(), head: { ref: 'align-versions/old', repo: { full_name: repository } } };
        const api = fakeApi([older, newPull()], failure);
        await assert.rejects(run({ api, ...options, log() {} }), new RegExp(`API failure: ${failure}`));
        const count = { listPulls: 0, listComments: 0, getPull: 0, comment: 0, close: 1, deleteBranch: 2 }[failure];
        assert.equal(api.writes.length, count);
    }
});


test('changed eligibility after the receipt prevents closing or deleting', async () => {
    for (const change of [
        older => { older.head.sha = movedSha; },
        older => { older.labels.push({ name: 'keep-open' }); },
        (_, newer) => { newer.state = 'closed'; },
    ]) {
        const older = oldPull();
        const newer = newPull();
        const api = fakeApi([older, newer]);
        const comment = api.comment;
        api.comment = async (...args) => { await comment(...args); change(older, newer); };
        await run({ api, ...options, log() {} });
        assert.deepEqual(api.writes, [['comment', 1, 'Superseded by #2']]);
        assert.equal(older.state, 'open');
        assert.equal(api.refs.get(older.head.ref), sha);
    }
});

test('retries a transient close failure without writing a second receipt', async () => {
    const older = oldPull();
    const api = fakeApi([older, newPull()]);
    const close = api.close;
    api.close = async () => { throw new Error('Temporary close failure'); };
    await assert.rejects(run({ api, ...options, log() {} }), /Temporary close failure/);
    assert.deepEqual(api.writes, [['comment', 1, 'Superseded by #2']]);
    assert.equal(older.state, 'open');
    api.close = close;
    await run({ api, ...options, log() {} });
    assert.deepEqual(api.writes, [['comment', 1, 'Superseded by #2'], ['close', 1], ['deleteBranch', older.head.ref]]);
    assert.equal(api.refs.has(older.head.ref), false);
});

test('recovers only the exact head and replacement after a close interrupted before deletion', async () => {
    for (const condition of ['unchanged', 'replacement-merged', 'forged', 'reopened', 'reclosed', 'reused', 'reused-same-head', 'replacement', 'closed-by-other', 'ambiguous', 'unmarked']) {
        const older = oldPull();
        const newer = newPull();
        const api = fakeApi([older, newer], 'deleteBranch');
        await assert.rejects(run({ api, ...options, log() {} }), /API failure: deleteBranch/);
        assert.equal(older.state, 'closed');
        const [receipt] = api.comments.get(1);
        switch (condition) {
            case 'replacement-merged': newer.state = 'closed'; newer.merged = true; newer.merged_at = older.closed_at; break;
            case 'forged': api.comments.set(1, [{ ...receipt, user: { ...bot, id: 42 } }]); break;
            case 'reopened': older.state = 'open'; break;
            case 'reclosed': api.events.get(1).push({ event: 'reopened', created_at: '2026-10-31T00:00:02Z' }); break;
            case 'reused': api.refs.set(older.head.ref, movedSha); break;
            case 'reused-same-head':
                api.events.get(1).push({ event: 'head_ref_deleted', created_at: '2026-10-31T00:00:02Z' });
                break;
            case 'replacement': newer.head.sha = movedSha; break;
            case 'closed-by-other': api.events.get(1)[0].actor = { ...bot, id: 42 }; break;
            case 'ambiguous': api.comments.set(1, [receipt, receipt]); break;
            case 'unmarked': api.comments.delete(1); break;
        }
        api.deleteBranch = async (ref, expected) => {
            if (!api.refs.has(ref)) return 'absent';
            if (api.refs.get(ref) !== expected) return 'changed';
            api.writes.push(['deleteBranch', ref]);
            api.refs.delete(ref);
            return 'deleted';
        };
        await run({ api, ...options, log() {} });
        const listComments = api.listComments;
        api.listComments = async number => {
            if (!api.refs.has(older.head.ref)) assert.notEqual(number, 1, 'deleted branches must not be revisited');
            return listComments(number);
        };
        await run({ api, ...options, log() {} });
        const recovered = ['unchanged', 'replacement-merged'].includes(condition);
        assert.deepEqual(api.writes, [['comment', 1, 'Superseded by #2'], ['close', 1],
            ...(recovered ? [['deleteBranch', older.head.ref]] : [])], condition);
        assert.equal(api.refs.has(older.head.ref), !recovered, condition);
    }
});

test('GitHub adapter reads large pages and scopes recovery to surviving prefixes and exact heads', () => {
    const root = mkdtempSync(join(tmpdir(), 'bump-api-fixture-'));
    try {
        const older = { ...oldPull(), state: 'closed', merged_at: null };
        older.head.sha = sha;
        const closedPage = [older, ...Array.from({ length: 24 }, (_, index) => ({
            ...older, number: index + 10, merged_at: older.created_at,
        }))];
        const moduleUrl = new URL('../close-superseded-bump-pulls.mjs', import.meta.url).href;
        const commands = `
            import assert from 'node:assert/strict';
            import { existsSync, writeFileSync } from 'node:fs';
            const processed = ${JSON.stringify(join(root, 'candidate-read'))};
            const [command, methodOption, method, path, jqOption, jq] = process.argv.slice(2);
            assert.equal(command, 'api');
            assert.equal(methodOption, '--method');
            assert.equal(method, 'GET');
            assert.equal(jqOption, '--jq');
            const { pathname, searchParams } = new URL(path, 'https://example.invalid');
            const base = '/repos/${repository}/';
            const branch = ${JSON.stringify(older.head.ref)};
            let response;
            if (pathname === base + 'pulls') {
                const state = searchParams.get('state');
                const page = searchParams.get('page');
                assert.equal(searchParams.get('per_page'), '25');
                assert.ok(jq.includes('.head.ref') && !jq.includes('body'));
                if (state === 'open') {
                    assert.ok(!searchParams.has('head'));
                    assert.equal(page, '1');
                    response = [];
                } else {
                    assert.equal(state, 'closed');
                    assert.equal(searchParams.get('head'), 'Cratis:' + branch);
                    if (page === '1') {
                        // Even an unexpectedly large result must fit the explicit page buffer.
                        response = ${JSON.stringify(closedPage)}.map(pull => ({ ...pull, body: 'x'.repeat(82 * 1024) }));
                    } else {
                        assert.equal(page, '2');
                        assert.ok(existsSync(processed), 'recovery must process candidates before fetching the next page');
                        response = [];
                    }
                }
            } else if (pathname === base + 'git/matching-refs/heads/align-versions/') {
                assert.ok(jq.includes('.object.sha'));
                response = [{ ref: 'refs/heads/' + branch, sha: '${sha}' },
                    { ref: 'refs/heads/unrelated/branch', sha: '${sha}' }];
            } else if (pathname === base + 'issues/1/comments') {
                writeFileSync(processed, '');
                response = [];
            } else {
                throw new Error('Unexpected endpoint: ' + path);
            }
            console.log(JSON.stringify(response));
        `;
        writeFileSync(join(root, 'gh'), `#!${process.execPath}\n${commands}`, { mode: 0o755 });
        const program = `import { githubApi, run } from ${JSON.stringify(moduleUrl)};
            const repository = ${JSON.stringify(repository)};
            await run({ api: githubApi(repository), repository, dryRun: true, log() {} });`;
        execFileSync(process.execPath, ['--input-type=module', '-e', program], {
            env: { PATH: `${root}:${process.env.PATH}` }, encoding: 'utf8',
        });
    } finally {
        rmSync(root, { recursive: true, force: true });
    }
});

test('leased deletion preserves a branch advanced after inspection', () => {
    const remote = mkdtempSync(join(tmpdir(), 'bump-receive-fixture-'));
    try {
        const git = (...args) => execFileSync('git', args, { cwd: remote, encoding: 'utf8' }).trim();
        git('init', '--bare', '--template=');
        git('config', 'user.name', 'Fixture');
        git('config', 'user.email', 'fixture@example.invalid');
        const tree = git('write-tree');
        const old = git('commit-tree', tree, '-m', 'Old');
        const next = git('commit-tree', tree, '-p', old, '-m', 'New');
        const ref = 'refs/heads/align-versions/old';
        git('update-ref', ref, old);
        git('update-ref', 'refs/heads/align-versions/other', old);
        git('update-ref', 'refs/heads/fixture-anchor', next);
        git('config', 'core.hooksPath', remote);
        writeFileSync(join(remote, 'pre-receive'), `#!/bin/sh\ngit update-ref ${ref} ${next} ${old}\n`, { mode: 0o755 });
        assert.equal(deleteWithLease(remote, 'align-versions/old', old), 'changed');
        assert.equal(git('rev-parse', ref), next);
        rmSync(join(remote, 'pre-receive'));
        assert.equal(deleteWithLease(remote, 'align-versions/old', next), 'deleted');
        assert.equal(deleteWithLease(remote, 'align-versions/old', next), 'absent');
        assert.equal(git('rev-parse', 'refs/heads/align-versions/other'), old);
    } finally {
        rmSync(remote, { recursive: true, force: true });
    }
});
