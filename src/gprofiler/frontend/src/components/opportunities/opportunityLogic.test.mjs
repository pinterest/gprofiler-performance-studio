/*
 * Tests for what the efficiency opportunity pages work out in the browser:
 *
 *     node --test src/gprofiler/frontend/src/components/opportunities/opportunityLogic.test.mjs
 *
 * The rows are the synthetic demo (a made-up serving stack). Expected dollars are worked out by hand.
 */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import {
    actionsFor,
    blockingFactorsOf,
    cleanPrices,
    conclusionLine,
    errorMessage,
    factorLine,
    eventText,
    impliedHourlyPrice,
    instanceTypesOf,
    kindsOf,
    matchesFilters,
    openFactorsOf,
    reprice,
    runLine,
    safeHref,
    sizeOf,
    statusLabel,
    totalsOf,
    wouldBeOf,
} from './opportunityLogic.mjs';

const row = (id, stage, status, sizeKind, usd, pricing, extra = {}) => ({
    id,
    stage,
    status,
    size_kind: sizeKind,
    usd_per_year: usd,
    owner: 'ranking-team',
    clusters: [id.replace(/^g\d-/, '')],
    pricing: { cluster_usd_per_year: null, hosts: null, instance_types: [], ...pricing },
    finding: { finding: `${id} finding`, ask: 'ask', when: 'now', size: { kind: sizeKind, usd_per_year: usd } },
    ...extra,
});

// 250 hosts of one type, $1,500,000 a year in the evidence; the finding frees 60% of it.
const RANKER = row('g1-ranker', 'done', 'measured', 'counted', 900000, {
    cluster_usd_per_year: 1500000,
    hosts: 250,
    instance_types: ['m7g.2xlarge'],
});
const FEED_API = row('g2-feed-api', 'vetted', 'ticketed', 'counted', 1312000, {
    cluster_usd_per_year: 2400000,
    hosts: 400,
    instance_types: ['c7g.4xlarge'],
});
const FEATURE_STORE = row('g3-feed-api-feature-store', 'vetted', 'ticketed', 'time', null, {});
const NOTIF = row('g1-notif-worker', 'draft', 'gated', 'counted', 240000, {
    cluster_usd_per_year: 600000,
    hosts: 100,
    instance_types: ['c7g.2xlarge'],
});
const KV_CACHE = row('g1-kv-cache', 'draft', 'gated', 'upper_bound', 576000, {
    cluster_usd_per_year: 800000,
    hosts: 80,
    instance_types: ['r7g.4xlarge'],
});
const DECLINED = row('g2-search-root', 'closed', 'declined', 'counted', 208000, {});
const DEMO = [NOTIF, FEED_API, RANKER, KV_CACHE, FEATURE_STORE, DECLINED];

// What two of the clusters spend on serialization: 21% of feed-api's cost and 3% of ranker's. Upper bounds.
// The response waits on feed-api, so its share is part of the latency fix; ranker's saves cost only.
const FEED_SERDE = row('g2-feed-api-serde', 'draft', 'gated', 'upper_bound', 504000, FEED_API.pricing, {
    clusters: ['feed-api'],
});
const RANKER_SERDE = row('g1-ranker-serde', 'draft', 'gated', 'upper_bound', 45000, RANKER.pricing, {
    clusters: ['ranker'],
});

// The same rows with what kind of opportunity each is, as the backend sends it.
const kind = (group, rule, ruleTitle, category = null, categoryTitle = null) => ({
    group,
    rule,
    rule_title: ruleTitle,
    category,
    category_title: categoryTitle,
});
const HOTTER = { group_title: 'Can run hotter' };
const LATENCY = { group_title: 'Latency first' };
const SERDE = kind('G2', 'G2.2', 'CPU by cost category', 'serde', 'Serialization');
const SERDE_COST_ONLY = kind('G1', 'G1.7', 'CPU by cost category, cost only', 'serde', 'Serialization');
const DEMO_KINDS = [
    { ...NOTIF, ...HOTTER, kind: kind('G1', 'G1.2', 'Waiting on an outside party') },
    { ...FEED_API, ...LATENCY, kind: kind('G2', 'G2.1', 'Where latency breaks under load') },
    { ...RANKER_SERDE, ...HOTTER, kind: SERDE_COST_ONLY },
    { ...FEED_SERDE, ...LATENCY, kind: SERDE },
    { ...RANKER, ...HOTTER, kind: kind('G1', 'G1.1', 'Off the path') },
    { ...KV_CACHE, ...HOTTER, kind: kind('G1', 'G1.1', 'Off the path') },
    { ...FEATURE_STORE, group_title: 'Downstream calls', kind: kind('G3', 'G3.1', 'Serial rounds of the same call') },
    { ...DECLINED, ...LATENCY, kind: kind('G2', 'G2.1', 'Where latency breaks under load') },
];

// Findings that passed the check and are not opportunities, as the backend sends them: no size of their own.
const factor = (name, title, state, basis, answeredBy = null) => ({
    factor: name,
    title,
    state,
    basis,
    answered_by: answeredBy,
});
const MEMORY = factor('memory', 'Memory leaves room for fewer hosts', 'clear', 'memory at 70% p95, limit 90%');
// Every host of kv-cache holds a shard, and nothing says how many are spare replicas.
const KV_OPEN = row('g1-kv-cache', 'not_concluded', 'not_concluded', 'not_sized', null, KV_CACHE.pricing, {
    ...HOTTER,
    kind: kind('G1', 'G1.1', 'Off the path'),
    conclusion: 'not_concluded',
    factors: [
        MEMORY,
        factor(
            'shard',
            'Hosts hold no shard, or hold spare replicas',
            'not_checked',
            'each host holds a shard, and the evidence does not say how many are spare',
            'utilization.spare_replica_pct'
        ),
    ],
    if_it_applies: { kind: 'upper_bound', usd_per_year: 576000, basis: '72% by CPU, if replicas could go' },
});
// upload-spool runs cold, and its disks would be busy 165% of the time with the hosts its CPU could spare gone.
const SPOOL_RULED_OUT = row(
    'g1-upload-spool',
    'does_not_apply',
    'does_not_apply',
    'not_sized',
    null,
    {},
    {
        ...HOTTER,
        kind: kind('G1', 'G1.1', 'Off the path'),
        conclusion: 'does_not_apply',
        factors: [
            MEMORY,
            factor(
                'disk_io',
                'Disk I/O keeps up with fewer hosts',
                'blocks',
                'disk I/O at 55% p95, 165% with 67% fewer hosts'
            ),
        ],
        if_it_applies: null,
    }
);
// search-root's data would cost more to move than its compression costs in CPU: the only finding of its
// kind, and it is ruled out.
const SEARCH_COMPRESSION = row(
    'g2-search-root-compression',
    'does_not_apply',
    'does_not_apply',
    'not_sized',
    null,
    {},
    {
        ...LATENCY,
        clusters: ['search-root'],
        kind: kind('G2', 'G2.2', 'CPU by cost category', 'compression', 'Compression'),
        conclusion: 'does_not_apply',
        factors: [
            factor(
                'transfer_cost',
                'Less compression costs less than it saves',
                'blocks',
                'uncompressed, its data would cost $98,550 a year more to move, against $60,000 of CPU'
            ),
        ],
    }
);
const ASIDE = [KV_OPEN, SPOOL_RULED_OUT, SEARCH_COMPRESSION];

describe('findings that are not opportunities', () => {
    it('shows no size for a finding that is not concluded or does not apply, whatever prices the reader has', () => {
        const read = (r) => {
            const { text, added, qualifier, usd, repriced } = sizeOf(r, { 'r7g.4xlarge': 0.5 });
            return { text, added, qualifier, usd, repriced };
        };
        assert.deepEqual(read(KV_OPEN), {
            text: 'Not concluded',
            added: false,
            qualifier: 'No size until its factors are checked',
            usd: null,
            repriced: false,
        });
        assert.deepEqual(read(SPOOL_RULED_OUT), {
            text: 'Does not apply',
            added: false,
            qualifier: null,
            usd: null,
            repriced: false,
        });
    });

    it('keeps what an open finding would be worth for that finding alone, marked as what it is', () => {
        assert.deepEqual(wouldBeOf(KV_OPEN), {
            text: 'Up to $576,000 a year',
            basis: '72% by CPU, if replicas could go',
        });
        assert.equal(wouldBeOf(SPOOL_RULED_OUT), null);
        assert.equal(wouldBeOf(RANKER), null);
        // A finding that applies has its size, even if an old would-be figure were still attached.
        assert.equal(wouldBeOf({ ...RANKER, conclusion: 'applies', if_it_applies: KV_OPEN.if_it_applies }), null);
    });

    it('adds them to no total', () => {
        assert.deepEqual(totalsOf([...DEMO, ...ASIDE]), totalsOf(DEMO));
    });

    it('counts them on the line of their kind, with no dollars', () => {
        const kinds = kindsOf([...DEMO_KINDS, ...ASIDE]);
        const before = kindsOf(DEMO_KINDS);
        const [hotter, latency] = kinds;
        // Can run hotter: kv-cache waits for evidence, upload-spool was ruled out. Both are off the path.
        assert.deepEqual([hotter.open, hotter.ruledOut], [1, 1]);
        assert.deepEqual(
            [hotter.lines[0].label, hotter.lines[0].open, hotter.lines[0].ruledOut],
            ['Off the path', 1, 1]
        );
        // Compression has no opportunity at all: its line is there so a reader sees the kind was looked at.
        const compression = latency.lines.find((line) => line.key === 'G2|G2.2|compression');
        assert.deepEqual(compression, {
            key: 'G2|G2.2|compression',
            label: 'CPU by cost category · Compression',
            services: 0,
            count: 0,
            notAdded: 0,
            draft: 0,
            vetted: 0,
            done: 0,
            upTo: { draft: 0, vetted: 0, done: 0 },
            open: 0,
            ruledOut: 1,
        });
        // Every dollar and every count of opportunities is what it was without them.
        const money = (list) => list.map((k) => [k.count, k.services, k.draft, k.vetted, k.done, k.upTo]);
        assert.deepEqual(money(kinds), money(before));
    });

    it('names the factors that hold a finding where it is', () => {
        assert.deepEqual(
            openFactorsOf(KV_OPEN).map((f) => [f.factor, f.answered_by]),
            [['shard', 'utilization.spare_replica_pct']]
        );
        assert.deepEqual(
            blockingFactorsOf(SPOOL_RULED_OUT).map((f) => f.factor),
            ['disk_io']
        );
        assert.deepEqual(
            [openFactorsOf(SPOOL_RULED_OUT), blockingFactorsOf(KV_OPEN), openFactorsOf(RANKER)],
            [[], [], []]
        );
    });

    it('says in a sentence what the factors add up to', () => {
        assert.equal(
            conclusionLine(KV_OPEN),
            '1 of 2 factors not checked: the evidence does not answer it, so nothing is concluded and no size is counted.'
        );
        assert.equal(conclusionLine(SPOOL_RULED_OUT), '1 of 2 factors rules it out, so the rule does not apply here.');
        // More than one: the sentence agrees with the count.
        const both = (state) => ({
            ...SPOOL_RULED_OUT,
            conclusion: state === 'blocks' ? 'does_not_apply' : 'not_concluded',
            factors: SPOOL_RULED_OUT.factors.map((f) => ({ ...f, state })),
        });
        assert.equal(conclusionLine(both('blocks')), '2 of 2 factors rule it out, so the rule does not apply here.');
        assert.equal(
            conclusionLine(both('not_checked')),
            '2 of 2 factors not checked: the evidence does not answer them, so nothing is concluded and no size is counted.'
        );
        assert.equal(
            conclusionLine({ conclusion: 'applies', factors: [MEMORY, MEMORY] }),
            'All 2 factors of its rules are clear, so the rule applies.'
        );
        assert.equal(
            conclusionLine({ conclusion: 'applies', factors: [MEMORY] }),
            'The one factor of its rules is clear, so the rule applies.'
        );
        assert.equal(
            conclusionLine({ conclusion: 'applies', factors: [] }),
            'Its rules name no other factor to check.'
        );
        assert.equal(factorLine({ findings: 3, clusters: 2 }), '3 findings on 2 clusters');
        assert.equal(factorLine({ findings: 1, clusters: 1 }), '1 finding on 1 cluster');
    });

    it('offers no action on them: nothing to vet, rank or decline', () => {
        ASIDE.forEach((r) => {
            ['program_review', 'vetting', 'my_services'].forEach((view) => {
                assert.deepEqual(actionsFor(r, {}, view), { vet: false, prioritize: false, decline: false }, r.id);
            });
        });
        assert.equal(statusLabel(KV_OPEN), 'Waiting for evidence');
        assert.equal(statusLabel(SPOOL_RULED_OUT), 'Looked at, nothing to do');
    });
});

describe('reprice', () => {
    it('moves a saving in proportion to what the cluster costs at the reader price', () => {
        // 250 hosts x $0.50 x 8760 h = $1,095,000 a year; 60% of that is $657,000.
        const priced = reprice(RANKER, { 'm7g.2xlarge': 0.5 });
        assert.equal(priced.usd, 657000);
        assert.equal(priced.repriced, true);
        assert.match(priced.note, /\$1,095,000 a year, against \$1,500,000 in the evidence/);
    });

    it('keeps the evidence figure when the reader has no price for the instance type', () => {
        assert.deepEqual(reprice(RANKER, { 'c7g.4xlarge': 0.5 }), { usd: 900000, repriced: false, note: null });
        assert.deepEqual(reprice(RANKER), { usd: 900000, repriced: false, note: null });
    });

    it('does not reprice a cluster on several instance types, and says why', () => {
        const mixed = { ...RANKER, pricing: { ...RANKER.pricing, instance_types: ['m7g.2xlarge', 'm6g.2xlarge'] } };
        const priced = reprice(mixed, { 'm7g.2xlarge': 0.5 });
        assert.equal(priced.usd, 900000);
        assert.equal(priced.repriced, false);
        assert.match(priced.note, /2 instance types/);
    });

    it('does not reprice when the evidence has no host count or cost', () => {
        const bare = { ...RANKER, pricing: { ...RANKER.pricing, hosts: null } };
        const priced = reprice(bare, { 'm7g.2xlarge': 0.5 });
        assert.equal(priced.usd, 900000);
        assert.equal(priced.repriced, false);
        assert.match(priced.note, /no host count or cost/);
    });

    it('leaves a size without dollars without dollars', () => {
        const timed = { ...FEATURE_STORE, pricing: RANKER.pricing };
        assert.deepEqual(reprice(timed, { 'm7g.2xlarge': 0.5 }), { usd: null, repriced: false, note: null });
    });
});

describe('sizeOf', () => {
    it('reads each kind of size in its own words, and only counted dollars may be added', () => {
        const read = (r) => {
            const { text, added, qualifier } = sizeOf(r);
            return { text, added, qualifier };
        };
        assert.deepEqual(read(RANKER), { text: '$900,000 a year', added: true, qualifier: null });
        assert.deepEqual(read(KV_CACHE), {
            text: 'Up to $576,000 a year',
            added: false,
            qualifier: 'Upper bound, not added to totals',
        });
        assert.deepEqual(read(row('g4-scorer-gpu-memory', 'draft', 'gated', 'not_counted', 3000000, {})), {
            text: '$3,000,000 a year',
            added: false,
            qualifier: 'For scale only, not a saving',
        });
        const timed = { ...FEATURE_STORE, finding: { size: { kind: 'time', ms_off_path: 45 } } };
        assert.deepEqual(read(timed), { text: '45 ms off the request', added: false, qualifier: 'Time, no dollars' });
        assert.deepEqual(read(row('g4-scorer-gpu-tracing', 'draft', 'gated', 'not_sized', null, {})), {
            text: 'Not sized',
            added: false,
            qualifier: null,
        });
    });
});

describe('totalsOf', () => {
    it('adds counted dollars by stage and keeps draft, vetted and fixed apart', () => {
        const totals = totalsOf(DEMO);
        // Vetted: feed-api $1,312,000; the feature-store finding is time and is not added.
        assert.deepEqual(totals.vetted, {
            usd: 1312000,
            count: 2,
            notAdded: 1,
            repriced: 0,
            byWhen: { now: 1312000 },
        });
        // Draft: notif-worker $240,000; the kv-cache $576,000 is an upper bound and is not added.
        assert.deepEqual(totals.draft, { usd: 240000, count: 2, notAdded: 1, repriced: 0, byWhen: { now: 240000 } });
        assert.deepEqual(totals.done, { usd: 900000, count: 1, notAdded: 0, repriced: 0, byWhen: { now: 900000 } });
    });

    it('leaves declined, rejected and dropped rows out of every total', () => {
        const totals = totalsOf([DECLINED, row('g1-x', 'dropped', 'check_failed', 'counted', 5000000, {})]);
        assert.deepEqual(
            Object.values(totals).map((bucket) => [bucket.usd, bucket.count]),
            [
                [0, 0],
                [0, 0],
                [0, 0],
            ]
        );
    });

    it('carries the reader prices into the totals and says how many rows they reached', () => {
        // ranker at $0.50 an hour: $657,000 (see reprice). feed-api has no price given and stays.
        const totals = totalsOf(DEMO, { 'm7g.2xlarge': 0.5 });
        assert.equal(totals.done.usd, 657000);
        assert.equal(totals.done.repriced, 1);
        assert.equal(totals.vetted.usd, 1312000);
        assert.equal(totals.vetted.repriced, 0);
    });
});

describe('kindsOf', () => {
    it('adds dollars by kind of opportunity across services, each stage on its own', () => {
        const kinds = kindsOf(DEMO_KINDS);
        assert.deepEqual(
            kinds.map((k) => k.label),
            ['Can run hotter', 'Latency first', 'Downstream calls']
        );
        // Can run hotter: ranker fixed $900,000, notif-worker draft $240,000, and two upper bounds (not added):
        // kv-cache, whose hosts hold a shard, and what ranker spends on serialization.
        const { lines, ...hotter } = kinds[0];
        assert.deepEqual(hotter, {
            key: 'G1',
            label: 'Can run hotter',
            services: 3,
            count: 4,
            notAdded: 2,
            draft: 240000,
            vetted: 0,
            done: 900000,
            upTo: { draft: 576000 + 45000, vetted: 0, done: 0 },
            open: 0,
            ruledOut: 0,
        });
        // Under it, the rule each finding rests on, largest first: off the path is ranker and kv-cache. The
        // line that holds an upper bound only comes last.
        assert.deepEqual(lines, [
            {
                key: 'G1|G1.1|',
                label: 'Off the path',
                services: 2,
                count: 2,
                notAdded: 1,
                draft: 0,
                vetted: 0,
                done: 900000,
                upTo: { draft: 576000, vetted: 0, done: 0 },
                open: 0,
                ruledOut: 0,
            },
            {
                key: 'G1|G1.2|',
                label: 'Waiting on an outside party',
                services: 1,
                count: 1,
                notAdded: 0,
                draft: 240000,
                vetted: 0,
                done: 0,
                upTo: { draft: 0, vetted: 0, done: 0 },
                open: 0,
                ruledOut: 0,
            },
            {
                key: 'G1|G1.7|serde',
                label: 'CPU by cost category, cost only · Serialization',
                services: 1,
                count: 1,
                notAdded: 1,
                draft: 0,
                vetted: 0,
                done: 0,
                upTo: { draft: 45000, vetted: 0, done: 0 },
                open: 0,
                ruledOut: 0,
            },
        ]);
    });

    it('sums a cost category across services as an upper bound, beside the counted dollars and never in them', () => {
        // Serialization takes $26,000 of search-root too, and the response waits on it as it does on feed-api.
        const searchSerde = row(
            'g2-search-root-serde',
            'draft',
            'gated',
            'upper_bound',
            26000,
            {},
            {
                clusters: ['search-root'],
            }
        );
        const latency = kindsOf([...DEMO_KINDS, { ...searchSerde, ...LATENCY, kind: SERDE }])[1];
        // The headroom of feed-api is vetted and counted. Serialization is $504,000 of feed-api and $26,000 of
        // search-root: one line, two services. The declined search-root finding ($208,000) is in no kind.
        assert.deepEqual(latency.lines, [
            {
                key: 'G2|G2.1|',
                label: 'Where latency breaks under load',
                services: 1,
                count: 1,
                notAdded: 0,
                draft: 0,
                vetted: 1312000,
                done: 0,
                upTo: { draft: 0, vetted: 0, done: 0 },
                open: 0,
                ruledOut: 0,
            },
            {
                key: 'G2|G2.2|serde',
                label: 'CPU by cost category · Serialization',
                services: 2,
                count: 2,
                notAdded: 2,
                draft: 0,
                vetted: 0,
                done: 0,
                upTo: { draft: 530000, vetted: 0, done: 0 },
                open: 0,
                ruledOut: 0,
            },
        ]);
        assert.deepEqual([latency.vetted, latency.draft, latency.upTo.draft], [1312000, 0, 530000]);
    });

    it('keeps CPU the response does not wait on out of the latency lines: it saves cost only', () => {
        const [hotter, latency] = kindsOf(DEMO_KINDS);
        const serde = (group) => group.lines.filter((line) => line.key.endsWith('|serde')).map((line) => line.key);
        // ranker's $45,000 of serialization is under Can run hotter, on a line of its own.
        assert.deepEqual(serde(hotter), ['G1|G1.7|serde']);
        assert.deepEqual(serde(latency), ['G2|G2.2|serde']);
        assert.equal(latency.upTo.draft, 504000);
    });

    it('moves an upper bound with the reader prices, like any dollar size', () => {
        // feed-api: 400 hosts x $0.50 x 8,760 h = $1,752,000 a year against $2,400,000; 21% of it is $367,920.
        const latency = kindsOf(DEMO_KINDS, { 'c7g.4xlarge': 0.5 })[1];
        assert.equal(latency.lines[1].upTo.draft, 367920);
    });

    it('adds up to the totals of each stage, with the reader prices too', () => {
        const prices = { 'm7g.2xlarge': 0.5 }; // ranker becomes $657,000 (see reprice)
        const kinds = kindsOf(DEMO_KINDS, prices);
        const totals = totalsOf(DEMO_KINDS, prices);
        ['draft', 'vetted', 'done'].forEach((stage) => {
            const sum = kinds.reduce((usd, k) => usd + k[stage], 0);
            assert.equal(sum, totals[stage].usd, stage);
        });
        assert.equal(kinds[0].done, 657000);
    });
});

describe('the pricing form', () => {
    it('keeps positive numbers and drops everything else', () => {
        assert.deepEqual(
            cleanPrices({ a: 0.5, b: '0.25', c: 0, d: -1, e: 'cheap', f: '', g: null, h: Infinity, i: [1] }),
            { a: 0.5, b: 0.25 }
        );
        assert.deepEqual(cleanPrices(null), {});
        assert.deepEqual(cleanPrices('{"a":1}'), {});
        assert.deepEqual(cleanPrices([1, 2]), {});
    });

    it('lists each instance type once with the number of clusters on it', () => {
        const other = { ...NOTIF, id: 'g1-account-api', clusters: ['account-api'] };
        assert.deepEqual(instanceTypesOf([NOTIF, other, RANKER, FEATURE_STORE]), [
            { type: 'c7g.2xlarge', clusters: 2 },
            { type: 'm7g.2xlarge', clusters: 1 },
        ]);
    });

    it('shows what the evidence implies an instance type costs an hour', () => {
        // $1,500,000 / 250 hosts / 8760 h = $0.6849 an hour.
        assert.equal(impliedHourlyPrice(DEMO, 'm7g.2xlarge').toFixed(4), '0.6849');
        assert.equal(impliedHourlyPrice(DEMO, 'x1.unknown'), null);
    });
});

describe('actionsFor', () => {
    it('opens vetting on a row that waits for an expert, unless the reader is known not to be one', () => {
        assert.equal(actionsFor(NOTIF, { may_vet: true }).vet, true);
        assert.equal(actionsFor(NOTIF, { may_vet: null }).vet, true);
        assert.equal(actionsFor(NOTIF, { may_vet: false }).vet, false);
        assert.equal(actionsFor(FEED_API, { may_vet: true }).vet, false);
    });

    it('opens vetting on a ticketed row picked for sample review', () => {
        assert.equal(actionsFor({ ...FEED_API, awaits_sample_review: true }, {}).vet, true);
    });

    it('lets an owner decline while the ticket is open, on the page owners work from', () => {
        assert.equal(actionsFor(FEED_API, {}, 'my_services').decline, true);
        assert.equal(actionsFor(NOTIF, {}, 'my_services').decline, false);
        assert.equal(actionsFor(RANKER, {}, 'my_services').decline, false);
        assert.equal(actionsFor(FEED_API, {}, 'program_review').decline, false);
        assert.equal(actionsFor(FEED_API, {}, 'vetting').decline, false);
    });

    it('offers a priority until the opportunity is fixed or closed', () => {
        assert.equal(actionsFor(NOTIF).prioritize, true);
        assert.equal(actionsFor(FEED_API).prioritize, true);
        assert.equal(actionsFor(RANKER).prioritize, false);
        assert.equal(actionsFor(DECLINED).prioritize, false);
        assert.equal(actionsFor(NOTIF, { may_prioritize: false }).prioritize, false);
        assert.equal(actionsFor(FEED_API, {}, 'my_services').prioritize, false);
    });
});

describe('errorMessage', () => {
    it('reads the reason the backend sends as a bare string', () => {
        assert.equal(errorMessage('reason: say why it is rejected', 400), 'reason: say why it is rejected');
    });

    it('reads a detail field and a list of validation errors', () => {
        assert.equal(errorMessage({ detail: 'no such opportunity' }, 404), 'no such opportunity');
        const invalid = { detail: [{ loc: ['body', 'run_id'], msg: 'field required' }, { msg: 'second' }] };
        assert.equal(errorMessage(invalid, 422), 'run_id: field required; second');
    });

    it('falls back to the status when there is nothing to read', () => {
        assert.equal(errorMessage(null, 502), 'The request failed (502)');
        assert.equal(errorMessage({}, 500), 'The request failed (500)');
        assert.equal(errorMessage({ detail: [] }, 422), 'The request failed (422)');
    });
});

describe('safeHref', () => {
    it('follows web addresses and nothing else', () => {
        assert.equal(safeHref('https://tickets.example/browse/RANK-1'), 'https://tickets.example/browse/RANK-1');
        assert.equal(safeHref('http://127.0.0.1:8089/browse/RANK-1'), 'http://127.0.0.1:8089/browse/RANK-1');
        for (const bad of [
            'javascript:alert(1)',
            'data:text/html,x',
            '//tickets.example',
            'https://a b',
            '',
            null,
            7,
        ]) {
            assert.equal(safeHref(bad), null, String(bad));
        }
    });
});

describe('what a reader is told', () => {
    it('says when a closed ticket still waits for the next run, and why an accepted one has no ticket', () => {
        assert.equal(statusLabel(FEED_API), 'Ticket open');
        assert.equal(statusLabel({ ...FEED_API, ticket: { closed: true } }), 'Ticket closed, waiting for the next run');
        const held = {
            ...FEED_API,
            status: 'accepted',
            ticket: { waiting: 'no ticket project is configured for this owner' },
        };
        assert.equal(statusLabel(held), 'Accepted; no ticket yet: no ticket project is configured for this owner');
    });

    it('writes the history in words, with the reason where there is one', () => {
        const failed = {
            event: 'check_failed',
            detail: { problems: ['group: the evidence puts feed-api in G2, not G1'] },
        };
        assert.equal(eventText(failed), 'Failed the recompute check: group: the evidence puts feed-api in G2, not G1');
        assert.equal(
            eventText({ event: 'prioritized', detail: { priority: 'pursue', note: 'January review' } }),
            'Marked to pursue: January review'
        );
        assert.equal(eventText({ event: 'prioritized', detail: { priority: null } }), 'Priority cleared');
        assert.equal(
            eventText({
                event: 'outcome_measured',
                detail: { realized_usd_per_year: 840000, predicted_usd_per_year: 900000 },
            }),
            'Outcome: $840,000 a year realized, $900,000 predicted'
        );
        assert.equal(eventText({ event: 'something_new', detail: null }), 'something_new');
    });

    it('sums up a run in one line', () => {
        const run = {
            received: 10,
            clusters_covered: 7,
            malformed: 0,
            check_failed: 2,
            analyzer_error_rate: 0.2,
            verified: 8,
            refuted: 1,
            to_expert: 7,
            cleared_for_ticket: 0,
            withdrawn: 0,
        };
        assert.equal(
            runLine(run),
            '10 findings from 7 clusters · 2 dropped by the check (analyzer error rate 20%) · 1 of 8 refuted by the verifier · 7 sent to an expert'
        );
    });

    it('says in the run line what the factors of the checked findings added up to', () => {
        const run = {
            received: 17,
            clusters_covered: 8,
            malformed: 0,
            check_failed: 0,
            analyzer_error_rate: 0,
            applies: 10,
            not_concluded: 2,
            does_not_apply: 5,
            verified: 0,
            refuted: 0,
            to_expert: 0,
            cleared_for_ticket: 0,
            withdrawn: 0,
        };
        assert.equal(
            runLine(run),
            '17 findings from 8 clusters · 0 dropped by the check (analyzer error rate 0%) · 10 apply, 2 not concluded, 5 do not apply · 0 of 0 refuted by the verifier · 0 sent to an expert'
        );
        assert.match(
            runLine({ ...run, applies: 1, does_not_apply: 1 }),
            /1 applies, 2 not concluded, 1 does not apply/
        );
    });

    it('says in the history where a finding went after the check', () => {
        const checked = (conclusion) => eventText({ event: 'checked', detail: { conclusion } });
        assert.equal(checked('applies'), 'Passed the recompute check');
        assert.equal(checked(undefined), 'Passed the recompute check');
        assert.match(checked('not_concluded'), /not checked, so it waits for evidence/);
        assert.match(checked('does_not_apply'), /rules it out, so there is nothing to do/);
    });
});

describe('matchesFilters', () => {
    it('finds a row by cluster, owner or the words of the finding, whatever the case', () => {
        assert.equal(matchesFilters(RANKER, { search: 'RANK' }), true);
        assert.equal(matchesFilters(RANKER, { search: 'g1-ranker finding' }), true);
        assert.equal(matchesFilters(RANKER, { search: 'feed' }), false);
        assert.equal(matchesFilters(RANKER, {}), true);
    });

    it('narrows to a kind of opportunity: a whole group, or one line under it', () => {
        const shown = (kind) => DEMO_KINDS.filter((r) => matchesFilters(r, { kind })).map((r) => r.id);
        assert.deepEqual(shown('G1'), ['g1-notif-worker', 'g1-ranker-serde', 'g1-ranker', 'g1-kv-cache']);
        assert.deepEqual(shown('G1|G1.1|'), ['g1-ranker', 'g1-kv-cache']);
        // The same cost category is two lines: one where the response waits on the CPU, one where it does not.
        assert.deepEqual(shown('G2|G2.2|serde'), ['g2-feed-api-serde']);
        assert.deepEqual(shown('G1|G1.7|serde'), ['g1-ranker-serde']);
    });

    it('narrows by owner and by stage', () => {
        assert.equal(matchesFilters(RANKER, { owner: 'ranking-team', stage: 'done' }), true);
        assert.equal(matchesFilters(RANKER, { owner: 'search-team' }), false);
        assert.equal(matchesFilters(RANKER, { stage: 'draft' }), false);
    });
});
