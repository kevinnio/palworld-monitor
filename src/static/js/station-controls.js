import { byId } from './dom.js';
import { copyText } from './clipboard.js';

export function initStationControls() {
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
