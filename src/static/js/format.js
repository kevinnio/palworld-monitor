export function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) return '—';
    const units = [['TB', 1024 ** 4], ['GB', 1024 ** 3], ['MB', 1024 ** 2], ['KB', 1024]];
    for (const [unit, size] of units) {
        if (bytes >= size) return `${(bytes / size).toFixed(1)} ${unit}`;
    }
    return `${Math.round(bytes)} B`;
}

export function formatDuration(seconds) {
    if (!Number.isInteger(seconds) || seconds < 0) return '—';

    const parts = [];
    for (const [size, label] of [[86400, 'd'], [3600, 'h'], [60, 'm'], [1, 's']]) {
        const value = Math.floor(seconds / size);
        if (value) parts.push(`${value}${label}`);
        seconds %= size;
    }
    return parts.join(' ') || '0s';
}

export function formatTimestamp(timestamp) {
    const seconds = Date.now() / 1000 - timestamp;
    if (!Number.isFinite(seconds)) return 'Unknown';

    if (seconds < 60) return 'Just now';

    const [unit, duration] = seconds < 3600 ? ['minute', 60] : seconds < 86400 ? ['hour', 3600] : ['day', 86400];
    const count = Math.floor(seconds / duration);
    return `${count} ${unit}${count === 1 ? '' : 's'} ago`;
}
