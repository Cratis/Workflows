// Copyright (c) Cratis. All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.

import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { delimiter, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { discover, gitClient, githubApi, planUpdate, renderBody, summarize, supersededManualPrs, updateConsumer } from '../update-ai-corpus-consumers.mjs';

const fixture = JSON.parse(readFileSync(new URL('fixtures/update-ai-corpus-consumers/consumers.json', import.meta.url), 'utf8'));
const version = '3.10.0';
const sha = 'a'.repeat(40);
const appSlug = 'cratis-automation';
const login = `${appSlug}[bot]`;
const id = 42;
const email = `${id}+${login}@users.noreply.github.com`;
const managed = '.cratis/ai.manifest.json';
const newBranch = 'cratis/ai-corpus-update';
const updateRef = `refs/heads/${newBranch}`;
const endpoint = 'repos/Cratis/Vendored';
const oldManifest = {
    SourceRevision: 'b'.repeat(40),
    Integrations: [{ Path: '.github/copilot-instructions.md' }, { Path: '.harness/skills', IsDirectory: true }],
    McpServers: [{ Path: '.mcp.json' }],
};
const delivery = 'pull-request';
const common = { delivery, version, manifestBefore: oldManifest, diffVsDefault: [managed] };
const pull = { number: 21 };

function discoveryApi() {
    return githubApi((program, args) => {
        assert.equal(program, 'gh');
        assert.deepEqual(args, ['api', '--paginate', '--slurp', 'orgs/Cratis/repos?per_page=100&type=public']);
        return { status: 0, stdout: JSON.stringify(fixture.pages) };
    });
}

const readFixture = (repo, ref, path) => {
    assert.equal(ref, fixture.pages.flat().find(entry => entry.name === repo).default_branch);
    assert.ok(!['Archived', 'AI'].includes(repo));
    return path === '.cratis/ai.json' ? fixture.config[repo] ?? null : repo === 'Subscription' ? null : '{}';
};

test('discovers a vendored consumer on a later page, excludes other repos, and reports ineligible configurations', async () => {
    const result = await discover(discoveryApi().repos(), readFixture);
    assert.deepEqual(result.matrix, [
        { repo: 'Vendored', defaultBranch: 'next', delivery: 'pull-request' },
        { repo: 'Train', defaultBranch: 'main', delivery: 'release-candidate' },
    ]);
    assert.deepEqual(Object.fromEntries(result.skipped.map(({ repo, reason }) => [repo, reason])), {
        Subscription: 'skipped:subscription', Invalid: 'failed:invalid-ai-json',
        OptOut: 'skipped:opted-out', UnknownDelivery: 'failed:unknown-delivery',
    });
    assert.deepEqual(await discover(discoveryApi().repos(), readFixture, ['Train']), { matrix: [result.matrix[1]], skipped: [] });
});

const publicRepo = { name: 'PublicConsumer', default_branch: 'main', visibility: 'public', private: false };
const privateRepo = { name: 'PrivateConsumer', default_branch: 'next', visibility: 'private', private: true };
const unverifiedRepos = [privateRepo,
    { ...publicRepo, name: 'InternalConsumer', visibility: 'internal' },
    { ...publicRepo, name: 'MissingVisibility', visibility: undefined },
    { ...publicRepo, name: 'MissingPrivateFlag', private: undefined },
    { ...publicRepo, name: 'ConflictingVisibility', private: true },
];

function discoveryRun(t, listing, type) {
    const root = mkdtempSync(join(tmpdir(), 'workflows-corpus-discovery-'));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const report = join(root, 'discovery.json');
    const requests = join(root, 'requests');
    writeFileSync(requests, '');
    const script = fileURLToPath(new URL('../update-ai-corpus-consumers.mjs', import.meta.url));
    writeFileSync(join(root, 'gh'), `#!/usr/bin/env node\n` + `
        const assert = require('node:assert/strict');
        const args = process.argv.slice(2);
        if (args.includes('--paginate')) {
            assert.deepEqual(args, ['api', '--paginate', '--slurp', 'orgs/Cratis/repos?per_page=100&type=${type}']);
            console.log(JSON.stringify([${JSON.stringify(listing)}]));
        } else {
            const repo = /^repos\\/Cratis\\/([^/]+)\\/contents\\//.exec(args[1])[1];
            require('node:fs').appendFileSync(${JSON.stringify(requests)}, repo + '\\n');
            console.log(JSON.stringify({ type: 'file', encoding: 'base64', content: 'e30=' }));
        }
    `, { mode: 0o700 });
    function run(operation, settings, output) {
        const input = join(root, `${operation}-input.json`);
        writeFileSync(input, JSON.stringify(settings));
        return spawnSync(process.execPath, [script, operation, '--json-in', input, '--json-out', output], {
            encoding: 'utf8', env: { ...process.env, PATH: `${root}${delimiter}${process.env.PATH}` },
        });
    }
    return settings => {
        const discovery = run('discover', settings, report);
        assert.equal(discovery.status, 0, discovery.stderr);
        const contents = readFileSync(report, 'utf8');
        const { matrix } = JSON.parse(contents);
        const directory = join(root, 'results');
        mkdirSync(directory);
        const artifacts = matrix.map(({ repo }) => `ai-corpus-update-${repo}`);
        for (const [index, name] of artifacts.entries()) {
            mkdirSync(join(directory, name));
            writeFileSync(join(directory, name, 'result.json'), JSON.stringify({ repo: matrix[index].repo, action: 'noop' }));
        }
        const summaryPath = join(root, 'summary.json');
        const summary = run('summarize', { discovery: report, directory }, summaryPath);
        return { matrix, artifacts, contents, summary: summary.status, output: readFileSync(summaryPath, 'utf8'),
            logs: discovery.stdout + discovery.stderr + summary.stdout + summary.stderr,
            readRepos: [...new Set(readFileSync(requests, 'utf8').split('\n').filter(Boolean))] };
    };
}

for (const { label, listing, type, settings, expected, summary } of [
    { label: 'protects the default even if the listing contains non-public records', listing: [publicRepo, ...unverifiedRepos],
        type: 'public', settings: {}, expected: [publicRepo], summary: 0 },
    { label: 'refuses an explicit private name absent from the public listing', listing: [publicRepo],
        type: 'public', settings: { only: [privateRepo.name], includePrivate: false }, expected: [], summary: 1 },
    { label: 'includes private consumers only on opt-in', listing: [publicRepo, privateRepo],
        type: 'all', settings: { includePrivate: true }, expected: [publicRepo, privateRepo], summary: 0 },
]) {
    test(`discovery ${label}`, t => {
        const result = discoveryRun(t, listing, type)(settings);
        assert.deepEqual(result.matrix.map(row => row.repo), expected.map(repo => repo.name));
        assert.deepEqual(result.artifacts, expected.map(repo => `ai-corpus-update-${repo.name}`));
        assert.deepEqual(result.readRepos, expected.map(repo => repo.name));
        assert.equal(result.summary, summary);
        if (summary === 1) assert.match(JSON.parse(result.output).markdown, /not verified as public: 1\b/);
        for (const { name } of unverifiedRepos.filter(repo => !expected.includes(repo))) {
            assert.ok(![result.contents, result.output, result.logs].some(text => text.includes(name)));
        }
    });
}

test('plans comment-only train delivery and keeps an update waiting if no train is open', () => {
    const state = { ...common, delivery: 'release-candidate' };
    assert.equal(planUpdate(state).action, 'await-train');
    assert.equal(planUpdate({ ...state, openTrainPr: { number: 42 } }).action, 'comment-train');
});

test('refreshes older App work, reconciles the same release, and skips newer proven releases', () => {
    assert.equal(planUpdate({ ...common, existingBotPr: pull, branchVersion: '3.9.9' }).action, 'refresh');
    assert.equal(planUpdate({ ...common, existingBotPr: pull, branchVersion: version }).action, 'reconcile-pr');
    for (const branchVersion of ['3.10.1', '3.11.0']) {
        assert.equal(planUpdate({ ...common, existingBotPr: pull, branchVersion }).action, 'skip-newer-pr');
    }
});

test('with no diff, closes only a stale App PR and otherwise does nothing', () => {
    assert.equal(planUpdate({ ...common, diffVsDefault: [] }).action, 'noop');
    assert.equal(planUpdate({ ...common, diffVsDefault: [], existingBotPr: pull }).action, 'close-noop');
});

test('admits managed integration changes and MCP files but rejects unrelated paths', () => {
    const manifestAfter = { Integrations: [{ Path: '.next/instructions.md' }] };
    const state = { ...common, manifestAfter };
    for (const path of ['.cratis/ai.json', '.cratis/ai/hooks/entry.mjs', managed, '.harness/skills/name/SKILL.md',
        '.github/copilot-instructions.md', '.next/instructions.md', '.mcp.json']) {
        assert.equal(planUpdate({ ...state, diffVsDefault: [path] }).action, 'open');
    }
    for (const path of ['README.md', '.harness/skills-other/SKILL.md', '.github/workflows/ci.yml']) {
        assert.equal(planUpdate({ ...state, diffVsDefault: [managed, path] }).action, 'fail-unmanaged-paths');
    }
});

test('renders a release-note-only body with an absolute release link and optional hooks impact', () => {
    const body = renderBody({ version });
    const hooksBody = renderBody({ version, hooksChanged: true });
    assert.deepEqual([...hooksBody.matchAll(/^## (.+)$/gm)].map(match => match[1]), ['Changed']);
    assert.deepEqual([...body.matchAll(/\]\(([^)]+)\)/g)].map(match => match[1]), [`https://github.com/Cratis/AI/releases/tag/v${version}`]);
    assert.doesNotMatch(body, /\.cratis\/ai\/hooks/);
    assert.match(hooksBody, /\.cratis\/ai\/hooks/);
    assert.doesNotMatch(hooksBody, /\b(?:Closes|Fixes|Refs) #|\[(?:skip ci|ci skip|no ci|skip actions)\]/i);
});

test('only supersedes a manual corpus-only PR with a proven ancestor revision', async () => {
    const manual = { number: 5, state: 'open', title: 'Update the Cratis AI corpus', branch: 'chore/update-ai-corpus-5', paths: [managed], revision: sha };
    const candidates = [manual, { ...manual, number: 6, paths: [managed, 'README.md'] },
        { ...manual, number: 7, revision: 'c'.repeat(40) }, { ...manual, number: 8, title: 'Another title' },
        { ...manual, number: 9, bot: true }, { ...manual, number: 10, branch: 'other' }];
    const replacement = 'https://github.com/Cratis/Vendored/pull/31';
    const matches = await supersededManualPrs(candidates, revision => revision === sha, [oldManifest], replacement);
    assert.deepEqual(matches.map(match => match.number), [5]);
    assert.ok(matches[0].comment.includes(replacement));
});

test('reports successful, failed, and missing results, and exits nonzero on any failure', () => {
    const success = { repo: 'One', action: 'open', pr: 'https://github.com/Cratis/One/pull/14' };
    const results = [success, { repo: 'Two', action: 'fail-update', reason: 'Corpus file was modified' }];
    const report = summarize(results, ['One', 'Two', 'Three']);
    assert.equal(report.exitCode, 1);
    assert.match(report.markdown, /One.*https:\/\/github.com\/Cratis\/One\/pull\/14/);
    assert.match(report.markdown, /Two.*Corpus file was modified/);
    assert.match(report.markdown, /Three.*fail-missing-result/);
    assert.equal(summarize([success], ['One']).exitCode, 0);
});

function localConsumer(t, { mode = delivery, pulls = [], seed = () => {} } = {}) {
    const root = mkdtempSync(join(tmpdir(), 'workflows-corpus-spec-'));
    t.after(() => rmSync(root, { recursive: true, force: true }));
    const origin = join(root, 'origin');
    const consumer = join(root, 'consumer');
    const exec = (path, ...args) => execFileSync('git', ['-C', path, '-c', 'core.hooksPath=/dev/null', ...args], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] }).trim();
    const git = (...args) => exec(consumer, ...args);
    const file = (path, value) => writeFileSync(join(consumer, path), JSON.stringify(value));
    exec(root, 'init', '--bare', '--initial-branch=main', origin);
    exec(root, 'clone', origin, consumer);
    git('config', 'user.name', 'Fixture Maintainer');
    git('config', 'user.email', 'maintainer@example.test');
    mkdirSync(join(consumer, '.cratis'));
    file('.cratis/ai.json', { corpusUpdates: { delivery: mode } });
    file(managed, oldManifest);
    seed(consumer);
    git('add', '--all');
    git('commit', '-m', 'Default branch');
    git('push', 'origin', 'main');
    const base = git('rev-parse', 'HEAD');
    const pushBranch = (name, changes = () => {}, message = 'Fixture branch') => {
        git('switch', '--create', name, 'main');
        changes();
        git('add', '--all');
        git('commit', '--allow-empty', '-m', message);
        git('push', 'origin', name);
        const head = git('rev-parse', 'HEAD');
        git('switch', 'main');
        git('branch', '-D', name);
        return head;
    };
    const writes = [];
    const activities = [];
    const record = (after, before = null, actor = id) => {
        activities.unshift({ ref: updateRef, activity_type: before ? 'push' : 'branch_creation',
            actor: { id: actor }, after, before: before ?? '0'.repeat(40) });
    };
    const client = gitClient(consumer);
    const push = client.push;
    client.push = before => {
        const status = push(before);
        const after = git('rev-parse', 'HEAD');
        if (status === 0 && after !== before) record(after, before);
        return status;
    };
    const input = { repo: 'Vendored', defaultBranch: 'main', delivery: mode, version, sha, appSlug, apply: false, closeSuperseded: false };
    const dependencies = {
        git: client,
        sourceGit: { try: args => args.at(-1) === sha ? 0 : 1 },
        runUpdate: () => { file(managed, { ...oldManifest, SourceRevision: sha }); return { status: 0 }; },
        api: {
            get(path) {
                if (path.startsWith('users/')) return { login, id, type: 'Bot' };
                if (path === endpoint) return { full_name: 'Cratis/Vendored', default_branch: 'main' };
                const found = pulls.find(item => path === `${endpoint}/pulls/${item.number}`);
                assert.ok(found, path);
                return found;
            },
            pages(path) {
                if (path.endsWith('/comments')) return [];
                if (path === `${endpoint}/activity?ref=${encodeURIComponent(updateRef)}&direction=desc`) return activities;
                assert.equal(path, `${endpoint}/pulls?state=open`);
                return pulls;
            },
            send(method, path, data) { writes.push({ method, path, data }); return { number: 31 }; },
        },
    };
    return { git, file, input, dependencies, writes, base, pushBranch, origin, consumer, exec, record };
}

function trackManualPr(fixture, pulls) {
    const head = fixture.pushBranch('chore/update-ai-corpus-25', () => fixture.file(managed, { ...oldManifest, SourceRevision: sha }));
    fixture.exec(fixture.origin, 'update-ref', 'refs/pull/25/head', head);
    pulls.push({ number: 25, title: 'Update the Cratis AI corpus', state: 'open', user: { id: 77 },
        head: { sha: head, ref: 'chore/update-ai-corpus-25', repo: { full_name: 'Cratis/Vendored' } },
        base: { ref: 'main', sha: fixture.base } });
}

function remoteExists(fixture, branch) {
    return Boolean(fixture.git('ls-remote', 'origin', `refs/heads/${branch}`));
}

test('dry run prepares the exact diff and lists superseded manual PRs without even attempting a write', async t => {
    const pulls = [];
    const fixture = localConsumer(t, { pulls });
    trackManualPr(fixture, pulls);
    fixture.dependencies.git.push = () => assert.fail('Unexpected push');
    const result = await updateConsumer({ ...fixture.input, closeSuperseded: true }, fixture.dependencies);
    assert.equal(result.action, 'open', result.reason);
    assert.deepEqual(result.superseded, [25]);
    assert.match(result.body, /v3\.10\.0/);
    assert.ok(result.diffStat.includes(managed));
    assert.equal(remoteExists(fixture, newBranch), false);
    assert.deepEqual(fixture.writes, []);
});

for (const closeSuperseded of [false, true]) {
    test(`apply uses the dedicated App branch and closes qualifying manual PRs only when opted in (${closeSuperseded})`, async t => {
        const pulls = [];
        const fixture = localConsumer(t, { pulls });
        trackManualPr(fixture, pulls);
        const result = await updateConsumer({ ...fixture.input, apply: true, closeSuperseded }, fixture.dependencies);
        assert.equal(result.action, 'open', result.reason);
        assert.equal(result.pr, 'https://github.com/Cratis/Vendored/pull/31');
        assert.equal(fixture.exec(fixture.origin, 'log', '-1', '--format=%ae', newBranch), email);
        assert.match(fixture.exec(fixture.origin, 'log', '-1', '--format=%B', newBranch), /Cratis-AI-Release: v3\.10\.0/);
        assert.deepEqual(fixture.writes.map(({ method, path }) => [method, path]), [
            ['POST', `${endpoint}/pulls`], ['POST', `${endpoint}/issues/31/labels`],
            ...(closeSuperseded ? [['POST', `${endpoint}/issues/25/comments`], ['PATCH', `${endpoint}/pulls/25`]] : []),
        ]);
        assert.deepEqual(fixture.writes[1].data.labels, ['no-release']);
        assert.equal(remoteExists(fixture, 'chore/update-ai-corpus-25'), true);
        assert.equal(fixture.exec(fixture.origin, 'rev-parse', 'main'), fixture.base);
    });
}

test('train delivery publishes the App branch and writes only a marker comment to the train', async t => {
    const train = { number: 15, state: 'open', user: { id: 77 }, base: { ref: 'main' },
        head: { ref: 'train/today', sha: 'c'.repeat(40), repo: { full_name: 'Cratis/Vendored' } } };
    const fixture = localConsumer(t, { mode: 'release-candidate', pulls: [train] });
    train.head.sha = fixture.pushBranch(train.head.ref);
    const result = await updateConsumer({ ...fixture.input, apply: true }, fixture.dependencies);
    assert.equal(result.action, 'comment-train', result.reason);
    assert.equal(remoteExists(fixture, newBranch), true);
    assert.equal(fixture.exec(fixture.origin, 'rev-parse', train.head.ref), train.head.sha);
    assert.deepEqual(fixture.writes.map(({ method, path }) => [method, path]), [['POST', `${endpoint}/issues/15/comments`]]);
    assert.ok(fixture.writes[0].data.body.includes(newBranch));
});

for (const history of ['missing', 'foreign-head', 'foreign-parent']) {
    test(`refuses a spoofed App identity or release trailer when push provenance is ${history}`, async t => {
        const fixture = localConsumer(t);
        const { git, dependencies, record, pushBranch, writes, exec, origin } = fixture;
        git('config', 'user.email', email);
        let head = pushBranch(newBranch, undefined, 'Empty forged commit\n\nCratis-AI-Release: v99.0.0');
        if (history !== 'missing') record(head, null, 77);
        if (history === 'foreign-parent') {
            const parent = head;
            git('switch', '--create', newBranch, `origin/${newBranch}`);
            git('commit', '--allow-empty', '-m', 'Later App commit\n\nCratis-AI-Release: v99.0.0');
            git('push', 'origin', newBranch);
            head = git('rev-parse', 'HEAD');
            record(head, parent);
        }
        dependencies.git.push = () => assert.fail('Unexpected push');
        dependencies.runUpdate = () => assert.fail('Unexpected update');
        const result = await updateConsumer({ ...fixture.input, apply: true }, dependencies);
        assert.equal(result.action, 'fail-foreign-commits', result.reason);
        assert.equal(exec(origin, 'rev-parse', newBranch), head);
        assert.deepEqual(writes, []);
    });
}

test('an owned head without a release stamp cannot use its App PR body as a version', async t => {
    const pulls = [];
    const fixture = localConsumer(t, { pulls });
    const head = fixture.pushBranch(newBranch);
    fixture.record(head);
    pulls.push({ number: 21, state: 'open', user: { id }, body: renderBody({ version: '99.0.0' }),
        head: { sha: head, ref: newBranch, repo: { full_name: 'Cratis/Vendored' } }, base: { ref: 'main' } });
    fixture.dependencies.git.push = () => assert.fail('Unexpected push');
    fixture.dependencies.runUpdate = () => assert.fail('Unexpected update');
    const result = await updateConsumer({ ...fixture.input, apply: true }, fixture.dependencies);
    assert.equal(result.action, 'fail-operation');
    assert.deepEqual(fixture.writes, []);
});

test('rejects even a fast-forward if a branch appeared after discovery', async t => {
    const fixture = localConsumer(t);
    const push = fixture.dependencies.git.push;
    fixture.dependencies.git.push = expected => {
        fixture.exec(fixture.origin, 'update-ref', `refs/heads/${newBranch}`, fixture.base);
        return push(expected);
    };
    const result = await updateConsumer({ ...fixture.input, apply: true }, fixture.dependencies);
    assert.equal(result.action, 'fail-operation', result.reason);
    assert.equal(fixture.exec(fixture.origin, 'rev-parse', newBranch), fixture.base);
    assert.deepEqual(fixture.writes, []);
});

test('refresh preserves the existing App commit and retries by merging the fetched default branch', async t => {
    const pulls = [];
    const fixture = localConsumer(t, { pulls });
    const { git, file, exec, origin, consumer, input, dependencies, writes } = fixture;
    git('config', 'user.email', email);
    const previous = fixture.pushBranch(newBranch, () => file(managed, { ...oldManifest, SourceRevision: 'c'.repeat(40) }),
        'Older App update\n\nCratis-AI-Release: v3.9.9');
    fixture.record(previous);
    // The mutable PR prose must not cause a skip over the proven older branch.
    pulls.push({ number: 21, state: 'open', user: { id }, body: renderBody({ version: '99.0.0' }),
        head: { sha: previous, ref: newBranch, repo: { full_name: 'Cratis/Vendored' } }, base: { ref: 'main', sha: fixture.base } });
    const other = join(consumer, '..', 'another-checkout');
    exec(consumer, 'clone', origin, other);
    exec(other, 'config', 'user.name', 'Another maintainer');
    exec(other, 'config', 'user.email', 'another@example.test');
    writeFileSync(join(other, 'README.md'), 'Unrelated work on main');
    exec(other, 'add', 'README.md');
    exec(other, 'commit', '-m', 'Independent default branch change');
    const currentMain = exec(other, 'rev-parse', 'HEAD');
    const push = dependencies.git.push;
    let attempts = 0;
    dependencies.git.push = expected => {
        if (++attempts === 1) {
            exec(other, 'push', 'origin', 'main');
            return 1;
        }
        return push(expected);
    };
    dependencies.api.send = (method, path, data) => { writes.push({ method, path, data }); return { number: 21 }; };
    const result = await updateConsumer({ ...input, apply: true }, dependencies);
    assert.equal(result.action, 'refresh', result.reason);
    assert.equal(attempts, 2);
    assert.equal(exec(origin, 'merge-base', previous, newBranch), previous);
    assert.equal(exec(origin, 'merge-base', currentMain, newBranch), currentMain);
    assert.match(exec(origin, 'log', '-1', '--format=%B', newBranch), /Cratis-AI-Release: v3\.10\.0/);
    assert.deepEqual(writes.map(({ method, path }) => [method, path]), [['PATCH', `${endpoint}/pulls/21`], ['POST', `${endpoint}/issues/21/labels`]]);
});

for (const mode of ['pull-request', 'release-candidate']) {
    test(`reuses the retained App branch after the first release is consumed (${mode})`, async t => {
        const pulls = [];
        const fixture = localConsumer(t, { mode, pulls });
        const { git, exec, origin, dependencies, input, pushBranch, writes, file } = fixture;
        const train = (number) => {
            const ref = `train/release-${number}`;
            return { number, state: 'open', user: { id: 77 }, base: { ref: 'main' },
                head: { ref, sha: pushBranch(ref), repo: { full_name: 'Cratis/Vendored' } } };
        };
        const isTrain = mode === 'release-candidate';
        if (isTrain) pulls.push(train(15));
        const first = await updateConsumer({ ...input, apply: true }, dependencies);
        assert.equal(first.action, isTrain ? 'comment-train' : 'open', first.reason);
        const firstHead = exec(origin, 'rev-parse', newBranch);
        git('switch', 'main');
        if (isTrain) git('merge', '--no-edit', `origin/${pulls[0].head.ref}`);
        git('merge', '--no-ff', '--no-edit', firstHead);
        git('push', 'origin', 'main');
        git('branch', '-d', newBranch);
        const secondBase = git('rev-parse', 'HEAD');
        assert.equal(exec(origin, 'rev-parse', newBranch), firstHead);
        pulls.splice(0);
        writes.splice(0);
        if (isTrain) pulls.push(train(16));
        const secondSha = 'd'.repeat(40);
        dependencies.sourceGit.try = args => {
            assert.deepEqual(args, ['merge-base', '--is-ancestor', secondSha, sha]);
            return 1;
        };
        dependencies.runUpdate = () => { file(managed, { ...oldManifest, SourceRevision: secondSha }); return { status: 0 }; };
        const second = await updateConsumer({ ...input, version: '3.11.0', sha: secondSha, apply: true }, dependencies);
        assert.equal(second.action, isTrain ? 'comment-train' : 'open', second.reason);
        assert.equal(exec(origin, 'rev-parse', `${newBranch}^`), secondBase);
        assert.equal(JSON.parse(exec(origin, 'show', `${newBranch}:${managed}`)).SourceRevision, secondSha);
        assert.equal(exec(origin, 'rev-parse', 'main'), secondBase);
        if (isTrain) {
            assert.equal(exec(origin, 'rev-parse', pulls[0].head.ref), pulls[0].head.sha);
            assert.deepEqual(writes.map(write => write.path), [`${endpoint}/issues/16/comments`]);
        }
    });
}

test('an opted-in same-version retry closes superseded manual PRs without another push', async t => {
    const pulls = [];
    const fixture = localConsumer(t, { pulls });
    const head = fixture.pushBranch(newBranch, () => fixture.file(managed, { ...oldManifest, SourceRevision: sha }),
        `Prepared release\n\nCratis-AI-Release: v${version}`);
    fixture.record(head);
    pulls.push({ number: 21, state: 'open', user: { id }, labels: [{ name: 'no-release' }],
        title: 'Update the Cratis AI corpus to v3.10.0', body: renderBody({ version }),
        head: { sha: head, ref: newBranch, repo: { full_name: 'Cratis/Vendored' } }, base: { ref: 'main' } });
    trackManualPr(fixture, pulls);
    fixture.dependencies.git.push = () => assert.fail('Unexpected push');
    fixture.dependencies.runUpdate = () => assert.fail('Unexpected update');
    const notOptedIn = await updateConsumer({ ...fixture.input, apply: true }, fixture.dependencies);
    assert.equal(notOptedIn.action, 'reconcile-pr', notOptedIn.reason);
    assert.deepEqual(fixture.writes, []);
    const result = await updateConsumer({ ...fixture.input, apply: true, closeSuperseded: true }, fixture.dependencies);
    assert.equal(result.action, 'reconcile-pr', result.reason);
    assert.deepEqual(result.superseded, [25]);
    assert.deepEqual(fixture.writes.map(({ method, path }) => [method, path]),
        [['POST', `${endpoint}/issues/25/comments`], ['PATCH', `${endpoint}/pulls/25`]]);
    assert.ok(fixture.writes[0].data.body.includes('https://github.com/Cratis/Vendored/pull/21'));
});

test('retry after a successful push and failed PR update repairs the release note before label and cleanup, without pushing', async t => {
    const pulls = [];
    const fixture = localConsumer(t, { pulls });
    const { consumer, input, dependencies, file, pushBranch, record, exec, origin, writes } = fixture;
    const previous = pushBranch(newBranch, () => file(managed, { ...oldManifest, SourceRevision: 'c'.repeat(40) }),
        'Older App update\n\nCratis-AI-Release: v3.9.9');
    record(previous);
    const appPull = { number: 21, state: 'open', user: { id }, labels: [],
        title: 'Update the Cratis AI corpus to v3.9.9', body: renderBody({ version: '3.9.9' }),
        head: { sha: previous, ref: newBranch, repo: { full_name: 'Cratis/Vendored' } }, base: { ref: 'main' } };
    pulls.push(appPull);
    trackManualPr(fixture, pulls);
    const runUpdate = dependencies.runUpdate;
    dependencies.runUpdate = () => {
        const hooks = join(consumer, '.cratis/ai/hooks');
        mkdirSync(hooks, { recursive: true });
        writeFileSync(join(hooks, 'update.sh'), '#!/bin/sh\n');
        return runUpdate();
    };
    const send = dependencies.api.send;
    dependencies.api.send = (method, path, data) => {
        send(method, path, data);
        throw new Error('Injected PR PATCH failure');
    };
    const apply = { ...input, apply: true, closeSuperseded: true };
    const failed = await updateConsumer(apply, dependencies);
    assert.equal(failed.action, 'fail-operation');
    assert.deepEqual(writes.map(({ method, path }) => [method, path]), [['PATCH', `${endpoint}/pulls/21`]]);
    const published = exec(origin, 'rev-parse', newBranch);
    assert.notEqual(published, previous);

    // On retry GitHub reports the new head, but the failed PATCH left the old prose.
    appPull.head.sha = published;
    writes.splice(0);
    dependencies.api.send = send;
    dependencies.git.push = () => assert.fail('Unexpected push on retry');
    dependencies.runUpdate = () => assert.fail('Unexpected CLI update on retry');
    const result = await updateConsumer(apply, dependencies);
    assert.equal(result.action, 'reconcile-pr', result.reason);
    assert.equal(exec(origin, 'rev-parse', newBranch), published);
    assert.deepEqual(writes.map(({ method, path }) => [method, path]), [
        ['PATCH', `${endpoint}/pulls/21`], ['POST', `${endpoint}/issues/21/labels`],
        ['POST', `${endpoint}/issues/25/comments`], ['PATCH', `${endpoint}/pulls/25`],
    ]);
    assert.deepEqual(writes[0].data, {
        title: 'Update the Cratis AI corpus to v3.10.0', body: renderBody({ version: '3.10.0', hooksChanged: true }),
    });
});

for (const output of ['legacy-upgrade', 'unrelated-ignore', 'regular-file', 'wrong-target', 'replace-existing']) {
    test(`an older installation permits only the journal rule and a new recorded symlink (${output})`, async t => {
        const ignore = '.cratis/.gitignore';
        const hook = '.codex/hooks.json';
        const target = '../.cratis/ai/harnesses/codex/hooks.json';
        const baseline = '# Existing ignore rules\nprivate.tmp';
        const fixture = localConsumer(t, { seed(root) {
            writeFileSync(join(root, ignore), baseline);
            if (output === 'replace-existing') {
                mkdirSync(join(root, '.codex'));
                writeFileSync(join(root, hook), '{}');
            }
        } });
        const { consumer, file, input, dependencies, exec, origin, writes } = fixture;
        dependencies.runUpdate = () => {
            const suffix = output === 'unrelated-ignore' ? '*.json\n' : '';
            writeFileSync(join(consumer, ignore), `${baseline}\nai.journal.lock\n${suffix}`);
            const hookPath = join(consumer, hook);
            mkdirSync(join(consumer, '.codex'), { recursive: true });
            if (output === 'replace-existing') rmSync(hookPath);
            if (output === 'regular-file') writeFileSync(hookPath, target);
            else symlinkSync(output === 'wrong-target' ? '../README.md' : target, hookPath);
            file(managed, { ...oldManifest, SourceRevision: sha,
                Integrations: [...oldManifest.Integrations, { Path: hook, Target: target, PreserveExisting: true }] });
            return { status: 0 };
        };
        const result = await updateConsumer({ ...input, apply: true }, dependencies);
        if (output === 'legacy-upgrade') {
            assert.equal(result.action, 'open', result.reason);
            assert.equal(exec(origin, 'show', `${newBranch}:${ignore}`), `${baseline}\nai.journal.lock`);
            assert.equal(exec(origin, 'ls-tree', '--format=%(objectmode)', newBranch, '--', hook), '120000');
            assert.equal(exec(origin, 'show', `${newBranch}:${hook}`), target);
        } else {
            assert.equal(result.action, 'fail-unmanaged-paths', result.reason);
            assert.equal(remoteExists(fixture, newBranch), false);
            assert.deepEqual(writes, []);
        }
    });
}

test('a queued older release cannot replace a newer corpus already on the default branch', async t => {
    const fixture = localConsumer(t);
    fixture.dependencies.sourceGit.try = args => {
        assert.deepEqual(args, ['merge-base', '--is-ancestor', sha, oldManifest.SourceRevision]);
        return 0;
    };
    fixture.dependencies.runUpdate = () => assert.fail('Unexpected update');
    const result = await updateConsumer({ ...fixture.input, apply: true }, fixture.dependencies);
    assert.equal(result.action, 'noop', result.reason);
    assert.equal(remoteExists(fixture, newBranch), false);
    assert.deepEqual(fixture.writes, []);
});

test('CLI failure leaves the consumer untouched and does not leak CLI diagnostics into artifacts', async t => {
    const fixture = localConsumer(t);
    fixture.dependencies.runUpdate = () => ({ status: 23, stdout: 'PRIVATE_FIXTURE_DIAGNOSTIC' });
    const result = await updateConsumer({ ...fixture.input, apply: true }, fixture.dependencies);
    assert.equal(result.action, 'fail-update');
    assert.match(result.reason, /23/);
    assert.doesNotMatch(result.reason, /PRIVATE_FIXTURE_DIAGNOSTIC/);
    assert.equal(remoteExists(fixture, newBranch), false);
    assert.deepEqual(fixture.writes, []);
});

test('workflow pins source and actions, defaults to dry run, and scopes write access and concurrency', () => {
    const read = path => readFileSync(new URL(path, import.meta.url), 'utf8');
    const workflow = read('../../workflows/update-ai-corpus-consumers.yml');
    const script = read('../update-ai-corpus-consumers.mjs');
    assert.match(workflow, /repository: Cratis\/AI\s+ref: refs\/tags\/v\$\{\{ inputs\.ai-version \}\}/);
    assert.match(workflow, /git -C ai-source rev-parse HEAD/);
    assert.match(workflow, /git -C ai-source status --porcelain .*--ignored/);
    assert.match(workflow, /\[\[ "\$actual" != "\$\{AI_SHA,,\}" \|\| -n "\$status" \]\]/);
    assert.match(workflow, /apply:\s+description: [^\n]+\s+type: boolean\s+default: false/);
    assert.match(workflow, /include-private:\s+description: [^\n]+\s+type: boolean\s+default: false/);
    assert.match(workflow, /INCLUDE_PRIVATE: \$\{\{ inputs\.include-private \}\}/);
    assert.match(workflow, /close-superseded:\s+description: [^\n]+\s+type: boolean\s+default: false/);
    for (const scope of ['contents', 'pull-requests']) {
        assert.match(workflow, new RegExp(`permission-${scope}: \\$\\{\\{ inputs\\.apply && 'write' \\|\\| 'read' \\}\\}`));
    }
    assert.match(workflow, /repositories: \$\{\{ matrix\.repo \}\}/);
    assert.match(workflow, /group: ai-corpus-update-\$\{\{ matrix\.repo \}\}\s+queue: max/);
    assert.match(workflow, /fail-fast: false\s+max-parallel: 6/);
    assert.equal([...workflow.matchAll(/environment: ai-corpus-updates/g)].length, 2);
    assert.doesNotMatch(workflow + script, /cancel-in-progress|--force(?:-with-lease)?\b|push -f\b|--accept-moved-tags/);
    for (const [, use] of workflow.matchAll(/uses: (\S+)/g)) assert.match(use, /@[0-9a-f]{40}$/);
});
