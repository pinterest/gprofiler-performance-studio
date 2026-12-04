/*
 * Tests for reading bulk profiling responses on the Profiling Status page:
 *
 *     node --test src/gprofiler/frontend/src/components/console/profilingDryRun.test.mjs
 */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { errorMessageFromResponse, hostCountLabel, INITIAL_DRY_RUN, summarizeDryRun } from './profilingDryRun.mjs';

describe('errorMessageFromResponse', () => {
    it('joins the messages of a 422 detail list, keeping the line breaks of the host limit message', () => {
        const limit =
            'This start would profile 1200 hosts (svc-a); the limit is 1000 hosts per start request.\nNarrow the scope';
        const errData = { detail: [{ loc: ['body', 'requests'], msg: limit, type: 'value_error' }, { msg: 'second' }] };
        assert.equal(errorMessageFromResponse(errData, 422), `${limit}; second`);
    });

    it('returns a string detail as is', () => {
        assert.equal(errorMessageFromResponse({ detail: 'No active targets' }, 422), 'No active targets');
    });

    it('falls back to the status when there is no detail', () => {
        assert.equal(errorMessageFromResponse({}, 500), 'Request failed with status 500');
        assert.equal(errorMessageFromResponse(null, 502), 'Request failed with status 502');
    });
});

describe('summarizeDryRun', () => {
    it('reports the resolved host count and the confirmation flag of a valid dry run', () => {
        const summary = summarizeDryRun({
            failed_count: 0,
            results: [{ service_name: 'svc-a', success: true }],
            total_resolved_hosts: 150,
            requires_confirmation: true,
        });
        assert.deepEqual(summary, { ...INITIAL_DRY_RUN, isValid: true, hostCount: 150, requiresConfirmation: true });
    });

    it('lists the failed items per service', () => {
        const summary = summarizeDryRun({
            failed_count: 1,
            results: [
                { service_name: 'svc-a', success: true },
                { service_name: 'svc-b', success: false, error: 'No active targets' },
            ],
            total_resolved_hosts: 3,
            requires_confirmation: false,
        });
        assert.equal(summary.isValid, false);
        assert.deepEqual(summary.errors, ['svc-b: No active targets']);
        assert.equal(summary.requiresConfirmation, false);
    });

    it('leaves the host count unknown when an older backend does not return it', () => {
        const summary = summarizeDryRun({ failed_count: 0, results: [] });
        assert.equal(summary.hostCount, null);
        assert.equal(summary.requiresConfirmation, false);
    });
});

describe('hostCountLabel', () => {
    it('pluralizes', () => {
        assert.equal(hostCountLabel(1), '1 host');
        assert.equal(hostCountLabel(0), '0 hosts');
        assert.equal(hostCountLabel(150), '150 hosts');
    });
});
