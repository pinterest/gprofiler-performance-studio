const sameSelection = (left, right) => {
    if (!left || !right || left.length !== right.length) return false;
    const wanted = new Set(left.map((id) => String(id)));
    return right.every((id) => wanted.has(String(id)));
};

// The suggestion replaces every filter with this hostname alone. A later host
// check should drop that narrowing, and leave any filter the user applied.
export const suggestionOwnsHostnameFilter = (pod, appliedFilters) => {
    const hostname = pod && (pod.hostname || pod.host);
    if (!hostname || !appliedFilters || appliedFilters.hostname !== hostname) return false;
    return Object.entries(appliedFilters).every(([key, value]) => key === 'hostname' || !value);
};

// The worklist row's hostname is a preview. Start uses the host returned when
// the pod is picked, which is the newest heartbeat and not the DCGM host tag.
export const podHostFromLookup = (body) => {
    if (!body || typeof body !== 'object') {
        return { hostname: '', status: 'error', serviceName: '', namespace: '', workloadName: '', hasSession: false, sessionNames: [] };
    }
    const hostname = String(body.hostname || body.host || '').trim();
    const sessionNames = Array.isArray(body.session_names)
        ? body.session_names
        : (Array.isArray(body.sessionNames) ? body.sessionNames : []);
    return {
        hostname,
        status: hostname ? 'ready' : 'missing',
        serviceName: body.service_name || body.serviceName || '',
        namespace: body.namespace || '',
        workloadName: body.workload_name || body.workloadName || '',
        hasSession: Boolean(body.has_session ?? body.hasSession),
        sessionNames,
    };
};

// A checkbox change after a suggested pod supersedes it. The ids the suggestion
// just checked are the same selection, so that arrival must not clear itself.
export const hostSelectionAfterSuggestion = ({
    model,
    currentSelection,
    selectedPod,
    appliedFilters,
    suggestionSelection,
}) => {
    // The grid echoes the selection it already shows. That includes the check
    // a suggestion just applied, and it is not the user picking a host.
    if (sameSelection(model, currentSelection) || sameSelection(model, suggestionSelection)) {
        return {
            clearSuggestion: false,
            clearHostnameFilter: false,
            consumeSuggestionSelection: sameSelection(model, suggestionSelection),
        };
    }
    if (!selectedPod) {
        return { clearSuggestion: false, clearHostnameFilter: false, consumeSuggestionSelection: false };
    }
    return {
        clearSuggestion: true,
        clearHostnameFilter: suggestionOwnsHostnameFilter(selectedPod, appliedFilters),
        consumeSuggestionSelection: false,
    };
};
