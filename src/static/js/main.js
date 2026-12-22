import { byId } from './dom.js';
import { initThemeMenu } from './theme.js';
import { initReleaseDialogs, renderMonitorUpdate } from './monitor-update.js';
import { registerSnapshotRenderer } from './snapshot.js';
import { initLiveStream } from './stream.js';
import { updateLiveCounters, updateServerNameUI, updateServerStatusUI } from './server-status.js';
import { renderServerUpdate } from './server-update.js';
import { initRosterControls, refreshRelativeTimestamps, updatePlayerInfoUI } from './roster.js';
import { initStationControls } from './station-controls.js';
import { confirmAndHandleServerAction, handleServerAction } from './server-actions.js';

// Inline onclick handlers in index.html resolve these globals; module scope
// keeps everything else off window.
window.handleServerAction = handleServerAction;
window.confirmAndHandleServerAction = confirmAndHandleServerAction;

registerSnapshotRenderer(data => {
    updateServerStatusUI(data.state);
    updateServerNameUI(data.palServerName);
    updatePlayerInfoUI(data);
    renderServerUpdate(data.serverUpdate);
    renderMonitorUpdate(data.monitorUpdate);
    byId('palServerVersion').textContent = data.palServerVersion || '—';
    updateLiveCounters();
});

document.addEventListener('DOMContentLoaded', () => {
    initThemeMenu();
    initReleaseDialogs();
    const streamStatus = byId('streamStatus');
    if (!streamStatus) return;

    initRosterControls();
    initStationControls();
    handleServerAction('getStatus');
    initLiveStream(streamStatus);
    setInterval(updateLiveCounters, 1000);
    setInterval(refreshRelativeTimestamps, 30000);
});
