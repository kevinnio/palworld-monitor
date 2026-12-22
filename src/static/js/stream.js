import { applySnapshot, resetStreamState } from './snapshot.js';

export function initLiveStream(streamStatus) {
    const stream = new EventSource('/stream');
    stream.onopen = () => {
        resetStreamState();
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
