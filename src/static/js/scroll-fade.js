// Any scroll region can ask for its clipped edges: whether content is hidden
// above, below, both, or neither. One attribute carries the answer and CSS
// draws the surface-coloured strips; the region itself stays unchanged.
const scrollFadeRegions = new WeakSet();
const SCROLL_FADE_SLACK = 1;

function scrollFadeState(region) {
    const maxScroll = region.scrollHeight - region.clientHeight;
    if (maxScroll <= SCROLL_FADE_SLACK) return 'none';
    if (region.scrollTop <= SCROLL_FADE_SLACK) return 'start';
    if (region.scrollTop >= maxScroll - SCROLL_FADE_SLACK) return 'end';
    return 'middle';
}

export function syncScrollFade(region) {
    if (!region) return;
    region.dataset.scroll = scrollFadeState(region);
}

export function bindScrollFade(region) {
    if (!region || scrollFadeRegions.has(region)) return;
    scrollFadeRegions.add(region);
    region.addEventListener('scroll', () => syncScrollFade(region), { passive: true });
    syncScrollFade(region);
}
