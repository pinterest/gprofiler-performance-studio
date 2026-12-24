/*
 * Copyright (C) 2023 Intel Corporation
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *    http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

/*
 * What the efficiency opportunity pages work out in the browser: how a size reads, what a reader's
 * own instance prices do to it, what is added to a total, and which actions a row is open to.
 * No React in here, so it runs under `node --test`.
 */

export const HOURS_PER_YEAR = 8760;

export const VIEWS = [
    { key: 'program_review', label: 'Program review' },
    { key: 'vetting', label: 'Vetting queue' },
    { key: 'my_services', label: 'My services' },
    { key: 'rules', label: 'Rules' },
];

export const STAGE_LABELS = {
    pending: 'Being checked',
    draft: 'Draft',
    vetted: 'Vetted',
    done: 'Fixed',
    closed: 'Closed',
    dropped: 'Dropped',
};

const STATUS_LABELS = {
    proposed: 'Waiting for the check',
    check_failed: 'Failed the check',
    checked: 'Waiting for the verifier',
    verified: 'Verified',
    refuted: 'Refuted by the verifier',
    gated: 'Waiting for an expert',
    accepted: 'Accepted, no ticket yet',
    rejected: 'Rejected by an expert',
    ticketed: 'Ticket open',
    declined: 'Declined by the owner',
    fixed: 'Fixed',
    measured: 'Fixed and measured',
    withdrawn: 'No longer reported',
};

export const WHEN_LABELS = {
    now: 'Now',
    after_check: 'After a check',
    after_code_fix: 'After a code fix',
    after_latency_fix: 'After the latency fixes',
};

export const CLAIM_LABELS = {
    measured: 'Measured',
    inferred: 'Inferred',
    hypothesis: 'Hypothesis',
};

export const statusLabel = (row) => {
    if (row.status === 'ticketed' && row.ticket?.closed) return 'Ticket closed, waiting for the next run';
    if (row.status === 'accepted' && row.ticket?.waiting) return `Accepted; no ticket yet: ${row.ticket.waiting}`;
    if (row.status === 'accepted' && row.ticket?.error)
        return 'Accepted; filing the ticket failed and will be tried again';
    return STATUS_LABELS[row.status] || row.status;
};

export const formatUsd = (value) => (value == null ? '' : `$${Math.round(value).toLocaleString('en-US')}`);

export const formatPercent = (fraction) => (fraction == null ? 'n/a' : `${Math.round(fraction * 100)}%`);

/* ------------------------------------------------------------------ the reader's own prices */

export const isPrice = (value) => typeof value === 'number' && Number.isFinite(value) && value > 0;

/** Every instance type the rows run on, with how many clusters run on it. */
export const instanceTypesOf = (rows) => {
    const clusters = new Map();
    rows.forEach((row) => {
        (row.pricing?.instance_types || []).forEach((type) => {
            if (!clusters.has(type)) clusters.set(type, new Set());
            clusters.get(type).add((row.clusters || [])[0]);
        });
    });
    return [...clusters.entries()]
        .map(([type, names]) => ({ type, clusters: names.size }))
        .sort((a, b) => a.type.localeCompare(b.type));
};

/** What the evidence implies an instance type costs an hour, where one cluster runs on that type alone. */
export const impliedHourlyPrice = (rows, type) => {
    const row = rows.find(
        (r) =>
            (r.pricing?.instance_types || []).length === 1 &&
            r.pricing.instance_types[0] === type &&
            r.pricing.hosts > 0 &&
            r.pricing.cluster_usd_per_year > 0
    );
    return row ? row.pricing.cluster_usd_per_year / row.pricing.hosts / HOURS_PER_YEAR : null;
};

/** Keep what is a usable price; anything else in storage or in a form is left out. */
export const cleanPrices = (prices) => {
    const out = {};
    if (!prices || typeof prices !== 'object' || Array.isArray(prices)) return out;
    Object.entries(prices).forEach(([type, value]) => {
        const price = typeof value === 'string' && value.trim() !== '' ? Number(value) : value;
        if (isPrice(price) && type.length <= 50) out[type] = price;
    });
    return out;
};

/**
 * A row's dollars at the reader's prices.
 *
 * The evidence prices a cluster as a whole. A reader's hourly price for the cluster's instance type
 * gives the cluster another cost (hosts x price x hours in a year), and the finding's dollars move
 * in proportion. Only a cluster on one instance type can be repriced: the evidence names the types
 * a cluster runs on, not how many hosts run on each.
 */
export const reprice = (row, prices = {}) => {
    const base = row.usd_per_year ?? null;
    const pricing = row.pricing || {};
    const types = pricing.instance_types || [];
    if (base == null || !types.some((type) => isPrice(prices[type]))) return { usd: base, repriced: false, note: null };
    if (types.length !== 1) {
        return {
            usd: base,
            repriced: false,
            note: `Runs on ${types.length} instance types. The evidence does not say how many hosts run on each, so your prices are not applied.`,
        };
    }
    if (!(pricing.hosts > 0) || !(pricing.cluster_usd_per_year > 0)) {
        return {
            usd: base,
            repriced: false,
            note: 'The evidence has no host count or cost for this cluster, so your prices are not applied.',
        };
    }
    const price = prices[types[0]];
    const clusterUsd = pricing.hosts * price * HOURS_PER_YEAR;
    return {
        usd: Math.round((base * clusterUsd) / pricing.cluster_usd_per_year),
        repriced: true,
        note: `At your price: ${pricing.hosts} x ${types[0]} at $${price} an hour is ${formatUsd(
            clusterUsd
        )} a year, against ${formatUsd(pricing.cluster_usd_per_year)} in the evidence.`,
    };
};

/* ------------------------------------------------------------------ sizes and totals */

/** How a size reads, and whether it may be added to a total. Only counted dollars are. */
export const sizeOf = (row, prices = {}) => {
    const size = row.finding?.size || {};
    const { usd, repriced, note } = reprice(row, prices);
    const common = { kind: row.size_kind, usd, repriced, note, basis: size.basis || '', added: false };
    switch (row.size_kind) {
        case 'counted':
            return { ...common, added: usd != null, text: `${formatUsd(usd)} a year`, qualifier: null };
        case 'upper_bound':
            return { ...common, text: `Up to ${formatUsd(usd)} a year`, qualifier: 'Upper bound, not added to totals' };
        case 'not_counted':
            return { ...common, text: `${formatUsd(usd)} a year`, qualifier: 'For scale only, not a saving' };
        case 'time':
            return {
                ...common,
                text: size.ms_off_path != null ? `${size.ms_off_path} ms off the request` : 'Time off the request',
                qualifier: 'Time, no dollars',
            };
        default:
            return { ...common, text: 'Not sized', qualifier: null };
    }
};

const TOTAL_STAGES = ['draft', 'vetted', 'done'];

/**
 * Dollars a year by stage, the same way the backend adds them: counted sizes only, and draft, vetted
 * and fixed each on their own. Worked out here so a reader's prices reach the totals too.
 */
export const totalsOf = (rows, prices = {}) => {
    const out = {};
    TOTAL_STAGES.forEach((stage) => {
        out[stage] = { usd: 0, count: 0, notAdded: 0, repriced: 0, byWhen: {} };
    });
    rows.forEach((row) => {
        const bucket = out[row.stage];
        if (!bucket) return;
        bucket.count += 1;
        const size = sizeOf(row, prices);
        if (!size.added) {
            bucket.notAdded += 1;
            return;
        }
        bucket.usd += size.usd;
        bucket.repriced += size.repriced ? 1 : 0;
        const when = row.finding?.when || 'unspecified';
        bucket.byWhen[when] = (bucket.byWhen[when] || 0) + size.usd;
    });
    return out;
};

/* ------------------------------------------------------------------ kinds, across services */

/** What kind of opportunity a row is: its group, the rule it rests on and, when it names one, its cost category. */
export const kindKeyOf = (row) => [row.kind?.group || '', row.kind?.rule || '', row.kind?.category || ''].join('|');

export const kindLabel = (row) =>
    [row.kind?.rule_title, row.kind?.category_title].filter(Boolean).join(' · ') || row.group_title || 'Other';

const newKind = (key, label) => ({
    key,
    label,
    services: new Set(),
    count: 0,
    notAdded: 0,
    draft: 0,
    vetted: 0,
    done: 0,
});

const addToKind = (kind, row, size) => {
    kind.services.add(row.clusters?.[0] || row.id);
    kind.count += 1;
    if (size.added) kind[row.stage] += size.usd;
    else kind.notAdded += 1;
};

const closeKind = ({ services, ...kind }) => ({ ...kind, services: services.size });

const largestFirst = (a, b) =>
    b.vetted + b.draft + b.done - (a.vetted + a.draft + a.done) || a.label.localeCompare(b.label);

/**
 * Dollars by kind of opportunity, across services: one entry per group, with a line under it for
 * each rule (and cost category) its findings rest on. A row counts under one kind, and dollars are
 * added the way the totals are (counted sizes only; draft, vetted and fixed each on their own), so
 * the lines of a stage add up to that stage's total.
 */
export const kindsOf = (rows, prices = {}) => {
    const groups = new Map();
    rows.forEach((row) => {
        if (!TOTAL_STAGES.includes(row.stage)) return;
        const groupKey = row.kind?.group || '';
        if (!groups.has(groupKey)) {
            groups.set(groupKey, { ...newKind(groupKey, row.group_title || 'Other'), lines: new Map() });
        }
        const group = groups.get(groupKey);
        const lineKey = kindKeyOf(row);
        if (!group.lines.has(lineKey)) group.lines.set(lineKey, newKind(lineKey, kindLabel(row)));
        const size = sizeOf(row, prices);
        addToKind(group, row, size);
        addToKind(group.lines.get(lineKey), row, size);
    });
    return [...groups.values()]
        .map(({ lines, ...group }) => ({
            ...closeKind(group),
            lines: [...lines.values()].map(closeKind).sort(largestFirst),
        }))
        .sort((a, b) => a.key.localeCompare(b.key));
};

/* ------------------------------------------------------------------ reading and acting */

// A kind filter is a group ('G2') or one line under it ('G2|G2.2|serde').
const matchesKind = (row, kind) => (kind.includes('|') ? kindKeyOf(row) === kind : (row.kind?.group || '') === kind);

export const matchesFilters = (row, { search = '', owner = '', stage = '', kind = '' } = {}) => {
    if (owner && row.owner !== owner) return false;
    if (stage && row.stage !== stage) return false;
    if (kind && !matchesKind(row, kind)) return false;
    const needle = search.trim().toLowerCase();
    if (!needle) return true;
    return [row.id, row.owner, row.group_title, row.finding?.finding, row.finding?.ask, ...(row.clusters || [])].some(
        (text) => typeof text === 'string' && text.toLowerCase().includes(needle)
    );
};

/**
 * What a reader may do with a row in a view. The backend decides in the end; this only keeps
 * buttons that cannot work, or that belong to another reader, off the page. `may_vet` and `may_prioritize` are false when the backend knows the
 * reader and they are not on the list, and null when it cannot tell who is reading.
 */
export const actionsFor = (row, settings = {}, view = 'program_review') => ({
    vet: (row.status === 'gated' || Boolean(row.awaits_sample_review)) && settings.may_vet !== false,
    // A priority is a leader's call and a decline is the owner's: each is offered where that reader works.
    prioritize:
        view !== 'my_services' &&
        ['pending', 'draft', 'vetted'].includes(row.stage) &&
        settings.may_prioritize !== false,
    decline: view === 'my_services' && row.status === 'ticketed',
});

/** The reason in a refused request. The backend sends it as a bare JSON string; validation errors come as a list. */
export const errorMessage = (body, status) => {
    const detail = body && typeof body === 'object' && !Array.isArray(body) ? body.detail : body;
    if (typeof detail === 'string' && detail.trim()) return detail;
    if (Array.isArray(detail)) {
        const parts = detail
            .map((item) => {
                if (!item || typeof item.msg !== 'string') return null;
                const where = Array.isArray(item.loc) ? item.loc.filter((part) => part !== 'body').join('.') : '';
                return where ? `${where}: ${item.msg}` : item.msg;
            })
            .filter(Boolean);
        if (parts.length) return parts.join('; ');
    }
    return `The request failed (${status})`;
};

/** A link out of the page is followed only if it is a web address. Anything else is shown as text. */
export const safeHref = (url) => (typeof url === 'string' && /^https?:\/\/[^\s]+$/i.test(url) ? url : null);

const EVENT_TEXT = {
    proposed: (d) =>
        d?.replaces ? 'Reported again with newer evidence; the checks start over' : 'Reported by the analyzer',
    reraised: () => 'Raised again: its size changed since it was decided',
    reopened: () => 'Raised again after it was fixed',
    withdrawn: () => 'No longer reported by a run that covered its cluster',
    checked: () => 'Passed the recompute check',
    check_failed: (d) => `Failed the recompute check: ${(d?.problems || []).join('; ')}`,
    verdict_supported: (d) => `Verifier: supported, ${formatPercent(d?.confidence)} confident`,
    verdict_conflicting: (d) => `Verifier: conflicts with another finding, ${formatPercent(d?.confidence)} confident`,
    verdict_refuted: (d) => `Verifier: refuted, ${formatPercent(d?.confidence)} confident`,
    gated: (d) => `Sent to an expert: ${(d?.reasons || []).join('; ')}`,
    cleared_for_ticket: (d) =>
        `Cleared for a ticket on the record of its rules${d?.sample ? '; picked for sample review' : ''}`,
    dropped_refuted: () => 'Dropped: the verifier refuted it',
    expert_accepted: (d) => `Accepted${d?.reason ? `: ${d.reason}` : ''}`,
    expert_rejected: (d) => `Rejected: ${d?.reason || ''}`,
    prioritized: (d) =>
        d?.priority
            ? `Marked ${d.priority === 'pursue' ? 'to pursue' : 'for later'}${d.note ? `: ${d.note}` : ''}`
            : 'Priority cleared',
    ticket_filed: (d) =>
        `Ticket ${d?.key || ''} filed in ${d?.project || 'the project'} for ${d?.owner || 'the owner'}`,
    ticket_updated: (d) => `Ticket ${d?.key || ''} linked again`,
    ticket_commented: () => 'Comment posted on the ticket',
    ticket_failed: (d) => `Ticket not filed (attempt ${d?.attempts ?? '?'}): ${d?.error || ''}`,
    ticket_closed: (d) => `Ticket closed${d?.resolution ? ` as ${d.resolution}` : ''}`,
    ticket_reopened: () => 'Ticket reopened',
    size_changed: (d) =>
        `Size changed by ${
            d?.change_pct != null ? `${Math.round(d.change_pct)}%` : 'more than the threshold'
        }; the ticket is told`,
    owner_declined: (d) => `Declined by the owner: ${d?.reason || ''}`,
    fix_resolved: () => 'Fix check: the next run no longer reports it',
    fix_partly_resolved: () => 'Fix check: still reported, but smaller',
    fix_still_open: () => 'Fix check: still reported at the same size',
    outcome_measured: (d) =>
        d?.realized_usd_per_year != null
            ? `Outcome: ${formatUsd(d.realized_usd_per_year)} a year realized, ${formatUsd(
                  d.predicted_usd_per_year
              )} predicted`
            : 'Outcome measured',
    outcome_not_measured: (d) => `Outcome not measured: ${d?.reason || ''}`,
};

export const eventText = (event) => {
    const write = EVENT_TEXT[event.event];
    return write ? write(event.detail || {}).trim() : event.event;
};

/** Who an actor name stands for: a person, or one of the stations. */
export const actorLabel = (actor) => {
    if (typeof actor !== 'string' || !actor) return 'unknown';
    if (actor.startsWith('analyzer:')) return `Analyzer ${actor.slice(9)}`;
    if (actor === 'station:recompute') return 'Recompute check';
    if (actor === 'station:gate') return 'Confidence gate';
    if (actor === 'station:tickets') return 'Ticket workflow';
    if (actor === 'station:fix_check') return 'Fix check';
    if (actor === 'station:outcome') return 'Outcome measure';
    if (actor === 'station:ingest') return 'Run intake';
    if (actor.startsWith('station:')) return `Station ${actor.slice(8)}`;
    return actor;
};

/** One run in a sentence, for the strip above the tables. */
export const runLine = (run) => {
    const dropped = run.malformed + run.check_failed;
    const parts = [
        `${run.received} ${run.received === 1 ? 'finding' : 'findings'} from ${run.clusters_covered} clusters`,
        `${dropped} dropped by the check (analyzer error rate ${formatPercent(run.analyzer_error_rate)})`,
        `${run.refuted} of ${run.verified} refuted by the verifier`,
        `${run.to_expert} sent to an expert`,
    ];
    if (run.cleared_for_ticket) parts.push(`${run.cleared_for_ticket} cleared for a ticket`);
    if (run.withdrawn) parts.push(`${run.withdrawn} no longer reported`);
    return parts.join(' · ');
};
