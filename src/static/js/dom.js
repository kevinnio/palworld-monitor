export function byId(id) {
    return document.getElementById(id);
}

export function setVisible(id, visible) {
    const element = byId(id);
    if (!element) return;

    element.style.display = visible ? '' : 'none';
}

export function createStrong(id, text) {
    const strong = document.createElement('strong');
    strong.id = id;
    strong.textContent = text;
    return strong;
}

export async function withButtonLoading(button, busyLabel, fn) {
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
