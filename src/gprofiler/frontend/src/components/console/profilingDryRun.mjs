/*
 * Reads the responses of POST /api/metrics/profile_request/bulk for the Profiling Status page:
 * the dry run that validates a selection before the confirmation dialog enables its button,
 * and the real request submitted afterwards.
 */

export const INITIAL_DRY_RUN = {
    isValidating: false,
    isValid: false,
    errors: [],
    hostCount: null,
    requiresConfirmation: false,
};

// A 422 carries FastAPI's `detail`: a list of {msg} for body validation (including the start
// host limit) or a plain string for errors raised by the single-request logic.
export const errorMessageFromResponse = (errData, status) => {
    const detail = errData && errData.detail;
    if (Array.isArray(detail)) {
        return detail.map((err) => err.msg || JSON.stringify(err)).join('; ');
    }
    return detail || `Request failed with status ${status}`;
};

export const summarizeDryRun = (bulkResponse) => {
    const errors = (bulkResponse.results || [])
        .filter((result) => !result.success)
        .map((result) => `${result.service_name}: ${result.error}`);
    return {
        ...INITIAL_DRY_RUN,
        isValid: (bulkResponse.failed_count || 0) === 0,
        errors,
        hostCount: typeof bulkResponse.total_resolved_hosts === 'number' ? bulkResponse.total_resolved_hosts : null,
        requiresConfirmation: Boolean(bulkResponse.requires_confirmation),
    };
};

export const hostCountLabel = (count) => `${count} ${count === 1 ? 'host' : 'hosts'}`;
