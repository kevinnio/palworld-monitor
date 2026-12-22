import { byId } from './dom.js';

// Snapshot state shared by the dashboard modules. The revisions guard order
// and identity so stale or out-of-order observations never regress the UI.
export const snapshotState = {
    lastSnapshotRevision: -1,
    latestSnapshot: null,
    snapshotReceivedAt: 0,
    displayedUptimeSeconds: 0,
};

let renderSnapshot = null;

export function registerSnapshotRenderer(render) {
    renderSnapshot = render;
}

export function resetStreamState() {
    // A restarted controller can start revisions over, and a run that ended
    // while disconnected cannot be told from a delayed snapshot: re-base
    // both on the next snapshot.
    snapshotState.lastSnapshotRevision = -1;
    snapshotState.displayedUptimeSeconds = 0;
}

export function applySnapshot(data, autoStop) {
    if (!data) return;

    const revision = typeof data.revision === 'number' ? data.revision : 0;
    if (revision < snapshotState.lastSnapshotRevision) return;

    snapshotState.lastSnapshotRevision = revision;
    snapshotState.latestSnapshot = data;
    snapshotState.snapshotReceivedAt = Date.now();

    const stopDelay = autoStop && autoStop.stopDelay;
    const notice = byId('autoStopNotice');
    if (notice && Number.isInteger(stopDelay)) {
        notice.dataset.delay = String(stopDelay);
    }

    if (renderSnapshot) renderSnapshot(data);
    byId('lastUpdatedText').textContent = new Date().toLocaleTimeString();
}
