// Commands for the C51 reader, exchanged through the local Windows bridge.
// Protocol reference: https://dientuagv.com/san-pham/dau-doc-ghi-the-rfid-125khz-agv/
const READER_ID = 'C51-EM4095-EM4305-Reader';
const DEVICE = 0x01;
const EM4305 = 0x03;
const IDENTIFY = 0x02;
const BEEP = 0x03;
const SET_LED = 0x04;
const READ_FDX_B = 0x0b;
const WRITE_WORD = 0x01;
const READ_WORD = 0x02;
const SET_ENCODING = 0x06;
const DEFAULT_ENCODING = 0x00;
const BIPHASE_RF32 = 0x02;
const OFF = 0x00;
const RED = 0x01;
const GREEN = 0x02;
const NO_TAG = 0x01;
const RETRYABLE_READ_STATUSES = new Set([NO_TAG, 0x02, 0x03]);
const FDX_WORDS = [5, 6, 7, 8];
const BLINK_INTERVAL_MS = 280;
const SCAN_WINDOW_MS = 4000;
export const CHANGE_TAG_WAIT_SECONDS = 8;
const CHANGE_TAG_POLL_MS = 250;
// Match Bi-phase RF/32, default read through word 8, with RTF and pigeon mode off.
const FDX_CONFIG_MASK = 0x0503c3ff;
const FDX_CONFIG = 0x0002008f;
const delay = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));

async function acknowledge(exchange, group, command, value) {
    try {
        const { status } = await exchange(group, command, value);
        return status === 0;
    } catch {
        return false;
    }
}

async function readFdxReply(exchange, waitForTag = false) {
    const deadline = performance.now() + SCAN_WINDOW_MS;
    const attempts = waitForTag ? 12 : 4;
    for (let attempt = 1; ; attempt++) {
        const reply = await exchange(DEVICE, READ_FDX_B);
        if (!RETRYABLE_READ_STATUSES.has(reply.status) || attempt >= attempts ||
            (waitForTag && performance.now() >= deadline)) return reply;
        await delay(waitForTag ? 350 : 250);
    }
}

function fdxNumber(country, national) {
    return String(country).padStart(3, '0') + String(national).padStart(12, '0');
}

function decodeFdxReply({ status, data }) {
    if (status === NO_TAG && data.length === 0) return null;
    if (status !== 0) {
        const errorCode = status.toString(16).padStart(2, '0');
        throw new Error('Программатор отвечает, но не смог считать метку FDX-B (0x' + errorCode +
            '). Сдвиньте или поверните метку на площадке и повторите чтение.');
    }
    if (data.length !== 12) throw new Error('Программатор вернул неполные данные FDX-B.');

    const national = data.slice(0, 5).reduce((value, byte) => value * 256 + byte, 0);
    const country = data[5] * 256 + data[6];
    if (country > 999 || national >= 2 ** 38) {
        throw new Error('Код в ответе программатора выходит за диапазон FDX-B.');
    }
    return fdxNumber(country, national);
}

function startBlink(exchange, color) {
    let active = true;
    let visible = false;
    let pending = false;
    let confirmed = true;
    let last = Promise.resolve();
    const tick = () => {
        if (!active || pending) return;
        pending = true;
        visible = !visible;
        last = acknowledge(exchange, DEVICE, SET_LED, visible ? color : OFF).then(applied => {
            confirmed = confirmed && applied;
            pending = false;
        });
    };
    tick();
    const timer = setInterval(tick, BLINK_INTERVAL_MS);
    return async () => {
        active = false;
        clearInterval(timer);
        await last;
        return confirmed;
    };
}

function withC51(port, color, operation) {
    return port.withExchange(async transport => {
        // The LED timer and RFID operations share one request/response queue.
        let queue = Promise.resolve();
        const exchange = (...args) => {
            const reply = queue.then(() => transport(...args));
            queue = reply.catch(() => {});
            return reply;
        };
        exchange.bridgeSession = transport.bridgeSession;
        const identity = await exchange(DEVICE, IDENTIFY);
        if (identity.status !== 0 || String.fromCharCode(...identity.data) !== READER_ID) {
            throw new Error('Выбранный порт не ответил как программатор C51.');
        }

        let result;
        let feedbackConfirmed;
        let standbyRestored;
        const stopBlink = startBlink(exchange, color);
        try {
            try {
                result = await operation(exchange);
            } finally {
                const blinkingConfirmed = await stopBlink();
                if (result) result.blinkingConfirmed = blinkingConfirmed;
            }
            if (result.code || result.formatted) {
                const green = await acknowledge(exchange, DEVICE, SET_LED, GREEN);
                const beep = await acknowledge(exchange, DEVICE, BEEP, 20);
                feedbackConfirmed = green && beep;
                if (green) await delay(650);
            }
        } finally {
            standbyRestored = await acknowledge(exchange, DEVICE, SET_LED, RED);
        }
        return { ...result, feedbackConfirmed, standbyRestored };
    });
}

async function withEm4305Mode(exchange, operation) {
    let value;
    let modeRestored;
    try {
        const { status } = await exchange(EM4305, SET_ENCODING, BIPHASE_RF32);
        if (status !== 0) throw new Error('Программатор не переключился в режим памяти EM4305.');
        value = await operation();
    } finally {
        modeRestored = await acknowledge(exchange, EM4305, SET_ENCODING, DEFAULT_ENCODING);
    }
    return { ...value, modeRestored };
}

async function readWord(exchange, address, attempts = 24) {
    for (let attempt = 0; attempt < attempts; attempt++) {
        const { status, data } = await exchange(EM4305, READ_WORD, address);
        if (status === 0 && data.length === 4) {
            return (data[0] | (data[1] << 8) | (data[2] << 16) | (data[3] << 24)) >>> 0;
        }
        if (!RETRYABLE_READ_STATUSES.has(status)) break;
        if (attempt + 1 < attempts) await delay(45);
    }
    return null;
}

async function requireWord(exchange, address) {
    const value = await readWord(exchange, address);
    if (value === null) {
        throw new Error('Не удалось прочитать блок ' + address + ' метки EM4305. Проверьте положение метки.');
    }
    return value;
}

async function checkUid(exchange, uid) {
    if (await requireWord(exchange, 1) !== uid) {
        throw new Error('На площадке обнаружена другая метка EM4305.');
    }
}

function isEm4305(chipType) {
    return chipType !== null && ((chipType >>> 1) & 0x0f) === 9;
}

function isFdxConfig(configuration) {
    return configuration !== null && (configuration & FDX_CONFIG_MASK) === FDX_CONFIG;
}

function fdxWriteAccess(configuration, protectionWords) {
    if (configuration === null) return 'unknown';
    if (configuration & (1 << 20)) return 'password';
    if (protectionWords.includes(null)) return 'unknown';

    const active = protectionWords.filter(word => word & 0x8000);
    if (active.length !== 1) return 'unknown';
    return FDX_WORDS.some(address => active[0] & (1 << address)) ? 'locked' : 'unprotected';
}

async function diagnoseEm4305(exchange) {
    const uid = await readWord(exchange, 1, 8);
    if (uid === null) return {};
    const chipType = await readWord(exchange, 0, 8);
    if (!isEm4305(chipType)) return { uid };

    const configuration = await readWord(exchange, 4, 8);
    const protection = [await readWord(exchange, 14, 8), await readWord(exchange, 15, 8)];
    const words = [];
    for (const address of FDX_WORDS) words.push(await readWord(exchange, address, 8));
    if (await readWord(exchange, 1, 8) !== uid) return { changed: true };

    const memory = words.includes(null) ? 'incomplete' : words.every(word => word === 0) ? 'empty' : 'readable';
    const encoding = configuration === null ? 'unknown' : isFdxConfig(configuration) ? 'fdx' : 'other';
    return { uid, type: 'EM4305', encoding, memory, writeAccess: fdxWriteAccess(configuration, protection) };
}

async function readUnnumberedTag(exchange) {
    const uid = await readWord(exchange, 1, 8);
    if (uid === null || !isEm4305(await readWord(exchange, 0, 8)) ||
        !isFdxConfig(await readWord(exchange, 4, 8))) return {};
    const words = [];
    for (const address of FDX_WORDS) {
        const word = await readWord(exchange, address, 8);
        if (word === null) return {};
        words.push(word);
    }
    if (await readWord(exchange, 1, 8) !== uid) return {};
    return { uid, formatted: words.every(word => word === 0) };
}

async function writeWord(exchange, uid, address, value, previous) {
    for (let attempt = 0; attempt < 3; attempt++) {
        await checkUid(exchange, uid);
        const bytes = [value & 0xff, (value >>> 8) & 0xff, (value >>> 16) & 0xff, value >>> 24];
        const { status } = await exchange(EM4305, WRITE_WORD, address, ...bytes);
        const actual = await requireWord(exchange, address);
        if (actual === value) return;
        if (actual !== previous || (status !== 0 && !RETRYABLE_READ_STATUSES.has(status))) break;
    }
    throw new Error('Программатор не подтвердил запись блока ' + address + '.');
}

export class C51TagWaitError extends Error {}

async function waitForTagIdentity(readIdentity, expectedIdentity, deadline) {
    let sawDifferentTag = false;
    while (true) {
        const identity = await readIdentity();
        if (identity !== null) {
            if (expectedIdentity === undefined || identity === expectedIdentity) return identity;
            sawDifferentTag = true;
        }

        const remaining = deadline - performance.now();
        if (remaining <= 0) break;
        await delay(Math.min(remaining, CHANGE_TAG_POLL_MS));
    }

    throw new C51TagWaitError(sawDifferentTag
        ? 'Обнаружилась другая метка. Поднесите ранее считанную метку и повторите операцию.'
        : 'Не удалось подтвердить метку за ' + CHANGE_TAG_WAIT_SECONDS +
            ' секунд. Поднесите или поверните ранее считанную метку и повторите операцию.');
}

async function readWritableTag(exchange, uid) {
    const chipType = await requireWord(exchange, 0);
    const configuration = await requireWord(exchange, 4);
    if (!isEm4305(chipType) || !isFdxConfig(configuration)) {
        throw new Error('Запись и форматирование поддерживают метки EM4305 в режиме FDX-B.');
    }
    if (configuration & (1 << 20)) throw new Error('Запись памяти метки защищена паролем.');
    const protection = [await requireWord(exchange, 14), await requireWord(exchange, 15)];
    if (fdxWriteAccess(configuration, protection) !== 'unprotected') {
        throw new Error('Не подтверждено, что блоки FDX-B открыты для записи.');
    }
    const words = [];
    for (const address of FDX_WORDS) words.push(await requireWord(exchange, address));
    await checkUid(exchange, uid);
    return words;
}

async function verifyWords(exchange, uid, words) {
    await checkUid(exchange, uid);
    for (const [index, address] of FDX_WORDS.entries()) {
        if (await requireWord(exchange, address) !== words[index]) {
            throw new Error('При повторном чтении не совпали данные блока ' + address + '.');
        }
    }
    await checkUid(exchange, uid);
}

async function applyWords(exchange, uid, previous, next, setOutcome) {
    const touched = [];
    try {
        for (const [index, address] of FDX_WORDS.entries()) {
            if (previous[index] === next[index]) continue;
            await checkUid(exchange, uid);
            if (await requireWord(exchange, address) !== previous[index]) {
                throw new Error('Данные метки изменились после чтения.');
            }
            touched.push(index);
            setOutcome('uncertain');
            await writeWord(exchange, uid, address, next[index], previous[index]);
        }
        await verifyWords(exchange, uid, next);
    } catch (error) {
        if (!touched.length) throw error;
        try {
            for (const index of touched.reverse()) {
                await checkUid(exchange, uid);
                const address = FDX_WORDS[index];
                const actual = await requireWord(exchange, address);
                if (actual !== previous[index]) {
                    await writeWord(exchange, uid, address, previous[index], actual);
                }
            }
            await verifyWords(exchange, uid, previous);
        } catch {
            throw new Error('Операция прервалась. Состояние метки проверить не удалось. ' +
                'Прежние данные сохранены в архиве перезаписей.');
        }
        setOutcome('unchanged');
        throw new Error(error.message + ' Исходные данные метки восстановлены и проверены.');
    }
}

export function diagnoseC51Chip(port) {
    return withC51(port, RED, async exchange => {
        const reply = await readFdxReply(exchange, true);
        let code = null;
        let fdxError = '';
        if (reply.status === 0) {
            try {
                code = decodeFdxReply(reply);
            } catch (error) {
                fdxError = error.message;
            }
        }
        let memory;
        try {
            memory = await withEm4305Mode(exchange, () => diagnoseEm4305(exchange));
        } catch (error) {
            memory = { memoryError: error.message };
        }
        return { ...memory, code, fdxStatus: reply.status, fdxError };
    });
}

export function readC51Chip(port) {
    return withC51(port, RED, async exchange => {
        const reply = await readFdxReply(exchange, true);
        if (RETRYABLE_READ_STATUSES.has(reply.status)) {
            const result = await withEm4305Mode(exchange, () => readUnnumberedTag(exchange));
            if (result.uid !== undefined || !result.modeRestored) return result;
        }
        return { code: decodeFdxReply(reply) };
    });
}

export function changeC51Chip(chip, prepare, setOutcome) {
    return withC51(chip.port, GREEN, async exchange => {
        const deadline = performance.now() + CHANGE_TAG_WAIT_SECONDS * 1000;
        const code = chip.code || '';
        if (code) {
            await waitForTagIdentity(async () => {
                const reply = await exchange(DEVICE, READ_FDX_B);
                if (RETRYABLE_READ_STATUSES.has(reply.status)) return null;
                return decodeFdxReply(reply);
            }, code, deadline);
        }

        const result = await withEm4305Mode(exchange, async () => {
            const uid = await waitForTagIdentity(() => readWord(exchange, 1, 1), chip.uid, deadline);
            const words = await readWritableTag(exchange, uid);
            const plan = await prepare({ uid, words, current_code: code,
                ...(exchange.bridgeSession ? { bridge_session: exchange.bridgeSession } : {}),
            });
            await verifyWords(exchange, uid, words);
            await applyWords(exchange, uid, words, plan.words, setOutcome);
            return { code: plan.digital_id, rshn: plan.rshn_tag, formatted: !plan.digital_id };
        });

        if (result.formatted) {
            setOutcome('completed');
            return result;
        }

        let confirmed = false;
        try {
            confirmed = decodeFdxReply(await readFdxReply(exchange)) === result.code;
        } catch {
            // The archive keeps the original data if the RF broadcast cannot be verified.
        }
        if (!confirmed) {
            throw new Error('Блоки записаны и перечитаны. Подтвердить новый код по FDX-B не удалось. ' +
                'Считайте метку повторно. Прежние данные есть в архиве.');
        }
        setOutcome('completed');
        return result;
    });
}
