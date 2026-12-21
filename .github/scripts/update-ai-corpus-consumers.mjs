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
const journalIgnorePath = '.cratis/.gitignore';
const journalRule = 'ai.journal.lock';
const zeroSha = '0'.repeat(40);
const defaultDelivery = 'pull-request';
const releaseTitle = 'Update the Cratis AI corpus';
const stableVersion = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;
const shaPattern = /^[a-f0-9]{40}$/i;
const repoPattern = /^[A-Za-z0-9_.-]{1,100}$/;
const branchPattern = /^[A-Za-z0-9_][A-Za-z0-9_./-]*$/;
const trainMarker = '<!-- cratis-ai-corpus-update -->';
const releaseUrl = version => `https://github.com/Cratis/AI/releases/tag/v${version}`;
const pullTitle = version => `${releaseTitle} to v${version}`;
const prUrl = (repo, number) => `https://github.com/${owner}/${repo}/pull/${number}`;

function deliveryOf(configuration) {
    if (!configuration || typeof configuration !== 'object' || Array.isArray(configuration)) {
        throw new Error('Expected ai.json to contain an object');
    }
    const delivery = configuration.corpusUpdates?.delivery;
    return delivery === undefined ? defaultDelivery : delivery;
}

function rejectedSelections(repos, only, includePrivate) {
    const names = new Set(repos.map(repo => repo.name));
    const rejected = only.filter(name => !names.has(name));
    if (includePrivate) return rejected.map(repo => ({ repo, reason: 'failed:unknown-repository' }));
    if (rejected.length === 0) return [];
    // A name absent from the public listing may be private or invisible to the App.
    return [{ repo: '(selection)', reason: `failed: selected repositories not verified as public: ${rejected.length}` }];
}

function discoveryScope(repos, only, includePrivate) {
    if (!repos.length && (includePrivate || !only.length)) throw new Error('The organization repository list is empty');
    const visible = includePrivate ? repos : repos.filter(repo => repo.visibility === 'public' && repo.private === false);
    return { visible, skipped: rejectedSelections(visible, only, includePrivate) };
}

export async function discover(repos, readFile, only = [], includePrivate = false) {
    const { visible, skipped } = discoveryScope(repos, only, includePrivate === true);
    const matrix = [];
    for (const { name: repo, archived, default_branch: defaultBranch } of visible) {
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

function covers(path, integration) {
    return path === integration.Path || (integration.IsDirectory === true && path.startsWith(`${integration.Path}/`));
}

function needsTreeProof(path, manifests) {
    return path === journalIgnorePath || manifests.some(manifest =>
        (manifest?.Integrations ?? []).some(integration => integration.PreserveExisting && covers(path, integration)));
}

function allows(path, manifests, verifiedAdditions) {
    const key = path.toLowerCase();
    if (key === '.github/workflows' || key.startsWith('.github/workflows/')) return false;
    if (needsTreeProof(path, manifests)) return verifiedAdditions?.has(path) === true;
    if (path === configPath || path === manifestPath || path.startsWith('.cratis/ai/')) return true;
    return manifests.some(manifest => (manifest?.Integrations ?? []).some(integration => covers(path, integration)) ||
        (manifest?.McpServers ?? []).some(server => path === server.Path));
}

export function planUpdate(state) {
    const { delivery, version, existingBotPr, diffVsDefault = [], verifiedAdditions,
        manifestBefore, manifestAfter, openTrainPr, updateError, foreignBranch, branchVersion } = state;
    if (foreignBranch) {
        return { action: 'fail-foreign-commits', reason: 'The update branch or pull request is not proven to be owned by the App' };
    }
    if (atLeast(branchVersion, version) && (existingBotPr || branchVersion !== version)) {
        if (branchVersion === version && delivery === 'pull-request') return { action: 'reconcile-pr' };
        return { action: 'skip-newer-pr', reason: 'The App already prepared this release or a newer one' };
    }
    if (updateError) return { action: 'fail-update', reason: updateError };
    if (diffVsDefault.some(path => !allows(path, [manifestBefore, manifestAfter], verifiedAdditions))) {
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
            !pull.paths.length || pull.paths.some(path => !allows(path, manifests, pull.verifiedAdditions)) || !shaPattern.test(pull.revision ?? '')) continue;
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
        repos: (includePrivate = false) => request(['--paginate', '--slurp',
            `orgs/Cratis/repos?per_page=100&type=${includePrivate === true ? 'all' : 'public'}`]).flat(),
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
    function execute(args, authenticated, encoding = 'utf8') {
        // Keep the per-repo credential out of .git/config and out of the CLI process.
        const config = authenticated ? ['-c', 'credential.helper=', '-c', 'credential.https://github.com.helper=!gh auth git-credential',
            '-c', 'http.followRedirects=false'] : [];
        return run('git', ['-C', directory, '-c', 'core.hooksPath=/dev/null', ...config, ...args],
            { encoding, input: '', env: { ...process.env, GIT_TERMINAL_PROMPT: '0' } });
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
                const before = expectedHead ?? zeroSha;
                writeFileSync(join(hooks, 'pre-push'), `#!/bin/sh\n` +
                    `read -r local oid remote old || exit 1\n` +
                    `[ "$remote" = '${branchRef}' ] && [ "$old" = '${before}' ] || exit 1\n` +
                    `! read -r extra\n`, { mode: 0o700 });
                return execute(['-c', `core.hooksPath=${hooks}`, 'push', 'origin', `HEAD:${branchRef}`], true).status;
            } finally {
                rmSync(hooks, { recursive: true, force: true });
            }
        },
        blob(oid) {
            const result = execute(['cat-file', 'blob', oid], false, 'buffer');
            if (result.status !== 0) throw new Error('Reading a Git blob failed');
            return result.stdout;
        },
        get(args, authenticated = false) {
            const result = execute(args, authenticated);
            if (result.status !== 0) throw new Error(`Git ${args[0]} failed`);
            return result.stdout;
        },
    };
}

function gitSnapshot(git, baseRef) {
    const botRef = `refs/remotes/origin/${branch}`;
    const status = git.try(['show-ref', '--verify', '--quiet', botRef]);
    if (status !== 0 && status !== 1) throw new Error('Could not resolve the remote App branch');
    return {
        base: git.get(['rev-parse', '--verify', baseRef]).trim(),
        botHead: status === 0 ? git.get(['rev-parse', botRef]).trim() : null,
    };
}

function prepareBranch(git, { base, botHead }, bot) {
    git.get(['config', 'user.name', bot.login]);
    git.get(['config', 'user.email', bot.email]);
    const activeHead = botHead && !isAncestor(git, botHead, base) ? botHead : null;
    git.get(['switch', '--create', branch, activeHead ?? base]);
    if (activeHead) mergeBase(git, base);
}

function mergeBase(git, base) {
    if (git.try(['merge', '--no-edit', base]) !== 0) {
        git.try(['merge', '--abort']);
        throw new Error('Merging the current default branch failed; resolve it manually');
    }
}

function isAncestor(git, before, after) {
    return git.try(['merge-base', '--is-ancestor', before, after]) === 0;
}

function appOwnsBranch({ api, endpoint, git, bot }, head) {
    // Do not filter out other actors or activity types: an unbroken App chain must
    // account for the current ref all the way back to its most recent creation.
    const activity = api.pages(`${endpoint}/activity?ref=${encodeURIComponent(branchRef)}&direction=desc`);
    let expected = head;
    for (const event of activity) {
        if (event.ref !== branchRef || event.after !== expected || event.actor?.id !== bot.id) return false;
        if (event.activity_type === 'branch_creation') return event.before === zeroSha;
        if (event.activity_type !== 'push' || !shaPattern.test(event.before ?? '') || event.before === expected ||
            !isAncestor(git, event.before, expected)) return false;
        expected = event.before;
    }
    return false;
}

function appReleaseVersion(git, head, { version, sha }) {
    const stamp = git.get(['log', '-1', '--format=%(trailers:key=Cratis-AI-Release,valueonly)', head]).trim();
    const release = stamp.startsWith('v') ? stamp.slice(1) : '';
    if (!stableVersion.test(release)) throw new Error('The App branch head has no unambiguous release stamp');
    if (release === version && manifest(git, head).SourceRevision !== sha) {
        throw new Error('The App already prepared this release version with a different source SHA');
    }
    return release;
}

function headOf(pull) {
    return { ref: pull.head.ref, repo: pull.head.repo?.full_name, sha: pull.head.sha };
}

function existingUpdate(pulls, repo, bot, botHead, defaultBranch) {
    const candidates = pulls.filter(pull => pull.head.ref === branch && pull.head.repo?.full_name === `${owner}/${repo}`);
    const [pull] = candidates;
    if (!pull) return {};
    const valid = candidates.length === 1 && pull.user.id === bot.id && pull.head.sha === botHead && pull.base.ref === defaultBranch;
    if (!valid) return { foreignBranch: true };
    return { existingBotPr: { number: pull.number } };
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

function treeEntry(git, ref, path) {
    const command = ref
        ? ['ls-tree', '-z', '--format=%(objectmode) %(objectname)%x09%(path)', ref]
        : ['ls-files', '-z', '--stage'];
    const entry = splitPaths(git.get(['--literal-pathspecs', ...command, '--', path]));
    if (!entry.length) return null;
    const match = /^(\d{6}) ([0-9a-f]{40})(?: 0)?\t/.exec(entry[0]);
    if (entry.length !== 1 || !match || entry[0].slice(match[0].length) !== path) {
        throw new Error('The journal or integration path has an unexpected Git entry');
    }
    return { mode: match[1], oid: match[2] };
}

function appendsJournalRule(git, before, after) {
    if (!after || !['100644', '100755'].includes(after.mode) || (before && before.mode !== after.mode)) return false;
    const oldBytes = before ? git.blob(before.oid) : Buffer.alloc(0);
    const bom = Buffer.from([0xef, 0xbb, 0xbf]);
    const lines = oldBytes.subarray(oldBytes.subarray(0, 3).equals(bom) ? 3 : 0);
    if (lines.toString().split('\n').some(line => line.replace(/\r+$/, '') === journalRule)) return false;
    const separator = lines.length && lines.at(-1) !== 10 ? '\n' : '';
    return git.blob(after.oid).equals(Buffer.concat([oldBytes, Buffer.from(`${separator}${journalRule}\n`)]));
}

function createsPreservedLink(git, before, after, integrations, path) {
    if (before || after?.mode !== '120000') return false;
    const target = git.blob(after.oid);
    return integrations.some(link => link.PreserveExisting && link.Path === path &&
        typeof link.Target === 'string' && target.equals(Buffer.from(link.Target)));
}

function verifyTreeAdditions(git, { base, head, paths, manifests }) {
    const additions = new Set();
    const integrations = manifests[1]?.Integrations ?? [];
    for (const path of paths.filter(path => needsTreeProof(path, manifests))) {
        const before = treeEntry(git, base, path);
        const after = treeEntry(git, head, path);
        const allowed = path === journalIgnorePath ? appendsJournalRule(git, before, after)
            : createsPreservedLink(git, before, after, integrations, path);
        if (allowed) additions.add(path);
    }
    return additions;
}

function stagedCorpus(git, base, sha) {
    const manifestBefore = manifest(git, base);
    const manifestAfter = manifest(git, '');
    if (manifestAfter.SourceRevision !== sha) throw new Error('The CLI did not record the pinned source revision');
    const diffVsDefault = splitPaths(git.get([...diffPaths, '--cached', base]));
    const verifiedAdditions = verifyTreeAdditions(git, { base, head: '', paths: diffVsDefault, manifests: [manifestBefore, manifestAfter] });
    return { manifestBefore, manifestAfter, diffVsDefault, verifiedAdditions };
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

function readManualPull(git, base, pull, manifests) {
    if (!shaPattern.test(pull.head.sha)) throw new Error('Invalid manual PR head');
    git.get(['fetch', '--no-tags', 'origin', `refs/pull/${pull.number}/head`], true);
    if (git.get(['rev-parse', 'FETCH_HEAD']).trim() !== pull.head.sha) throw new Error('Manual PR head changed; rerun discovery');
    const common = git.get(['merge-base', base, pull.head.sha]).trim();
    const paths = splitPaths(git.get([...diffPaths, common, pull.head.sha]));
    let revision;
    try { revision = manifest(git, pull.head.sha).SourceRevision; } catch { /* Cannot prove supersession without a manifest. */ }
    const verifiedAdditions = verifyTreeAdditions(git, { base: common, head: pull.head.sha, paths, manifests });
    return { number: pull.number, state: pull.state, title: pull.title, branch: pull.head.ref, head: pull.head.sha, paths, revision, verifiedAdditions };
}

async function manualCandidates({ api, pulls, endpoint, bot, git, sourceGit, state, base, sha, replacement }) {
    const candidates = pulls.filter(pull => pull.user.id !== bot.id && pull.title === releaseTitle &&
        pull.head.ref.startsWith('chore/update-ai-corpus-'));
    if (candidates.length > 20) throw new Error('More than 20 manual corpus PRs in one repository; review them individually');
    const manifests = [state.manifestBefore, state.manifestAfter];
    const actions = await supersededManualPrs(candidates.map(pull => readManualPull(git, base, pull, manifests)),
        revision => isAncestor(sourceGit, revision, sha), manifests, replacement);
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
    const title = pullTitle(version);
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
    const state = { ...existingUpdate(allOpenPulls, repo, bot, snapshot.botHead, defaultBranch), delivery, version, openTrainPr };
    const context = { input, api, git, sourceGit, endpoint, baseRef, bot, pulls, snapshot, state };
    if (!state.foreignBranch && snapshot.botHead) {
        if (!appOwnsBranch(context, snapshot.botHead)) state.foreignBranch = true;
        else state.branchVersion = appReleaseVersion(git, snapshot.botHead, input);
    }
    return context;
}

function readCurrentAppPull({ api, endpoint, bot, snapshot, state, input }) {
    const { number } = state.existingBotPr;
    const current = api.get(`${endpoint}/pulls/${number}`);
    if (current.state !== 'open' || current.user.id !== bot.id || current.head.sha !== snapshot.botHead ||
        current.base.ref !== input.defaultBranch) throw new Error('The App pull request changed; rerun against the current pull request');
    return current;
}

function ensureLabel({ api, endpoint }, number) {
    // This endpoint accepts Pull requests: write for labels on a pull request.
    api.send('POST', `${endpoint}/issues/${number}/labels`, { labels: ['no-release'] });
}

function inspectManualPrs(context, base, replacement) {
    return manualCandidates({ ...context, base, sha: context.input.sha, replacement });
}

function corpusPullBody(version, paths) {
    return renderBody({ version, hooksChanged: paths.some(path => path.startsWith('.cratis/ai/hooks/')) });
}

function reconcilePreparedPull(context, result) {
    const { api, endpoint, git, input, snapshot } = context;
    const current = readCurrentAppPull(context);
    const { number } = current;
    const title = pullTitle(input.version);
    const paths = splitPaths(git.get([...diffPaths, snapshot.base, snapshot.botHead]));
    result.body = corpusPullBody(input.version, paths);
    if (current.title !== title || current.body !== result.body) {
        api.send('PATCH', `${endpoint}/pulls/${number}`, { title, body: result.body });
    }
    if (!current.labels?.some(label => label.name === 'no-release')) ensureLabel(context, number);
}

async function reportPreparedRelease(context, result) {
    const { input, state, snapshot, git } = context;
    const reconcile = input.apply && result.action === 'reconcile-pr';
    let candidates;
    if (!input.apply || (reconcile && input.closeSuperseded)) {
        state.manifestBefore = manifest(git, snapshot.base);
        state.manifestAfter = manifest(git, snapshot.botHead);
        candidates = await inspectManualPrs(context, snapshot.base, result.pr);
        result.superseded = candidates.numbers;
    }
    if (reconcile) {
        reconcilePreparedPull(context, result);
        await candidates?.close();
    }
    return result;
}

function prepareUpdate({ snapshot, bot, git, input, state }, runUpdate) {
    prepareBranch(git, snapshot, bot);
    const updated = runUpdate();
    if (updated.status !== 0) return planUpdate({ ...state, updateError: updateErrors(updated) });
    // Stage in the disposable checkout so deletions and new files are both in the candidate tree.
    git.get(['add', '--all']);
    Object.assign(state, stagedCorpus(git, snapshot.base, input.sha));
    const touched = splitPaths(git.get([...diffPaths, '--cached', 'HEAD']));
    const manifests = [manifest(git, 'HEAD'), state.manifestAfter];
    const verifiedAdditions = verifyTreeAdditions(git, { base: 'HEAD', head: '', paths: touched, manifests });
    if (touched.some(path => !allows(path, manifests, verifiedAdditions))) {
        return { action: 'fail-unmanaged-paths', reason: 'The CLI changed paths outside the managed corpus' };
    }
    return planUpdate(state);
}

function renderDiff({ git, state }, result, base) {
    result.body = corpusPullBody(state.version, state.diffVsDefault);
    result.diffStat = git.get(['diff', '--cached', '--stat', base]).trim();
}

function stampRelease(git, version) {
    git.get(['commit', '--allow-empty', '--message', `${releaseTitle} to v${version}`, '--trailer', `Cratis-AI-Release: v${version}`]);
}

function pushAppBranch(context, action) {
    const { git, snapshot, input, baseRef, state } = context;
    const { sha, delivery, version } = input;
    const pending = splitPaths(git.get([...diffPaths, '--cached', 'HEAD']));
    const head = git.get(['rev-parse', 'HEAD']).trim();
    if (pending.length || head !== snapshot.botHead || state.branchVersion !== version) stampRelease(git, version);
    if (git.push(snapshot.botHead) === 0) return snapshot.base;
    git.get(['fetch', '--prune', 'origin'], true);
    const fresh = gitSnapshot(git, baseRef);
    // Never absorb a concurrent writer on the dedicated branch. Only merge the default branch.
    if (fresh.botHead !== snapshot.botHead || (fresh.botHead && !appOwnsBranch(context, fresh.botHead))) {
        throw new Error('The App branch changed during push; rerun against the current branch');
    }
    assertConfig(git, fresh.base, delivery);
    if (defaultHasNewerSource(context, fresh.base)) throw new Error('The default branch moved to a newer corpus revision');
    const beforeMerge = git.get(['rev-parse', 'HEAD']).trim();
    mergeBase(git, fresh.base);
    Object.assign(state, stagedCorpus(git, fresh.base, sha));
    if (planUpdate(state).action !== action) throw new Error('The update plan changed after fetching the default branch');
    if (git.get(['rev-parse', 'HEAD']).trim() !== beforeMerge) stampRelease(git, version);
    if (git.push(fresh.botHead) !== 0) throw new Error('Pushing the App branch failed after merging the current default branch');
    return fresh.base;
}

async function applyUpdate(context, result, candidates) {
    const { api, endpoint, input, state, bot } = context;
    const { existingBotPr, openTrainPr } = state;
    if (result.action === 'close-noop') {
        const { number } = readCurrentAppPull(context);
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
        if (early.action === 'skip-newer-pr' || early.action === 'reconcile-pr') {
            return await reportPreparedRelease(context, { ...result, ...early });
        }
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
        const includePrivate = settings.includePrivate === true;
        result = await discover(api.repos(includePrivate), api.readFile, settings.only, includePrivate);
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
