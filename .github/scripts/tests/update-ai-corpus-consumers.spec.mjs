// Copyright (c) Cratis. All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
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
const endpoint = 'repos/Cratis/Vendored';
const oldManifest = {
    SourceRevision: 'b'.repeat(40),
    Integrations: [{ Path: '.github/copilot-instructions.md' }, { Path: '.harness/skills', IsDirectory: true }],
    McpServers: [{ Path: '.mcp.json' }],
};
const delivery = 'pull-request';
const common = { delivery, version, manifestBefore: oldManifest, diffVsDefault: [managed], botEmail: email };
const pull = { number: 21, version: '3.9.9' };

function discoveryApi() {
    return githubApi((program, args) => {
        assert.equal(program, 'gh');
        assert.deepEqual(args, ['api', '--paginate', '--slurp', 'orgs/Cratis/repos?per_page=100&type=all']);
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

test('plans comment-only train delivery and keeps an update waiting if no train is open', () => {
    const state = { ...common, delivery: 'release-candidate' };
    assert.equal(planUpdate(state).action, 'await-train');
    assert.equal(planUpdate({ ...state, openTrainPr: { number: 42 } }).action, 'comment-train');
});

test('refreshes older App work, skips the same and newer releases, and refuses a foreign commit', () => {
    assert.equal(planUpdate({ ...common, existingBotPr: pull }).action, 'refresh');
    for (const prior of ['3.10.0', '3.10.1', '3.11.0']) {
        assert.equal(planUpdate({ ...common, existingBotPr: { ...pull, version: prior } }).action, 'skip-newer-pr');
    }
    for (const commit of [{ author: 'foreign', committer: email }, { author: email, committer: 'foreign' }]) {
        assert.equal(planUpdate({ ...common, existingBotPr: pull, botBranchCommits: [commit] }).action, 'fail-foreign-commits');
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

function localConsumer(t, { mode = delivery, pulls = [] } = {}) {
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
    git('add', '--all');
    git('commit', '-m', 'Default branch');
    git('push', 'origin', 'main');
    const base = git('rev-parse', 'HEAD');
    const pushBranch = (name, changes = () => {}) => {
        git('switch', '--create', name, 'main');
        changes();
        git('add', '--all');
        git('commit', '--allow-empty', '-m', 'Fixture branch');
        git('push', 'origin', name);
        const head = git('rev-parse', 'HEAD');
        git('switch', 'main');
        git('branch', '-D', name);
        return head;
    };
    const writes = [];
    const input = { repo: 'Vendored', defaultBranch: 'main', delivery: mode, version, sha, appSlug, apply: false, closeSuperseded: false };
    const dependencies = {
        git: gitClient(consumer),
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
                assert.equal(path, `${endpoint}/pulls?state=open`);
                return pulls;
            },
            send(method, path, data) { writes.push({ method, path, data }); return { number: 31 }; },
        },
    };
    return { git, file, input, dependencies, writes, base, pushBranch, origin, consumer, exec };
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

test('foreign bot-branch commits stop the update before running the CLI or pushing', async t => {
    const fixture = localConsumer(t);
    const foreign = fixture.pushBranch(newBranch);
    fixture.dependencies.runUpdate = () => assert.fail('Unexpected update');
    const result = await updateConsumer({ ...fixture.input, apply: true }, fixture.dependencies);
    assert.equal(result.action, 'fail-foreign-commits', result.reason);
    assert.equal(fixture.exec(fixture.origin, 'rev-parse', newBranch), foreign);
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
    const previous = fixture.pushBranch(newBranch, () => file(managed, { ...oldManifest, SourceRevision: 'c'.repeat(40) }));
    pulls.push({ number: 21, state: 'open', user: { id }, body: renderBody({ version: '3.9.9' }),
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
    assert.deepEqual(writes.map(({ method, path }) => [method, path]), [['PATCH', `${endpoint}/pulls/21`], ['POST', `${endpoint}/issues/21/labels`]]);
});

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
