// A typed gallery search applies once typing pauses, not on every keystroke.
// DOM-free: the gallery's main search and each Compare picker own one each.
//
// Measured on Testground (1,428 assets, Sonder App, CPU server, 2026-12-18): the
// first letter of a word rebuilt ~300 rows in ~310 ms, so at an 80 ms typing
// pace the next keystrokes landed up to 275 ms late, and up to 209 ms at 150 ms.
// The wait trades lag for latency: a gap between keys longer than it renders
// mid-word. Average typists leave ~240 ms between keys (Dhakal et al., CHI 2018,
// 136M keystrokes), fast ones much less, so 250 ms spares fast typing every
// mid-word render and slower typing some; the maintainer judges the feel (FBB-1).
export const SEARCH_SETTLE_MS = 250;

/**
 * One pending search. `schedule()` restarts the wait; when it ends, `apply()`
 * runs and reads whatever the box holds then. `cancel()` drops it.
 */
export function createSearchSettle({
    apply,
    delayMs = SEARCH_SETTLE_MS,
    setTimer = (fn, ms) => setTimeout(fn, ms),
    clearTimer = (id) => clearTimeout(id),
} = {}) {
    let timer = null;
    const cancel = () => {
        if (timer === null) return;
        clearTimer(timer);
        timer = null;
    };
    return {
        schedule() {
            cancel();
            timer = setTimer(() => {
                timer = null;
                apply();
            }, delayMs);
        },
        cancel,
    };
}

// An Enter that applies the search now. Not while an IME is composing: that
// Enter commits the composition.
export function isSearchApplyKey(event) {
    return event?.key === "Enter" && !event.isComposing && event.keyCode !== 229;
}
