import { byId, createStrong, setVisible } from './dom.js';
import { formatDuration } from './format.js';
import { snapshotState } from './snapshot.js';

const DEFAULT_SERVER_NAME = 'Palworld Server';

export function updateServerNameUI(serverName) {
    const el = byId('serverName');
    if (!el) return;

    const clean = typeof serverName === 'string' ? serverName.trim() : '';
    el.textContent = clean || DEFAULT_SERVER_NAME;
}

export function updateServerStatusUI(state) {
    setVisible('serverStatusOn', state === 'RUNNING');
    setVisible('serverStatusOff', state === 'STOPPED');
    byId('serverStateText').textContent = state === 'STARTING' ? 'Starting' : 'Stopping';
    setVisible('serverStateText', state === 'STARTING' || state === 'STOPPING');
    // The notice describes an empty server, which only a readable roster can
    // confirm: with player data unavailable there is nothing to count down to.
    setVisible('autoStopNotice', state === 'RUNNING' && snapshotState.latestSnapshot.playerData === 'ok');
    setVisible('offBtn', state === 'RUNNING');
    // A build update rewrites the server's files, so Start is not offered
    // while one runs; the supervisor refuses that press anyway.
    const updating = Boolean(
        snapshotState.latestSnapshot.serverUpdate && snapshotState.latestSnapshot.serverUpdate.running
    );
    setVisible('onBtn', state === 'STOPPED' && !updating);
}

export function updateLiveCounters() {
    if (!snapshotState.latestSnapshot) return;

    const elapsed = Math.max(0, Math.floor((Date.now() - snapshotState.snapshotReceivedAt) / 1000));
    const running = snapshotState.latestSnapshot.state === 'RUNNING';
    updateUptimeDisplay(elapsed, running);
    updateAutoStopDisplay(elapsed, running);
}

function updateUptimeDisplay(elapsed, running) {
    const uptimeEl = byId('uptime');
    if (!uptimeEl) return;

    const base = snapshotState.latestSnapshot.uptimeSeconds;
    if (!Number.isInteger(base)) {
        // A restart clears the sample; the next run starts counting afresh.
        snapshotState.displayedUptimeSeconds = 0;
        uptimeEl.textContent = formatDuration(base);
        return;
    }

    // The snapshot states uptime as of the read, and the tick counts from
    // there. A snapshot can still trail the tick by its delivery time, so the
    // counter keeps the highest value this run has shown and never steps back.
    const live = running ? base + elapsed : base;
    snapshotState.displayedUptimeSeconds = Math.max(snapshotState.displayedUptimeSeconds, live);
    uptimeEl.textContent = formatDuration(snapshotState.displayedUptimeSeconds);
}

function updateAutoStopDisplay(elapsed, running) {
    const notice = byId('autoStopNotice');
    const textEl = byId('autoStopText');
    if (!notice || !textEl || !running) return;

    const baseRemaining = snapshotState.latestSnapshot.autoStopRemainingSeconds;
    if (Number.isInteger(baseRemaining)) {
        const remaining = Math.max(0, baseRemaining - elapsed);
        notice.dataset.active = 'true';
        textEl.replaceChildren(
            document.createTextNode('Auto-stopping in '),
            createStrong('ServerAutoOffTime', formatDuration(remaining)),
            document.createTextNode(' (no players online).'),
        );
        return;
    }

    delete notice.dataset.active;
    const delay = parseInt(notice.dataset.delay, 10);
    textEl.replaceChildren(
        document.createTextNode('Auto-stop after '),
        createStrong('ServerAutoOffTime', Number.isInteger(delay) ? formatDuration(delay) : '—'),
        document.createTextNode(' with no players online.'),
    );
}
