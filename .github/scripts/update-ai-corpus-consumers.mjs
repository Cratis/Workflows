// Copyright (c) Cratis. All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.

import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const owner = 'Cratis';
const branch = 'cratis/ai-corpus-update';
const branchRef = `refs/heads/${branch}`;
const configPath = '.cratis/ai.json';
const manifestPath = '.cratis/ai.manifest.json';
const defaultDelivery = 'pull-request';
const releaseTitle = 'Update the Cratis AI corpus';
const stableVersion = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const shaPattern = /^[a-f0-9]{40}$/i;
const repoPattern = /^[A-Za-z0-9_.-]{1,100}$/;
const branchPattern = /^[A-Za-z0-9_][A-Za-z0-9_./-]*$/;
const trainMarker = '<!-- cratis-ai-corpus-update -->';
const releaseUrl = version => `https://github.com/Cratis/AI/releases/tag/v${version}`;
const prUrl = (repo, number) => `https://github.com/${owner}/${repo}/pull/${number}`;

function deliveryOf(configuration) {
    if (!configuration || typeof configuration !== 'object' || Array.isArray(configuration)) {
        throw new Error('Expected ai.json to contain an object');
    }
    const delivery = configuration.corpusUpdates?.delivery;
    return delivery === undefined ? defaultDelivery : delivery;
}

export async function discover(repos, readFile, only = []) {
    if (!repos.length) throw new Error('The organization repository list is empty');
    const matrix = [];
    const skipped = [];
    for (const repo of only.filter(name => !repos.some(entry => entry.name === name))) {
        skipped.push({ repo, reason: 'failed:unknown-repository' });
    }
    for (const { name: repo, archived, default_branch: defaultBranch } of repos) {
        if (archived || repo.toLowerCase() === 'ai' || (only.length && !only.includes(repo))) continue;
        if (!repoPattern.test(repo) || !branchPattern.test(defaultBranch ?? '') || defaultBranch === branch) {
            skipped.push({ repo, reason: 'failed:invalid-repository' });
            continue;
        }
        try {
            const text = await readFile(repo, defaultBranch, configPath);
            if (text === null) continue;
            let delivery;
            try {
                delivery = deliveryOf(JSON.parse(text.replace(/^\uFEFF/, '')));
            } catch {
                skipped.push({ repo, reason: 'failed:invalid-ai-json' });
                continue;
            }
            if (await readFile(repo, defaultBranch, manifestPath) === null) {
                skipped.push({ repo, reason: 'skipped:subscription' });
            } else if (delivery === 'off') {
                skipped.push({ repo, reason: 'skipped:opted-out' });
            } else if (delivery === 'pull-request' || delivery === 'release-candidate') {
                matrix.push({ repo, defaultBranch, delivery });
            } else {
                skipped.push({ repo, reason: 'failed:unknown-delivery' });
            }
        } catch {
            skipped.push({ repo, reason: 'failed:discovery-read' });
        }
    }
    // GitHub Actions does not allow more than 256 matrix jobs in a workflow run.
    if (matrix.length > 256) throw new Error('Too many consumers; use an explicit repository selection');
    return { matrix, skipped };
}

function atLeast(left, right) {
    if (!stableVersion.test(left) || !stableVersion.test(right)) return false;
    const a = left.split('.').map(BigInt);
    const b = right.split('.').map(BigInt);
    const i = a.findIndex((part, index) => part !== b[index]);
    return i < 0 || a[i] > b[i];
}

function allows(path, manifests) {
    const key = path.toLowerCase();
    if (key === '.github/workflows' || key.startsWith('.github/workflows/')) return false;
    if (path === configPath || path === manifestPath || path.startsWith('.cratis/ai/')) return true;
    return manifests.some(manifest => (manifest?.Integrations ?? []).some(integration => !integration.PreserveExisting &&
        (path === integration.Path || (integration.IsDirectory === true && path.startsWith(`${integration.Path}/`)))) ||
        (manifest?.McpServers ?? []).some(server => path === server.Path));
}

export function planUpdate(state) {
    const { delivery, version, existingBotPr, botBranchCommits = [], botEmail, diffVsDefault = [],
        manifestBefore, manifestAfter, openTrainPr, updateError, foreignBranch, branchVersion } = state;
    if (foreignBranch || botBranchCommits.some(({ author, committer }) => author !== botEmail || committer !== botEmail)) {
        return { action: 'fail-foreign-commits', reason: 'The update branch or pull request is not owned by the App' };
    }
    if (atLeast(existingBotPr?.version, version) || (branchVersion !== version && atLeast(branchVersion, version))) {
        return { action: 'skip-newer-pr', reason: 'The App already prepared this release or a newer one' };
    }
    if (updateError) return { action: 'fail-update', reason: updateError };
    if (diffVsDefault.some(path => !allows(path, [manifestBefore, manifestAfter]))) {
        return { action: 'fail-unmanaged-paths', reason: 'The update changes paths outside the managed corpus' };
    }
    if (!diffVsDefault.length) return { action: existingBotPr && delivery === 'pull-request' ? 'close-noop' : 'noop' };
    if (delivery === 'release-candidate') {
        if (openTrainPr && existingBotPr) return { action: 'fail-update', reason: 'Close the existing App pull request before using train delivery' };
        return { action: openTrainPr ? 'comment-train' : 'await-train' };
    }
    return { action: existingBotPr ? 'refresh' : 'open' };
}

export function renderBody({ version, hooksChanged }) {
    if (!stableVersion.test(version)) throw new Error('Expected a stable release version');
    return `## Changed\n\n- ${releaseTitle} to [v${version}](${releaseUrl(version)})\n` +
        (hooksChanged ? '- The update changes the agent hook scripts in `.cratis/ai/hooks`\n' : '');
}

export async function supersededManualPrs(prs, isAncestor, manifests, replacement) {
    const superseded = [];
    for (const pull of prs) {
        if (pull.state !== 'open' || pull.bot || pull.title !== releaseTitle || !pull.branch.startsWith('chore/update-ai-corpus-') ||
            !pull.paths.length || pull.paths.some(path => !allows(path, manifests)) || !shaPattern.test(pull.revision ?? '')) continue;
        if (await isAncestor(pull.revision)) superseded.push({ number: pull.number, head: pull.head,
            comment: replacement ? `Superseded by ${replacement}.` : null });
    }
    return superseded;
}

function markdown(value) {
    return String(value ?? '').replace(/[\r\n]/g, ' ').replace(/[&<>|[\]]/g,
        char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '|': '&#124;', '[': '&#91;', ']': '&#93;' })[char]);
}

export function summarize(results, expectedRepos) {
    const rows = [...results];
    for (const repo of expectedRepos) {
        if (!results.some(result => result.repo === repo)) rows.push({ repo, action: 'fail-missing-result', reason: 'No result artifact was produced' });
    }
    const table = rows.map(({ repo, action, pr, reason, superseded }) => {
        const validPr = /^https:\/\/github\.com\/Cratis\/[A-Za-z0-9_.-]+\/pull\/\d+$/;
        const candidates = (superseded ?? []).map(number => `#${number}`);
        const note = [reason, candidates.length ? `Superseded manual PRs: ${candidates.join(', ')}` : ''].filter(Boolean).join('; ');
        return `| ${markdown(repo)} | ${markdown(action)} | ${validPr.test(pr) ? `[PR](${pr})` : ''} | ${markdown(note)} |`;
    });
    return {
        results: rows,
        markdown: ['| Repository | Action | PR | Reason |', '| --- | --- | --- | --- |', ...table, ''].join('\n'),
        exitCode: rows.some(row => row.action.startsWith('fail')) ? 1 : 0,
    };
}

function command(program, args, options) {
    return spawnSync(program, args, { encoding: 'utf8', maxBuffer: 16 * 1024 * 1024, ...options });
}

export function githubApi(run = command) {
    function request(args, data, { missing = false } = {}) {
        const { status, stdout, stderr } = run('gh', ['api', ...args], { input: data === undefined ? '' : JSON.stringify(data) });
        if (missing && status === 1 && /\(HTTP 404\)/.test(stderr ?? '')) return null;
        if (status !== 0) throw new Error('GitHub API request failed');
        return stdout ? JSON.parse(stdout) : null;
    }
    return {
        repos: () => request(['--paginate', '--slurp', 'orgs/Cratis/repos?per_page=100&type=all']).flat(),
        get: path => request([path]),
        pages: path => request(['--paginate', '--slurp', `${path}${path.includes('?') ? '&' : '?'}per_page=100`]).flat(),
        send: (method, path, data) => request(['--method', method, path, '--input', '-'], data),
        readFile(repo, ref, path) {
            const contents = request([`repos/${owner}/${repo}/contents/${path}?ref=${encodeURIComponent(ref)}`], undefined, { missing: true });
            if (contents === null) return null;
            if (contents.type !== 'file' || contents.encoding !== 'base64') throw new Error('Expected a GitHub text file');
            return Buffer.from(contents.content, 'base64').toString('utf8');
        },
    };
}

const splitPaths = value => value.split('\0').filter(Boolean);
const diffPaths = ['diff', '--no-renames', '--name-only', '-z'];

export function gitClient(directory, run = command) {
    function execute(args, authenticated) {
        // Keep the per-repo credential out of .git/config and out of the CLI process.
        const config = authenticated ? ['-c', 'credential.helper=', '-c', 'credential.https://github.com.helper=!gh auth git-credential',
            '-c', 'http.followRedirects=false'] : [];
        return run('git', ['-C', directory, '-c', 'core.hooksPath=/dev/null', ...config, ...args],
            { input: '', env: { ...process.env, GIT_TERMINAL_PROMPT: '0' } });
    }
    return {
        try: (args, authenticated = false) => execute(args, authenticated).status,
        push(expectedHead) {
            if (expectedHead !== null && !shaPattern.test(expectedHead)) throw new Error('Invalid expected App branch head');
            if (expectedHead && execute(['rev-parse', 'HEAD'], false).stdout.trim() === expectedHead) {
                const observed = execute(['ls-remote', '--exit-code', 'origin', branchRef], true);
                return observed.status === 0 && observed.stdout.trim() === `${expectedHead}\t${branchRef}` ? 0 : 1;
            }
            const hooks = mkdtempSync(join(tmpdir(), 'cratis-corpus-push-'));
            try {
                // Check the old ref advertised for this ordinary push. Git checks the same old
                // value atomically on the server; an unexpected ref cannot be fast-forwarded.
                const before = expectedHead ?? '0'.repeat(40);
                writeFileSync(join(hooks, 'pre-push'), `#!/bin/sh\n` +
                    `read -r local oid remote old || exit 1\n` +
                    `[ "$remote" = '${branchRef}' ] && [ "$old" = '${before}' ] || exit 1\n` +
                    `! read -r extra\n`, { mode: 0o700 });
                return execute(['-c', `core.hooksPath=${hooks}`, 'push', 'origin', `HEAD:${branchRef}`], true).status;
            } finally {
                rmSync(hooks, { recursive: true, force: true });
            }
        },
        get(args, authenticated = false) {
            const result = execute(args, authenticated);
            if (result.status !== 0) throw new Error(`Git ${args[0]} failed`);
            return result.stdout;
        },
    };
}

function gitSnapshot(git, baseRef) {
    return {
        base: git.get(['rev-parse', '--verify', baseRef]).trim(),
        botHead: git.try(['show-ref', '--verify', '--quiet', branchRef.replace('refs/heads/', 'refs/remotes/origin/')]) === 0
            ? git.get(['rev-parse', `refs/remotes/origin/${branch}`]).trim() : null,
    };
}

function prepareBranch(git, { base, botHead }, bot) {
    git.get(['config', 'user.name', bot.login]);
    git.get(['config', 'user.email', bot.email]);
    git.get(['switch', '--create', branch, botHead ?? base]);
    if (botHead) mergeBase(git, base);
}

function mergeBase(git, base) {
    if (git.try(['merge', '--no-edit', base]) !== 0) {
        git.try(['merge', '--abort']);
        throw new Error('Merging the current default branch failed; resolve it manually');
    }
}

function botCommits(git, { base, botHead }) {
    if (!botHead) return [];
    return git.get(['log', '--format=%ae%x00%ce', `${base}..${botHead}`]).trim().split('\n').filter(Boolean)
        .map(line => { const [author, committer] = line.split('\0'); return { author, committer }; });
}

function headOf(pull) {
    return { ref: pull.head.ref, repo: pull.head.repo?.full_name, sha: pull.head.sha };
}

function existingUpdate(pulls, repo, bot, botHead, defaultBranch) {
    const candidates = pulls.filter(pull => pull.head.ref === branch && pull.head.repo?.full_name === `${owner}/${repo}`);
    const [pull] = candidates;
    if (!pull) return {};
    const valid = candidates.length === 1 && pull.user.id === bot.id && pull.head.sha === botHead && pull.base.ref === defaultBranch;
    const version = /^- Update the Cratis AI corpus to \[v([0-9.]+)\]\(https:\/\/github\.com\/Cratis\/AI\/releases\/tag\/v\1\)$/m.exec(pull.body ?? '')?.[1];
    if (!valid || !stableVersion.test(version)) return { foreignBranch: true };
    return { existingBotPr: { number: pull.number, version, hasLabel: pull.labels?.some(label => label.name === 'no-release') } };
}

function assertConfig(git, ref, delivery) {
    if (deliveryOf(JSON.parse(git.get(['show', `${ref}:${configPath}`]).replace(/^\uFEFF/, ''))) !== delivery) {
        throw new Error('Delivery changed since discovery; rerun with the current default branch');
    }
}

function manifest(git, ref) {
    return JSON.parse(git.get(['show', `${ref}:${manifestPath}`]).replace(/^\uFEFF/, ''));
}

function defaultHasNewerSource({ git, sourceGit, input }, base) {
    const revision = manifest(git, base).SourceRevision;
    return shaPattern.test(revision ?? '') && revision !== input.sha &&
        sourceGit.try(['merge-base', '--is-ancestor', input.sha, revision]) === 0;
}

function stagedCorpus(git, base, sha) {
    const manifestBefore = manifest(git, base);
    const manifestAfter = manifest(git, '');
    if (manifestAfter.SourceRevision !== sha) throw new Error('The CLI did not record the pinned source revision');
    const diffVsDefault = splitPaths(git.get([...diffPaths, '--cached', base]));
    return { manifestBefore, manifestAfter, diffVsDefault };
}

function appIdentity(api, appSlug) {
    if (!/^[a-z0-9-]+$/.test(appSlug ?? '')) throw new Error('Expected the GitHub App slug');
    const login = `${appSlug}[bot]`;
    const user = api.get(`users/${encodeURIComponent(login)}`);
    if (user.type !== 'Bot' || user.login !== login || !Number.isSafeInteger(user.id)) throw new Error('Expected the GitHub App bot account');
    return { login, id: user.id, email: `${user.id}+${login}@users.noreply.github.com` };
}

function updateErrors(result) {
    // Do not copy raw command output (consumer configuration or credentials) to a receipt.
    // Report the CLI's fixed conflict explanation when its validation error is present.
    const conflict = 'Cratis-managed AI files were modified, a user-owned path conflicts, a managed file\'s mode cannot be changed, or a plugin\'s tag moved; no files were changed.';
    return `cratis ai update exited ${result.status ?? 'without an exit code'}.` +
        (`${result.stdout ?? ''}\n${result.stderr ?? ''}`.includes(conflict) ? ` ${conflict}` : ' Inspect the consumer locally for CLI diagnostics.');
}

function readManualPull(git, base, pull) {
    if (!shaPattern.test(pull.head.sha)) throw new Error('Invalid manual PR head');
    git.get(['fetch', '--no-tags', 'origin', `refs/pull/${pull.number}/head`], true);
    if (git.get(['rev-parse', 'FETCH_HEAD']).trim() !== pull.head.sha) throw new Error('Manual PR head changed; rerun discovery');
    const common = git.get(['merge-base', base, pull.head.sha]).trim();
    const paths = splitPaths(git.get([...diffPaths, common, pull.head.sha]));
    let revision;
    try { revision = manifest(git, pull.head.sha).SourceRevision; } catch { /* Cannot prove supersession without a manifest. */ }
    return { number: pull.number, state: pull.state, title: pull.title, branch: pull.head.ref, head: pull.head.sha, paths, revision };
}

async function manualCandidates({ api, pulls, endpoint, bot, git, sourceGit, state, base, sha, replacement }) {
    const candidates = pulls.filter(pull => pull.user.id !== bot.id && pull.title === releaseTitle &&
        pull.head.ref.startsWith('chore/update-ai-corpus-'));
    if (candidates.length > 20) throw new Error('More than 20 manual corpus PRs in one repository; review them individually');
    const manifests = [state.manifestBefore, state.manifestAfter];
    const isAncestor = revision => sourceGit.try(['merge-base', '--is-ancestor', revision, sha]) === 0;
    const actions = await supersededManualPrs(candidates.map(pull => readManualPull(git, base, pull)), isAncestor, manifests, replacement);
    return {
        numbers: actions.map(action => action.number),
        async close() {
            for (const action of actions) {
                const { number, comment } = action;
                const original = candidates.find(pull => pull.number === number);
                const current = api.get(`${endpoint}/pulls/${number}`);
                if (current.state !== 'open' || current.user.id !== original.user.id || current.title !== original.title ||
                    JSON.stringify(headOf(current)) !== JSON.stringify(headOf(original)) || current.base.ref !== original.base.ref ||
                    current.base.sha !== original.base.sha) {
                    throw new Error('A superseded manual PR changed; no further PRs were closed');
                }
                api.send('POST', `${endpoint}/issues/${number}/comments`, { body: comment });
                api.send('PATCH', `${endpoint}/pulls/${number}`, { state: 'closed' });
            }
        },
    };
}

function publishPull(api, endpoint, { version, defaultBranch }, result, existingBotPr, bot) {
    const title = `${releaseTitle} to v${version}`;
    if (existingBotPr) {
        const current = api.get(`${endpoint}/pulls/${existingBotPr.number}`);
        if (current.state !== 'open' || current.user.id !== bot.id || current.base.ref !== defaultBranch) {
            throw new Error('The App pull request changed after pushing; rerun against the current pull request');
        }
    }
    return existingBotPr
        ? api.send('PATCH', `${endpoint}/pulls/${existingBotPr.number}`, { title, body: result.body, base: defaultBranch }).number
        : api.send('POST', `${endpoint}/pulls`, { head: branch, base: defaultBranch, title, body: result.body }).number;
}

function commentOnTrain(api, endpoint, repo, version, train, bot) {
    const current = api.get(`${endpoint}/pulls/${train.number}`);
    if (current.state !== 'open' || JSON.stringify(headOf(current)) !== JSON.stringify(headOf(train))) {
        throw new Error('The release train changed; rerun against the current train');
    }
    const body = `${trainMarker}\nThe Cratis AI corpus [v${version}](${releaseUrl(version)}) is ready to fold from [\`${branch}\`](https://github.com/${owner}/${repo}/tree/${branch}).`;
    const comments = `${endpoint}/issues/${train.number}/comments`;
    const previous = api.pages(comments).find(comment => comment.user.id === bot.id && comment.body.startsWith(trainMarker));
    if (previous?.body === body) return;
    if (previous) api.send('PATCH', `${endpoint}/issues/comments/${previous.id}`, { body });
    else api.send('POST', comments, { body });
}

function validateInputs({ repo, defaultBranch, delivery, version, sha, apply, closeSuperseded }) {
    if (!repoPattern.test(repo) || repo.toLowerCase() === 'ai') throw new Error('Invalid consumer repository');
    if (!branchPattern.test(defaultBranch) || defaultBranch === branch) throw new Error('Invalid default branch');
    if (!stableVersion.test(version) || !shaPattern.test(sha)) throw new Error('Invalid pinned AI release');
    if (!['pull-request', 'release-candidate'].includes(delivery)) throw new Error('Invalid consumer delivery');
    if (typeof apply !== 'boolean' || typeof closeSuperseded !== 'boolean') throw new Error('Invalid apply settings');
}

function readContext(input, { api, git, sourceGit }) {
    const { repo, defaultBranch, delivery, appSlug, version } = input;
    const endpoint = `repos/${owner}/${repo}`;
    const baseRef = `refs/remotes/origin/${defaultBranch}`;
    const metadata = api.get(endpoint);
    if (metadata.full_name !== `${owner}/${repo}` || metadata.archived || metadata.default_branch !== defaultBranch) {
        throw new Error('Repository identity or default branch changed since discovery');
    }
    const bot = appIdentity(api, appSlug);
    const allOpenPulls = api.pages(`${endpoint}/pulls?state=open`);
    const pulls = allOpenPulls.filter(pull => pull.base.ref === defaultBranch);
    const snapshot = gitSnapshot(git, baseRef);
    assertConfig(git, snapshot.base, delivery);
    const openTrainPr = pulls.find(pull => pull.head.repo?.full_name === `${owner}/${repo}` && pull.head.ref.startsWith('train/'));
    const state = { ...existingUpdate(allOpenPulls, repo, bot, snapshot.botHead, defaultBranch), delivery, version, openTrainPr,
        botEmail: bot.email, botBranchCommits: botCommits(git, snapshot) };
    if (snapshot.botHead && !state.botBranchCommits.length && !state.existingBotPr) state.foreignBranch = true;
    if (!state.foreignBranch && snapshot.botHead) {
        state.branchVersion = git.get(['log', '--first-parent', '--format=%(trailers:key=Cratis-AI-Release,valueonly)',
            `${snapshot.base}..${snapshot.botHead}`]).split('\n').map(line => line.trim()).find(line => /^v[0-9.]+$/.test(line))?.slice(1);
    }
    return { input, api, git, sourceGit, endpoint, baseRef, bot, pulls, snapshot, state };
}

function readCurrentAppPull({ api, endpoint, bot, snapshot, state, input }) {
    const { number } = state.existingBotPr;
    const current = api.get(`${endpoint}/pulls/${number}`);
    if (current.state !== 'open' || current.user.id !== bot.id || current.head.sha !== snapshot.botHead ||
        current.base.ref !== input.defaultBranch) throw new Error('The App pull request changed; rerun against the current pull request');
    return number;
}

function ensureLabel({ api, endpoint }, number) {
    // This endpoint accepts Pull requests: write for labels on a pull request.
    api.send('POST', `${endpoint}/issues/${number}/labels`, { labels: ['no-release'] });
}

function inspectManualPrs(context, base, replacement) {
    return manualCandidates({ ...context, base, sha: context.input.sha, replacement });
}

async function reportPreparedRelease(context, result) {
    const { input, state, snapshot, git } = context;
    const { existingBotPr } = state;
    if (!input.apply) {
        state.manifestBefore = manifest(git, snapshot.base);
        state.manifestAfter = manifest(git, snapshot.botHead);
        result.superseded = (await inspectManualPrs(context, snapshot.base)).numbers;
    } else if (input.delivery === 'pull-request' && existingBotPr?.version === input.version && !existingBotPr.hasLabel) {
        // Repair a PR left without its label by an interrupted apply, not any newer PR.
        ensureLabel(context, readCurrentAppPull(context));
    }
    return result;
}

function prepareUpdate({ snapshot, bot, git, input, state }, runUpdate) {
    prepareBranch(git, snapshot, bot);
    const updated = runUpdate();
    if (updated.status !== 0) return planUpdate({ ...state, updateError: updateErrors(updated) });
    const touched = [...splitPaths(git.get([...diffPaths, 'HEAD'])), ...splitPaths(git.get(['ls-files', '--others', '--exclude-standard', '-z']))];
    // Stage in the disposable checkout so deletions and new files are both in the candidate tree.
    git.get(['add', '--all']);
    Object.assign(state, stagedCorpus(git, snapshot.base, input.sha));
    const mergedManifest = manifest(git, 'HEAD');
    if (touched.some(path => !allows(path, [mergedManifest, state.manifestAfter]))) {
        return { action: 'fail-unmanaged-paths', reason: 'The CLI changed paths outside the managed corpus' };
    }
    return planUpdate(state);
}

function renderDiff({ git, state }, result, base) {
    result.body = renderBody({ version: state.version, hooksChanged: state.diffVsDefault.some(path => path.startsWith('.cratis/ai/hooks/')) });
    result.diffStat = git.get(['diff', '--cached', '--stat', base]).trim();
}

function pushAppBranch(context, action) {
    const { git, snapshot, input, baseRef, state } = context;
    const { sha, delivery, version } = input;
    const pending = splitPaths(git.get([...diffPaths, '--cached', 'HEAD']));
    if (pending.length) git.get(['commit', '--message', `${releaseTitle} to v${version}`, '--trailer', `Cratis-AI-Release: v${version}`]);
    if (git.push(snapshot.botHead) === 0) return snapshot.base;
    git.get(['fetch', '--prune', 'origin'], true);
    const fresh = gitSnapshot(git, baseRef);
    // Never absorb a concurrent writer on the dedicated branch. Only merge the default branch.
    if (fresh.botHead !== snapshot.botHead) throw new Error('The App branch changed during push; rerun against the current branch');
    assertConfig(git, fresh.base, delivery);
    if (defaultHasNewerSource(context, fresh.base)) throw new Error('The default branch moved to a newer corpus revision');
    mergeBase(git, fresh.base);
    Object.assign(state, stagedCorpus(git, fresh.base, sha));
    if (planUpdate(state).action !== action) throw new Error('The update plan changed after fetching the default branch');
    if (git.push(fresh.botHead) !== 0) throw new Error('Pushing the App branch failed after merging the current default branch');
    return fresh.base;
}

async function applyUpdate(context, result, candidates) {
    const { api, endpoint, input, state, bot } = context;
    const { existingBotPr, openTrainPr } = state;
    if (result.action === 'close-noop') {
        const number = readCurrentAppPull(context);
        api.send('POST', `${endpoint}/issues/${number}/comments`, { body: 'Closed because the update has no changes against the default branch.' });
        api.send('PATCH', `${endpoint}/pulls/${number}`, { state: 'closed' });
        return;
    }
    if (!['open', 'refresh', 'comment-train'].includes(result.action)) return;
    const base = pushAppBranch(context, result.action);
    renderDiff(context, result, base);
    if (result.action === 'comment-train') commentOnTrain(api, endpoint, input.repo, input.version, openTrainPr, bot);
    else {
        const number = publishPull(api, endpoint, input, result, existingBotPr, bot);
        result.pr = prUrl(input.repo, number);
        ensureLabel(context, number);
    }
    if (input.closeSuperseded && candidates?.numbers.length) {
        const reviewed = await inspectManualPrs(context, base, result.pr);
        if (reviewed.numbers.join() !== candidates.numbers.join()) throw new Error('Supersession candidates changed; rerun before closing them');
        await reviewed.close();
    }
}

export async function updateConsumer(input, dependencies) {
    const result = { repo: input.repo, apply: input.apply };
    try {
        validateInputs(input);
        const context = readContext(input, dependencies);
        const { state, snapshot } = context;
        if (state.existingBotPr) result.pr = prUrl(input.repo, state.existingBotPr.number);
        const early = planUpdate(state);
        if (early.action.startsWith('fail')) return { ...result, ...early };
        if (early.action === 'skip-newer-pr') return await reportPreparedRelease(context, { ...result, ...early });
        if (defaultHasNewerSource(context, snapshot.base)) {
            return { ...result, action: 'noop', reason: 'The default branch already contains a newer corpus revision' };
        }
        Object.assign(result, prepareUpdate(context, dependencies.runUpdate));
        if (result.action.startsWith('fail')) return result;
        renderDiff(context, result, snapshot.base);
        if (result.action === 'comment-train') result.pr = prUrl(input.repo, state.openTrainPr.number);
        const candidates = !input.apply || input.closeSuperseded ? await inspectManualPrs(context, snapshot.base) : null;
        if (candidates) result.superseded = candidates.numbers;
        if (input.apply) await applyUpdate(context, result, candidates);
        return result;
    } catch (error) {
        return { ...result, action: 'fail-operation', reason: error instanceof SyntaxError ? 'A repository document is invalid JSON' :
            error instanceof TypeError ? 'Expected repository data was missing or invalid' : error.message };
    }
}

function loadJson(path) { return JSON.parse(readFileSync(path, 'utf8')); }

async function main([subcommand, inFlag, input, outFlag, output]) {
    if (inFlag !== '--json-in' || outFlag !== '--json-out' || !input || !output) throw new Error('Expected <subcommand> --json-in PATH --json-out PATH');
    const settings = loadJson(input);
    let result;
    if (subcommand === 'discover') {
        const api = githubApi();
        result = await discover(api.repos(), api.readFile, settings.only);
    } else if (subcommand === 'update') {
        const { workspace, cli } = settings;
        const borrower = join(workspace, 'consumer');
        const source = join(workspace, 'ai-source');
        result = await updateConsumer(settings, {
            api: githubApi(), git: gitClient(borrower), sourceGit: gitClient(source),
            runUpdate: () => {
                const env = { ...process.env };
                for (const key of ['GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN']) delete env[key];
                return command(cli, ['ai', 'update', '--source', source], { cwd: borrower, env, stdio: ['ignore', 'pipe', 'pipe'] });
            },
        });
    } else if (subcommand === 'summarize') {
        const { discovery, runFailed, directory } = settings;
        const report = discovery ? loadJson(discovery) : { matrix: [], skipped: [] };
        const results = report.skipped.map(({ repo, reason }) => ({ repo, action: reason.split(':')[0], reason }));
        for (const name of directory ? readdirSync(directory) : []) {
            const expected = report.matrix.find(({ repo }) => name === `ai-corpus-update-${repo}`);
            if (expected) {
                const entry = loadJson(join(directory, name, 'result.json'));
                if (entry.repo === expected.repo && typeof entry.action === 'string') results.push(entry);
            }
        }
        if (!discovery || runFailed) results.push({ repo: '(workflow)', action: 'fail-workflow', reason: 'A discovery or update job did not complete successfully' });
        result = summarize(results, report.matrix.map(({ repo }) => repo));
    } else throw new Error('Unknown subcommand');
    writeFileSync(output, `${JSON.stringify(result, null, 2)}\n`);
    return subcommand === 'summarize' ? result.exitCode : 0;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
    try { process.exitCode = await main(process.argv.slice(2)); }
    catch (error) {
        console.error(error instanceof SyntaxError ? 'Invalid controller input or artifact JSON' : error.message);
        process.exitCode = 1;
    }
}
