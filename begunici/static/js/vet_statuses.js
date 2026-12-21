import { apiRequest } from './utils.js';

for (const form of document.querySelectorAll('#status-list form')) {
    const color = form.elements.color;
    const actions = form.querySelector('[data-actions]');
    const error = form.querySelector('[role="alert"]');

    color.addEventListener('input', () => {
        actions.hidden = color.value === color.defaultValue.toLowerCase();
        error.textContent = '';
    });
    form.addEventListener('reset', () => {
        actions.hidden = true;
        error.textContent = '';
    });
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (actions.hidden || color.disabled) return;
        for (const field of form.elements) field.disabled = true;
        error.textContent = '';
        try {
            const saved = await apiRequest('/veterinary/api/status/' + form.dataset.id + '/', 'PATCH', {color: color.value});
            color.defaultValue = saved.color;
            actions.hidden = true;
        } catch (exc) {
            error.textContent = exc.message || 'Не удалось сохранить цвет.';
        } finally {
            for (const field of form.elements) field.disabled = false;
        }
    });
}
