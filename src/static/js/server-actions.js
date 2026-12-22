import { withButtonLoading } from './dom.js';
import { setFeedback } from './feedback.js';
import { openConfirmDialog } from './confirm-dialog.js';
import { postAction } from './api.js';
import { applySnapshot } from './snapshot.js';

const SERVER_BUSY_LABELS = { startServer: 'Starting…', stopServer: 'Stopping…', getStatus: 'Refreshing…', syncBans: 'Syncing…', updateServer: 'Updating…' };

export async function handleServerAction(action, button = null) {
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

export async function confirmAndHandleServerAction(action, button = null) {
    const confirmed = await openConfirmDialog({
        title: 'Stop server?',
        message: 'Are you sure you want to stop the Palworld server? Connected players will be disconnected.',
        confirmLabel: 'Stop Server',
        danger: true,
    });
    if (!confirmed) return;

    await handleServerAction(action, button);
}
