import { byId } from './dom.js';

export function initThemeMenu() {
    const root = document.documentElement;
    const button = byId('themeMenuButton');
    const menu = byId('themeMenu');
    if (!button || !menu) return;

    const menuContainer = menu.closest('.theme-menu');
    const modeOptions = Array.from(menu.querySelectorAll('.theme-mode-option'));
    const paletteOptions = Array.from(menu.querySelectorAll('.theme-swatch-option'));
    const mascotImgs = Array.from(document.querySelectorAll('[data-mascot-img]'));
    const defaultMascotUrl = menu.dataset.defaultMascot || '';
    const cookieSuffix = `; path=/; SameSite=Lax${window.location.protocol === 'https:' ? '; Secure' : ''}`;
    let mascotSwapSeq = 0;

    const syncRadioGroup = (options, activeOption) => {
        for (const option of options) {
            const checked = option === activeOption;
            option.setAttribute('aria-checked', String(checked));
            option.tabIndex = checked ? 0 : -1;
        }
    };

    const activePaletteLabel = () => {
        const current = root.dataset.palette || 'cattiva';
        const match = paletteOptions.find(option => option.dataset.palette === current)
            || paletteOptions.find(option => option.getAttribute('aria-checked') === 'true');
        return match?.dataset.label || 'Cattiva';
    };

    const updateButtonLabel = () => {
        const mode = root.dataset.theme || 'system';
        const label = `Appearance: ${activePaletteLabel()}, ${mode}`;
        button.title = label;
        button.setAttribute('aria-label', label);
    };

    const focusCheckedMode = () => {
        const target = menu.querySelector('.theme-mode-option[tabindex="0"]')
            || menu.querySelector('.theme-mode-option[aria-checked="true"]')
            || modeOptions[0];
        target?.focus();
    };

    const isOpen = () => !menu.hidden;

    const openMenu = ({ focusMode = false } = {}) => {
        menu.hidden = false;
        button.setAttribute('aria-expanded', 'true');
        if (focusMode) focusCheckedMode();
    };

    const closeMenu = ({ returnFocus = false } = {}) => {
        if (menu.hidden) return;
        menu.hidden = true;
        button.setAttribute('aria-expanded', 'false');
        if (returnFocus) button.focus();
    };

    const applyFallbackMascot = img => {
        if (!defaultMascotUrl || img.dataset.mascotFallbackApplied === 'true') return;
        img.dataset.mascotFallbackApplied = 'true';
        img.src = defaultMascotUrl;
        img.dataset.mascotPalette = 'cattiva';
    };

    for (const img of mascotImgs) {
        img.addEventListener('error', () => applyFallbackMascot(img));
        if (img.getAttribute('src') && img.complete && img.naturalWidth === 0) {
            applyFallbackMascot(img);
        }
    }

    const swapMascots = (targetMascotUrl, targetMascotPalette) => {
        if (!targetMascotUrl || mascotImgs.length === 0) return;
        const seq = ++mascotSwapSeq;
        const loader = new Image();
        loader.onload = () => {
            if (seq !== mascotSwapSeq) return;
            for (const img of mascotImgs) {
                delete img.dataset.mascotFallbackApplied;
                img.src = targetMascotUrl;
                img.dataset.mascotPalette = targetMascotPalette;
            }
        };
        loader.onerror = () => {
            if (seq !== mascotSwapSeq) return;
            for (const img of mascotImgs) {
                applyFallbackMascot(img);
            }
        };
        loader.src = targetMascotUrl;
    };

    const selectMode = option => {
        const mode = option.dataset.mode;
        if (!mode) return;
        root.dataset.theme = mode;
        const age = mode === 'system' ? 0 : 31536000;
        document.cookie = `theme=${mode}; max-age=${age}${cookieSuffix}`;
        syncRadioGroup(modeOptions, option);
        updateButtonLabel();
    };

    const selectPalette = option => {
        const palette = option.dataset.palette;
        if (!palette) return;
        root.dataset.palette = palette;
        const age = palette === 'cattiva' ? 0 : 31536000;
        document.cookie = `palette=${palette}; max-age=${age}${cookieSuffix}`;
        syncRadioGroup(paletteOptions, option);
        updateButtonLabel();
        swapMascots(option.dataset.mascot, option.dataset.mascotPalette || 'cattiva');
    };

    const initialMode = modeOptions.find(o => o.dataset.mode === root.dataset.theme)
        || modeOptions.find(o => o.getAttribute('aria-checked') === 'true')
        || modeOptions[0];
    if (initialMode) syncRadioGroup(modeOptions, initialMode);

    const initialPalette = paletteOptions.find(o => o.dataset.palette === root.dataset.palette)
        || paletteOptions.find(o => o.getAttribute('aria-checked') === 'true')
        || paletteOptions[0];
    if (initialPalette) syncRadioGroup(paletteOptions, initialPalette);

    updateButtonLabel();

    button.addEventListener('click', event => {
        if (isOpen()) closeMenu();
        else openMenu({ focusMode: event.detail === 0 });
    });

    button.addEventListener('keydown', event => {
        if (event.key === 'ArrowDown') {
            event.preventDefault();
            openMenu({ focusMode: true });
        }
    });

    if (menuContainer) {
        menuContainer.addEventListener('focusout', event => {
            if (isOpen() && !(event.relatedTarget instanceof Node && menuContainer.contains(event.relatedTarget))) {
                closeMenu();
            }
        });
    }

    document.addEventListener('click', event => {
        if (isOpen() && (!(event.target instanceof Element) || !event.target.closest('.theme-menu'))) {
            closeMenu();
        }
    });

    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && isOpen()) {
            event.preventDefault();
            closeMenu({ returnFocus: true });
        }
    });

    for (const group of menu.querySelectorAll('[role="radiogroup"]')) {
        group.addEventListener('keydown', event => {
            if (!(event.target instanceof Element)) return;
            const options = Array.from(group.querySelectorAll('[role="radio"]'));
            const current = event.target.closest('[role="radio"]');
            const index = options.indexOf(current);
            if (index === -1) return;

            let nextIndex = -1;
            if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
                nextIndex = (index + 1) % options.length;
            } else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
                nextIndex = (index - 1 + options.length) % options.length;
            } else if (event.key === 'Home') {
                nextIndex = 0;
            } else if (event.key === 'End') {
                nextIndex = options.length - 1;
            }
            if (nextIndex === -1) return;

            event.preventDefault();
            const nextOption = options[nextIndex];
            nextOption.focus();
            if (nextOption.classList.contains('theme-mode-option')) {
                selectMode(nextOption);
            } else if (nextOption.classList.contains('theme-swatch-option')) {
                selectPalette(nextOption);
            }
        });
    }

    for (const option of modeOptions) {
        option.addEventListener('click', () => selectMode(option));
    }

    for (const option of paletteOptions) {
        option.addEventListener('click', () => selectPalette(option));
    }
}
