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

import { formatUsd } from './opportunityLogic.mjs';
import { SMALL } from './opportunityParts';

const HEAD = { fontSize: 12, fontWeight: 600, color: 'text.secondary', whiteSpace: 'nowrap', py: 3 };
const NUMBER = { ...SMALL, textAlign: 'right', whiteSpace: 'nowrap', py: 3 };

/** Counted dollars and, in grey, the upper bounds that sit beside them and are in no total. */
const Money = ({ usd, upTo }) => {
    if (!usd && !upTo) return '—';
    return (
        <>
            {usd ? formatUsd(usd) : null}
            {upTo > 0 && (
                <Box
                    component='span'
                    sx={{ display: usd ? 'block' : 'inline', color: 'text.secondary', fontWeight: 400 }}>
                    up to {formatUsd(upTo)}
                </Box>
            )}
        </>
    );
};

const KindRow = ({ kind, group = false, selected, onSelect }) => (
    <TableRow
        hover
        selected={selected === kind.key}
        tabIndex={0}
        onClick={() => onSelect(selected === kind.key ? '' : kind.key)}
        onKeyDown={(e) => e.key === 'Enter' && onSelect(selected === kind.key ? '' : kind.key)}
        sx={{ cursor: 'pointer' }}>
        <TableCell sx={{ ...SMALL, py: 3, pl: group ? 5 : 9, fontWeight: group ? 600 : 400 }}>{kind.label}</TableCell>
        <TableCell sx={NUMBER}>{kind.services}</TableCell>
        <TableCell sx={NUMBER}>
            {kind.count}
            {kind.notAdded > 0 && (
                <Box component='span' sx={{ color: 'text.secondary' }}>
                    {' '}
                    ({kind.notAdded} not added)
                </Box>
            )}
        </TableCell>
        <TableCell sx={{ ...NUMBER, fontWeight: group ? 600 : 400 }}>
            <Money usd={kind.vetted} upTo={kind.upTo.vetted} />
        </TableCell>
        <TableCell sx={{ ...NUMBER, color: 'text.secondary' }}>
            <Money usd={kind.draft} upTo={kind.upTo.draft} />
        </TableCell>
        <TableCell sx={NUMBER}>
            <Money usd={kind.done} upTo={kind.upTo.done} />
        </TableCell>
        <TableCell sx={{ ...NUMBER, color: 'text.secondary' }}>{kind.open || '—'}</TableCell>
        <TableCell sx={{ ...NUMBER, color: 'text.secondary' }}>{kind.ruledOut || '—'}</TableCell>
    </TableRow>
);

/**
 * Program review by kind of opportunity, across services: how much sits under each rule the
 * findings rest on. Selecting a line narrows the list below it to that kind.
 */
const KindRollup = ({ kinds, selected, onSelect }) => (
    <Box>
        <Typography sx={{ fontSize: 12, fontWeight: 600, letterSpacing: 0.6, color: 'text.secondary', mb: 2 }}>
            BY KIND OF OPPORTUNITY, ACROSS SERVICES
        </Typography>
        <TableContainer sx={{ backgroundColor: 'white.main', borderRadius: 1, boxShadow: 1 }}>
            <Table size='small' aria-label='By kind of opportunity'>
                <TableHead>
                    <TableRow>
                        <TableCell sx={{ ...HEAD, pl: 5 }}>Kind</TableCell>
                        <TableCell sx={{ ...HEAD, textAlign: 'right' }}>Services</TableCell>
                        <TableCell sx={{ ...HEAD, textAlign: 'right' }}>Opportunities</TableCell>
                        <TableCell sx={{ ...HEAD, textAlign: 'right' }}>Vetted, a year</TableCell>
                        <TableCell sx={{ ...HEAD, textAlign: 'right' }}>Draft · not vetted</TableCell>
                        <TableCell sx={{ ...HEAD, textAlign: 'right' }}>Fixed</TableCell>
                        <TableCell sx={{ ...HEAD, textAlign: 'right' }}>Not concluded</TableCell>
                        <TableCell sx={{ ...HEAD, textAlign: 'right' }}>Does not apply</TableCell>
                    </TableRow>
                </TableHead>
                <TableBody>
                    {kinds.map((group) => [
                        <KindRow key={group.key} kind={group} group selected={selected} onSelect={onSelect} />,
                        ...group.lines.map((line) => (
                            <KindRow key={line.key} kind={line} selected={selected} onSelect={onSelect} />
                        )),
                    ])}
                </TableBody>
            </Table>
        </TableContainer>
        <Typography sx={{ ...SMALL, color: 'text.secondary', mt: 2 }}>
            Each opportunity counts under one kind: the rule it rests on and, when the finding names one, its cost
            category. A figure marked &ldquo;up to&rdquo; is an upper bound, such as all the CPU the services spend in
            one cost category: it overlaps with the other dollars of the same services and is in no total. A cost
            category is under Latency first where the response waits on that CPU, and on a &ldquo;cost only&rdquo; line
            under Can run hotter where it does not: cutting it there saves hosts and no latency. Columns are not added
            to each other. The last two columns count findings of the kind that are not opportunities: the evidence
            leaves a factor of the rule open, or a factor rules it out. They carry no dollars. Select a line to see the
            services behind it.
        </Typography>
    </Box>
);

export default KindRollup;
