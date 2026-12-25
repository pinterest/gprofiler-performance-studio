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
    Chip,
    Link,
    MenuItem,
    Skeleton,
    Table,
    TableBody,
    TableCell,
    TableContainer,
    TableHead,
    TableRow,
    TextField,
    Typography,
} from '@mui/material';
import { useRequest } from 'ahooks';
import { useMemo, useState } from 'react';

import KindRollup from './KindRollup';
import { getView } from './opportunitiesApi';
import { factorLine, formatUsd, kindsOf, matchesFilters, runLine, totalsOf, WHEN_LABELS } from './opportunityLogic.mjs';
import { fieldSx, Note, SMALL } from './opportunityParts';
import OpportunityTable from './OpportunityTable';

const counted = (count, one, many) => `${count} ${count === 1 ? one : many}`;

const byWhenLine = (byWhen) =>
    Object.entries(byWhen)
        .sort((a, b) => b[1] - a[1])
        .map(([when, usd]) => `${WHEN_LABELS[when] || 'No date'} ${formatUsd(usd)}`)
        .join(' · ');

// One stage's dollars. Draft has its own card with a dashed edge: it is never added to vetted.
// When the hosts can come out says nothing once the fix is in, so the fixed card leaves it out.
const TotalCard = ({ title, bucket, draft = false, timing = true, children }) => (
    <Box
        sx={{
            flex: 1,
            minWidth: 260,
            p: 6,
            borderRadius: 1,
            backgroundColor: 'white.main',
            border: draft ? '1px dashed' : '1px solid',
            borderColor: draft ? 'warning.main' : 'divider',
        }}>
        <Typography
            sx={{
                fontSize: 12,
                fontWeight: 600,
                letterSpacing: 0.6,
                color: draft ? 'warning.dark' : 'text.secondary',
            }}>
            {title.toUpperCase()}
        </Typography>
        <Typography
            sx={{
                fontSize: 28,
                lineHeight: '38px',
                fontWeight: 600,
                color: draft ? 'text.secondary' : 'text.primary',
            }}>
            {formatUsd(bucket.usd)}
            <Box component='span' sx={{ ...SMALL, ml: 2 }}>
                a year
            </Box>
        </Typography>
        <Typography sx={SMALL}>
            {counted(bucket.count, 'opportunity', 'opportunities')}
            {bucket.notAdded > 0 && `, ${bucket.notAdded} not added to the total`}
        </Typography>
        {timing && Object.keys(bucket.byWhen).length > 0 && (
            <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{byWhenLine(bucket.byWhen)}</Typography>
        )}
        {bucket.repriced > 0 && (
            <Typography sx={{ ...SMALL, color: 'primary.main' }}>
                {counted(bucket.repriced, 'size', 'sizes')} at your instance prices
            </Typography>
        )}
        {children}
    </Box>
);

const HEAD = { fontSize: 12, fontWeight: 600, color: 'text.secondary', whiteSpace: 'nowrap', py: 3 };
const CELL = { ...SMALL, verticalAlign: 'top', py: 3 };

// Which factors hold the findings of a list, most findings first, and for the open ones what to fetch.
const FactorSummary = ({ entries, countHead, evidenceHead }) => (
    <TableContainer sx={{ backgroundColor: 'white.main', borderRadius: 1, boxShadow: 1, mt: 3, mb: 4 }}>
        <Table size='small'>
            <TableHead>
                <TableRow>
                    <TableCell sx={HEAD}>Factor</TableCell>
                    <TableCell sx={HEAD}>{countHead}</TableCell>
                    {evidenceHead && <TableCell sx={HEAD}>{evidenceHead}</TableCell>}
                </TableRow>
            </TableHead>
            <TableBody>
                {entries.map((entry) => (
                    <TableRow key={entry.factor}>
                        <TableCell sx={{ ...CELL, fontWeight: 600 }}>{entry.title}</TableCell>
                        <TableCell sx={{ ...CELL, whiteSpace: 'nowrap' }}>{factorLine(entry)}</TableCell>
                        {evidenceHead && (
                            <TableCell sx={{ ...CELL, color: 'text.secondary' }}>{entry.answered_by || '—'}</TableCell>
                        )}
                    </TableRow>
                ))}
            </TableBody>
        </Table>
    </TableContainer>
);

// Findings that are not opportunities, kept apart from the ones that are: no dollars, in no total.
const AsideList = ({ title, intro, all, shown, startOpen, children }) => {
    const [open, setOpen] = useState(startOpen);
    if (!all) return null;
    return (
        <Box sx={{ mt: 8 }}>
            <Box sx={{ display: 'flex', alignItems: 'baseline', gap: 3 }}>
                <Typography sx={{ fontSize: 12, fontWeight: 600, letterSpacing: 0.6, color: 'text.secondary' }}>
                    {title.toUpperCase()} · {shown === all ? all : `${shown} OF ${all}`}
                </Typography>
                <Link component='button' onClick={() => setOpen(!open)} aria-expanded={open} sx={SMALL}>
                    {open ? 'Hide' : 'Show'}
                </Link>
            </Box>
            <Typography sx={{ ...SMALL, color: 'text.secondary', maxWidth: 980, mt: 1 }}>{intro}</Typography>
            {open && children}
        </Box>
    );
};

const alsoInLedger = (byStatus) => {
    const parts = [
        byStatus.not_concluded && `${byStatus.not_concluded} not concluded`,
        byStatus.does_not_apply && `${byStatus.does_not_apply} that do not apply (both listed below)`,
        byStatus.checked && `${byStatus.checked} waiting for the verifier`,
        byStatus.declined && `${byStatus.declined} declined by owners`,
        byStatus.rejected && `${byStatus.rejected} rejected by experts`,
        byStatus.check_failed && `${byStatus.check_failed} dropped by the recompute check`,
        byStatus.refuted && `${byStatus.refuted} refuted by the verifier`,
        byStatus.withdrawn && `${byStatus.withdrawn} no longer reported`,
    ].filter(Boolean);
    return parts.length ? `Not in these numbers: ${parts.join(', ')}.` : '';
};

const STAGE_FILTERS = [
    { value: '', label: 'Vetted, draft and fixed' },
    { value: 'vetted', label: 'Vetted' },
    { value: 'draft', label: 'Draft' },
    { value: 'done', label: 'Fixed' },
];

const ProgramReviewView = ({ prices, onOpen, selectedId, version }) => {
    const { data, error } = useRequest(() => getView('program_review'), { refreshDeps: [version] });
    const [filters, setFilters] = useState({ search: '', owner: '', stage: '', kind: '' });
    const rows = useMemo(() => data?.rows || [], [data]);
    const open = useMemo(() => data?.not_concluded?.rows || [], [data]);
    const ruledOut = useMemo(() => data?.does_not_apply?.rows || [], [data]);
    const totals = useMemo(() => totalsOf(rows, prices), [rows, prices]);
    // The roll-up counts the open and ruled-out findings on their kind's line; they add to no dollars.
    const kinds = useMemo(() => kindsOf([...rows, ...open, ...ruledOut], prices), [rows, open, ruledOut, prices]);
    const owners = useMemo(
        () => [...new Set([...rows, ...open, ...ruledOut].map((row) => row.owner))].sort(),
        [rows, open, ruledOut]
    );
    const shown = useMemo(() => rows.filter((row) => matchesFilters(row, filters)), [rows, filters]);
    // The stage filter is about opportunities. Search, owner and kind narrow the other two lists too.
    const [shownOpen, shownRuledOut] = useMemo(() => {
        const aside = { ...filters, stage: '' };
        return [open, ruledOut].map((list) => list.filter((row) => matchesFilters(row, aside)));
    }, [open, ruledOut, filters]);
    const selectedKind = kinds.flatMap((group) => [group, ...group.lines]).find((k) => k.key === filters.kind);

    if (error) return <Note severity='error'>Could not load the opportunities: {error.message}</Note>;
    if (!data) return <Skeleton variant='rectangular' height={240} animation='wave' />;

    const run = data.runs[0];
    const realized = data.totals.realized;
    return (
        <Box>
            <Box sx={{ display: 'flex', gap: 5, flexWrap: 'wrap' }}>
                <TotalCard title='Vetted' bucket={totals.vetted} />
                <TotalCard title='Draft · not vetted' bucket={totals.draft} draft />
                <TotalCard title='Fixed' bucket={totals.done} timing={false}>
                    {realized.count > 0 && (
                        <Typography sx={SMALL}>
                            Measured after the fix: <b>{formatUsd(realized.usd_per_year)}</b> realized of{' '}
                            {formatUsd(realized.predicted_usd_per_year)} predicted ({realized.count} measured)
                            {totals.done.repriced > 0 && ' (at evidence prices)'}
                        </Typography>
                    )}
                </TotalCard>
            </Box>
            <Typography sx={{ ...SMALL, color: 'text.secondary', mt: 3 }}>
                Draft and vetted dollars are never added together. A total holds counted savings only: upper bounds,
                time savings and figures given for scale stay out. {alsoInLedger(data.by_status)}
            </Typography>

            {run ? (
                <Box
                    sx={{
                        mt: 5,
                        p: 5,
                        borderRadius: 1,
                        backgroundColor: 'white.main',
                        border: '1px solid',
                        borderColor: 'divider',
                    }}>
                    <Typography sx={SMALL}>
                        <b>Latest run</b> {new Date(run.created_at).toLocaleString()} · {run.analyzer.family}{' '}
                        {run.analyzer.version} · scope {run.scope}
                    </Typography>
                    <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{runLine(run)}</Typography>
                    {run.totals_match === false && (
                        <Typography sx={{ ...SMALL, color: 'warning.dark' }}>
                            The totals the analyzer reported do not match its own findings. The numbers here are added
                            from the findings.
                        </Typography>
                    )}
                </Box>
            ) : (
                <Note severity='info' sx={{ mt: 5 }}>
                    No analysis run has been handed over yet.
                </Note>
            )}

            {kinds.length > 0 && (
                <Box sx={{ mt: 6 }}>
                    <KindRollup
                        kinds={kinds}
                        selected={filters.kind}
                        onSelect={(kind) => setFilters({ ...filters, kind })}
                    />
                </Box>
            )}

            <Box sx={{ display: 'flex', gap: 4, flexWrap: 'wrap', alignItems: 'center', mt: 6, mb: 4 }}>
                <TextField
                    size='small'
                    placeholder='Search cluster, owner or finding'
                    value={filters.search}
                    onChange={(e) => setFilters({ ...filters, search: e.target.value })}
                    inputProps={{ 'aria-label': 'Search' }}
                    sx={{ ...fieldSx, width: 320 }}
                />
                <TextField
                    select
                    size='small'
                    value={filters.stage}
                    onChange={(e) => setFilters({ ...filters, stage: e.target.value })}
                    SelectProps={{ displayEmpty: true, inputProps: { 'aria-label': 'Stage' } }}
                    sx={{ ...fieldSx, width: 240 }}>
                    {STAGE_FILTERS.map((option) => (
                        <MenuItem key={option.value} value={option.value}>
                            {option.label}
                        </MenuItem>
                    ))}
                </TextField>
                <TextField
                    select
                    size='small'
                    value={filters.owner}
                    onChange={(e) => setFilters({ ...filters, owner: e.target.value })}
                    SelectProps={{ displayEmpty: true, inputProps: { 'aria-label': 'Owner' } }}
                    sx={{ ...fieldSx, width: 240 }}>
                    <MenuItem value=''>All owners</MenuItem>
                    {owners.map((owner) => (
                        <MenuItem key={owner} value={owner}>
                            {owner}
                        </MenuItem>
                    ))}
                </TextField>
                {selectedKind && (
                    <Chip
                        size='small'
                        label={`Kind: ${selectedKind.label}`}
                        onDelete={() => setFilters({ ...filters, kind: '' })}
                        sx={{ fontSize: 12, fontWeight: 500 }}
                    />
                )}
            </Box>
            <OpportunityTable
                rows={shown}
                variant='review'
                prices={prices}
                onOpen={onOpen}
                selectedId={selectedId}
                empty={rows.length ? 'Nothing matches these filters.' : 'No opportunity has passed the checks yet.'}
            />

            <AsideList
                title='Not concluded'
                all={open.length}
                shown={shownOpen.length}
                startOpen
                intro={
                    'The evidence meets a rule here, and does not answer every factor the rule names, such as whether ' +
                    'the disks keep up with fewer hosts. Nothing is concluded until it does: these have no size, ' +
                    'are in no total, and get no ticket. The ones that would be largest come first.'
                }>
                <FactorSummary
                    entries={data.not_concluded.waiting_on}
                    countHead='Waiting on it'
                    evidenceHead='Evidence that answers it'
                />
                <OpportunityTable
                    rows={shownOpen}
                    variant='open'
                    prices={prices}
                    onOpen={onOpen}
                    selectedId={selectedId}
                    empty='Nothing here matches these filters.'
                />
            </AsideList>

            <AsideList
                title='Looked at, does not apply'
                all={ruledOut.length}
                shown={shownRuledOut.length}
                startOpen={false}
                intro={
                    'The evidence meets a rule here, and a factor rules it out: the disks would not keep up, the ' +
                    'CPU is off the request path, the data would cost more to move than the CPU saves. Kept so it ' +
                    'is known to have been looked at. No dollars, and nothing to do while the reason holds.'
                }>
                <FactorSummary entries={data.does_not_apply.blocked_by} countHead='Ruled out by it' />
                <OpportunityTable
                    rows={shownRuledOut}
                    variant='ruledOut'
                    prices={prices}
                    onOpen={onOpen}
                    selectedId={selectedId}
                    empty='Nothing here matches these filters.'
                />
            </AsideList>
        </Box>
    );
};

export default ProgramReviewView;
