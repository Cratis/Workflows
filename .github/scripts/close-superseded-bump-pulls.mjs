// Copyright (c) Cratis. All rights reserved.
// Licensed under the MIT license. See LICENSE file in the project root for full license information.
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const versionPattern = '(?:0|[1-9]\\d*)(?:\\.(?:0|[1-9]\\d*)){0,2}(?:-[0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*)?(?:\\+[0-9A-Za-z-]+(?:\\.[0-9A-Za-z-]+)*)?';

function versionParts(value) {
    if (!new RegExp(`^${versionPattern}$`).test(value)) return null;
    const [core] = value.split('+')[0].split('-');
    // Split at the first hyphen only: prerelease identifiers may themselves contain hyphens.
    const suffix = value.split('+')[0].slice(core.length + 1);
    const identifiers = suffix ? suffix.split('.') : [];
    if (identifiers.some(id => /^\d+$/.test(id) && id.length > 1 && id.startsWith('0'))) return null;
    return { core: core.split('.').map(BigInt).concat([0n, 0n]).slice(0, 3), identifiers };
}

export function compareVersions(left, right) {
    const a = versionParts(left);
    const b = versionParts(right);
    if (!a || !b) throw new Error(`Invalid version: ${!a ? left : right}`);
    for (let index = 0; index < 3; index++) {
        if (a.core[index] !== b.core[index]) return a.core[index] > b.core[index] ? 1 : -1;
    }
    if (!a.identifiers.length || !b.identifiers.length) {
        return a.identifiers.length === b.identifiers.length ? 0 : a.identifiers.length ? -1 : 1;
    }
    for (let index = 0; index < Math.max(a.identifiers.length, b.identifiers.length); index++) {
        const x = a.identifiers[index];
        const y = b.identifiers[index];
        if (x === y) continue;
        if (x === undefined || y === undefined) return x === undefined ? -1 : 1;
        const numericX = /^\d+$/.test(x);
        const numericY = /^\d+$/.test(y);
        if (numericX !== numericY) return numericX ? -1 : 1;
        return (numericX ? BigInt(x) > BigInt(y) : x > y) ? 1 : -1;
    }
    return 0;
}

function dependencyName(value) {
    return value.trim().toLowerCase().replace(/^cratis\s+/, '').replace(/^the stage images and packages$/, 'stage');
}

export function parseTitle(title) {
    if (!/^Bump /i.test(title)) return null;
    const dependencies = {};
    // An "and" inside a dependency name (Stage images and packages) is not a separator.
    const segments = title.slice(5).split(new RegExp(`(?<= to ${versionPattern}) and `, 'i'));
    for (const segment of segments) {
        const match = segment.match(new RegExp(`^(.+?)(?: from ${versionPattern})? to (${versionPattern})$`, 'i'));
        if (!match || !versionParts(match[2])) return null;
        const name = dependencyName(match[1]);
        if (Object.hasOwn(dependencies, name)) return null;
        Object.defineProperty(dependencies, name, { value: match[2], enumerable: true });
    }
    return dependencies;
}

export function decodeBranch(branch) {
    const match = branch.match(new RegExp(`^align-versions/stage-(${versionPattern})-scene-(${versionPattern})-screenplay-(${versionPattern})$`));
    if (!match || match.slice(1).some(version => !versionParts(version))) return null;
    return { stage: match[1], scene: match[2], screenplay: match[3] };
}

function dependencies(pull) {
    return decodeBranch(pull.head.ref) ?? parseTitle(pull.title);
}

export function supersedes(newer, older) {
    if (newer.number === older.number || newer.base.ref !== older.base.ref ||
        !(Date.parse(newer.created_at) > Date.parse(older.created_at))) return false;
    const next = dependencies(newer);
    const previous = dependencies(older);
    if (!next || !previous) return false;
    const comparisons = Object.entries(previous).map(([name, version]) =>
        Object.hasOwn(next, name) ? compareVersions(next[name], version) : -1);
    return comparisons.every(value => value >= 0) && comparisons.some(value => value > 0);
}

const bot = { login: 'github-actions[bot]', id: 41898282 };
const isWorkflowBot = user => user?.id === bot.id && user.login === bot.login;
const shaPattern = /^[0-9a-f]{40}$/;
const receiptPrefix = 'cratis-superseded-bump-v1:';
const identity = pull => [pull.number, pull.head.repo?.full_name ?? null, pull.base.ref, pull.head.ref, pull.head.sha];
const sameIdentity = (pull, expected) => JSON.stringify(identity(pull)) === JSON.stringify(expected);
const keptOpen = pull => pull.labels.some(label => label.name.toLowerCase() === 'keep-open');
const trusted = (pull, { repository, authors = bot.login, branchPrefixes = 'align-versions/' }) =>
    words(authors).some(author => author.toLowerCase() === pull.user.login.toLowerCase()) &&
    pull.head.repo?.full_name.toLowerCase() === repository.toLowerCase() &&
    words(branchPrefixes).some(prefix => pull.head.ref.startsWith(prefix));

const dependabot = pull => /^dependabot(?:\[bot\])?$/i.test(pull.user.login);
const words = value => value.split(/\s+/).filter(Boolean);

export function planActions(pulls, options) {
    const candidates = pulls.filter(pull => pull.state === 'open' && !dependabot(pull))
        .sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at) || b.number - a.number);
    const replacements = candidates.filter(pull => trusted(pull, options));
    return candidates.flatMap(pull => {
        if (keptOpen(pull)) return [];
        const replacement = replacements.find(candidate => supersedes(candidate, pull));
        if (!replacement) return [];
        const close = trusted(pull, options);
        return [{ number: pull.number, supersededBy: replacement.number, body: `Superseded by #${replacement.number}`,
            close, deleteBranch: close ? pull.head.ref : null,
            head: identity(pull), replacement: identity(replacement) }];
    });
}

function marker(action) {
    return `${receiptPrefix}${Buffer.from(JSON.stringify([action.head, action.replacement])).toString('base64url')}`;
}

function receipts(comments) {
    return comments.flatMap(comment => {
        const match = comment.body?.match(/\n<!-- cratis-superseded-bump-v1:([A-Za-z0-9_-]+) -->$/);
        if (!match || !isWorkflowBot(comment.user)) return [];
        try {
            const [head, replacement] = JSON.parse(Buffer.from(match[1], 'base64url'));
            const valid = entry => Array.isArray(entry) && entry.length === 5 &&
                Number.isSafeInteger(entry[0]) && entry.slice(1).every(value => typeof value === 'string') && shaPattern.test(entry[4]);
            if (!valid(head) || !valid(replacement)) return [];
            return [{ number: head[0], supersededBy: replacement[0], head, replacement, createdAt: comment.created_at }];
        } catch {
            return [];
        }
    });
}

async function revalidate(api, action, options, state) {
    const pull = await api.getPull(action.number);
    const replacement = await api.getPull(action.supersededBy);
    return pull.state === state && (state !== 'closed' || pull.merged === false) && (replacement.state === 'open' || (state === 'closed' && replacement.merged === true)) &&
        !dependabot(pull) && !dependabot(replacement) && !keptOpen(pull) &&
        trusted(pull, options) && trusted(replacement, options) && supersedes(replacement, pull) &&
        sameIdentity(pull, action.head) && sameIdentity(replacement, action.replacement) &&
        shaPattern.test(pull.head.sha) && shaPattern.test(replacement.head.sha);
}

async function deleteIfEligible(api, action, options, log) {
    const [, repo, , ref, sha] = action.head;
    const otherUsers = (await api.listPulls('open', ref)).some(pull => pull.head.ref === ref &&
        pull.head.repo?.full_name.toLowerCase() === repo.toLowerCase());
    if (otherUsers || !await revalidate(api, action, options, 'closed')) {
        log(`Leaving the branch for #${action.number} unchanged: eligibility changed.`);
        return;
    }
    if (await api.deleteBranch(ref, sha) === 'changed') {
        log(`Leaving the branch for #${action.number} unchanged: the head changed.`);
    }
}

function eventsSince(events, timestamp) {
    return events.filter(event => !(Date.parse(event.created_at) < timestamp));
}

async function retryableReceipt(api, action, previous) {
    if (previous.length !== 1 || marker(previous[0]) !== marker(action)) return false;
    const since = Date.parse(previous[0].createdAt);
    return Number.isFinite(since) && !eventsSince(await api.listEvents(action.number), since).some(event =>
        ['closed', 'reopened', 'head_ref_deleted', 'head_ref_restored'].includes(event.event));
}

async function corroborateReceipt(api, pull, previous) {
    const [receipt] = previous;
    const since = Date.parse(receipt.createdAt);
    const closedAt = Date.parse(pull.closed_at);
    if (previous.length !== 1 || !sameIdentity(pull, receipt.head) ||
        !Number.isFinite(since) || !(closedAt >= since)) return false;
    const events = eventsSince(await api.listEvents(pull.number), since);
    const closes = events.filter(event => event.event === 'closed');
    return closes.length === 1 && isWorkflowBot(closes[0].actor) && Date.parse(closes[0].created_at) === closedAt &&
        !events.some(event => ['reopened', 'head_ref_deleted', 'head_ref_restored'].includes(event.event));
}

async function recoverBranches(api, options, processed, dryRun, log) {
    for (const { ref, sha } of await api.listBranchHeads(words(options.branchPrefixes))) {
        let confirmed;
        for await (const pull of api.pullPages('closed', ref)) {
            if (processed.has(pull.number) || pull.state !== 'closed' || pull.merged_at !== null ||
                pull.head.ref !== ref || pull.head.sha !== sha || dependabot(pull) ||
                !trusted(pull, options) || keptOpen(pull)) continue;
            const previous = receipts(await api.listComments(pull.number));
            if (!previous.length) continue;
            if (!await corroborateReceipt(api, pull, previous)) {
                log(`Leaving the branch for #${pull.number} unchanged: cleanup receipt could not be confirmed.`);
                continue;
            }
            if (confirmed) {
                log(`Leaving the branch for #${pull.number} unchanged: more than one cleanup receipt matches.`);
                confirmed = undefined;
                break;
            }
            [confirmed] = previous;
        }
        if (confirmed) {
            log(`Found a cleanup receipt for #${confirmed.number}.`);
            if (!dryRun) await deleteIfEligible(api, confirmed, options, log);
        }
    }
}

export async function run({ api, repository, authors, branchPrefixes = 'align-versions/', dryRun = false, log = console.log }) {
    const options = { repository, authors, branchPrefixes };
    const actions = planActions(await api.listPulls('open'), options);
    const processed = new Set();
    for (const action of actions) {
        const comments = await api.listComments(action.number);
        const previous = receipts(comments);
        action.comment = !comments.some(comment => comment.body === action.body);
        log(JSON.stringify(action));
        if (dryRun) continue;
        if (!action.close) {
            if (action.comment) await api.comment(action.number, action.body);
            continue;
        }
        const matching = previous.length && await retryableReceipt(api, action, previous);
        if ((previous.length && !matching) || !await revalidate(api, action, options, 'open')) {
            log(`Leaving #${action.number} unchanged: the current eligibility or cleanup receipt could not be confirmed.`);
            continue;
        }
        if (!matching) {
            await api.comment(action.number, `${action.body}\n<!-- ${marker(action)} -->`);
            if (!await revalidate(api, action, options, 'open')) {
                log(`Leaving #${action.number} unchanged: eligibility changed.`);
                continue;
            }
        }
        await api.close(action.number);
        processed.add(action.number);
        await deleteIfEligible(api, action, options, log);
    }
    await recoverBranches(api, options, processed, dryRun, log);
    return actions;
}

// Use a fresh bare Git context with no runner or caller configuration. The
// expectation is compared by receive-pack, not by a separate REST deletion.
export function deleteWithLease(url, branch, sha, config = {}) {
    if (!shaPattern.test(sha)) throw new Error('Invalid expected branch head');
    const directory = mkdtempSync(join(tmpdir(), 'cratis-bump-cleanup-'));
    const env = { PATH: process.env.PATH, HOME: directory, XDG_CONFIG_HOME: directory,
        GIT_CONFIG_NOSYSTEM: '1', GIT_TERMINAL_PROMPT: '0', LC_ALL: 'C' };
    for (const [index, [key, value]] of Object.entries(config).entries()) {
        env[`GIT_CONFIG_KEY_${index}`] = key;
        env[`GIT_CONFIG_VALUE_${index}`] = value;
    }
    env.GIT_CONFIG_COUNT = String(Object.keys(config).length);
    const git = (...args) => {
        const result = spawnSync('git', args, { cwd: directory, env, encoding: 'utf8' });
        if (result.error) throw result.error;
        return result;
    };
    const ref = `refs/heads/${branch}`;
    try {
        if (git('check-ref-format', ref).status !== 0 || git('init', '--bare', '--template=').status !== 0) {
            throw new Error('Cannot initialize isolated branch cleanup');
        }
        const read = git('ls-remote', '--refs', url, ref);
        if (read.status !== 0) throw new Error('Cannot inspect cleanup branch');
        if (!read.stdout) return 'absent';
        if (read.stdout !== `${sha}\t${ref}\n`) return 'changed';
        const push = git('push', '--porcelain', `--force-with-lease=${ref}:${sha}`, url, `:${ref}`);
        if (push.status === 0) return 'deleted';
        if (push.stdout.includes('(stale info)')) return 'changed';
        // The ref may have changed after advertisement but before receive-pack.
        const current = git('ls-remote', '--refs', url, ref);
        if (current.status === 0 && current.stdout !== read.stdout) return current.stdout ? 'changed' : 'absent';
        throw new Error('Leased branch deletion failed');
    } finally {
        rmSync(directory, { recursive: true, force: true });
    }
}

const pageSize = 25;
const maxBuffer = 8 * 1024 * 1024;
const actorFields = '{login, id}';
const pullFields = `{number, title, state, created_at, closed_at, merged_at, merged, user: (.user | ${actorFields}),
    labels: [.labels[] | {name}], base: {ref: .base.ref},
    head: {ref: .head.ref, sha: .head.sha, repo: (.head.repo | if . == null then null else {full_name} end)}}`;

export function githubApi(repository) {
    const endpoint = `repos/${repository}`;
    const owner = repository.split('/')[0];
    function request(method, path, body, projection) {
        const args = ['api', '--method', method, path];
        if (projection) args.push('--jq', projection);
        if (body) args.push('--input', '-');
        const output = execFileSync('gh', args, { encoding: 'utf8', maxBuffer, input: body ? JSON.stringify(body) : undefined });
        return output.trim() ? JSON.parse(output) : null;
    }
    function* pages(path, params, fields) {
        for (let page = 1; ; page++) {
            const query = new URLSearchParams({ ...params, per_page: pageSize, page });
            const items = request('GET', `${endpoint}/${path}?${query}`, null, `map(${fields})`);
            if (!Array.isArray(items)) throw new Error('Expected a GitHub results page');
            yield* items;
            if (items.length < pageSize) return;
        }
    }
    function pullPages(state, ref) {
        if (state !== 'open' && !ref) throw new Error('Recovery requires an exact branch');
        return pages('pulls', ref ? { state, head: `${owner}:${ref}` } : { state }, pullFields);
    }
    return {
        listPulls: async (state, ref) => [...pullPages(state, ref)],
        pullPages,
        listBranchHeads: async prefixes => {
            const unique = new Map();
            for (const prefix of new Set(prefixes)) {
                const path = prefix.split('/').map(encodeURIComponent).join('/');
                const heads = request('GET', `${endpoint}/git/matching-refs/heads/${path}`, null,
                    'map(select(.object.type == "commit") | {ref, sha: .object.sha})');
                if (!Array.isArray(heads)) throw new Error('Expected matching GitHub branch refs');
                for (const head of heads) {
                    if (head.ref.startsWith(`refs/heads/${prefix}`) && shaPattern.test(head.sha)) {
                        unique.set(head.ref.slice('refs/heads/'.length), head.sha);
                    }
                }
            }
            return Array.from(unique, ([ref, sha]) => ({ ref, sha }));
        },
        getPull: async number => request('GET', `${endpoint}/pulls/${number}`, null, pullFields),
        listEvents: async number => [...pages(`issues/${number}/timeline`, {},
            `{event, created_at, actor: (.actor | ${actorFields})}`)],
        listComments: async number => [...pages(`issues/${number}/comments`, {},
            `{body, created_at, user: (.user | ${actorFields})}`)],
        comment: async (number, body) => request('POST', `${endpoint}/issues/${number}/comments`, { body }, '{id}'),
        close: async number => request('PATCH', `${endpoint}/pulls/${number}`, { state: 'closed' }, '{number}'),
        deleteBranch: async (branch, sha) => {
            if (!process.env.GH_TOKEN) throw new Error('Missing branch cleanup credential');
            const auth = Buffer.from(`x-access-token:${process.env.GH_TOKEN}`).toString('base64');
            return deleteWithLease(`https://github.com/${repository}.git`, branch, sha, {
                'http.https://github.com/.extraHeader': `Authorization: Basic ${auth}`,
                'http.followRedirects': 'false',
            });
        },
    };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
    const repository = process.env.GITHUB_REPOSITORY;
    if (!/^Cratis\/[A-Za-z0-9_.-]+$/i.test(repository ?? '')) throw new Error('GITHUB_REPOSITORY must name a Cratis repository');
    const dryRun = process.env.DRY_RUN ?? 'false';
    if (!['true', 'false'].includes(dryRun)) throw new Error('DRY_RUN must be true or false');
    const actions = await run({ api: githubApi(repository), repository, authors: process.env.AUTHORS,
        branchPrefixes: process.env.BRANCH_PREFIXES, dryRun: dryRun === 'true' });
    console.log(`${dryRun === 'true' ? 'Dry run' : 'Completed'}: ${actions.length} superseded bump PR(s)`);
}
