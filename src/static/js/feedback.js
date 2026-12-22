import { byId } from './dom.js';

const feedbackTimers = new WeakMap();

function clearFeedbackTimer(el) {
    const existing = feedbackTimers.get(el);
    if (!existing) return;

    clearTimeout(existing);
    feedbackTimers.delete(el);
}

export function setFeedback(id, message, tone = 'warning') {
    const el = byId(id);
    if (!el) return;

    clearFeedbackTimer(el);
    if (!message) {
        el.replaceChildren();
        delete el.dataset.tone;
        return;
    }

    el.dataset.tone = tone;
    const text = document.createElement('span');
    text.className = 'feedback-text';
    text.textContent = message;

    const dismiss = document.createElement('button');
    dismiss.type = 'button';
    dismiss.className = 'feedback-dismiss';
    dismiss.setAttribute('aria-label', 'Dismiss message');
    dismiss.textContent = '×';
    dismiss.addEventListener('click', () => setFeedback(id, ''));
    el.replaceChildren(text, dismiss);

    if (tone === 'success') {
        feedbackTimers.set(el, setTimeout(() => setFeedback(id, ''), 5000));
    }
}
