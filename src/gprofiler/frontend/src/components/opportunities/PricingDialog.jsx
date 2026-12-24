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
    Button,
    Dialog,
    DialogActions,
    DialogContent,
    DialogTitle,
    InputAdornment,
    Table,
    TableBody,
    TableCell,
    TableHead,
    TableRow,
    TextField,
    Typography,
} from '@mui/material';
import { useRequest } from 'ahooks';
import { useEffect, useState } from 'react';

import { getView } from './opportunitiesApi';
import { cleanPrices, impliedHourlyPrice, instanceTypesOf } from './opportunityLogic.mjs';
import { fieldSx, MONO, Note, SMALL } from './opportunityParts';

const TH = { fontSize: 12, fontWeight: 600, color: 'text.secondary', py: 2 };

/*
 * The reader's own hourly price per instance type. The evidence prices each cluster as a whole; a
 * price entered here replaces that for clusters on the one instance type, and the pages work the
 * dollars out again. The prices stay in this browser: the ledger and the tickets keep the evidence figures.
 */
const PricingDialog = ({ open, prices, onSave, onClose }) => {
    const { data, error } = useRequest(() => getView('program_review'), { ready: open, refreshDeps: [open] });
    const [draft, setDraft] = useState({});
    useEffect(() => {
        if (open) setDraft(Object.fromEntries(Object.entries(prices).map(([type, price]) => [type, String(price)])));
    }, [open, prices]);

    const rows = data?.rows || [];
    // Types in the evidence, and any the reader priced before that no current row runs on.
    const inEvidence = instanceTypesOf(rows);
    const known = new Set(inEvidence.map((entry) => entry.type));
    const types = [
        ...inEvidence,
        ...Object.keys(prices)
            .filter((type) => !known.has(type))
            .map((type) => ({ type, clusters: 0 })),
    ];
    const invalid = Object.entries(draft).filter(([, value]) => value.trim() !== '' && !(Number(value) > 0));

    return (
        <Dialog open={open} onClose={onClose} maxWidth='md' fullWidth>
            <DialogTitle>Your instance prices</DialogTitle>
            <DialogContent>
                <Typography sx={{ ...SMALL, mb: 4 }}>
                    Sizes use the cost of each cluster in the evidence. Enter what an instance type costs you an hour
                    and the pages work out the dollars again for clusters that run on that type alone. Your prices stay
                    in this browser. The ledger and the tickets keep the evidence figures.
                </Typography>
                {error && <Note severity='error'>Could not load the instance types: {error.message}</Note>}
                {!error && data && !types.length && (
                    <Typography sx={SMALL}>No opportunity in the ledger names an instance type yet.</Typography>
                )}
                {types.length > 0 && (
                    <Table size='small'>
                        <TableHead>
                            <TableRow>
                                <TableCell sx={TH}>Instance type</TableCell>
                                <TableCell sx={TH}>Clusters on it</TableCell>
                                <TableCell sx={TH}>In the evidence, an hour</TableCell>
                                <TableCell sx={TH}>Your price, an hour</TableCell>
                            </TableRow>
                        </TableHead>
                        <TableBody>
                            {types.map(({ type, clusters }) => {
                                const implied = impliedHourlyPrice(rows, type);
                                const value = draft[type] ?? '';
                                return (
                                    <TableRow key={type}>
                                        <TableCell sx={MONO}>{type}</TableCell>
                                        <TableCell sx={SMALL}>{clusters || 'none now'}</TableCell>
                                        <TableCell sx={SMALL}>
                                            {implied ? `$${implied.toFixed(4)}` : 'not known'}
                                        </TableCell>
                                        <TableCell>
                                            <TextField
                                                size='small'
                                                value={value}
                                                onChange={(e) => setDraft({ ...draft, [type]: e.target.value })}
                                                error={value.trim() !== '' && !(Number(value) > 0)}
                                                placeholder='evidence price'
                                                inputProps={{
                                                    inputMode: 'decimal',
                                                    'aria-label': `Your price for ${type}`,
                                                }}
                                                InputProps={{
                                                    startAdornment: <InputAdornment position='start'>$</InputAdornment>,
                                                }}
                                                sx={{ ...fieldSx, width: 180 }}
                                            />
                                        </TableCell>
                                    </TableRow>
                                );
                            })}
                        </TableBody>
                    </Table>
                )}
                {invalid.length > 0 && (
                    <Typography sx={{ ...SMALL, color: 'error.main', mt: 3 }}>
                        A price is a number above zero. Leave a field empty to use the evidence price.
                    </Typography>
                )}
            </DialogContent>
            <DialogActions sx={{ px: 7, pb: 5 }}>
                <Button variant='text' onClick={() => setDraft({})} disabled={!Object.keys(draft).length}>
                    Clear all
                </Button>
                <Button variant='text' onClick={onClose}>
                    Cancel
                </Button>
                <Button
                    variant='contained'
                    disabled={invalid.length > 0}
                    onClick={() => {
                        onSave(cleanPrices(draft));
                        onClose();
                    }}>
                    Use these prices
                </Button>
            </DialogActions>
        </Dialog>
    );
};

export default PricingDialog;
