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

import { Box, Link, Skeleton, Typography } from '@mui/material';
import { useRequest } from 'ahooks';

import { getView } from './opportunitiesApi';
import { MONO, Note, Section, SMALL } from './opportunityParts';
import OpportunityTable from './OpportunityTable';

const whyDropped = (row) =>
    row.status === 'check_failed'
        ? `Recompute check: ${(row.check_result?.problems || []).join('; ')}`
        : `Verifier: ${row.verification?.note || 'refuted'}`;

const Line = ({ row, onOpen, children }) => (
    <Box sx={{ display: 'flex', gap: 4, mb: 2, alignItems: 'baseline' }}>
        <Link component='button' onClick={() => onOpen(row.id)} sx={{ ...MONO, minWidth: 230, textAlign: 'left' }}>
            {row.id}
        </Link>
        <Typography sx={SMALL}>{children}</Typography>
    </Box>
);

const VettingView = ({ prices, onOpen, selectedId, version, settings }) => {
    const { data, error } = useRequest(() => getView('vetting'), { refreshDeps: [version] });

    if (error) return <Note severity='error'>Could not load the vetting queue: {error.message}</Note>;
    if (!data) return <Skeleton variant='rectangular' height={240} animation='wave' />;

    return (
        <Box>
            {settings.may_vet === false && (
                <Note severity='info' sx={{ mb: 5 }}>
                    You can read the queue. Accepting and rejecting is for the experts named in the policy file.
                </Note>
            )}
            {data.waiting_for_verifier > 0 && (
                <Note severity='info' sx={{ mb: 5 }}>
                    {data.waiting_for_verifier} more passed the recompute check and wait for the verifier agent.
                </Note>
            )}
            <Section title={`Waiting for an expert (${data.queue.length})`}>
                <Typography sx={{ ...SMALL, color: 'text.secondary', mb: 3 }}>
                    Each of these passed the recompute check and was read by the verifier agent against the evidence and
                    the other analyzers. Open one to see the evidence, then accept it or reject it with a reason.
                </Typography>
                <OpportunityTable
                    rows={data.queue}
                    variant='vetting'
                    prices={prices}
                    onOpen={onOpen}
                    selectedId={selectedId}
                    empty='Nothing is waiting for an expert.'
                />
            </Section>
            {data.sample.length > 0 && (
                <Section title={`Sample review (${data.sample.length})`}>
                    <Typography sx={{ ...SMALL, color: 'text.secondary', mb: 3 }}>
                        These went to a ticket on the record of their rules. A sample comes here so that record stays
                        honest: a rejection takes the finding back.
                    </Typography>
                    <OpportunityTable
                        rows={data.sample}
                        variant='vetting'
                        prices={prices}
                        onOpen={onOpen}
                        selectedId={selectedId}
                    />
                </Section>
            )}
            <Section title={`Recently decided (${data.decided.length})`}>
                {data.decided.length ? (
                    data.decided.map((row) => (
                        <Line key={row.id} row={row} onOpen={onOpen}>
                            <b>{row.expert.verdict === 'accepted' ? 'Accepted' : 'Rejected'}</b> by {row.expert.by},{' '}
                            {new Date(row.expert.at).toLocaleDateString()}
                            {row.expert.reason ? `: ${row.expert.reason}` : ''}
                        </Line>
                    ))
                ) : (
                    <Typography sx={{ ...SMALL, color: 'text.secondary' }}>No verdicts yet.</Typography>
                )}
            </Section>
            <Section title={`Dropped before review (${data.dropped.length})`}>
                <Typography sx={{ ...SMALL, color: 'text.secondary', mb: 3 }}>
                    Findings the recompute check or the verifier threw out. Nobody is asked to act on them; they are
                    here so the checks themselves can be checked.
                </Typography>
                {data.dropped.map((row) => (
                    <Line key={row.id} row={row} onOpen={onOpen}>
                        {whyDropped(row)}
                    </Line>
                ))}
            </Section>
        </Box>
    );
};

export default VettingView;
