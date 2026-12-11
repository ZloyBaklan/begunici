(() => {
    'use strict';
    const root = document.documentElement;
    // Django Admin also uses this key and supports the system setting "auto".
    const key = 'theme';
    const system = window.matchMedia('(prefers-color-scheme: dark)');
    function readPreference() {
        try { return localStorage.getItem(key) || 'light'; }
        catch { return 'light'; }
    }
    function apply(preference) {
        const mode = preference === 'dark' || (preference === 'auto' && system.matches) ? 'dark' : 'light';
        root.dataset.mode = mode;
        document.querySelectorAll('[data-theme-choice]').forEach(button => {
            button.setAttribute('aria-pressed', String(button.dataset.themeChoice === mode));
        });
        if (window.Chart?.defaults) {
            const styles = getComputedStyle(root);
            window.Chart.defaults.color = styles.getPropertyValue('--secondary').trim();
            window.Chart.defaults.borderColor = styles.getPropertyValue('--hair').trim();
            for (const chart of Object.values(window.Chart.instances || {})) chart.update('none');
        }
    }
    apply(readPreference());
    document.addEventListener('DOMContentLoaded', () => {
        for (const picker of document.querySelectorAll('[data-theme-picker]')) {
            picker.hidden = false;
            picker.addEventListener('click', event => {
                const button = event.target.closest('[data-theme-choice]');
                if (!button) return;
                const mode = button.dataset.themeChoice;
                try { localStorage.setItem(key, mode); } catch { /* Session-only when storage is disabled. */ }
                apply(mode);
            });
        }
        apply(root.dataset.mode);
    });
    function trackPointer(event) {
        if (event.pointerType) root.dataset.pointer = event.pointerType;
    }
    document.addEventListener('pointerover', trackPointer, {capture: true, passive: true});
    document.addEventListener('pointerdown', trackPointer, {capture: true, passive: true});
    window.addEventListener('storage', event => { if (!event.key || event.key === key) apply(readPreference()); });
    window.addEventListener('pageshow', event => { if (event.persisted) apply(readPreference()); });
    system.addEventListener('change', () => { if (readPreference() === 'auto') apply('auto'); });
})();
