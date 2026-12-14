import {
    Autocomplete,
    Box,
    TextField,
    Tooltip,
    Typography,
} from '@mui/material';
import React from 'react';

const field = (row, snake, camel) => row?.[snake] ?? row?.[camel];

const num = (value, digits) => (typeof value === 'number' ? Number(value).toFixed(digits) : '—');

const podKey = (row) => (row ? `${field(row, 'cluster', 'cluster')}/${field(row, 'pod', 'pod')}` : '');

const replicasOf = (row) => {
    const count = field(row, 'replica_count', 'replicaCount');
    return typeof count === 'number' && count > 1 ? count : 0;
};

const rowTitle = (row) => {
    const workload = field(row, 'workload_name', 'workloadName');
    if (replicasOf(row) && workload) return workload;
    return field(row, 'pod', 'pod') || workload || '';
};

const blockReason = (row) => (
    field(row, 'block_reason', 'blockReason')
    || (field(row, 'bucket', 'bucket') === 'ncu' ? 'memory-bound: use Nsight Compute' : '')
);

const metricsLine = (row) => {
    const host = field(row, 'hostname', 'hostname');
    const replicas = replicasOf(row);
    const parts = [
        replicas ? `${replicas} pods` : null,
        replicas ? field(row, 'pod', 'pod') : null,
        field(row, 'cluster', 'cluster'),
        host || null,
        `util ${num(field(row, 'gpu_util', 'gpuUtil'), 0)}`,
        `SM ${num(field(row, 'sm_active', 'smActive'), 2)}`,
        `DRAM ${num(field(row, 'dram_active', 'dramActive'), 2)}`,
    ];
    return parts.filter(Boolean).join(' · ');
};

const CUT_TOOLTIP = [
    'One row per workload, from the last 6 hours of DCGM.',
    'A pod with no data in the last 15 minutes is left out.',
    'GPU util is at least 80 while SM activity stays under 0.4 and DRAM stays under 0.3:',
    'the GPU looks busy and is not. Rows are ranked by that gap.',
    'DRAM at 0.3 or higher stays in the list as memory-bound and is not a start.',
].join(' ');

const GpuPodSuggestions = ({
    loading,
    error,
    data,
    selectedPod,
    onSelect,
}) => {
    const options = [...(data?.nsys || []), ...(data?.ncu || [])];
    // The picked row carries the live host lookup. The list row is only a preview.
    const selected = selectedPod && options.some((row) => podKey(row) === podKey(selectedPod))
        ? selectedPod
        : null;
    const selectedHost = selected ? field(selected, 'hostname', 'hostname') : '';
    const hostStatus = selected ? field(selected, 'host_status', 'hostStatus') : '';
    const memoryBound = selected && field(selected, 'bucket', 'bucket') === 'ncu';

    return (
        <Box sx={{ ml: 3, maxWidth: 420 }}>
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 0.5, mb: 0.5 }}>
                <Typography variant='body2' sx={{ fontSize: '0.875rem', fontWeight: 500 }}>
                    Suggested pods for GPU profiling
                </Typography>
                <Tooltip title={CUT_TOOLTIP}>
                    <Box
                        component='span'
                        sx={{
                            width: 16,
                            height: 16,
                            borderRadius: '50%',
                            border: '1px solid',
                            borderColor: 'text.disabled',
                            color: 'text.secondary',
                            fontSize: '0.7rem',
                            lineHeight: '14px',
                            textAlign: 'center',
                            cursor: 'help',
                            userSelect: 'none',
                        }}
                    >
                        i
                    </Box>
                </Tooltip>
            </Box>
            <Autocomplete
                size='small'
                options={options}
                loading={loading && options.length === 0}
                value={selected}
                onChange={(_, row) => onSelect(row)}
                groupBy={(row) => (field(row, 'bucket', 'bucket') === 'ncu' ? 'Memory-bound' : 'Worth a timeline')}
                getOptionLabel={(row) => rowTitle(row)}
                isOptionEqualToValue={(left, right) => podKey(left) === podKey(right)}
                getOptionDisabled={(row) => field(row, 'bucket', 'bucket') === 'ncu'}
                filterOptions={(rows, state) => {
                    const query = state.inputValue.trim().toLowerCase();
                    if (!query) return rows;
                    return rows.filter((row) => (
                        `${rowTitle(row)} ${field(row, 'pod', 'pod')} ${field(row, 'workload_name', 'workloadName') || ''} ${field(row, 'cluster', 'cluster')} ${field(row, 'hostname', 'hostname') || ''}`
                            .toLowerCase()
                            .includes(query)
                    ));
                }}
                noOptionsText={error || (loading ? 'Reading Statsboard…' : 'No pods in this cut')}
                renderInput={(params) => (
                    <TextField
                        {...params}
                        placeholder={loading && options.length === 0 ? 'Reading Statsboard…' : 'Workload, pod, cluster, or host'}
                        error={Boolean(error)}
                        helperText={error || undefined}
                    />
                )}
                renderOption={(props, row) => (
                    <li {...props} key={podKey(row)}>
                        <Box sx={{ py: 0.25, minWidth: 0 }}>
                            <Typography variant='body2' noWrap sx={{ fontSize: '0.8125rem' }}>
                                {rowTitle(row)}
                            </Typography>
                            <Typography variant='caption' color='text.secondary' noWrap component='div'>
                                {metricsLine(row)}
                            </Typography>
                            {blockReason(row) && (
                                <Typography variant='caption' color='text.secondary' noWrap component='div'>
                                    {blockReason(row)}
                                </Typography>
                            )}
                        </Box>
                    </li>
                )}
                componentsProps={{
                    paper: { sx: { minWidth: 460 } },
                }}
            />
            {selected && (
                <Typography variant='caption' sx={{ color: 'text.secondary', display: 'block', mt: 0.5 }}>
                    {metricsLine(selected)}
                    {'. '}
                    {hostStatus === 'pending'
                        ? 'Looking up the host this pod is on now.'
                        : hostStatus === 'error'
                            ? 'The host lookup failed, so this pod was not applied.'
                            : memoryBound
                                ? 'memory-bound: use Nsight Compute'
                                : selectedHost
                                    ? 'nsys attaches to the named launch session on this host, the process tree from nsys launch.'
                                    : 'No heartbeat for this pod in the last 15 minutes, so it cannot be started.'}
                </Typography>
            )}
        </Box>
    );
};

export default GpuPodSuggestions;
