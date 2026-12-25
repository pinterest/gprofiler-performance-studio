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

import { Alert, Box, Chip, Link, Tooltip, Typography } from '@mui/material';

import { COLORS } from '../../theme/colors';
import { FACTOR_STATE_LABELS, safeHref, sizeOf, STAGE_LABELS, statusLabel } from './opportunityLogic.mjs';

// Outlined inputs have no border in this theme; a tint shows where to type.
export const fieldSx = { '& .MuiOutlinedInput-root': { backgroundColor: COLORS.INPUT_GREY } };

export const SMALL = { fontSize: 13, lineHeight: '18px', fontWeight: 400 };
export const MONO = { fontFamily: 'Menlo, monospace', fontSize: 12, fontWeight: 400 };
// Alerts take the theme's bold body text; notes on these pages read as plain text.
export const Note = ({ sx, ...props }) => <Alert {...props} sx={{ '& .MuiAlert-message': SMALL, ...sx }} />;

const STAGE_CHIP = {
    pending: { color: 'default', variant: 'outlined' },
    draft: { color: 'warning', variant: 'outlined' },
    vetted: { color: 'success', variant: 'filled' },
    done: { color: 'primary', variant: 'filled' },
    closed: { color: 'default', variant: 'filled' },
    dropped: { color: 'error', variant: 'outlined' },
    not_concluded: { color: 'info', variant: 'outlined' },
    does_not_apply: { color: 'default', variant: 'outlined' },
};

const FACTOR_CHIP = {
    clear: { color: 'success', variant: 'outlined' },
    blocks: { color: 'error', variant: 'filled' },
    not_checked: { color: 'info', variant: 'filled' },
};

// One factor's answer. The word carries it; the colour only repeats it.
export const FactorState = ({ state }) => (
    <Chip
        size='small'
        label={FACTOR_STATE_LABELS[state] || state}
        sx={{ fontSize: 12, fontWeight: 500 }}
        {...(FACTOR_CHIP[state] || { color: 'default', variant: 'outlined' })}
    />
);

// Draft and vetted are told apart wherever a row or a number shows: a draft has not been through an expert.
export const StageChip = ({ stage }) => (
    <Chip
        size='small'
        label={stage === 'draft' ? 'Draft · not vetted' : STAGE_LABELS[stage] || stage}
        sx={{ fontSize: 12, fontWeight: 500 }}
        {...(STAGE_CHIP[stage] || STAGE_CHIP.pending)}
    />
);

export const StatusText = ({ row }) => (
    <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{statusLabel(row)}</Typography>
);

export const PriorityChip = ({ priority }) =>
    priority ? (
        <Chip
            size='small'
            color={priority === 'pursue' ? 'secondary' : 'default'}
            label={priority === 'pursue' ? 'Pursue' : 'Later'}
            sx={{ fontSize: 12, fontWeight: 500 }}
        />
    ) : null;

export const SizeText = ({ row, prices, large = false }) => {
    const size = sizeOf(row, prices);
    return (
        <Box>
            <Typography sx={{ fontSize: large ? 20 : 14, fontWeight: 600, whiteSpace: 'nowrap' }}>
                {size.text}
                {size.repriced && (
                    <Tooltip title={size.note}>
                        <Box component='span' sx={{ ...SMALL, color: 'primary.main', ml: 2, cursor: 'help' }}>
                            your price
                        </Box>
                    </Tooltip>
                )}
            </Typography>
            {size.qualifier && <Typography sx={{ ...SMALL, color: 'text.secondary' }}>{size.qualifier}</Typography>}
        </Box>
    );
};

// The address comes from the ticket system by way of the ledger. It is followed only if it is a web address.
export const TicketLink = ({ ticket }) => {
    if (!ticket?.key) return null;
    const href = safeHref(ticket.url);
    return href ? (
        <Link
            href={href}
            target='_blank'
            rel='noopener noreferrer'
            // In a table row, the link opens the ticket and not the row.
            onClick={(e) => e.stopPropagation()}
            sx={{ fontSize: 13, whiteSpace: 'nowrap' }}>
            {ticket.key}
        </Link>
    ) : (
        <Typography component='span' sx={SMALL}>
            {ticket.key}
        </Typography>
    );
};

export const Section = ({ title, children, aside }) => (
    <Box sx={{ mb: 7 }}>
        <Box sx={{ display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', mb: 2 }}>
            <Typography sx={{ fontSize: 12, fontWeight: 600, letterSpacing: 0.6, color: 'text.secondary' }}>
                {title.toUpperCase()}
            </Typography>
            {aside}
        </Box>
        {children}
    </Box>
);

export const Empty = ({ children }) => (
    <Typography sx={{ ...SMALL, color: 'text.secondary', py: 5 }}>{children}</Typography>
);
