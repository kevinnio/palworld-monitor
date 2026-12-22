function initThemeMenu() {
    const root = document.documentElement;
    const button = byId('themeMenuButton');
    const menu = byId('themeMenu');
    if (!button || !menu) return;

    const menuContainer = menu.closest('.theme-menu');
    const modeOptions = Array.from(menu.querySelectorAll('.theme-mode-option'));
    const paletteOptions = Array.from(menu.querySelectorAll('.theme-swatch-option'));
    const mascotImgs = Array.from(document.querySelectorAll('[data-mascot-img]'));
    const defaultMascotUrl = menu.dataset.defaultMascot || '';
    const cookieSuffix = `; path=/; SameSite=Lax${window.location.protocol === 'https:' ? '; Secure' : ''}`;
    let mascotSwapSeq = 0;

    const syncRadioGroup = (options, activeOption) => {
        for (const option of options) {
            const checked = option === activeOption;
            option.setAttribute('aria-checked', String(checked));
            option.tabIndex = checked ? 0 : -1;
        }
    };

    const activePaletteLabel = () => {
        const current = root.dataset.palette || 'cattiva';
        const match = paletteOptions.find(option => option.dataset.palette === current)
            || paletteOptions.find(option => option.getAttribute('aria-checked') === 'true');
        return match?.dataset.label || 'Cattiva';
    };

    const updateButtonLabel = () => {
        const mode = root.dataset.theme || 'system';
        const label = `Appearance: ${activePaletteLabel()}, ${mode}`;
        button.title = label;
        button.setAttribute('aria-label', label);
    };

    const focusCheckedMode = () => {
        const target = menu.querySelector('.theme-mode-option[tabindex="0"]')
            || menu.querySelector('.theme-mode-option[aria-checked="true"]')
            || modeOptions[0];
        target?.focus();
    };

    const isOpen = () => !menu.hidden;

    const openMenu = ({ focusMode = false } = {}) => {
        menu.hidden = false;
        button.setAttribute('aria-expanded', 'true');
        if (focusMode) focusCheckedMode();
    };

    const closeMenu = ({ returnFocus = false } = {}) => {
        if (menu.hidden) return;
        menu.hidden = true;
        button.setAttribute('aria-expanded', 'false');
        if (returnFocus) button.focus();
    };

    const applyFallbackMascot = img => {
        if (!defaultMascotUrl || img.dataset.mascotFallbackApplied === 'true') return;
        img.dataset.mascotFallbackApplied = 'true';
        img.src = defaultMascotUrl;
        img.dataset.mascotPalette = 'cattiva';
    };

    for (const img of mascotImgs) {
        img.addEventListener('error', () => applyFallbackMascot(img));
        if (img.getAttribute('src') && img.complete && img.naturalWidth === 0) {
            applyFallbackMascot(img);
        }
    }

    const swapMascots = (targetMascotUrl, targetMascotPalette) => {
        if (!targetMascotUrl || mascotImgs.length === 0) return;
        const seq = ++mascotSwapSeq;
        const loader = new Image();
        loader.onload = () => {
            if (seq !== mascotSwapSeq) return;
            for (const img of mascotImgs) {
                delete img.dataset.mascotFallbackApplied;
                img.src = targetMascotUrl;
                img.dataset.mascotPalette = targetMascotPalette;
            }
        };
        loader.onerror = () => {
            if (seq !== mascotSwapSeq) return;
            for (const img of mascotImgs) {
                applyFallbackMascot(img);
            }
        };
        loader.src = targetMascotUrl;
    };

    const selectMode = option => {
        const mode = option.dataset.mode;
        if (!mode) return;
        root.dataset.theme = mode;
        const age = mode === 'system' ? 0 : 31536000;
        document.cookie = `theme=${mode}; max-age=${age}${cookieSuffix}`;
        syncRadioGroup(modeOptions, option);
        updateButtonLabel();
    };

    const selectPalette = option => {
        const palette = option.dataset.palette;
        if (!palette) return;
        root.dataset.palette = palette;
        const age = palette === 'cattiva' ? 0 : 31536000;
        document.cookie = `palette=${palette}; max-age=${age}${cookieSuffix}`;
        syncRadioGroup(paletteOptions, option);
        updateButtonLabel();
        swapMascots(option.dataset.mascot, option.dataset.mascotPalette || 'cattiva');
    };

    const initialMode = modeOptions.find(o => o.dataset.mode === root.dataset.theme)
        || modeOptions.find(o => o.getAttribute('aria-checked') === 'true')
        || modeOptions[0];
    if (initialMode) syncRadioGroup(modeOptions, initialMode);

    const initialPalette = paletteOptions.find(o => o.dataset.palette === root.dataset.palette)
        || paletteOptions.find(o => o.getAttribute('aria-checked') === 'true')
        || paletteOptions[0];
    if (initialPalette) syncRadioGroup(paletteOptions, initialPalette);

    updateButtonLabel();

    button.addEventListener('click', event => {
        if (isOpen()) closeMenu();
        else openMenu({ focusMode: event.detail === 0 });
    });

    button.addEventListener('keydown', event => {
        if (event.key === 'ArrowDown') {
            event.preventDefault();
            openMenu({ focusMode: true });
        }
    });

    if (menuContainer) {
        menuContainer.addEventListener('focusout', event => {
            if (isOpen() && !(event.relatedTarget instanceof Node && menuContainer.contains(event.relatedTarget))) {
                closeMenu();
            }
        });
    }

    document.addEventListener('click', event => {
        if (isOpen() && (!(event.target instanceof Element) || !event.target.closest('.theme-menu'))) {
            closeMenu();
        }
    });

    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && isOpen()) {
            event.preventDefault();
            closeMenu({ returnFocus: true });
        }
    });

    for (const group of menu.querySelectorAll('[role="radiogroup"]')) {
        group.addEventListener('keydown', event => {
            if (!(event.target instanceof Element)) return;
            const options = Array.from(group.querySelectorAll('[role="radio"]'));
            const current = event.target.closest('[role="radio"]');
            const index = options.indexOf(current);
            if (index === -1) return;

            let nextIndex = -1;
            if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
                nextIndex = (index + 1) % options.length;
            } else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
                nextIndex = (index - 1 + options.length) % options.length;
            } else if (event.key === 'Home') {
                nextIndex = 0;
            } else if (event.key === 'End') {
                nextIndex = options.length - 1;
            }
            if (nextIndex === -1) return;

            event.preventDefault();
            const nextOption = options[nextIndex];
            nextOption.focus();
            if (nextOption.classList.contains('theme-mode-option')) {
                selectMode(nextOption);
            } else if (nextOption.classList.contains('theme-swatch-option')) {
                selectPalette(nextOption);
            }
        });
    }

    for (const option of modeOptions) {
        option.addEventListener('click', () => selectMode(option));
    }

    for (const option of paletteOptions) {
        option.addEventListener('click', () => selectPalette(option));
    }
}

let lastSnapshotRevision = -1;
let latestSnapshot = null;
let snapshotReceivedAt = 0;
let displayedUptimeSeconds = 0;
let activeFilter = 'all';
let searchQuery = '';
let offlineExpanded = false;
let lastRosterSignature = null;
const feedbackTimers = new WeakMap();
const byId = id => document.getElementById(id);

const COPY_ICON_SVG = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>';
const CHECK_ICON_SVG = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 13l4 4L19 7"/></svg>';
const MONITOR_ICON_SVG = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8m-4-4v4"/></svg>';
const ARROW_ICON_SVG = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 12h15m-6-6 6 6-6 6"/></svg>';
const CLOSE_ICON_SVG = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg>';
const DOWNLOAD_ICON_SVG = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12m-5-5 5 5 5-5M4 21h16"/></svg>';
const SERVER_BUSY_LABELS = { startServer: 'Starting…', stopServer: 'Stopping…', getStatus: 'Refreshing…', syncBans: 'Syncing…', updateServer: 'Updating…' };
const PLAYER_BUSY_LABELS = { Kick: 'Kicking…', Ban: 'Banning…', Unban: 'Unbanning…' };
const COMPLETED_VERBS = { Kick: 'kicked', Ban: 'banned', Unban: 'unbanned' };

function applySnapshot(data, autoStop) {
    if (!data) return;

    const revision = typeof data.revision === 'number' ? data.revision : 0;
    if (revision < lastSnapshotRevision) return;

    lastSnapshotRevision = revision;
    latestSnapshot = data;
    snapshotReceivedAt = Date.now();

    const stopDelay = autoStop && autoStop.stopDelay;
    const notice = byId('autoStopNotice');
    if (notice && Number.isInteger(stopDelay)) {
        notice.dataset.delay = String(stopDelay);
    }

    updateServerStatusUI(data.state);
    updateServerNameUI(data.palServerName);
    updatePlayerInfoUI(data);
    renderServerUpdate(data.serverUpdate);
    renderMonitorUpdate(data.monitorUpdate);
    byId('palServerVersion').textContent = data.palServerVersion || '—';
    updateLiveCounters();
    byId('lastUpdatedText').textContent = new Date().toLocaleTimeString();
}

function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) return '—';
    const units = [['TB', 1024 ** 4], ['GB', 1024 ** 3], ['MB', 1024 ** 2], ['KB', 1024]];
    for (const [unit, size] of units) {
        if (bytes >= size) return `${(bytes / size).toFixed(1)} ${unit}`;
    }
    return `${Math.round(bytes)} B`;
}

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

function renderServerUpdate(info) {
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

function monitorReleaseUrl(url) {
    if (typeof url !== 'string') return null;
    const text = url.trim();
    return /^https:\/\/github\.com\/[^\s"'<>]+$/i.test(text) ? text : null;
}

function monitorDownload(info) {
    const download = info && info.download;
    if (!download || typeof download !== 'object') return null;
    const href = monitorReleaseUrl(download.url);
    const label = typeof download.label === 'string' ? download.label.trim() : '';
    return href && label ? { href, label } : null;
}

function releaseTitle(info) {
    const latest = info && typeof info.latest === 'string' ? info.latest : '';
    return `Monitor ${latest}`.trim();
}

function buildMonitorReleaseButton() {
    const button = document.createElement('button');
    button.type = 'button';
    button.id = 'monitorUpdateBtn';
    button.className = 'monitor-update-action';
    button.dataset.releaseDialog = 'releaseNotesDialog';
    button.setAttribute('aria-haspopup', 'dialog');
    button.setAttribute('aria-controls', 'releaseNotesDialog');
    button.innerHTML = `View release ${ARROW_ICON_SVG}`;
    return button;
}

function noteBlocks(notes) {
    return Array.isArray(notes) ? notes.filter(block => block && typeof block === 'object') : [];
}

// Blocks come parsed from the server, so a page loaded later and a page updated
// over SSE draw the same thing. Every string is set with textContent: release
// notes are someone else's text and never become markup.
function appendNoteBlocks(container, notes) {
    let list = null;
    for (const block of notes) {
        const text = typeof block.text === 'string' ? block.text : '';
        if (block.kind === 'item') {
            if (!list) {
                list = document.createElement('ul');
                list.className = 'monitor-update-notes-list';
                container.appendChild(list);
            }
            const item = document.createElement('li');
            item.textContent = text;
            list.appendChild(item);
            continue;
        }
        list = null;
        const line = document.createElement('p');
        line.className = block.kind === 'heading'
            ? 'monitor-update-notes-heading'
            : 'monitor-update-notes-line';
        line.textContent = text;
        container.appendChild(line);
    }
}

function buildMonitorNotesRegion(notes) {
    const region = document.createElement('div');
    // scroll-fade is the same helper the player roster binds; styles.css draws
    // the edge strips from the data-scroll state it sets.
    region.className = 'release-notes-scroll scroll-fade';
    region.tabIndex = 0;
    region.setAttribute('role', 'region');
    region.setAttribute('aria-label', 'Release notes');
    region.dataset.notes = JSON.stringify(notes);
    appendNoteBlocks(region, notes);
    bindScrollFade(region);
    return region;
}

function buildMonitorDownloadLink(download) {
    const link = document.createElement('a');
    link.className = 'btn btn-primary release-download';
    link.href = download.href;
    link.target = '_blank';
    link.rel = 'noopener';
    link.dataset.label = download.label;
    link.innerHTML = DOWNLOAD_ICON_SVG;
    link.append(document.createTextNode(` ${download.label}`));
    return link;
}

function buildMonitorReleaseCard(info) {
    const card = document.createElement('div');
    card.className = 'release-card';

    const head = document.createElement('div');
    head.className = 'release-head';
    const title = document.createElement('h2');
    title.id = 'releaseNotesTitle';
    title.className = 'release-title';
    title.textContent = releaseTitle(info);
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'icon-btn release-close';
    close.dataset.releaseClose = '';
    close.setAttribute('aria-label', 'Close release notes');
    close.innerHTML = CLOSE_ICON_SVG;
    head.append(title, close);
    card.appendChild(head);

    const notes = noteBlocks(info.notes);
    if (notes.length) card.appendChild(buildMonitorNotesRegion(notes));

    const download = monitorDownload(info);
    if (download) card.appendChild(buildMonitorDownloadLink(download));
    return card;
}

function buildMonitorReleaseDialog(info) {
    const dialog = document.createElement('dialog');
    dialog.id = 'releaseNotesDialog';
    dialog.className = 'release-dialog';
    dialog.setAttribute('aria-modal', 'true');
    dialog.setAttribute('aria-labelledby', 'releaseNotesTitle');
    dialog.appendChild(buildMonitorReleaseCard(info));
    return dialog;
}

// A dialog that is already open stays open while its contents follow the
// notice, so an SSE arrival updates this release instead of stacking another.
function updateMonitorReleaseDialog(dialog, info) {
    const title = dialog.querySelector('#releaseNotesTitle');
    if (title) title.textContent = releaseTitle(info);

    const notes = noteBlocks(info.notes);
    let region = dialog.querySelector('.release-notes-scroll');
    if (!notes.length) {
        if (region) region.remove();
    } else if (!region) {
        const card = dialog.querySelector('.release-card');
        if (card) card.insertBefore(buildMonitorNotesRegion(notes), card.querySelector('.release-download'));
    } else {
        const key = JSON.stringify(notes);
        if (region.dataset.notes !== key) {
            region.dataset.notes = key;
            region.replaceChildren();
            appendNoteBlocks(region, notes);
        }
    }

    const download = monitorDownload(info);
    const link = dialog.querySelector('.release-download');
    if (!download) {
        if (link) link.remove();
    } else if (!link) {
        const card = dialog.querySelector('.release-card');
        if (card) card.appendChild(buildMonitorDownloadLink(download));
    } else {
        if (link.getAttribute('href') !== download.href) link.href = download.href;
        if (link.dataset.label !== download.label) {
            link.dataset.label = download.label;
            link.innerHTML = DOWNLOAD_ICON_SVG;
            link.append(document.createTextNode(` ${download.label}`));
        }
    }

    // Notes replaced in place, or added after the dialog was built, get the
    // same scroll state a fresh region would, in the same pass.
    syncScrollFade(dialog.querySelector('.release-notes-scroll'));

    if (dialog.open && !dialog.contains(document.activeElement)) {
        const close = dialog.querySelector('[data-release-close]');
        if (close) close.focus();
    }
}

// The native dialog owns Escape and the focus trap; the backdrop click and the
// close button share one close call, and focus returns to what opened it.
function bindReleaseDialog(dialog) {
    if (!dialog || dialog.dataset.bound === 'true') return;
    dialog.dataset.bound = 'true';
    bindScrollFade(dialog.querySelector('.release-notes-scroll'));
    const close = () => {
        if (dialog.open) dialog.close();
    };
    dialog.addEventListener('click', event => {
        if (event.target === dialog) close();
    });
    for (const button of dialog.querySelectorAll('[data-release-close]')) {
        button.addEventListener('click', close);
    }
    dialog.addEventListener('close', () => {
        const opener = dialog._opener;
        dialog._opener = null;
        if (opener && document.contains(opener)) opener.focus();
    });
}

function openReleaseDialog(trigger) {
    const dialog = byId('releaseNotesDialog');
    if (!dialog) return;
    dialog._opener = trigger;
    if (!dialog.open && typeof dialog.showModal === 'function') dialog.showModal();
    // A closed dialog has no layout, so its state is only real once it shows.
    syncScrollFade(dialog.querySelector('.release-notes-scroll'));
}

function initReleaseDialogs() {
    const dialog = byId('releaseNotesDialog');
    if (dialog) bindReleaseDialog(dialog);
    window.addEventListener('resize', () => {
        const open = byId('releaseNotesDialog');
        if (open) syncScrollFade(open.querySelector('.release-notes-scroll'));
    });
    document.addEventListener('click', event => {
        const trigger = event.target.closest('[data-release-dialog]');
        if (!trigger) return;
        event.preventDefault();
        openReleaseDialog(trigger);
    });
}

function buildMonitorUpdateCard(info) {
    const card = document.createElement('div');
    card.id = 'monitorUpdateCard';
    card.className = 'update-card';

    const heading = document.createElement('div');
    heading.className = 'update-card-heading';
    heading.innerHTML = `${MONITOR_ICON_SVG} Monitor`;
    card.appendChild(heading);

    const text = document.createElement('p');
    text.className = 'update-card-text';
    text.append('Version ');
    const version = document.createElement('strong');
    version.className = 'update-card-version';
    version.textContent = typeof info.latest === 'string' ? info.latest : '';
    text.append(version, ' is available.');
    card.appendChild(text);
    card.appendChild(buildMonitorReleaseButton());
    return card;
}

// The release card is web state, so a page that is open when the check worker
// finds a release re-renders it from the snapshot; there is no "up to date"
// state, and no card or dialog at all without a notice.
function renderMonitorUpdate(info) {
    const slot = byId('monitorUpdateSlot');
    if (!slot) return;
    const card = byId('monitorUpdateCard');
    if (!info) {
        if (card) card.remove();
        const dialog = byId('releaseNotesDialog');
        if (dialog) {
            if (dialog.open) dialog.close();
            dialog.remove();
        }
        return;
    }

    if (!card) {
        slot.appendChild(buildMonitorUpdateCard(info));
    } else {
        const latest = typeof info.latest === 'string' ? info.latest : '';
        const version = card.querySelector('.update-card-version');
        if (version && version.textContent !== latest) version.textContent = latest;
        if (!card.querySelector('[data-release-dialog]')) {
            card.appendChild(buildMonitorReleaseButton());
        }
    }

    const dialog = byId('releaseNotesDialog');
    if (!dialog) {
        const created = buildMonitorReleaseDialog(info);
        document.body.appendChild(created);
        bindReleaseDialog(created);
    } else {
        updateMonitorReleaseDialog(dialog, info);
    }
}

function formatDuration(seconds) {
    if (!Number.isInteger(seconds) || seconds < 0) return '—';

    const parts = [];
    for (const [size, label] of [[86400, 'd'], [3600, 'h'], [60, 'm'], [1, 's']]) {
        const value = Math.floor(seconds / size);
        if (value) parts.push(`${value}${label}`);
        seconds %= size;
    }
    return parts.join(' ') || '0s';
}

function setVisible(id, visible) {
    const element = byId(id);
    if (!element) return;

    element.style.display = visible ? '' : 'none';
}

const DEFAULT_SERVER_NAME = 'Palworld Server';

function updateServerNameUI(serverName) {
    const el = byId('serverName');
    if (!el) return;

    const clean = typeof serverName === 'string' ? serverName.trim() : '';
    el.textContent = clean || DEFAULT_SERVER_NAME;
}

function updateServerStatusUI(state) {
    setVisible('serverStatusOn', state === 'RUNNING');
    setVisible('serverStatusOff', state === 'STOPPED');
    byId('serverStateText').textContent = state === 'STARTING' ? 'Starting' : 'Stopping';
    setVisible('serverStateText', state === 'STARTING' || state === 'STOPPING');
    // The notice describes an empty server, which only a readable roster can
    // confirm: with player data unavailable there is nothing to count down to.
    setVisible('autoStopNotice', state === 'RUNNING' && latestSnapshot.playerData === 'ok');
    setVisible('offBtn', state === 'RUNNING');
    // A build update rewrites the server's files, so Start is not offered
    // while one runs; the supervisor refuses that press anyway.
    const updating = Boolean(
        latestSnapshot.serverUpdate && latestSnapshot.serverUpdate.running
    );
    setVisible('onBtn', state === 'STOPPED' && !updating);
}

function updateLiveCounters() {
    if (!latestSnapshot) return;

    const elapsed = Math.max(0, Math.floor((Date.now() - snapshotReceivedAt) / 1000));
    const running = latestSnapshot.state === 'RUNNING';
    updateUptimeDisplay(elapsed, running);
    updateAutoStopDisplay(elapsed, running);
}

function updateUptimeDisplay(elapsed, running) {
    const uptimeEl = byId('uptime');
    if (!uptimeEl) return;

    const base = latestSnapshot.uptimeSeconds;
    if (!Number.isInteger(base)) {
        // A restart clears the sample; the next run starts counting afresh.
        displayedUptimeSeconds = 0;
        uptimeEl.textContent = formatDuration(base);
        return;
    }

    // The snapshot states uptime as of the read, and the tick counts from
    // there. A snapshot can still trail the tick by its delivery time, so the
    // counter keeps the highest value this run has shown and never steps back.
    const live = running ? base + elapsed : base;
    displayedUptimeSeconds = Math.max(displayedUptimeSeconds, live);
    uptimeEl.textContent = formatDuration(displayedUptimeSeconds);
}

function updateAutoStopDisplay(elapsed, running) {
    const notice = byId('autoStopNotice');
    const textEl = byId('autoStopText');
    if (!notice || !textEl || !running) return;

    const baseRemaining = latestSnapshot.autoStopRemainingSeconds;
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

function createStrong(id, text) {
    const strong = document.createElement('strong');
    strong.id = id;
    strong.textContent = text;
    return strong;
}

function refreshRelativeTimestamps() {
    for (const el of document.querySelectorAll('.last-seen[data-timestamp]')) {
        const ts = Number(el.dataset.timestamp);
        if (Number.isFinite(ts)) el.textContent = formatTimestamp(ts);
    }
}

function clearFeedbackTimer(el) {
    const existing = feedbackTimers.get(el);
    if (!existing) return;

    clearTimeout(existing);
    feedbackTimers.delete(el);
}

function setFeedback(id, message, tone = 'warning') {
    const el = byId(id);
    if (!el) return;

    clearFeedbackTimer(el);
    if (!message) {
        el.replaceChildren();
        delete el.dataset.tone;
        return;
    }

    el.dataset.tone = tone;
    const text = document.createElement('span');
    text.className = 'feedback-text';
    text.textContent = message;

    const dismiss = document.createElement('button');
    dismiss.type = 'button';
    dismiss.className = 'feedback-dismiss';
    dismiss.setAttribute('aria-label', 'Dismiss message');
    dismiss.textContent = '×';
    dismiss.addEventListener('click', () => setFeedback(id, ''));
    el.replaceChildren(text, dismiss);

    if (tone === 'success') {
        feedbackTimers.set(el, setTimeout(() => setFeedback(id, ''), 5000));
    }
}

function buildRosterList(data) {
    const banned = new Set(data.banned_players || []);
    const players = (data.players || []).map(player => ({ ...player, banned: banned.has(player.steam_id) }));
    const known = new Set(players.map(player => player.steam_id));
    for (const id of banned) {
        if (!known.has(id)) {
            players.push({ steam_id: id, name: id, level: 'N/A', currently_online: false, banned: true });
        }
    }
    return players.sort((a, b) =>
        Number(b.currently_online) - Number(a.currently_online) ||
        Number(a.banned) - Number(b.banned) ||
        (parseInt(b.level, 10) || 0) - (parseInt(a.level, 10) || 0) ||
        a.name.localeCompare(b.name));
}

function playerState(player) {
    return player.banned ? 'banned' : player.currently_online ? 'online' : 'offline';
}

function isOfflinePlayer(player) {
    return !player.banned && !player.currently_online;
}

function matchesSearch(player, query) {
    return player.name.toLowerCase().includes(query) || player.steam_id.toLowerCase().includes(query);
}

function filterPlayers(players) {
    const query = searchQuery.trim().toLowerCase();
    return players.filter(player => {
        if (activeFilter !== 'all' && playerState(player) !== activeFilter) return false;
        if (!query) return true;
        return matchesSearch(player, query);
    });
}

function createPlayersTable() {
    const table = document.createElement('table');
    table.className = 'players-table';
    table.setAttribute('role', 'table');
    table.setAttribute('aria-labelledby', 'rosterTitle');
    table.innerHTML = `<thead role="rowgroup"><tr role="row">
        <th scope="col" role="columnheader">Player</th><th scope="col" role="columnheader">Level</th>
        <th scope="col" role="columnheader">Status</th><th scope="col" role="columnheader">Actions</th>
    </tr></thead><tbody id="playersBody" role="rowgroup"></tbody>`;
    return table;
}

function populatePlayerIdentity(cell, player, focused) {
    cell.querySelector('.player-avatar').textContent = Array.from(player.name)[0]?.toUpperCase() || '?';
    cell.querySelector('.player-display-name').textContent = player.name;

    const idRow = cell.querySelector('.player-id-row');
    if (!player.steam_id) {
        idRow.remove();
        return null;
    }

    const copyBtn = createCopyButton(player.steam_id, `Copy Steam ID for ${player.name}`);
    if (player.name === player.steam_id) {
        cell.querySelector('.player-name-line').append(copyBtn);
        idRow.remove();
    } else {
        const idSpan = document.createElement('span');
        idSpan.className = 'player-steam-id';
        idSpan.textContent = player.steam_id;
        idSpan.title = player.steam_id;
        idRow.append(idSpan, copyBtn);
    }
    return focused?.dataset.copyId === player.steam_id ? copyBtn : null;
}

function appendPlayerRow(tbody, player, focused) {
    const row = tbody.insertRow();
    const status = player.banned ? 'Banned' : player.currently_online ? 'Online' : 'Offline';
    const state = status.toLowerCase();
    row.className = `player-row ${state}`;
    row.setAttribute('role', 'row');
    row.innerHTML = `<td class="player-name" role="cell"><div class="player-identity"><span class="player-avatar" aria-hidden="true"></span><div class="player-meta"><span class="player-name-line"><span class="player-display-name"></span></span><span class="player-id-row"></span></div></div></td>
        <td class="player-level" role="cell"></td>
        <td class="player-status" role="cell"><span class="status-pill status-${state}">${status}</span></td>
        <td class="player-actions" role="cell"><div></div></td>`;

    const [identity, level, statusCell, actions] = row.cells;
    let focusTarget = populatePlayerIdentity(identity, player, focused);
    level.textContent = player.level === 'N/A' ? '—' : `LVL ${player.level}`;

    if (state === 'offline' && player.last_online) {
        const seen = document.createElement('small');
        seen.className = 'last-seen';
        seen.dataset.timestamp = String(player.last_online);
        seen.textContent = formatTimestamp(player.last_online);
        statusCell.append(seen);
    }

    const allowed = player.banned ? ['Unban'] : player.currently_online ? ['Kick', 'Ban'] : ['Ban'];
    for (const action of allowed) {
        const button = playerActionButton(action, player);
        actions.firstElementChild.append(button);
        if (focused?.dataset.player === button.dataset.player && focused.dataset.action === action) {
            focusTarget = button;
        }
    }
    return focusTarget;
}

function emptyRosterText(hasAnyPlayers, stopped, playerData) {
    if (hasAnyPlayers) return 'No players match your filter.';
    if (stopped || playerData === 'ok') return 'No players found';
    return playerData === 'unavailable' ? 'Player data unavailable' : 'Waiting for player data…';
}

function renderEmptyRoster(text) {
    const empty = document.createElement('p');
    empty.className = 'empty-roster';
    empty.textContent = text;
    return empty;
}

function buildRosterView(allPlayers, stopped, playerData) {
    const query = searchQuery.trim().toLowerCase();
    const players = filterPlayers(allPlayers);
    const offlineCount = players.filter(isOfflinePlayer).length;
    const showSummary = activeFilter === 'all' && offlineCount > 0;
    const expanded = Boolean(query) || offlineExpanded;
    // Every row that is shown comes first, so the summary never pushes an
    // online or banned row under the fold; it sits at the end of the list.
    const rows = players
        .filter(player => expanded || !showSummary || !isOfflinePlayer(player))
        .map(player => ({ type: 'player', player }));

    if (showSummary) {
        // A query always reveals its matches, so the summary then only
        // reports how many offline players it found. Otherwise it is the
        // toggle that shows and hides the offline rows above it.
        rows.push({
            type: 'summary',
            count: offlineCount,
            expanded,
            interactive: !query,
        });
    }

    return {
        rows,
        query,
        totalCount: allPlayers.length,
        matchCount: query ? allPlayers.filter(player => matchesSearch(player, query)).length : 0,
        emptyText: players.length ? null : emptyRosterText(allPlayers.length > 0, stopped, playerData),
    };
}

// What the last draw showed. A poll that produces the same rows in the same
// order changes nothing on screen, so the table is left alone instead of
// rebuilt; scroll position, open offline rows and focus all survive.
function rosterSignature(view) {
    return JSON.stringify([
        view.emptyText,
        view.rows.map(entry => entry.type === 'summary'
            ? ['summary', entry.count, entry.expanded, entry.interactive]
            : ['player', entry.player.steam_id, entry.player.name, entry.player.level, playerState(entry.player), entry.player.last_online || 0]),
    ]);
}

function appendOfflineSummaryRow(tbody, summary, focused) {
    const row = tbody.insertRow();
    row.className = 'roster-summary-row';
    row.setAttribute('role', 'row');
    const cell = row.insertCell();
    cell.className = 'roster-summary-cell';
    cell.colSpan = 4;
    cell.setAttribute('role', 'cell');

    if (!summary.interactive) {
        const note = document.createElement('span');
        note.className = 'roster-summary-note';
        note.textContent = `${summary.count} offline ${summary.count === 1 ? 'match' : 'matches'}`;
        cell.append(note);
        return null;
    }

    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'roster-summary-toggle';
    button.dataset.rosterToggle = 'true';
    button.setAttribute('aria-expanded', String(summary.expanded));
    button.setAttribute('aria-controls', 'playersBody');
    button.textContent = summary.expanded
        ? `${summary.count} offline, hide`
        : `${summary.count} offline, show`;
    button.addEventListener('click', () => {
        offlineExpanded = !offlineExpanded;
        if (latestSnapshot) updatePlayerInfoUI(latestSnapshot);
    });
    cell.append(button);

    return focused?.dataset.rosterToggle !== undefined ? button : null;
}

// Any scroll region can ask for its clipped edges: whether content is hidden
// above, below, both, or neither. One attribute carries the answer and CSS
// draws the surface-coloured strips; the region itself stays unchanged.
const scrollFadeRegions = new WeakSet();
const SCROLL_FADE_SLACK = 1;

function scrollFadeState(region) {
    const maxScroll = region.scrollHeight - region.clientHeight;
    if (maxScroll <= SCROLL_FADE_SLACK) return 'none';
    if (region.scrollTop <= SCROLL_FADE_SLACK) return 'start';
    if (region.scrollTop >= maxScroll - SCROLL_FADE_SLACK) return 'end';
    return 'middle';
}

function syncScrollFade(region) {
    if (!region) return;
    region.dataset.scroll = scrollFadeState(region);
}

function bindScrollFade(region) {
    if (!region || scrollFadeRegions.has(region)) return;
    scrollFadeRegions.add(region);
    region.addEventListener('scroll', () => syncScrollFade(region), { passive: true });
    syncScrollFade(region);
}

function renderRoster(view) {
    const roster = byId('playersInfo');
    // Preserve the focused control and the scroll position across a rebuild.
    const focused = roster.contains(document.activeElement) ? document.activeElement : null;
    const scrollTop = roster.scrollTop;
    let replacementFocus = null;

    if (view.rows.length) {
        const table = createPlayersTable();
        const tbody = table.tBodies[0];
        for (const entry of view.rows) {
            if (entry.type === 'summary') {
                replacementFocus = appendOfflineSummaryRow(tbody, entry, focused) || replacementFocus;
            } else {
                replacementFocus = appendPlayerRow(tbody, entry.player, focused) || replacementFocus;
            }
        }
        roster.replaceChildren(table);
    } else {
        roster.replaceChildren(renderEmptyRoster(view.emptyText));
    }

    roster.scrollTop = scrollTop;
    syncScrollFade(roster);
    if (focused) (replacementFocus || roster).focus({ preventScroll: true });
}

function updateSearchUI(view) {
    const input = byId('playerSearch');
    if (input && input.value !== searchQuery) input.value = searchQuery;

    const active = Boolean(view.query);
    setVisible('searchClear', active);
    const count = byId('searchCount');
    if (!count) return;
    count.textContent = active ? `${view.matchCount} of ${view.totalCount}` : '';
    setVisible('searchCount', active);
}

function clearPlayerSearch() {
    searchQuery = '';
    const input = byId('playerSearch');
    if (input) input.value = '';
    if (latestSnapshot) updatePlayerInfoUI(latestSnapshot);
}

function updatePlayerInfoUI(data) {
    const playerData = data.playerData || 'unknown';
    const stopped = data.state === 'STOPPED';

    byId('onlineCount').textContent = stopped
        ? '0 online'
        : playerData === 'ok' && Number.isInteger(data.playerCount)
            ? `${data.playerCount} online`
            : '— online';
    byId('playerDataStatus').textContent = playerData === 'unavailable'
        ? 'Player data unavailable - showing last known roster'
        : 'Player data not available yet';
    setVisible('playerDataStatus', !stopped && playerData !== 'ok');

    const allPlayers = buildRosterList(data);
    setVisible('rosterToolbar', allPlayers.length > 0);
    const view = buildRosterView(allPlayers, stopped, playerData);
    updateSearchUI(view);

    const signature = rosterSignature(view);
    if (signature === lastRosterSignature) return;
    lastRosterSignature = signature;
    renderRoster(view);
}

function createCopyButton(value, ariaLabel) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'copy-btn';
    button.dataset.copyId = value;
    button.title = ariaLabel;
    button.setAttribute('aria-label', ariaLabel);
    button.innerHTML = COPY_ICON_SVG;
    button.addEventListener('click', () => copyText(value, button));
    return button;
}

async function writeToClipboard(text) {
    try {
        if (navigator.clipboard?.writeText) {
            await navigator.clipboard.writeText(text);
            return true;
        }
    } catch {
        // Fall through to execCommand for non-HTTPS LAN origins.
    }

    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.append(area);
    area.select();
    try {
        return document.execCommand('copy');
    } catch {
        return false;
    } finally {
        area.remove();
    }
}

function flashCopiedState(button) {
    button.classList.add('is-copied');
    button.innerHTML = CHECK_ICON_SVG;
    const previousTitle = button.title;
    button.title = 'Copied!';
    setTimeout(() => {
        button.classList.remove('is-copied');
        button.innerHTML = COPY_ICON_SVG;
        button.title = previousTitle;
    }, 1500);
}

async function copyText(text, button) {
    if (!text) return;

    if (await writeToClipboard(text) && button) {
        flashCopiedState(button);
    }
}

function formatTimestamp(timestamp) {
    const seconds = Date.now() / 1000 - timestamp;
    if (!Number.isFinite(seconds)) return 'Unknown';

    if (seconds < 60) return 'Just now';

    const [unit, duration] = seconds < 3600 ? ['minute', 60] : seconds < 86400 ? ['hour', 3600] : ['day', 86400];
    const count = Math.floor(seconds / duration);
    return `${count} ${unit}${count === 1 ? '' : 's'} ago`;
}

function playerActionButton(action, player) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = `${action.toLowerCase()}-btn`;
    button.textContent = action;
    button.dataset.player = player.steam_id;
    button.dataset.action = action;
    button.setAttribute('aria-label', `${action} ${player.name}`);
    button.addEventListener('click', () => handlePlayerAction(action, player, button));
    return button;
}

async function withButtonLoading(button, busyLabel, fn) {
    if (!button) return fn();

    if (button.disabled) return;

    const labelEl = button.querySelector('.btn-label') || button;
    const originalText = labelEl.textContent;
    button.disabled = true;
    button.classList.add('is-loading');
    if (busyLabel) labelEl.textContent = busyLabel;
    try {
        return await fn();
    } finally {
        button.disabled = false;
        button.classList.remove('is-loading');
        labelEl.textContent = originalText;
    }
}

function openConfirmDialog({ title, message, confirmLabel = 'Confirm', danger = false }) {
    const dialog = byId('confirmDialog');
    const okBtn = byId('confirmOkBtn');
    const cancelBtn = byId('confirmCancelBtn');
    byId('confirmTitle').textContent = title;
    byId('confirmMessage').textContent = message;
    okBtn.textContent = confirmLabel;
    okBtn.className = danger ? 'btn btn-danger' : 'btn btn-primary';

    return new Promise(resolve => {
        const finish = confirmed => {
            dialog.removeEventListener('close', onClose);
            dialog.removeEventListener('click', onBackdropClick);
            cancelBtn.removeEventListener('click', onCancel);
            resolve(confirmed);
        };
        const onClose = () => finish(dialog.returnValue === 'confirm');
        const onCancel = () => dialog.close('cancel');
        const onBackdropClick = event => {
            if (event.target === dialog) dialog.close('cancel');
        };
        dialog.addEventListener('close', onClose, { once: true });
        dialog.addEventListener('click', onBackdropClick);
        cancelBtn.addEventListener('click', onCancel);
        dialog.returnValue = '';
        dialog.showModal();
    });
}

async function postAction(path, fields) {
    const formData = new FormData();
    for (const [key, value] of Object.entries(fields)) formData.append(key, value);
    formData.append('csrf_token', document.querySelector('meta[name="csrf-token"]').content);
    const response = await fetch(path, { method: 'POST', body: formData });
    if (response.status === 401) {
        window.location.href = '/login?redirect=' + encodeURIComponent(window.location.pathname);
        return null;
    }

    if (!response.ok) throw new Error(`HTTP ${response.status}`);

    return response.json();
}

async function handleServerAction(action, button = null) {
    setFeedback('actionFeedback', '');
    await withButtonLoading(button, SERVER_BUSY_LABELS[action], async () => {
        try {
            const result = await postAction('/action', { action });
            if (result) {
                applySnapshot(result.data, result.autoStop);
                if (result.message) {
                    setFeedback('actionFeedback', result.message, result.success ? 'success' : 'error');
                }
            }
        } catch (error) {
            console.error('Server request failed:', error);
            setFeedback('actionFeedback', 'Could not complete the server request. Try again.', 'error');
        }
    });
}

async function confirmAndHandleServerAction(action, button = null) {
    const confirmed = await openConfirmDialog({
        title: 'Stop server?',
        message: 'Are you sure you want to stop the Palworld server? Connected players will be disconnected.',
        confirmLabel: 'Stop Server',
        danger: true,
    });
    if (!confirmed) return;

    await handleServerAction(action, button);
}

function reportModerationResult(action, player, result) {
    if (result.success) {
        setFeedback('moderationFeedback', `${player.name} was ${COMPLETED_VERBS[action]}.`, 'success');
        return;
    }

    const detail = result.message ? ` ${result.message}` : '';
    setFeedback('moderationFeedback', `Failed to ${action.toLowerCase()} ${player.name}.${detail}`, 'error');
}

async function handlePlayerAction(action, player, button = null) {
    const verb = action.toLowerCase();
    const consequence = action === 'Ban'
        ? '\n\nThis will kick them immediately and prevent them from rejoining.'
        : '';
    const confirmed = await openConfirmDialog({
        title: `${action} ${player.name}?`,
        message: `Are you sure you want to ${verb} ${player.name}?${consequence}`,
        confirmLabel: action,
        danger: action !== 'Unban',
    });
    if (!confirmed) return;

    setFeedback('moderationFeedback', '');
    await withButtonLoading(button, PLAYER_BUSY_LABELS[action], async () => {
        try {
            const result = await postAction(`/${verb}`, { steam_id: player.steam_id });
            if (!result) return;

            applySnapshot(result.data, result.autoStop);
            reportModerationResult(action, player, result);
        } catch (error) {
            console.error(`Could not ${verb} player:`, error);
            setFeedback('moderationFeedback', `Could not ${verb} ${player.name}. Try again.`, 'error');
        }
    });
}

function initRosterControls() {
    bindScrollFade(byId('playersInfo'));
    window.addEventListener('resize', () => syncScrollFade(byId('playersInfo')));

    for (const chip of document.querySelectorAll('.filter-chip')) {
        chip.addEventListener('click', () => {
            activeFilter = chip.dataset.filter || 'all';
            for (const other of document.querySelectorAll('.filter-chip')) {
                other.setAttribute('aria-pressed', String(other === chip));
            }
            if (latestSnapshot) updatePlayerInfoUI(latestSnapshot);
        });
    }

    const search = byId('playerSearch');
    if (search) {
        const syncQuery = () => {
            searchQuery = search.value;
            if (latestSnapshot) updatePlayerInfoUI(latestSnapshot);
        };
        search.addEventListener('input', syncQuery);
        // The native clear control of a type="search" field fires this.
        search.addEventListener('search', syncQuery);
        search.addEventListener('keydown', event => {
            if (event.key !== 'Escape' || (!search.value && !searchQuery)) return;
            event.preventDefault();
            clearPlayerSearch();
        });

        const clear = byId('searchClear');
        if (clear) {
            clear.addEventListener('click', () => {
                clearPlayerSearch();
                search.focus();
            });
        }

        // "/" reaches the search box from anywhere that is not already a field.
        document.addEventListener('keydown', event => {
            if (event.key !== '/' || event.defaultPrevented) return;
            if (event.ctrlKey || event.metaKey || event.altKey) return;
            if (document.querySelector('dialog[open]')) return;
            const target = event.target;
            if (target instanceof HTMLElement) {
                if (target.isContentEditable) return;
                if (['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)) return;
            }
            event.preventDefault();
            search.focus();
        });
    }

    for (const button of document.querySelectorAll('.reveal-btn[data-reveal-target]')) {
        button.addEventListener('click', () => {
            const target = byId(button.dataset.revealTarget);
            if (!target || !target.dataset.ip) return;
            target.textContent = target.dataset.ip;
            target.classList.remove('ip-masked');
            target.removeAttribute('aria-label');
            button.style.display = 'none';
            const copyBtn = document.querySelector(`.copy-btn[data-copy-target="${target.id}"]`);
            if (copyBtn) {
                copyBtn.style.display = '';
                copyBtn.focus();
            }
        });
    }

    for (const button of document.querySelectorAll('.copy-btn[data-copy-target]')) {
        button.addEventListener('click', () => {
            const target = byId(button.dataset.copyTarget);
            if (target) copyText(target.textContent.trim(), button);
        });
    }
}

function initLiveStream(streamStatus) {
    const stream = new EventSource('/stream');
    stream.onopen = () => {
        // A restarted controller can start revisions over, and a run that ended
        // while disconnected cannot be told from a delayed snapshot: re-base
        // both on the next snapshot.
        lastSnapshotRevision = -1;
        displayedUptimeSeconds = 0;
    };
    stream.onmessage = event => {
        try {
            const payload = JSON.parse(event.data);
            applySnapshot(payload.data, payload.autoStop);
            if (streamStatus.dataset.connection !== 'live') {
                streamStatus.dataset.connection = 'live';
                streamStatus.textContent = 'Connected';
            }
        } catch (error) {
            console.error('Could not read live update:', error);
        }
    };
    stream.onerror = () => {
        streamStatus.dataset.connection = 'pending';
        if (stream.readyState === EventSource.CLOSED) {
            streamStatus.textContent = 'Disconnected';
        } else if (streamStatus.textContent !== 'Reconnecting') {
            streamStatus.textContent = 'Reconnecting';
        }
    };
}

document.addEventListener('DOMContentLoaded', () => {
    initThemeMenu();
    initReleaseDialogs();
    const streamStatus = byId('streamStatus');
    if (!streamStatus) return;

    initRosterControls();
    handleServerAction('getStatus');
    initLiveStream(streamStatus);
    setInterval(updateLiveCounters, 1000);
    setInterval(refreshRelativeTimestamps, 30000);
});
