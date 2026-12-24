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

import { Box, MenuItem, Skeleton, TextField, Typography } from '@mui/material';
import { useRequest } from 'ahooks';

import { getView } from './opportunitiesApi';
import { fieldSx, Note, SMALL } from './opportunityParts';
import OpportunityTable from './OpportunityTable';

const MyServicesView = ({ owner, onOwner, prices, onOpen, selectedId, version, settings }) => {
    const { data, error } = useRequest(() => getView('my_services', owner), { refreshDeps: [version, owner] });

    if (error) return <Note severity='error'>Could not load the opportunities: {error.message}</Note>;
    if (!data) return <Skeleton variant='rectangular' height={240} animation='wave' />;

    // An owner named in a link may have nothing in the ledger any more; keep it selectable.
    const owners =
        data.owners.some((entry) => entry.owner === owner) || !owner
            ? data.owners
            : [...data.owners, { owner, open: 0, total: 0 }];
    return (
        <Box>
            <Box sx={{ display: 'flex', gap: 5, alignItems: 'center', flexWrap: 'wrap', mb: 4 }}>
                <TextField
                    select
                    size='small'
                    value={owner || ''}
                    onChange={(e) => onOwner(e.target.value || undefined)}
                    SelectProps={{ displayEmpty: true, inputProps: { 'aria-label': 'Owning team' } }}
                    sx={{ ...fieldSx, width: 320 }}>
                    <MenuItem value=''>All teams</MenuItem>
                    {owners.map((entry) => (
                        <MenuItem key={entry.owner} value={entry.owner}>
                            {entry.owner} ({entry.open} open of {entry.total})
                        </MenuItem>
                    ))}
                </TextField>
                <Typography sx={{ ...SMALL, color: 'text.secondary', maxWidth: 720 }}>
                    Opportunities that were vetted and sent to the owning team. Nothing here has changed a setting: your
                    own load test decides. Decline one with a reason and it is not raised again unless its size moves by{' '}
                    {settings.reraise_size_change_pct ?? 25}% or more.
                </Typography>
            </Box>
            <OpportunityTable
                rows={data.rows}
                variant='owner'
                prices={prices}
                onOpen={onOpen}
                selectedId={selectedId}
                empty={
                    owner
                        ? `Nothing vetted is open for ${owner}.`
                        : 'No vetted opportunity has been sent to a team yet.'
                }
            />
        </Box>
    );
};

export default MyServicesView;
