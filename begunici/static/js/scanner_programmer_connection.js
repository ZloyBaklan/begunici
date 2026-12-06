const BRIDGE = 'http://127.0.0.1:8766';

async function bridgeRequest(path, body, timeout = 4000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    let response;
    try {
        response = await fetch(BRIDGE + path, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
            signal: controller.signal,
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'Ошибка локального моста программатора.');
        return result;
    } catch (error) {
        if (response) throw error;
        throw new Error('Локальный мост программатора недоступен. Запустите run_programmer_agent.cmd.');
    } finally {
        clearTimeout(timer);
    }
}

export function normalizeComPort(value) {
    const name = value.trim().toUpperCase();
    return /^COM[1-9][0-9]{0,3}$/.test(name) ? name : '';
}

export async function discoverC51Ports(port) {
    const result = await bridgeRequest('/ports', { port }, port ? 4000 : 30000);
    return result.ports;
}

export function c51BridgePort(port) {
    return {
        async withExchange(operation) {
            const { session } = await bridgeRequest('/open', { port });
            try {
                return await operation((group, command, ...parameters) =>
                    bridgeRequest('/command', { session, group, command, parameters }));
            } finally {
                // The bridge restores standby and releases the COM port, including on an expired session.
                await bridgeRequest('/close', { session }).catch(() => {});
            }
        },
    };
}
