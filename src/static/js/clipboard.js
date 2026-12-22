import { CHECK_ICON_SVG, COPY_ICON_SVG } from './icons.js';

export function createCopyButton(value, ariaLabel) {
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

export async function copyText(text, button) {
    if (!text) return;

    if (await writeToClipboard(text) && button) {
        flashCopiedState(button);
    }
}
