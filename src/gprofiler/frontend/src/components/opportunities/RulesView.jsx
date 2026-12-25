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
    Skeleton,
    Table,
    TableBody,
    TableCell,
    TableContainer,
    TableHead,
    TableRow,
    Typography,
} from '@mui/material';
import { useRequest } from 'ahooks';

import { getRules } from './opportunitiesApi';
import { formatPercent, formatUsd } from './opportunityLogic.mjs';
import { MONO, Note, SMALL } from './opportunityParts';

const HEAD = { fontSize: 12, fontWeight: 600, color: 'text.secondary', whiteSpace: 'nowrap', py: 3 };
const CELL = { fontSize: 13, fontWeight: 400, py: 3 };

const LEVEL_WORDS = { L0: 'L0 · expert review', L1: 'L1 · ticket-ready', L2: 'L2' };

const rate = (value, of) => (of ? formatPercent(value) : '—');

// The scorecard: how each rule has done, and how far the policy file lets it go on its own.
const RulesView = ({ version, settings }) => {
    const { data, error } = useRequest(getRules, { refreshDeps: [version] });

    if (error) return <Note severity='error'>Could not load the rules: {error.message}</Note>;
    if (!data) return <Skeleton variant='rectangular' height={240} animation='wave' />;

    const l1 = settings.l1;
    return (
        <Box>
            <Typography sx={{ ...SMALL, color: 'text.secondary', mb: 4, maxWidth: 980 }}>
                Every rule starts at L0: each finding from it goes to an expert. The policy file can move a vetted rule
                to L1, where a finding goes straight to a ticket and experts review a sample
                {l1 && (
                    <>
                        {' '}
                        ({l1.expert_sample_pct}%). A rule at L1 in the policy file acts at L1 only while its record
                        holds: at least {l1.min_verdicts} expert verdicts with {formatPercent(l1.min_accept_rate)} or
                        more accepted
                    </>
                )}
                . Only the policy file changes a level; nothing on this page does. Of the findings that cite a rule and
                passed the check, the page says how many apply, how many wait for evidence on a factor, and how many a
                factor ruled out.
            </Typography>
            <TableContainer sx={{ backgroundColor: 'white.main', borderRadius: 1, boxShadow: 1 }}>
                <Table size='small'>
                    <TableHead>
                        <TableRow>
                            {[
                                'Rule',
                                'Policy file',
                                'Acts at',
                                'Expert verdicts',
                                'Accepted',
                                'Applies / open / ruled out',
                                'Failed the check',
                                'Refuted',
                                'Tickets',
                                'Declined',
                                'Fixed',
                                'Predicted → realized',
                            ].map((head) => (
                                <TableCell key={head} sx={HEAD}>
                                    {head}
                                </TableCell>
                            ))}
                        </TableRow>
                    </TableHead>
                    <TableBody>
                        {data.rules.map((rule) => {
                            const checks = rule.checked + rule.check_failed;
                            const verdicts = rule.supported + rule.conflicting + rule.refuted;
                            return (
                                <TableRow key={`${rule.family}/${rule.rule}`}>
                                    <TableCell sx={CELL}>
                                        <Box component='span' sx={MONO}>
                                            {rule.rule}
                                        </Box>{' '}
                                        {rule.title}
                                    </TableCell>
                                    <TableCell sx={CELL}>
                                        {rule.status}, {rule.level}
                                    </TableCell>
                                    <TableCell sx={CELL}>
                                        {LEVEL_WORDS[rule.effective_level] || rule.effective_level}
                                        {rule.level !== rule.effective_level && ' (record too thin)'}
                                    </TableCell>
                                    <TableCell sx={CELL}>{rule.expert_verdicts}</TableCell>
                                    <TableCell sx={CELL}>{rate(rule.accept_rate, rule.expert_verdicts)}</TableCell>
                                    <TableCell sx={{ ...CELL, whiteSpace: 'nowrap' }}>
                                        {rule.checked
                                            ? `${rule.applies} / ${rule.not_concluded} / ${rule.does_not_apply}`
                                            : '—'}
                                    </TableCell>
                                    <TableCell sx={CELL}>
                                        {checks
                                            ? `${rule.check_failed} of ${checks} (${formatPercent(
                                                  rule.check_fail_rate
                                              )})`
                                            : '—'}
                                    </TableCell>
                                    <TableCell sx={CELL}>
                                        {verdicts
                                            ? `${rule.refuted} of ${verdicts} (${formatPercent(rule.refute_rate)})`
                                            : '—'}
                                    </TableCell>
                                    <TableCell sx={CELL}>{rule.tickets}</TableCell>
                                    <TableCell sx={CELL}>{rule.declined}</TableCell>
                                    <TableCell sx={CELL}>{rule.resolved}</TableCell>
                                    <TableCell sx={CELL}>
                                        {rule.measured
                                            ? `${formatUsd(rule.predicted_usd_per_year)} → ${formatUsd(
                                                  rule.realized_usd_per_year
                                              )}`
                                            : '—'}
                                    </TableCell>
                                </TableRow>
                            );
                        })}
                    </TableBody>
                </Table>
            </TableContainer>
        </Box>
    );
};

export default RulesView;
