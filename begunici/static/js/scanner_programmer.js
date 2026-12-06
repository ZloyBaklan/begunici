import { apiRequest } from './utils.js';
import { setReadIndicator } from './scanner_read_indicator.js?v=4';
import {
    C51TagWaitError,
    CHANGE_TAG_WAIT_SECONDS,
    changeC51Chip,
    diagnoseC51Chip,
    readC51Chip,
} from './scanner_programmer_c51.js?v=11';
import { c51BridgePort, discoverC51Ports, normalizeComPort } from './scanner_programmer_connection.js?v=3';

const app = document.getElementById('programmer-app');
const field = name => document.getElementById('programmer-' + name);
const codeInput = field('code');
const tagInput = field('farm-tag');
const readButton = field('read');
const diagnoseButton = field('diagnose');
const diagnosis = field('diagnosis');
const portInput = field('com-port');
const autodetectButton = field('autodetect');
const writeButton = field('write');
const formatButton = field('format');
const status = field('status');
const confirmation = field('confirmation');
const confirmButton = field('confirm-action');
let busy = false;
let currentChip = null;
let target = null;
let connectedPort = '';
let pendingChange = null;
const portStorageKey = 'begunici.programmer.com-port';

function showStatus(message, kind = 'secondary') {
    status.textContent = message;
    status.className = 'alert alert-' + kind + ' mt-3 mb-0';
}

function showChip(code, rshn = '') {
    field('current-id').textContent = code || '—';
    field('current-rshn').textContent = rshn;
}

function showInventory(animals) {
    const list = field('inventory');
    list.replaceChildren();
    for (const [index, animal] of animals.entries()) {
        const link = document.createElement('a');
        link.href = animal.url;
        link.textContent = animal.tag_number + ' (' + animal.animal_type_label + ')';
        if (animal.is_archived) link.textContent += ' · в архиве';
        if (index > 0) list.append(', ');
        list.append(link);
    }
    field('inventory-row').hidden = !animals.length;
}

function showTarget(result) {
    target = result?.digital_id ? result : null;
    field('target-id').textContent = result?.digital_id || '—';
    field('target-rshn').textContent = result?.rshn_tag || '';
    showInventory(result?.animals || []);
    updateControls();
}

function updateControls() {
    codeInput.disabled = field('convert').disabled = busy;
    tagInput.disabled = field('lookup-tag').disabled = busy;
    readButton.disabled = diagnoseButton.disabled = portInput.disabled = field('connect').disabled = autodetectButton.disabled = busy;
    writeButton.disabled = busy || !currentChip || !target || currentChip.code === target.digital_id;
    formatButton.disabled = busy || !currentChip || currentChip.formatted === true;
}

async function run(action, onError) {
    busy = true;
    updateControls();
    try {
        await action();
    } catch (error) {
        onError?.(error);
        showStatus(error.message || 'Операцию выполнить не удалось.', 'danger');
    } finally {
        busy = false;
        updateControls();
    }
}

function convert(code, lookup) {
    return apiRequest(app.dataset.convertUrl, 'POST', { code, lookup });
}

function reportDeviceResult(result, message, kind = 'success') {
    const notes = [];
    if (result.blinkingConfirmed === false) notes.push('Прибор не подтвердил мигание индикатора.');
    if (result.feedbackConfirmed === false) notes.push('Прибор не подтвердил световой или звуковой сигнал.');
    if (result.modeRestored === false) notes.push('Прибор не подтвердил возврат к обычному режиму чтения.');
    if (!result.standbyRestored) notes.push('Прибор не подтвердил возврат красного индикатора.');
    showStatus([message, ...notes].join(' '), notes.length ? 'warning' : kind);
}

function showConnectedPort(port) {
    connectedPort = port;
    field('port-label').textContent = port || 'COM…';
    if (port) {
        portInput.value = port;
        try { localStorage.setItem(portStorageKey, port); } catch {}
    }
}

async function findPort(automatic) {
    const entered = automatic ? undefined : normalizeComPort(portInput.value);
    if (!automatic && !entered) throw new Error('Введите имя COM-порта, например COM8.');
    const ports = await discoverC51Ports(entered);
    if (!ports.length) {
        throw new Error(entered ? 'На ' + entered + ' не получен ответ программатора C51.'
            : 'Программатор C51 не найден. Проверьте USB-подключение.');
    }
    if (ports.length > 1) {
        throw new Error('Найдены программаторы на ' + ports.join(', ') + '. Введите нужный порт.');
    }
    showConnectedPort(ports[0]);
    return ports[0];
}

async function selectedPort() {
    return connectedPort || findPort(!portInput.value.trim());
}

async function readSerialChip() {
    const name = await selectedPort();
    const port = c51BridgePort(name);
    setReadIndicator('reading');
    showStatus('Ожидаю метку FDX-B. Поднесите её к площадке.');
    const result = await readC51Chip(port);
    const { code, uid, formatted } = result;

    if (!code && uid === undefined) {
        reportDeviceResult(result, 'Положите метку FDX-B на площадку и повторите чтение.', 'warning');
        return 'empty';
    }

    const chip = { port, code, uid, formatted };
    currentChip = chip;
    if (formatted) {
        reportDeviceResult(result, 'Метка отформатирована. В блоках 5–8 подтверждены нули, код FDX-B пуст.');
        return 'formatted';
    }
    if (!code) {
        reportDeviceResult(result, 'Метка EM4305 обнаружена. В памяти есть данные, код FDX-B не распознан.', 'warning');
        return 'warning';
    }

    showChip(code);
    try {
        const converted = await convert(code);
        chip.rshn = converted.rshn_tag;
        showChip(code, chip.rshn);
    } catch {
        reportDeviceResult(result, 'Код считан. Сервис проверки РСХН не ответил.', 'warning');
        return 'warning';
    }
    reportDeviceResult(result, 'Код чипа принят с порта.');
    return 'success';
}

function showDiagnosis(port, result) {
    const memories = {
        empty: 'Блоки 5–8 пусты',
        readable: 'Блоки 5–8 читаются',
        incomplete: 'Считаны не все блоки',
    };
    const protections = {
        unprotected: 'Блоки 5–8 открыты для записи',
        locked: 'Блоки FDX-B защищены',
        password: 'Для записи нужен пароль',
    };
    const encodings = { fdx: 'режим FDX-B', other: 'другой режим', unknown: 'режим не определён' };
    const statusCode = '0x' + result.fdxStatus.toString(16).padStart(2, '0');
    field('diagnostic-port').textContent = port + ' · C51 отвечает';
    field('diagnostic-fdx').textContent = result.code || (result.fdxError
        ? 'Получен некорректный ответ'
        : result.fdxStatus === 1 ? 'Код не обнаружен' : 'Код не прочитан (' + statusCode + ')');
    field('diagnostic-type').textContent = result.type
        ? result.type + ' · ' + encodings[result.encoding]
        : 'Тип не подтверждён';
    field('diagnostic-uid').textContent = result.uid !== undefined
        ? result.uid.toString(16).padStart(8, '0').toUpperCase()
        : '—';
    field('diagnostic-memory').textContent = memories[result.memory] || 'Чтение не подтверждено';
    field('diagnostic-protection').textContent = protections[result.writeAccess] || 'Не определена';
    diagnosis.hidden = false;
}

function startDiagnosis() {
    if (busy) return;
    clearChipSelection();
    setReadIndicator('diagnosing');
    showStatus('Проверяю связь, чтение FDX-B и память. Оставьте одну метку на площадке.');
    run(async () => {
        const port = await selectedPort();
        const result = await diagnoseC51Chip(c51BridgePort(port));
        showDiagnosis(port, result);
        const message = result.memoryError || result.fdxError ||
            (result.changed ? 'Метка сместилась во время проверки. Повторите диагностику.' : '') ||
            (!result.code && result.uid === undefined
                ? 'Программатор отвечает. Ушную метку положите плашмя, маленькую попробуйте повернуть вертикально.'
                : 'Диагностика завершена.');
        const ready = result.type && result.encoding === 'fdx' &&
            (result.memory === 'empty' || (result.memory === 'readable' && result.code)) &&
            result.writeAccess === 'unprotected' && !result.fdxError;
        reportDeviceResult(result, message, ready ? 'success' : 'warning');
        setReadIndicator(ready ? 'diagnosed' : 'diagnosticWarning');
    }, () => setReadIndicator('diagnosticError'));
}

async function changeChip(chip, action, newCode) {
    let record;
    let outcome = 'unchanged';
    let result;
    let deviceError;
    try {
        result = await changeC51Chip(chip, async snapshot => {
            showStatus('Метка подтверждена. Сохраняю прежние данные в архив.');
            record = await apiRequest(app.dataset.prepareUrl, 'POST', { ...snapshot, action, code: newCode });
            showStatus(action === 'format' ? 'Форматирую метку. Удерживайте её на площадке.'
                : 'Записываю новый код. Удерживайте метку на площадке.');
            return record;
        }, value => { outcome = value; });
    } catch (error) {
        deviceError = error;
    }

    if (record) {
        try {
            await apiRequest(record.finish_url, 'POST', { outcome });
        } catch {
            const note = 'Прежние данные есть в архиве. Сохранить результат операции не удалось.';
            if (deviceError) throw new Error(deviceError.message + ' ' + note);
            result.archiveWarning = note;
        }
    }
    if (deviceError) throw deviceError;
    return result;
}

function showConfirmation(action) {
    const writing = action === 'write';
    const trigger = writing ? writeButton : formatButton;
    if (trigger.disabled || busy || pendingChange) return;
    if (!window.bootstrap?.Modal) {
        showStatus('Не удалось открыть окно подтверждения. Обновите страницу.', 'danger');
        return;
    }

    const chip = currentChip;
    const modal = window.bootstrap.Modal.getOrCreateInstance(confirmation);
    pendingChange = { action, chip, target: writing ? target : null, trigger, modal, confirmed: false };

    const replacing = writing && Boolean(chip.code);
    field('confirm-title').textContent = replacing ? 'Подтвердите перезапись метки'
        : writing ? 'Подтвердите запись на метку' : 'Подтвердите форматирование метки';
    field('confirm-chip-label').textContent = chip.code ? 'Код метки' : 'UID метки';
    field('confirm-chip').textContent = chip.code || chip.uid.toString(16).padStart(8, '0').toUpperCase();
    field('confirm-code-row').hidden = !writing;
    field('confirm-rshn-row').hidden = !writing || !target.rshn_tag;
    field('confirm-code').textContent = writing ? target.digital_id : '';
    field('confirm-rshn').textContent = writing ? target.rshn_tag : '';
    field('confirm-description').textContent = replacing
        ? 'Старый код сохранится в архиве. Поднесите к программатору указанную метку.'
        : writing ? 'Поднесите к программатору указанную метку.'
            : 'Код FDX-B будет удалён. Поднесите к программатору указанную метку.';
    confirmButton.textContent = replacing ? 'Перезаписать' : writing ? 'Подтвердить запись' : 'Форматировать';
    confirmButton.className = writing ? 'btn btn-success' : 'btn btn-danger';
    confirmButton.disabled = true;
    modal.show(trigger);
}

function startChange({ action, chip, target: requestedCode }) {
    if (busy || chip !== currentChip || (requestedCode && requestedCode !== target)) {
        showStatus('Данные изменились. Проверьте код и заново подтвердите операцию.', 'warning');
        return;
    }
    const newCode = requestedCode?.digital_id;

    clearChipSelection();
    setReadIndicator(newCode ? 'writing' : 'formatting');
    showStatus('Жду метку до ' + CHANGE_TAG_WAIT_SECONDS + ' секунд. Поднесите ранее считанную метку.');
    run(async () => {
        const result = await changeChip(chip, action, newCode);
        showChip(result.code, result.rshn);
        setReadIndicator(newCode ? 'written' : 'formatted');
        const verified = newCode ? 'Новый код записан и подтверждён чтением FDX-B.'
            : 'Метка отформатирована. В блоках 5–8 подтверждены нули, код FDX-B пуст.';
        reportDeviceResult(result, [verified, result.archiveWarning].filter(Boolean).join(' '),
            result.archiveWarning ? 'warning' : 'success');
    }, error => {
        if (error instanceof C51TagWaitError) {
            currentChip = chip;
            showChip(chip.code, chip.rshn);
        }
        setReadIndicator(newCode ? 'writeError' : 'formatError');
    });
}

function lookupNumber(value, lookup) {
    if (busy) return;
    showTarget(null);
    run(async () => {
        const result = await convert(value, lookup);
        showTarget(result);
        if (result.warning) {
            showStatus(result.warning, 'warning');
        } else if (result.animals.length > 1) {
            showStatus('Найдено несколько карточек. Сверьте привязку номера перед записью.', 'warning');
        } else if (result.animals.length) {
            showStatus('Животное найдено. Код FDX-B готов к записи.', 'success');
        } else {
            showStatus('Код проверен. Совпадений в учёте нет.', 'warning');
        }
    });
}

codeInput.addEventListener('input', () => showTarget(null));
tagInput.addEventListener('input', () => showTarget(null));
field('form').addEventListener('submit', event => {
    event.preventDefault();
    lookupNumber(codeInput.value, 'account');
});
field('tag-form').addEventListener('submit', event => {
    event.preventDefault();
    lookupNumber(tagInput.value, 'tag');
});

function clearChipSelection() {
    currentChip = null;
    diagnosis.hidden = true;
    showChip(null);
    updateControls();
}

function connectPort(automatic) {
    if (busy) return;
    showConnectedPort('');
    clearChipSelection();
    setReadIndicator('idle');
    showStatus(automatic ? 'Ищу программатор C51 среди COM-портов Windows.' : 'Проверяю выбранный COM-порт.');
    run(async () => {
        const port = await findPort(automatic);
        showStatus('Программатор подтверждён на ' + port + '.', 'success');
    });
}

function startReading() {
    if (busy) return;
    clearChipSelection();
    setReadIndicator('choosing');
    showStatus('Подключаюсь к программатору C51.');
    run(async () => {
        setReadIndicator(await readSerialChip());
    }, () => setReadIndicator('error'));
}

portInput.addEventListener('input', () => {
    showConnectedPort('');
    clearChipSelection();
});
field('port-form').addEventListener('submit', event => {
    event.preventDefault();
    connectPort(false);
});
autodetectButton.addEventListener('click', () => connectPort(true));
readButton.addEventListener('click', startReading);
diagnoseButton.addEventListener('click', startDiagnosis);
writeButton.addEventListener('click', () => showConfirmation('write'));
formatButton.addEventListener('click', () => showConfirmation('format'));

confirmation.addEventListener('shown.bs.modal', () => {
    confirmButton.disabled = false;
    field('confirm-cancel').focus();
});
confirmButton.addEventListener('click', () => {
    if (!pendingChange || pendingChange.confirmed) return;
    pendingChange.confirmed = true;
    confirmButton.disabled = true;
    pendingChange.modal.hide();
});
confirmation.addEventListener('hide.bs.modal', () => {
    if (confirmation.contains(document.activeElement)) document.activeElement.blur();
});
confirmation.addEventListener('hidden.bs.modal', () => {
    const request = pendingChange;
    pendingChange = null;
    if (!request) return;
    if (request.confirmed) {
        startChange(request);
        status.focus();
    } else {
        request.trigger.focus();
    }
});

try { portInput.value = normalizeComPort(localStorage.getItem(portStorageKey) || ''); } catch {}
updateControls();
setReadIndicator('idle');
showStatus('Укажите COM-порт или нажмите «Автоопределение».');
