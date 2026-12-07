/*
 * Background refresh of the Profiling Status page. Each refresh is scheduled once the previous
 * fetch settles. A refresh that comes due while the page is hidden (a background browser tab)
 * is held back and runs when the page becomes visible again, so a forgotten tab doesn't keep
 * re-running the status queries.
 */

export const AUTO_REFRESH_INTERVAL_MS = 30000;

export const createAutoRefresh = ({
    isHidden,
    intervalMs = AUTO_REFRESH_INTERVAL_MS,
    setTimer = (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimer = (id) => globalThis.clearTimeout(id),
}) => {
    let timer = null;
    let held = null;

    const cancel = () => {
        if (timer !== null) {
            clearTimer(timer);
            timer = null;
        }
        held = null;
    };

    return {
        // Replaces any pending refresh with `refresh`, due in `intervalMs`.
        schedule(refresh) {
            cancel();
            timer = setTimer(() => {
                timer = null;
                if (isHidden()) {
                    held = refresh;
                } else {
                    refresh();
                }
            }, intervalMs);
        },
        // Call on `visibilitychange`: runs the held refresh, if any, once the page is visible.
        resume() {
            if (held && !isHidden()) {
                const refresh = held;
                held = null;
                refresh();
            }
        },
        cancel,
    };
};
