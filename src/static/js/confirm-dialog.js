import { byId } from './dom.js';

export function openConfirmDialog({ title, message, confirmLabel = 'Confirm', danger = false }) {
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
