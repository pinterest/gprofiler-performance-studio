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

import { Box, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Typography } from '@mui/material';

import { blockingFactorsOf, formatPercent, kindLabel, openFactorsOf, WHEN_LABELS } from './opportunityLogic.mjs';
import { Empty, MONO, PriorityChip, SizeText, SMALL, StageChip, StatusText, TicketLink } from './opportunityParts';

const HEAD = { fontSize: 12, fontWeight: 600, color: 'text.secondary', whiteSpace: 'nowrap', py: 3 };
const CELL = { verticalAlign: 'top', py: 4 };

const VERDICT_WORDS = { supported: 'Supported', conflicting: 'Conflicts', refuted: 'Refuted' };

const Finding = ({ row }) => (
    <Box sx={{ minWidth: 280, maxWidth: 520 }}>
        <Typography sx={{ fontSize: 14, lineHeight: '20px', fontWeight: 400 }}>{row.finding.finding}</Typography>
        <Typography sx={{ ...MONO, color: 'text.secondary', mt: 1 }}>
            {row.clusters.join(', ')} · {row.id}
        </Typography>
    </Box>
);

const Verifier = ({ row }) =>
    row.verification ? (
        <Box sx={{ maxWidth: 300 }}>
            <Typography sx={{ ...SMALL, fontWeight: 600 }}>
                {VERDICT_WORDS[row.verification.verdict] || row.verification.verdict},{' '}
                {formatPercent(row.verification.confidence)} confident
            </Typography>
            <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{row.verification.note}</Typography>
        </Box>
    ) : (
        <Typography sx={{ ...SMALL, color: 'text.secondary' }}>Not verified yet</Typography>
    );

// The factors that hold a finding where it is: each by name, with what the evidence says or lacks.
const Factors = ({ factors, detail }) => (
    <Box sx={{ minWidth: 260, maxWidth: 460 }}>
        {factors.map((factor) => (
            <Box key={factor.factor} sx={{ mb: 1 }}>
                <Typography sx={{ ...SMALL, fontWeight: 600 }}>{factor.title}</Typography>
                <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{factor[detail] || factor.basis}</Typography>
            </Box>
        ))}
    </Box>
);

// The columns each audience reads. Rows come ranked from the backend and are shown in that order.
// The two lists of findings that are not opportunities have no size column: they carry no dollars.
const COLUMNS = {
    review: ['priority', 'finding', 'owner', 'kind', 'size', 'when', 'stage', 'ticket'],
    vetting: ['priority', 'finding', 'owner', 'kind', 'size', 'claim', 'verifier'],
    owner: ['finding', 'ask', 'size', 'when', 'stage', 'ticket'],
    open: ['finding', 'owner', 'kind', 'waitsOn'],
    ruledOut: ['finding', 'owner', 'kind', 'ruledOutBy'],
};

const COLUMN = {
    priority: { head: '', cell: (row) => <PriorityChip priority={row.priority} /> },
    finding: { head: 'Opportunity', cell: (row) => <Finding row={row} /> },
    ask: {
        head: 'What we ask',
        cell: (row) => <Typography sx={{ ...SMALL, maxWidth: 360 }}>{row.finding.ask}</Typography>,
    },
    owner: {
        head: 'Owner',
        cell: (row) => <Typography sx={{ ...SMALL, whiteSpace: 'nowrap' }}>{row.owner}</Typography>,
    },
    kind: {
        head: 'Kind',
        cell: (row) => (
            <Box sx={{ maxWidth: 200 }}>
                <Typography sx={SMALL}>{row.group_title}</Typography>
                {row.kind?.rule_title && (
                    <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{kindLabel(row)}</Typography>
                )}
            </Box>
        ),
    },
    size: { head: 'Size', cell: (row, prices) => <SizeText row={row} prices={prices} /> },
    when: {
        head: 'Hosts can come out',
        cell: (row) => <Typography sx={SMALL}>{WHEN_LABELS[row.finding.when] || '—'}</Typography>,
    },
    claim: {
        head: 'Analyzer says',
        cell: (row) => <Typography sx={{ ...SMALL, textTransform: 'capitalize' }}>{row.finding.confidence}</Typography>,
    },
    verifier: { head: 'Verifier', cell: (row) => <Verifier row={row} /> },
    stage: {
        head: 'Where it stands',
        cell: (row) => (
            <Box>
                <StageChip stage={row.stage} />
                <Box sx={{ mt: 1 }}>
                    <StatusText row={row} />
                </Box>
            </Box>
        ),
    },
    ticket: { head: 'Ticket', cell: (row) => <TicketLink ticket={row.ticket} /> },
    waitsOn: {
        head: 'Not checked, and the evidence that would answer it',
        cell: (row) => <Factors factors={openFactorsOf(row)} detail='answered_by' />,
    },
    ruledOutBy: {
        head: 'Ruled out by',
        cell: (row) => <Factors factors={blockingFactorsOf(row)} detail='basis' />,
    },
};

const OpportunityTable = ({ rows, variant = 'review', prices, onOpen, selectedId, empty }) => {
    const columns = COLUMNS[variant];
    if (!rows.length) return <Empty>{empty}</Empty>;
    return (
        <TableContainer sx={{ backgroundColor: 'white.main', borderRadius: 1, boxShadow: 1 }}>
            <Table size='small'>
                <TableHead>
                    <TableRow>
                        {columns.map((key) => (
                            <TableCell key={key} sx={HEAD}>
                                {COLUMN[key].head}
                            </TableCell>
                        ))}
                    </TableRow>
                </TableHead>
                <TableBody>
                    {rows.map((row) => (
                        <TableRow
                            key={row.id}
                            hover
                            selected={row.id === selectedId}
                            tabIndex={0}
                            onClick={() => onOpen(row.id)}
                            onKeyDown={(e) => e.key === 'Enter' && onOpen(row.id)}
                            sx={{ cursor: 'pointer' }}>
                            {columns.map((key) => (
                                <TableCell key={key} sx={CELL}>
                                    {COLUMN[key].cell(row, prices)}
                                </TableCell>
                            ))}
                        </TableRow>
                    ))}
                </TableBody>
            </Table>
        </TableContainer>
    );
};

export default OpportunityTable;
