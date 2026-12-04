/*
 * Tests for the Profiling Status page's background refresh:
 *
 *     node --test src/gprofiler/frontend/src/components/console/profilingAutoRefresh.test.mjs
 */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createAutoRefresh } from './profilingAutoRefresh.mjs';

// A fake clock: setTimer records the pending callback, fire() runs it.
const setup = () => {
    const page = { hidden: false };
    const timers = new Map();
    let nextId = 1;
    const autoRefresh = createAutoRefresh({
        isHidden: () => page.hidden,
        intervalMs: 1000,
        setTimer: (fn, ms) => {
            assert.equal(ms, 1000);
            timers.set(nextId, fn);
            return nextId++;
        },
        clearTimer: (id) => timers.delete(id),
    });
    const fire = () => {
        assert.equal(timers.size, 1, 'exactly one refresh pending');
        const [[id, fn]] = timers;
        timers.delete(id);
        fn();
    };
    return { page, timers, autoRefresh, fire };
};

describe('createAutoRefresh', () => {
    it('runs the refresh when it comes due on a visible page', () => {
        const { autoRefresh, fire } = setup();
        const calls = [];
        autoRefresh.schedule(() => calls.push('refresh'));
        fire();
        assert.deepEqual(calls, ['refresh']);
    });

    it('holds a refresh that comes due while hidden and runs it once the page is visible again', () => {
        const { page, timers, autoRefresh, fire } = setup();
        const calls = [];
        autoRefresh.schedule(() => calls.push('refresh'));
        page.hidden = true;
        fire();
        assert.deepEqual(calls, []);
        autoRefresh.resume(); // a visibilitychange to hidden runs nothing
        assert.deepEqual(calls, []);

        page.hidden = false;
        autoRefresh.resume();
        assert.deepEqual(calls, ['refresh']);
        autoRefresh.resume();
        assert.deepEqual(calls, ['refresh'], 'the held refresh runs once');
        assert.equal(timers.size, 0);
    });

    it('does nothing on resume when no refresh came due while hidden', () => {
        const { timers, autoRefresh } = setup();
        const calls = [];
        autoRefresh.schedule(() => calls.push('refresh'));
        autoRefresh.resume();
        assert.deepEqual(calls, []);
        assert.equal(timers.size, 1, 'the scheduled refresh is still pending');
    });

    it('keeps only the latest scheduled refresh', () => {
        const { autoRefresh, fire } = setup();
        const calls = [];
        autoRefresh.schedule(() => calls.push('first'));
        autoRefresh.schedule(() => calls.push('second'));
        fire();
        assert.deepEqual(calls, ['second']);
    });

    it('cancel drops both a pending and a held refresh', () => {
        const { page, timers, autoRefresh, fire } = setup();
        const calls = [];
        autoRefresh.schedule(() => calls.push('pending'));
        autoRefresh.cancel();
        assert.equal(timers.size, 0);

        autoRefresh.schedule(() => calls.push('held'));
        page.hidden = true;
        fire();
        autoRefresh.cancel();
        page.hidden = false;
        autoRefresh.resume();
        assert.deepEqual(calls, []);
    });
});
