{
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
}

import {
    Box,
    Button,
    Divider,
    Drawer,
    IconButton,
    Link,
    Skeleton,
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableRow,
    TextField,
    Typography,
} from '@mui/material';
import { useRequest } from 'ahooks';
import { useState } from 'react';

import Icon from '../common/icon/Icon';
import { ICONS_NAMES } from '../common/icon/iconsData';
import { getOpportunity, postAction } from './opportunitiesApi';
import {
    actionsFor,
    actorLabel,
    CLAIM_LABELS,
    conclusionLine,
    eventText,
    formatPercent,
    formatUsd,
    kindLabel,
    sizeOf,
    statusLabel,
    WHEN_LABELS,
    wouldBeOf,
} from './opportunityLogic.mjs';
import {
    FactorState,
    fieldSx,
    MONO,
    Note,
    PriorityChip,
    Section,
    SizeText,
    SMALL,
    StageChip,
    StatusText,
    TicketLink,
} from './opportunityParts';

const WIDTH = 760;
const TEXT = { fontSize: 14, lineHeight: '21px', fontWeight: 400 };
const TH = { fontSize: 12, fontWeight: 600, color: 'text.secondary', py: 2, px: 3, whiteSpace: 'nowrap' };
const TD = { fontSize: 13, fontWeight: 400, py: 2, px: 3, verticalAlign: 'top' };

const when = (iso) => (iso ? new Date(iso).toLocaleString() : '');
const pctOf = (value) => (value == null ? '—' : `${value}%`);

const Lines = ({ items }) => (
    <Box component='ul' sx={{ m: 0, pl: 6 }}>
        {items.map((item, index) => (
            <Typography component='li' key={index} sx={TEXT}>
                {item}
            </Typography>
        ))}
    </Box>
);

const evidenceLine = (item) => {
    const extras = [item.n != null && `n ${item.n}`, item.env && `env ${item.env}`].filter(Boolean).join(', ');
    return `${item.kind}: ${item.what}: ${item.value ?? ''}${extras ? ` (${extras})` : ''}`;
};

const HowSure = ({ row }) => {
    const { verification, gate, check_result: check } = row;
    return (
        <Box>
            <Typography sx={TEXT}>
                The analyzer labels its claim <b>{(CLAIM_LABELS[row.finding.confidence] || '').toLowerCase()}</b>.
            </Typography>
            {check && (
                <Typography sx={TEXT}>
                    {check.passed
                        ? 'The recompute check worked the numbers out again from the evidence and they match.'
                        : `The recompute check failed: ${check.problems.join('; ')}`}
                </Typography>
            )}
            {verification ? (
                <Typography sx={TEXT}>
                    The verifier agent says <b>{verification.verdict}</b>, {formatPercent(verification.confidence)}{' '}
                    confident: {verification.note}
                    {verification.conflicts_with?.length
                        ? ` Conflicts with ${verification.conflicts_with.join(', ')}.`
                        : ''}
                </Typography>
            ) : (
                check?.passed && (
                    <Typography sx={TEXT}>
                        {row.conclusion === 'applies'
                            ? 'The verifier agent has not looked at it yet.'
                            : 'Only a finding whose rule applies goes on to the verifier agent and to an expert.'}
                    </Typography>
                )
            )}
            {row.stand_in_profile && (
                <Note severity='warning' sx={{ mt: 3, py: 0 }}>
                    Built on a profile that stands in for prod (a canary, or another environment).
                </Note>
            )}
            {gate?.reasons?.length > 0 && (
                <Typography sx={{ ...SMALL, color: 'text.secondary', mt: 2 }}>
                    {gate.route === 'ticket' ? 'Cleared for a ticket' : 'Sent to an expert'} because:{' '}
                    {gate.reasons.join('; ')}.
                </Typography>
            )}
            {row.expert && (
                <Typography sx={{ ...TEXT, mt: 2 }}>
                    <b>{row.expert.verdict === 'accepted' ? 'Accepted' : 'Rejected'}</b> by {row.expert.by} on{' '}
                    {when(row.expert.at)}
                    {row.expert.reason ? `: ${row.expert.reason}` : '.'}
                </Typography>
            )}
        </Box>
    );
};

// What else has to hold before the rule applies, and what the evidence says about each.
const Factors = ({ row }) => (
    <Box>
        <Typography sx={{ ...TEXT, mb: 2 }}>{conclusionLine(row)}</Typography>
        {row.factors.length > 0 && (
            <Box sx={{ overflowX: 'auto' }}>
                <Table size='small'>
                    <TableHead>
                        <TableRow>
                            {['Factor', 'Answer', 'What the evidence says'].map((head) => (
                                <TableCell key={head} sx={TH}>
                                    {head}
                                </TableCell>
                            ))}
                        </TableRow>
                    </TableHead>
                    <TableBody>
                        {row.factors.map((factor) => (
                            <TableRow key={factor.factor}>
                                <TableCell sx={{ ...TD, minWidth: 180 }}>{factor.title}</TableCell>
                                <TableCell sx={TD}>
                                    <FactorState state={factor.state} />
                                </TableCell>
                                <TableCell sx={TD}>
                                    {factor.basis}
                                    {factor.state === 'not_checked' && factor.answered_by && (
                                        <Typography sx={{ ...SMALL, color: 'text.secondary', mt: 1 }}>
                                            Evidence that answers it: {factor.answered_by}
                                        </Typography>
                                    )}
                                </TableCell>
                            </TableRow>
                        ))}
                    </TableBody>
                </Table>
            </Box>
        )}
    </Box>
);

const Clusters = ({ clusters }) => {
    const names = Object.keys(clusters).filter((name) => clusters[name]);
    if (!names.length)
        return <Typography sx={SMALL}>The run that reported it has no evidence for its clusters.</Typography>;
    return (
        <Box sx={{ overflowX: 'auto' }}>
            <Table size='small'>
                <TableHead>
                    <TableRow>
                        {[
                            'Cluster',
                            'Hosts',
                            'Cost a year',
                            'CPU avg / p95',
                            'Mem p95',
                            'Instance types',
                            'Autoscaler',
                            'Profile',
                        ].map((head) => (
                            <TableCell key={head} sx={TH}>
                                {head}
                            </TableCell>
                        ))}
                    </TableRow>
                </TableHead>
                <TableBody>
                    {names.map((name) => {
                        const { utilization = {}, autoscaler, profile } = clusters[name];
                        return (
                            <TableRow key={name}>
                                <TableCell sx={{ ...TD, ...MONO }}>{name}</TableCell>
                                <TableCell sx={TD}>{utilization?.hosts ?? '—'}</TableCell>
                                <TableCell sx={TD}>{formatUsd(utilization?.usd_per_year) || '—'}</TableCell>
                                <TableCell sx={TD}>
                                    {pctOf(utilization?.cpu_avg_pct)} / {pctOf(utilization?.cpu_p95_pct)}
                                </TableCell>
                                <TableCell sx={TD}>{pctOf(utilization?.mem_p95_pct)}</TableCell>
                                <TableCell sx={{ ...TD, ...MONO }}>
                                    {(utilization?.instance_types || []).join(', ') || '—'}
                                </TableCell>
                                <TableCell sx={TD}>
                                    {autoscaler
                                        ? `${autoscaler.min}–${autoscaler.max} hosts, target ${pctOf(
                                              autoscaler.target_cpu_pct
                                          )}`
                                        : '—'}
                                </TableCell>
                                <TableCell sx={TD}>
                                    {profile
                                        ? [profile.type, profile.env, profile.status].filter(Boolean).join(', ')
                                        : '—'}
                                </TableCell>
                            </TableRow>
                        );
                    })}
                </TableBody>
            </Table>
        </Box>
    );
};

const Calls = ({ calls, leftOut }) => (
    <Box sx={{ overflowX: 'auto' }}>
        <Table size='small'>
            <TableHead>
                <TableRow>
                    {['Call', 'Rounds', 'In all', 'Longest round', 'Share of the request'].map((head) => (
                        <TableCell key={head} sx={TH}>
                            {head}
                        </TableCell>
                    ))}
                </TableRow>
            </TableHead>
            <TableBody>
                {calls.map((call, index) => (
                    <TableRow key={index}>
                        <TableCell sx={{ ...TD, ...MONO }}>
                            {call.caller} → {call.callee}
                        </TableCell>
                        <TableCell sx={TD}>{call.rounds ?? '—'}</TableCell>
                        <TableCell sx={TD}>{call.group_ms != null ? `${call.group_ms} ms` : '—'}</TableCell>
                        <TableCell sx={TD}>
                            {call.longest_round_ms != null ? `${call.longest_round_ms} ms` : '—'}
                        </TableCell>
                        <TableCell sx={TD}>{pctOf(call.path_share_pct)}</TableCell>
                    </TableRow>
                ))}
            </TableBody>
        </Table>
        {leftOut > 0 && (
            <Typography sx={{ ...SMALL, color: 'text.secondary', mt: 2 }}>{leftOut} more calls not shown.</Typography>
        )}
    </Box>
);

const Siblings = ({ siblings, onOpen }) => (
    <Box>
        {siblings.map((other) => (
            <Box key={other.id} sx={{ mb: 3 }}>
                <Link component='button' onClick={() => onOpen(other.id)} sx={{ ...MONO, textAlign: 'left' }}>
                    {other.id}
                </Link>
                <Typography component='span' sx={{ ...SMALL, color: 'text.secondary', ml: 3 }}>
                    {statusLabel(other)}
                    {other.verdict ? `, verifier: ${other.verdict}` : ''}
                </Typography>
                <Typography sx={SMALL}>{other.finding}</Typography>
            </Box>
        ))}
    </Box>
);

const Outcome = ({ row }) => {
    const { fix, outcome } = row;
    const FIX_WORDS = {
        resolved: 'The next run after the ticket closed no longer reports it.',
        partly_resolved: 'The next run after the ticket closed still reports it, but smaller.',
        still_open: 'The ticket closed, and the next run still reports it at the same size.',
    };
    return (
        <Box>
            {fix && <Typography sx={TEXT}>{FIX_WORDS[fix.result] || fix.result}</Typography>}
            {outcome?.measured && outcome.realized_usd_per_year != null && (
                <Typography sx={TEXT}>
                    Measured: <b>{formatUsd(outcome.realized_usd_per_year)}</b> a year realized, against{' '}
                    {formatUsd(outcome.predicted_usd_per_year)} predicted
                    {outcome.hosts_freed != null ? `; ${outcome.hosts_freed} hosts freed` : ''}. Basis: {outcome.basis}.
                </Typography>
            )}
            {outcome && !outcome.measured && <Typography sx={TEXT}>Not measured: {outcome.reason}</Typography>}
        </Box>
    );
};

const History = ({ events }) => (
    <Box>
        {[...events].reverse().map((event) => (
            <Box key={event.id} sx={{ display: 'flex', gap: 4, mb: 2 }}>
                <Typography sx={{ ...SMALL, color: 'text.secondary', minWidth: 150 }}>
                    {when(event.created_at)}
                </Typography>
                <Box>
                    <Typography sx={SMALL}>{eventText(event)}</Typography>
                    <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{actorLabel(event.actor)}</Typography>
                </Box>
            </Box>
        ))}
    </Box>
);

// What the reader can do with this opportunity. The backend has the last word on each of them.
const Actions = ({ row, settings, view, name, onDone }) => {
    const allowed = actionsFor(row, settings, view);
    const [text, setText] = useState('');
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    const signedIn = settings.identity === 'header';
    const actor = signedIn ? undefined : name.trim();
    const nameless = !signedIn && !actor;
    const reason = text.trim();

    if (!allowed.vet && !allowed.prioritize && !allowed.decline) return null;

    const act = async (action, body) => {
        setBusy(true);
        setError(null);
        try {
            await postAction(row.id, action, { ...body, actor });
            setText('');
            onDone();
        } catch (e) {
            if (e.code === 409) {
                // It moved on while the reader was looking: newer evidence, or someone else decided.
                setError(`${e.message.replace(/\.?$/, '.')} What you see now is the latest.`);
                onDone();
            } else {
                setError(e.message);
            }
        } finally {
            setBusy(false);
        }
    };
    const disabled = busy || nameless;

    return (
        <Box sx={{ borderTop: '1px solid', borderColor: 'divider', backgroundColor: 'white.main', px: 7, py: 5 }}>
            {error && (
                <Note severity='error' sx={{ mb: 3 }} onClose={() => setError(null)}>
                    {error}
                </Note>
            )}
            {nameless && (
                <Note severity='info' sx={{ mb: 3, py: 0 }}>
                    Enter your name at the top of the page to act. It is recorded with what you decide.
                </Note>
            )}
            <TextField
                size='small'
                fullWidth
                multiline
                maxRows={4}
                value={text}
                onChange={(e) => setText(e.target.value)}
                placeholder={
                    allowed.decline
                        ? 'Reason (needed to decline)'
                        : allowed.vet
                        ? 'Reason (needed to reject) or a note'
                        : 'Note for the priority (optional)'
                }
                inputProps={{ maxLength: 1000, 'aria-label': 'Reason or note' }}
                sx={{ ...fieldSx, mb: 3 }}
            />
            <Box sx={{ display: 'flex', gap: 3, flexWrap: 'wrap', alignItems: 'center' }}>
                {allowed.vet && (
                    <>
                        <Button
                            variant='contained'
                            color='success'
                            disabled={disabled}
                            onClick={() =>
                                act('verdict', {
                                    run_id: row.last_run_id,
                                    verdict: 'accepted',
                                    reason: reason || undefined,
                                })
                            }>
                            Accept
                        </Button>
                        <Button
                            variant='outlined'
                            color='error'
                            disabled={disabled || !reason}
                            onClick={() => act('verdict', { run_id: row.last_run_id, verdict: 'rejected', reason })}>
                            Reject
                        </Button>
                    </>
                )}
                {allowed.decline && (
                    <Button
                        variant='outlined'
                        color='error'
                        disabled={disabled || !reason}
                        onClick={() => act('decline', { reason })}>
                        Decline
                    </Button>
                )}
                {allowed.prioritize && (
                    <Box sx={{ display: 'flex', gap: 2, ml: 'auto' }}>
                        {row.priority !== 'pursue' && (
                            <Button
                                variant='text'
                                disabled={disabled}
                                onClick={() => act('priority', { priority: 'pursue', note: reason || undefined })}>
                                Pursue
                            </Button>
                        )}
                        {row.priority !== 'later' && (
                            <Button
                                variant='text'
                                disabled={disabled}
                                onClick={() => act('priority', { priority: 'later', note: reason || undefined })}>
                                Later
                            </Button>
                        )}
                        {row.priority && (
                            <Button
                                variant='text'
                                disabled={disabled}
                                onClick={() => act('priority', { priority: null })}>
                                Clear priority
                            </Button>
                        )}
                    </Box>
                )}
            </Box>
            {allowed.vet && (
                <Typography sx={{ ...SMALL, color: 'text.secondary', mt: 3 }}>
                    {settings.tickets_configured
                        ? 'Accepting files a ticket with the owning team.'
                        : 'No ticket system is configured, so an accepted opportunity waits without a ticket.'}
                </Typography>
            )}
        </Box>
    );
};

const Body = ({ data, prices, onOpen }) => {
    const { opportunity: row, rules, events, context } = data;
    const { finding } = row;
    const size = sizeOf(row, prices);
    const wouldBe = wouldBeOf(row);
    const factorTitle = Object.fromEntries((row.factors || []).map((factor) => [factor.factor, factor.title]));
    const links = [
        finding.blocked_by?.length > 0 && { label: 'Comes after', ids: finding.blocked_by },
        finding.unlocks?.length > 0 && { label: 'Unlocks', ids: finding.unlocks },
    ].filter(Boolean);
    return (
        <Box sx={{ px: 7, py: 6, overflowY: 'auto', flex: 1 }}>
            <Section title='What we found'>
                <Typography sx={TEXT}>{finding.finding}</Typography>
            </Section>
            <Section title='What we ask'>
                <Typography sx={TEXT}>{finding.ask}</Typography>
            </Section>
            <Section title='Does the rule apply'>
                <Factors row={row} />
            </Section>
            <Section title='Size'>
                <SizeText row={row} prices={prices} large />
                {size.basis && <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{size.basis}</Typography>}
                {size.note && <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{size.note}</Typography>}
                {wouldBe && (
                    <Typography sx={{ ...TEXT, mt: 2 }}>
                        If its open factors turn out clear: {wouldBe.text.replace(/^Up to/, 'up to')}
                        {wouldBe.basis ? ` (${wouldBe.basis})` : ''}. Shown here only: it is in no list and no total.
                    </Typography>
                )}
                {finding.when && (
                    <Typography sx={{ ...TEXT, mt: 2 }}>
                        Hosts can come out: {(WHEN_LABELS[finding.when] || finding.when).toLowerCase()}.
                    </Typography>
                )}
                {links.map(({ label, ids }) => (
                    <Typography key={label} sx={{ ...TEXT, mt: 1 }}>
                        {label}:{' '}
                        {ids.map((id, index) => (
                            <span key={id}>
                                {index > 0 && ', '}
                                <Link component='button' onClick={() => onOpen(id)} sx={MONO}>
                                    {id}
                                </Link>
                            </span>
                        ))}
                    </Typography>
                ))}
            </Section>
            <Section title='How sure'>
                <HowSure row={row} />
            </Section>
            {(row.ticket?.key || row.owner_response) && (
                <Section title='Ticket'>
                    {row.ticket?.key && (
                        <Typography sx={TEXT}>
                            <TicketLink ticket={row.ticket} /> in {row.ticket.project}, {row.ticket.state || 'open'}
                            {row.ticket.resolution ? ` as ${row.ticket.resolution}` : ''}. Filed{' '}
                            {when(row.ticket.filed_at)}.
                        </Typography>
                    )}
                    {row.owner_response && (
                        <Typography sx={TEXT}>
                            Declined by {row.owner_response.by} on {when(row.owner_response.at)}:{' '}
                            {row.owner_response.reason}
                        </Typography>
                    )}
                </Section>
            )}
            {(row.fix || row.outcome) && (
                <Section title='After the fix'>
                    <Outcome row={row} />
                </Section>
            )}
            <Section title='Evidence'>
                <Lines items={finding.evidence.map(evidenceLine)} />
                <Typography sx={{ ...SMALL, color: 'text.secondary', mt: 2 }}>
                    Time windows:{' '}
                    {Object.entries(context.run.windows)
                        .map(([name, range]) => `${name} ${range}`)
                        .join('; ') || 'not given'}
                    .
                </Typography>
            </Section>
            {finding.not_measured?.length > 0 && (
                <Section title='Not measured'>
                    <Lines items={finding.not_measured} />
                </Section>
            )}
            <Section title='Clusters in the evidence'>
                <Clusters clusters={context.clusters} />
            </Section>
            {context.calls.length > 0 && (
                <Section title='Calls between them'>
                    <Calls calls={context.calls} leftOut={context.calls_left_out} />
                </Section>
            )}
            {context.siblings.length > 0 && (
                <Section title='Other findings on these clusters'>
                    <Siblings siblings={context.siblings} onOpen={onOpen} />
                </Section>
            )}
            <Section title='Rules behind it'>
                {rules.map((rule) => (
                    <Typography key={rule.id} sx={SMALL}>
                        <Box component='span' sx={MONO}>
                            {rule.id}
                        </Box>{' '}
                        {rule.title}
                        {rule.level ? ` · ${rule.status}, ${rule.level}` : ''}
                        {rule.factors?.length > 0 && (
                            <Box component='span' sx={{ color: 'text.secondary' }}>
                                {' '}
                                · factors: {rule.factors.map((name) => factorTitle[name] || name).join('; ')}
                            </Box>
                        )}
                    </Typography>
                ))}
                <Typography sx={{ ...SMALL, color: 'text.secondary', mt: 2 }}>
                    From {row.analyzer} {row.analyzer_version}, run {row.last_run_id.slice(0, 8)} of{' '}
                    {when(context.run.created_at)}.
                </Typography>
            </Section>
            <Section title='History'>
                <History events={events} />
            </Section>
        </Box>
    );
};

const OpportunityDrawer = ({ id, view, settings, prices, name, onClose, onOpen, onChanged }) => {
    const { data, loading, error, refresh } = useRequest(() => getOpportunity(id), {
        ready: Boolean(id),
        refreshDeps: [id],
    });
    // While another opportunity loads, the one on screen is not the one asked for.
    const current = data?.opportunity?.id === id ? data : null;
    const row = current?.opportunity;

    return (
        <Drawer
            anchor='right'
            open={Boolean(id)}
            onClose={onClose}
            PaperProps={{ sx: { width: WIDTH, maxWidth: '100vw' } }}>
            <Box sx={{ display: 'flex', flexDirection: 'column', height: '100%', backgroundColor: 'grey.light' }}>
                <Box sx={{ px: 7, pt: 6, pb: 5, backgroundColor: 'white.main' }}>
                    <Box sx={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 4 }}>
                        <Box>
                            <Typography sx={{ ...MONO, color: 'text.secondary' }}>{id}</Typography>
                            {row && (
                                <Typography sx={{ fontSize: 18, fontWeight: 600, lineHeight: '26px' }}>
                                    {row.group_title}: {row.clusters.join(', ')}
                                </Typography>
                            )}
                            {row?.kind?.rule_title && (
                                <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{kindLabel(row)}</Typography>
                            )}
                        </Box>
                        <IconButton aria-label='Close' onClick={onClose} size='small'>
                            <Icon name={ICONS_NAMES.Close} size={18} />
                        </IconButton>
                    </Box>
                    {row && (
                        <Box sx={{ display: 'flex', alignItems: 'center', gap: 3, mt: 3, flexWrap: 'wrap' }}>
                            <StageChip stage={row.stage} />
                            <PriorityChip priority={row.priority} />
                            <StatusText row={row} />
                            <Typography sx={{ ...SMALL, color: 'text.secondary' }}>· Owner: {row.owner}</Typography>
                        </Box>
                    )}
                </Box>
                <Divider />
                {error ? (
                    <Note severity='error' sx={{ m: 6 }}>
                        Could not load this opportunity: {error.message}
                    </Note>
                ) : !current || (loading && !current) ? (
                    <Box sx={{ p: 7 }}>
                        <Skeleton height={28} />
                        <Skeleton height={28} width='80%' />
                        <Skeleton height={120} />
                    </Box>
                ) : (
                    <>
                        <Body data={current} prices={prices} onOpen={onOpen} />
                        <Actions
                            key={row.id}
                            row={row}
                            settings={settings}
                            view={view}
                            name={name}
                            onDone={() => {
                                refresh();
                                onChanged();
                            }}
                        />
                    </>
                )}
            </Box>
        </Drawer>
    );
};

export default OpportunityDrawer;
