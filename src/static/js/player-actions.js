import { withButtonLoading } from './dom.js';
import { setFeedback } from './feedback.js';
import { openConfirmDialog } from './confirm-dialog.js';
import { postAction } from './api.js';
import { applySnapshot } from './snapshot.js';

const PLAYER_BUSY_LABELS = { Kick: 'Kicking…', Ban: 'Banning…', Unban: 'Unbanning…' };
const COMPLETED_VERBS = { Kick: 'kicked', Ban: 'banned', Unban: 'unbanned' };

function reportModerationResult(action, player, result) {
    if (result.success) {
        setFeedback('moderationFeedback', `${player.name} was ${COMPLETED_VERBS[action]}.`, 'success');
        return;
    }

    const detail = result.message ? ` ${result.message}` : '';
    setFeedback('moderationFeedback', `Failed to ${action.toLowerCase()} ${player.name}.${detail}`, 'error');
}

export async function handlePlayerAction(action, player, button = null) {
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
