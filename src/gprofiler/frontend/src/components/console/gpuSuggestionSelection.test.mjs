import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { hostSelectionAfterSuggestion, podHostFromLookup, suggestionOwnsHostnameFilter } from './gpuSuggestionSelection.mjs';

const pod = { pod: 'tcp-a', cluster: 'mlp', hostname: 'gpu-1', bucket: 'nsys' };

const emptyFilters = {
    service: '',
    hostname: '',
    pids: '',
    ip: '',
    namespace: '',
    podName: '',
    containerName: '',
    processName: '',
    commandType: '',
    status: '',
};

describe('pod host lookup', () => {
    it('uses the heartbeat host and ignores a missing one', () => {
        assert.deepEqual(podHostFromLookup({ hostname: 'gpu-1', service_name: 'svc', has_session: true, session_names: ['cuda'] }), {
            hostname: 'gpu-1',
            status: 'ready',
            serviceName: 'svc',
            namespace: '',
            workloadName: '',
            hasSession: true,
            sessionNames: ['cuda'],
        });
        assert.equal(podHostFromLookup({ hostname: null }).status, 'missing');
        assert.equal(podHostFromLookup(null).status, 'error');
    });
});

describe('suggestion hostname filter', () => {
    it('recognizes the hostname-only filter a suggestion applies', () => {
        assert.equal(suggestionOwnsHostnameFilter(pod, { ...emptyFilters, hostname: 'gpu-1' }), true);
    });

    it('leaves a filter the user set', () => {
        assert.equal(
            suggestionOwnsHostnameFilter(pod, { ...emptyFilters, hostname: 'gpu-1', service: 'ads' }),
            false,
        );
        assert.equal(suggestionOwnsHostnameFilter(pod, { ...emptyFilters, hostname: 'other' }), false);
        assert.equal(suggestionOwnsHostnameFilter({ pod: 'tcp-a' }, { ...emptyFilters, hostname: 'gpu-1' }), false);
    });
});

describe('selecting a host after a suggested pod', () => {
    it('clears the suggestion and its hostname filter', () => {
        const decision = hostSelectionAfterSuggestion({
            model: ['host-row'],
            currentSelection: [],
            selectedPod: pod,
            appliedFilters: { ...emptyFilters, hostname: 'gpu-1' },
            suggestionSelection: null,
        });
        assert.deepEqual(decision, {
            clearSuggestion: true,
            clearHostnameFilter: true,
            consumeSuggestionSelection: false,
        });
    });

    it('clears the suggestion when the pod never narrowed the table', () => {
        const decision = hostSelectionAfterSuggestion({
            model: ['host-row'],
            currentSelection: [],
            selectedPod: { pod: 'tcp-a', bucket: 'nsys' },
            appliedFilters: emptyFilters,
            suggestionSelection: null,
        });
        assert.equal(decision.clearSuggestion, true);
        assert.equal(decision.clearHostnameFilter, false);
    });

    it('does not clear when the arriving rows are the suggestion checking its own host', () => {
        const decision = hostSelectionAfterSuggestion({
            model: ['host-row'],
            currentSelection: [],
            selectedPod: pod,
            appliedFilters: { ...emptyFilters, hostname: 'gpu-1' },
            suggestionSelection: ['host-row'],
        });
        assert.equal(decision.clearSuggestion, false);
        assert.equal(decision.clearHostnameFilter, false);
        assert.equal(decision.consumeSuggestionSelection, true);
    });

    it('ignores the grid echoing the check already on screen', () => {
        const decision = hostSelectionAfterSuggestion({
            model: ['host-row'],
            currentSelection: ['host-row'],
            selectedPod: pod,
            appliedFilters: { ...emptyFilters, hostname: 'gpu-1' },
            suggestionSelection: null,
        });
        assert.equal(decision.clearSuggestion, false);
        assert.equal(decision.clearHostnameFilter, false);
    });
});
