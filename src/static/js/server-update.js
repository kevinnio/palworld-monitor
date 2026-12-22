import { byId, setVisible } from './dom.js';
import { formatBytes, formatDuration } from './format.js';

function serverUpdateText(info) {
    if (!info) return 'Checking for updates…';
    if (info.running) return 'Updating the PalServer build…';
    if (info.queued) return 'Update queued — it runs when the server stops.';
    if (info.checkFailed) return 'The build check failed.';
    if (info.verdict === 'up_to_date') return `Up to date (build ${info.installedBuild}).`;
    if (info.verdict === 'update_available') {
        return info.installedBuild != null
            ? `Installed build ${info.installedBuild} — build ${info.latestBuild} is available.`
            : `Build ${info.latestBuild} is available.`;
    }
    if (info.verdict === 'installed_unknown') return `Installed build unreadable — the newest build is ${info.latestBuild}.`;
    return 'Checking for updates…';
}

function serverUpdateProgressText(progress) {
    if (!progress) return 'Downloading…';
    if (progress.phase === 'validating') return 'Verifying files…';
    const elapsed = Number.isFinite(progress.elapsedSeconds)
        ? ` · ${formatDuration(Math.round(progress.elapsedSeconds))} elapsed`
        : '';
    if (Number.isFinite(progress.percent)) {
        return `Downloading ${progress.percent}% (${formatBytes(progress.bytesDone)} / ${formatBytes(progress.bytesTotal)})${elapsed}`;
    }
    const soFar = Number.isFinite(progress.bytesDone)
        ? `${formatBytes(progress.bytesDone)} so far`
        : '';
    return soFar ? `Downloading… ${soFar}${elapsed}` : `Downloading…${elapsed}`;
}

export function renderServerUpdate(info) {
    const card = byId('serverUpdateCard');
    if (!card || !info) return;

    const running = Boolean(info.running);
    const queued = Boolean(info.queued);
    const errorMessage = running ? '' : info.error || '';
    const showCard =
        running ||
        queued ||
        Boolean(errorMessage) ||
        Boolean(info.checkFailed) ||
        info.verdict === 'update_available' ||
        info.verdict === 'installed_unknown';
    setVisible('serverUpdateCard', showCard);

    const progress = running && info.progress ? info.progress : null;
    byId('serverUpdateText').textContent = serverUpdateText(info);

    setVisible('serverUpdateError', Boolean(errorMessage));
    if (errorMessage) byId('serverUpdateError').textContent = errorMessage;

    // A percent is shown only when a trustworthy total is known. Without one
    // the bar stays indeterminate and the text carries bytes so far and
    // elapsed time, so a real download reads as alive instead of pretending
    // to be a number the host cannot see.
    const determinate = Boolean(progress && Number.isFinite(progress.percent));
    setVisible('updateProgress', Boolean(progress));
    const track = byId('updateProgress');
    if (track) {
        track.classList.toggle('indeterminate', Boolean(progress) && !determinate);
        if (determinate) track.setAttribute('aria-valuenow', String(progress.percent));
        else track.removeAttribute('aria-valuenow');
    }
    const fill = byId('updateProgressFill');
    if (fill) {
        fill.style.width = determinate
            ? `${Math.max(0, Math.min(100, progress.percent))}%`
            : '';
    }
    setVisible('updateProgressText', running);
    if (running) byId('updateProgressText').textContent = serverUpdateProgressText(progress);

    // The update is offered whenever a newer build is known — including an
    // unreadable installed build, which applying fixes — and never while one
    // is queued, already running, or when no steamcmd is configured.
    const offer =
        Boolean(info.offerUpdate) &&
        Boolean(info.steamcmdConfigured) &&
        !info.queued &&
        !running;
    setVisible('updateServerBtn', offer);
}
