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

import { useContext, useEffect, useState } from 'react';
import { Alert, Box, Typography, Select, MenuItem, FormControl, InputLabel, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, Paper, Button, Chip, IconButton, Collapse, Tooltip } from '@mui/material';
import { SelectorsContext } from '@/states';
import { FilterTagsContext } from '@/states/filters/FiltersTagsContext';
import useFetchWithRequest from '@/api/useFetchWithRequest';
import { DATA_URLS } from '@/api/urls';
import queryString from 'query-string';
import { getStartEndDateTimeFromSelection } from '@/api/utils';
import Flexbox from '@/components/common/layout/Flexbox';
import { formatDate, TIME_FORMATS } from '@/utils/datetimesUtils';
import Icon from '@/components/common/icon/Icon';
import { ICONS_NAMES } from '@/components/common/icon/iconsData';

/** True when this adhoc artifact looks like an nsys / GPU flamegraph. */
const isNsysGpuFile = (file) => {
    const events = file?.perf_events || file?.perfEvents || file?.events || [];
    const eventHit = Array.isArray(events) && events.some((ev) => {
        const s = String(ev).toLowerCase();
        return s === 'nsys' || s === 'nsys-cuda' || s.includes('nsys');
    });
    const name = String(file?.filename || '').toLowerCase();
    const nameHit = name.includes('nsys') || name.includes('cuda') || name.includes('gpu');
    return eventHit || nameHit;
};

const AdhocProfilingView = () => {
    const { selectedService, timeSelection, selectedHost } = useContext(SelectorsContext);
    const { activeFilterTag } = useContext(FilterTagsContext);
    const [selectedFile, setSelectedFile] = useState(null);
    const [selectedFileContent, setSelectedFileContent] = useState(null);
    const [isTableExpanded, setIsTableExpanded] = useState(true);
    const [gpuContext, setGpuContext] = useState(null);

    const timeParams = getStartEndDateTimeFromSelection(timeSelection);

    const { data: filesData, loading: filesLoading, error: filesError, run: fetchFiles } = useFetchWithRequest(
        {
            url: `${DATA_URLS.GET_ADHOC_FLAMEGRAPHS}?${queryString.stringify({
                serviceName: selectedService,
                ...timeParams,
                filter: activeFilterTag?.filter ? JSON.stringify(activeFilterTag) : undefined,
            })}`,
        },
        { manual: true }
    );

    const { data: fileContent, loading: contentLoading, error: contentError, run: fetchFileContent } = useFetchWithRequest(
        {
            url: `${DATA_URLS.GET_ADHOC_FLAMEGRAPH_CONTENT}?${queryString.stringify({
                serviceName: selectedService,
                filename: selectedFile?.filename,
            })}`,
        },
        { manual: true }
    );

    useEffect(() => {
        if (selectedService && timeSelection) {
            fetchFiles();
            setSelectedFile(null);
            setSelectedFileContent(null);
        }
    }, [selectedService, timeSelection, activeFilterTag, selectedHost, fetchFiles]);

    useEffect(() => {
        if (selectedFile) {
            fetchFileContent();
        }
    }, [selectedFile, fetchFileContent]);

    useEffect(() => {
        if (!selectedFile || !selectedService || !isNsysGpuFile(selectedFile) || !selectedFile.hostname) {
            setGpuContext(null);
            return undefined;
        }
        let cancelled = false;
        const params = queryString.stringify({
            service_name: selectedService,
            hostname: selectedFile.hostname,
            timestamp: selectedFile.timestamp,
        });
        fetch(`${DATA_URLS.GET_GPU_PROFILE_CONTEXT}?${params}`)
            .then((res) => (res.ok ? res.json() : null))
            .then((body) => {
                if (!cancelled) setGpuContext(body);
            })
            .catch(() => {
                if (!cancelled) setGpuContext(null);
            });
        return () => {
            cancelled = true;
        };
    }, [selectedFile, selectedService]);

    useEffect(() => {
        if (fileContent) {
            console.log('File content received:', fileContent);
            // Handle both direct content string and object with content property
            const htmlContent = typeof fileContent === 'string' ? fileContent : fileContent.content;
            setSelectedFileContent(htmlContent);
        } else {
            setSelectedFileContent(null);
        }
    }, [fileContent]);

    const handleFileSelect = (event) => {
        const filename = event.target.value;
        const file = filesData?.find(f => f.filename === filename);
        setSelectedFile(file);
    };

    const handleRowClick = (file) => {
        if (file.removed) return;
        setSelectedFile(file);
    };

    const handleRepDownload = (file) => {
        const repFilename = file.nsys_rep_s3_path.split('/').pop();
        const url = `${DATA_URLS.GET_ADHOC_NSYS_REP}?${queryString.stringify({
            serviceName: selectedService,
            filename: repFilename,
        })}`;
        const a = document.createElement('a');
        a.href = url;
        a.download = repFilename;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
    };

    if (filesLoading) {
        return <Typography>Loading adhoc flamegraphs...</Typography>;
    }

    if (filesError) {
        return <Typography color="error">Error loading adhoc flamegraphs: {filesError.message}</Typography>;
    }

    return (
        <Flexbox column sx={{ height: '100%', width: '100%', p: 2 }}>
            <Box
                sx={{
                    mb: 2,
                    display: 'flex',
                    alignItems: 'center',
                    gap: 2,
                    backgroundColor: filesData && filesData.length > 0 ? 'grey.100' : 'transparent',
                    p: filesData && filesData.length > 0 ? 2 : 0,
                    borderRadius: 1,
                    cursor: filesData && filesData.length > 0 ? 'pointer' : 'default',
                    '&:hover': filesData && filesData.length > 0 ? {
                        backgroundColor: 'grey.200',
                    } : {}
                }}
                onClick={() => filesData && filesData.length > 0 && setIsTableExpanded(!isTableExpanded)}
            >
                <Typography variant="h6">Adhoc Profiling</Typography>
                {filesData && filesData.length > 0 && (
                    <>
                        <FormControl sx={{ minWidth: 200 }}>
                            <InputLabel id="select-file-label">Select Flamegraph File</InputLabel>
                            <Select
                                labelId="select-file-label"
                                value={selectedFile?.filename || ''}
                                label="Select Flamegraph File"
                                onChange={handleFileSelect}
                                onClick={(e) => e.stopPropagation()}
                            >
                                {filesData.map((file) => (
                                    <MenuItem key={file.filename} value={file.filename} disabled={file.removed}>
                                        {formatDate(new Date(file.timestamp), TIME_FORMATS.DATETIME_WITH_SECONDS)} - {file.hostname || 'N/A'}
                                        {file.removed && ' (removed)'}
                                    </MenuItem>
                                ))}
                            </Select>
                        </FormControl>
                        <Box sx={{ ml: 'auto', display: 'flex', alignItems: 'center' }}>
                            <Icon name={isTableExpanded ? ICONS_NAMES.ChevronDown : ICONS_NAMES.ChevronRight} />
                        </Box>
                    </>
                )}
            </Box>

            {filesData && filesData.length > 0 ? (
                <Box sx={{ flexGrow: 1, display: 'flex', flexDirection: 'column', gap: 2, height: 'calc(100vh - 300px)' }}>
                    <Collapse in={isTableExpanded}>
                        <TableContainer component={Paper} sx={{ maxHeight: 300, overflowY: 'auto', flexShrink: 0 }}>
                            <Table stickyHeader size="small">
                                <TableHead>
                                    <TableRow>
                                        <TableCell>Timestamp</TableCell>
                                        <TableCell>Hostname</TableCell>
                                        <TableCell>Events</TableCell>
                                        <TableCell>Size</TableCell>
                                        <TableCell>Action</TableCell>
                                    </TableRow>
                                </TableHead>
                                <TableBody>
                                    {filesData.map((file) => {
                                        const removedCellSx = file.removed
                                            ? { textDecoration: 'line-through', color: 'text.disabled' }
                                            : {};
                                        return (
                                            <TableRow
                                                key={file.filename}
                                                onClick={() => handleRowClick(file)}
                                                selected={selectedFile?.filename === file.filename}
                                                sx={{
                                                    cursor: file.removed ? 'default' : 'pointer',
                                                    '&:hover': file.removed ? {} : { backgroundColor: 'action.hover' },
                                                }}
                                            >
                                                <TableCell sx={removedCellSx}>{formatDate(new Date(file.timestamp), TIME_FORMATS.DATETIME_WITH_SECONDS)}</TableCell>
                                                <TableCell sx={removedCellSx}>{file.hostname || 'N/A'}</TableCell>
                                                <TableCell sx={removedCellSx}>
                                                    <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, flexWrap: 'wrap' }}>
                                                        {isNsysGpuFile(file) && (
                                                            <Chip label="GPU / nsys" size="small" color="primary" variant="outlined" />
                                                        )}
                                                        <span>
                                                            {file.perf_events && file.perf_events.length > 0
                                                                ? file.perf_events.join(', ')
                                                                : isNsysGpuFile(file) ? '' : 'N/A'}
                                                        </span>
                                                    </Box>
                                                </TableCell>
                                                <TableCell sx={removedCellSx}>{(file.size / 1024).toFixed(2)} KB</TableCell>
                                                <TableCell>
                                                    {file.removed
                                                        ? <Chip label="Removed" size="small" color="error" variant="outlined" />
                                                        : (
                                                            <>
                                                                <Button size="small" onClick={(e) => { e.stopPropagation(); handleRowClick(file); }}>View</Button>
                                                                {file.nsys_rep_s3_path && (
                                                                    <Tooltip title="Download the raw .nsys-rep capture (open in NVIDIA Nsight Systems)">
                                                                        <Button size="small" onClick={(e) => { e.stopPropagation(); handleRepDownload(file); }}>
                                                                            .nsys-rep
                                                                        </Button>
                                                                    </Tooltip>
                                                                )}
                                                            </>
                                                        )
                                                    }
                                                </TableCell>
                                            </TableRow>
                                        );
                                    })}
                                </TableBody>
                            </Table>
                        </TableContainer>
                    </Collapse>

                    {gpuContext?.snapshot && (
                        <Alert severity={gpuContext.snapshot.bucket === 'ncu' ? 'warning' : 'info'}>
                            <Typography variant="body2">{gpuContext.snapshot.hint}</Typography>
                            <Typography variant="caption" display="block" sx={{ mt: 0.5 }}>
                                At start: gpu util {gpuContext.snapshot.gpu_util ?? '—'},
                                SM active {gpuContext.snapshot.sm_active ?? '—'},
                                DRAM {gpuContext.snapshot.dram_active ?? '—'}
                                {' '}({gpuContext.snapshot.cluster}/{gpuContext.snapshot.pod})
                            </Typography>
                            {gpuContext.reading && (
                                <Typography variant="body2" sx={{ mt: 0.5 }}>{gpuContext.reading}</Typography>
                            )}
                            {Array.isArray(gpuContext.series) && gpuContext.series.length > 0 && (
                                <Table size="small" sx={{ mt: 1, maxWidth: 420 }}>
                                    <TableHead>
                                        <TableRow>
                                            <TableCell>hour</TableCell>
                                            <TableCell align="right">gpu util</TableCell>
                                            <TableCell align="right">sm active</TableCell>
                                        </TableRow>
                                    </TableHead>
                                    <TableBody>
                                        {gpuContext.series.slice(-12).map((point) => (
                                            <TableRow key={point.t}>
                                                <TableCell>{formatDate(new Date(point.t * 1000), TIME_FORMATS.DATETIME_WITH_SECONDS)}</TableCell>
                                                <TableCell align="right">{point.gpu_util == null ? '—' : Number(point.gpu_util).toFixed(0)}</TableCell>
                                                <TableCell align="right">{point.sm_active == null ? '—' : Number(point.sm_active).toFixed(2)}</TableCell>
                                            </TableRow>
                                        ))}
                                    </TableBody>
                                </Table>
                            )}
                        </Alert>
                    )}

                    {contentLoading && <Typography>Loading flamegraph content...</Typography>}
                    {contentError && <Typography color="error">Error loading flamegraph content: {contentError.message}</Typography>}
                    {selectedFileContent ? (
                        <Box
                            sx={{
                                flexGrow: 1,
                                width: '100%',
                                minHeight: 0,
                                display: 'flex',
                                border: '1px solid',
                                borderColor: 'divider',
                                borderRadius: 1,
                                overflow: 'hidden'
                            }}
                        >
                            <iframe
                                style={{
                                    width: '100%',
                                    height: '100%',
                                    border: 'none',
                                    display: 'block'
                                }}
                                title="Adhoc Flamegraph"
                                srcDoc={selectedFileContent}
                                sandbox="allow-scripts allow-same-origin"
                            />
                        </Box>
                    ) : selectedFile && !contentLoading && !contentError ? (
                        <Typography>Click view to load flamegraph content</Typography>
                    ) : null}
                </Box>
            ) : (
                <Box>
                    <Typography>No adhoc flamegraphs found for the selected service and time range.</Typography>
                    <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
                        GPU (nsys) profiles appear here after an Adhoc Dynamic Profiling run with the
                        GPU (nsys) checkbox enabled. The profiled host must have NVIDIA Nsight Systems
                        (`nsys`) installed.
                    </Typography>
                </Box>
            )}
        </Flexbox>
    );
};

export default AdhocProfilingView;