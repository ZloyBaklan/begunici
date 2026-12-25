(() => {
    const buttons = document.querySelectorAll('button[data-help-text]');
    if (!buttons.length) return;

    let active;
    let pinned = false;
    let timer;

    function close() {
        clearTimeout(timer);
        active?.hide();
        active = null;
        pinned = false;
    }

    function leave() {
        // Allow the pointer to cross the gap between the question mark and the text.
        if (!pinned) timer = setTimeout(close, 160);
    }

    for (const button of buttons) {
        const tip = new bootstrap.Tooltip(button, {
            title: button.dataset.helpText,
            customClass: 'help-popup',
            trigger: 'manual',
            animation: false,
            fallbackPlacements: ['bottom'],
            container: button.closest('dialog') || document.body,
            popperConfig: config => ({
                ...config,
                modifiers: [...config.modifiers, {
                    name: 'preventOverflow',
                    // The service reserves a scrollbar gutter even on short pages.
                    options: {padding: {left: 12, right: 12 + window.innerWidth - document.documentElement.offsetWidth}},
                }],
            }),
        });

        function show() {
            clearTimeout(timer);
            if (active === tip) return;
            close();
            active = tip;
            tip.show();
            const popup = tip.getTipElement();
            popup.onpointerenter = () => clearTimeout(timer);
            popup.onpointerleave = leave;
        }

        button.addEventListener('pointerenter', event => {
            if (event.pointerType === 'mouse') show();
        });
        button.addEventListener('pointerleave', leave);
        button.addEventListener('focus', () => {
            if (button.matches(':focus-visible')) show();
        });
        button.addEventListener('blur', () => {
            if (active === tip) close();
        });
        button.addEventListener('click', () => {
            if (active === tip && pinned) return close();
            show();
            pinned = true;
        });
    }

    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape' || !active) return;
        // Dismiss help before closing the form that contains it.
        event.preventDefault();
        event.stopPropagation();
        close();
    }, true);
    document.addEventListener('pointerdown', event => {
        if (!event.target.closest('.help-tip, .help-popup')) close();
    });
})();
