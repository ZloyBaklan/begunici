const indicator = document.querySelector('[data-read-indicator]');
const label = indicator.querySelector('[data-read-label]');
const spinner = indicator.querySelector('.spinner-border');
const states = {
    idle: ['bg-secondary', 'Ожидание'],
    choosing: ['bg-warning text-dark', 'Выбор порта…'],
    reading: ['bg-warning text-dark', 'Чтение…'],
    success: ['bg-success', 'Чтение завершено'],
    diagnosing: ['bg-warning text-dark', 'Диагностика…'],
    diagnosed: ['bg-success', 'Диагностика завершена'],
    diagnosticWarning: ['bg-warning text-dark', 'Диагностика завершена'],
    diagnosticError: ['bg-danger', 'Ошибка диагностики'],
    formatting: ['bg-warning text-dark', 'Форматирование…'],
    formatted: ['bg-success', 'Метка отформатирована'],
    formatError: ['bg-danger', 'Ошибка форматирования'],
    writing: ['bg-warning text-dark', 'Запись…'],
    written: ['bg-success', 'Запись подтверждена'],
    writeError: ['bg-danger', 'Ошибка записи'],
    empty: ['bg-warning text-dark', 'Нет данных'],
    warning: ['bg-warning text-dark', 'Проверьте код'],
    unavailable: ['bg-warning text-dark', 'Порт недоступен'],
    error: ['bg-danger', 'Ошибка чтения'],
};

export function setReadIndicator(state) {
    const [colors, text] = states[state];
    indicator.className = 'badge rounded-pill d-inline-flex align-items-center gap-2 ' + colors;
    indicator.dataset.readIndicator = state;
    spinner.classList.toggle('d-none', !['reading', 'diagnosing', 'formatting', 'writing'].includes(state));
    label.textContent = text;
}
