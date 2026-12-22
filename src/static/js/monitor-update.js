import { byId } from './dom.js';
import { ARROW_ICON_SVG, CLOSE_ICON_SVG, DOWNLOAD_ICON_SVG, MONITOR_ICON_SVG } from './icons.js';
import { bindScrollFade, syncScrollFade } from './scroll-fade.js';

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

export function initReleaseDialogs() {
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
export function renderMonitorUpdate(info) {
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
