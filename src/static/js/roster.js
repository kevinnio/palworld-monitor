import { byId, setVisible } from './dom.js';
import { formatTimestamp } from './format.js';
import { bindScrollFade, syncScrollFade } from './scroll-fade.js';
import { createCopyButton } from './clipboard.js';
import { handlePlayerAction } from './player-actions.js';
import { snapshotState } from './snapshot.js';

let activeFilter = 'all';
let searchQuery = '';
let offlineExpanded = false;
let lastRosterSignature = null;

function buildRosterList(data) {
    const banlistAvailable = data.banlistAvailable !== false && data.banned_players != null;
    const banned = new Set(banlistAvailable ? data.banned_players : []);
    const players = (data.players || []).map(player => ({
        ...player,
        banned: banlistAvailable && banned.has(player.steam_id),
        banStatusUnknown: !banlistAvailable,
    }));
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
    const statusLabel = player.banStatusUnknown ? `${status} (ban unknown)` : status;
    const state = status.toLowerCase();
    row.className = `player-row ${state}`;
    row.setAttribute('role', 'row');
    row.innerHTML = `<td class="player-name" role="cell"><div class="player-identity"><span class="player-avatar" aria-hidden="true"></span><div class="player-meta"><span class="player-name-line"><span class="player-display-name"></span></span><span class="player-id-row"></span></div></div></td>
        <td class="player-level" role="cell"></td>
        <td class="player-status" role="cell"><span class="status-pill status-${state}">${statusLabel}</span></td>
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

    const allowed = player.banStatusUnknown
        ? (player.currently_online ? ['Kick'] : [])
        : player.banned ? ['Unban'] : player.currently_online ? ['Kick', 'Ban'] : ['Ban'];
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
            : ['player', entry.player.steam_id, entry.player.name, entry.player.level, playerState(entry.player), entry.player.banStatusUnknown || false, entry.player.last_online || 0]),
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
        if (snapshotState.latestSnapshot) updatePlayerInfoUI(snapshotState.latestSnapshot);
    });
    cell.append(button);

    return focused?.dataset.rosterToggle !== undefined ? button : null;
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
    if (snapshotState.latestSnapshot) updatePlayerInfoUI(snapshotState.latestSnapshot);
}

export function updatePlayerInfoUI(data) {
    const playerData = data.playerData || 'unknown';
    const stopped = data.state === 'STOPPED';

    byId('onlineCount').textContent = stopped
        ? '0 online'
        : playerData === 'ok' && Number.isInteger(data.playerCount)
            ? `${data.playerCount} online`
            : '— online';
    const statusMessages = [];
    if (!stopped && playerData !== 'ok') {
        statusMessages.push(playerData === 'unavailable'
            ? 'Player data unavailable - showing last known roster'
            : 'Player data not available yet');
    }
    if (data.banlistAvailable === false || data.banned_players == null) {
        statusMessages.push('Ban list unavailable - ban status unknown');
    }
    byId('playerDataStatus').textContent = statusMessages.join('; ');
    setVisible('playerDataStatus', statusMessages.length > 0);

    const banlistAvailable = data.banlistAvailable !== false && data.banned_players != null;
    const bannedFilter = document.querySelector('[data-filter="banned"]');
    if (bannedFilter) bannedFilter.disabled = !banlistAvailable;

    const allPlayers = buildRosterList(data);
    setVisible('rosterToolbar', allPlayers.length > 0);
    const view = buildRosterView(allPlayers, stopped, playerData);
    updateSearchUI(view);

    const signature = rosterSignature(view);
    if (signature === lastRosterSignature) return;
    lastRosterSignature = signature;
    renderRoster(view);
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

export function refreshRelativeTimestamps() {
    for (const el of document.querySelectorAll('.last-seen[data-timestamp]')) {
        const ts = Number(el.dataset.timestamp);
        if (Number.isFinite(ts)) el.textContent = formatTimestamp(ts);
    }
}

export function initRosterControls() {
    bindScrollFade(byId('playersInfo'));
    window.addEventListener('resize', () => syncScrollFade(byId('playersInfo')));

    for (const chip of document.querySelectorAll('.filter-chip')) {
        chip.addEventListener('click', () => {
            activeFilter = chip.dataset.filter || 'all';
            for (const other of document.querySelectorAll('.filter-chip')) {
                other.setAttribute('aria-pressed', String(other === chip));
            }
            if (snapshotState.latestSnapshot) updatePlayerInfoUI(snapshotState.latestSnapshot);
        });
    }

    const search = byId('playerSearch');
    if (search) {
        const syncQuery = () => {
            searchQuery = search.value;
            if (snapshotState.latestSnapshot) updatePlayerInfoUI(snapshotState.latestSnapshot);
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
}
