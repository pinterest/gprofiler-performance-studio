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

import { Box, Button, Tab, Tabs, TextField, Tooltip, Typography } from '@mui/material';
import { useLocalStorageState, useRequest } from 'ahooks';
import { useMemo, useState } from 'react';
import { StringParam, useQueryParams, withDefault } from 'use-query-params';

import Flexbox from '../common/layout/Flexbox';
import PageHeader from '../common/layout/PageHeader';
import MyServicesView from './MyServicesView';
import { getSettings } from './opportunitiesApi';
import OpportunityDrawer from './OpportunityDrawer';
import { cleanPrices, VIEWS } from './opportunityLogic.mjs';
import { fieldSx, Note, SMALL } from './opportunityParts';
import PricingDialog from './PricingDialog';
import ProgramReviewView from './ProgramReviewView';
import RulesView from './RulesView';
import VettingView from './VettingView';

const PRICES_KEY = 'gprofiler.opportunities.prices';
const NAME_KEY = 'gprofiler.opportunities.name';

/*
 * Efficiency opportunities, for three readers (docs/EFFICIENCY_OPPORTUNITIES.md):
 * leaders in program review, experts who vet, and the teams that own the services.
 */
const OpportunitiesPage = () => {
    const [query, setQuery] = useQueryParams({
        view: withDefault(StringParam, VIEWS[0].key),
        opportunity: StringParam,
        owner: StringParam,
    });
    const view = VIEWS.some((entry) => entry.key === query.view) ? query.view : VIEWS[0].key;
    const { data: settings, error: settingsError } = useRequest(getSettings);
    const [storedPrices, setStoredPrices] = useLocalStorageState(PRICES_KEY, { defaultValue: {} });
    const [storedName, setStoredName] = useLocalStorageState(NAME_KEY, { defaultValue: '' });
    const [pricingOpen, setPricingOpen] = useState(false);
    // Goes up after an action in the drawer, so the view behind it loads again.
    const [version, setVersion] = useState(0);

    const prices = useMemo(() => cleanPrices(storedPrices), [storedPrices]);
    const priced = Object.keys(prices).length;
    const name = typeof storedName === 'string' ? storedName : '';
    const known = settings || {};
    const open = (id) => setQuery({ opportunity: id });
    const shared = { prices, onOpen: open, selectedId: query.opportunity, version, settings: known };

    const identity =
        known.identity === 'header' ? (
            <Typography sx={SMALL}>{known.user ? `Signed in as ${known.user}` : 'Not signed in'}</Typography>
        ) : (
            <Tooltip title='This deployment does not sign people in. The name you type is recorded with what you decide.'>
                <TextField
                    size='small'
                    placeholder='Your name'
                    value={name}
                    onChange={(e) => setStoredName(e.target.value.slice(0, 200))}
                    inputProps={{ 'aria-label': 'Your name' }}
                    sx={{ ...fieldSx, width: 200 }}
                />
            </Tooltip>
        );

    return (
        <Flexbox column sx={{ minHeight: '100%', backgroundColor: 'grey.light' }}>
            <PageHeader
                title='Efficiency Opportunities'
                rightElement={
                    <Flexbox alignItems='center' spacing={4} justifyContent='flex-end' sx={{ width: '100%' }}>
                        <Button variant='text' onClick={() => setPricingOpen(true)}>
                            {priced ? `Instance prices (${priced} yours)` : 'Instance prices'}
                        </Button>
                        {settings && identity}
                    </Flexbox>
                }
            />
            <Box sx={{ backgroundColor: 'white.main', px: 6, borderBottom: '1px solid', borderColor: 'divider' }}>
                <Tabs value={view} onChange={(_, next) => setQuery({ view: next, opportunity: undefined })}>
                    {VIEWS.map((entry) => (
                        <Tab
                            key={entry.key}
                            value={entry.key}
                            label={entry.label}
                            sx={{ textTransform: 'none', fontSize: 14 }}
                        />
                    ))}
                </Tabs>
            </Box>
            <Box sx={{ px: 6, py: 6 }}>
                {settingsError && (
                    <Note severity='error' sx={{ mb: 5 }}>
                        Could not reach the opportunity API: {settingsError.message}
                    </Note>
                )}
                {known.policy_error && (
                    <Note severity='error' sx={{ mb: 5 }}>
                        The policy file cannot be used, so nothing moves until it is fixed: {known.policy_error}
                    </Note>
                )}
                {view === 'program_review' && <ProgramReviewView {...shared} />}
                {view === 'vetting' && <VettingView {...shared} />}
                {view === 'my_services' && (
                    <MyServicesView {...shared} owner={query.owner} onOwner={(owner) => setQuery({ owner })} />
                )}
                {view === 'rules' && <RulesView {...shared} />}
            </Box>
            <OpportunityDrawer
                id={query.opportunity}
                view={view}
                settings={known}
                prices={prices}
                name={name}
                onOpen={open}
                onClose={() => setQuery({ opportunity: undefined })}
                onChanged={() => setVersion((current) => current + 1)}
            />
            <PricingDialog
                open={pricingOpen}
                prices={prices}
                onSave={setStoredPrices}
                onClose={() => setPricingOpen(false)}
            />
        </Flexbox>
    );
};

export default OpportunitiesPage;
