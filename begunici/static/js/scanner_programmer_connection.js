import { apiRequest } from './utils.js';

async function bridgeRequest(action, body, timeout = 10000) {
    const url = document.getElementById('programmer-app').dataset.bridgeUrl.replace(/ports\/$/, `${action}/`);
    const { status_url: statusUrl } = await apiRequest(url, 'POST', body);
    const deadline = Date.now() + timeout;
    do {
        await new Promise(resolve => setTimeout(resolve, 200));
        const result = await apiRequest(statusUrl);
        if (!result.pending) return result;
    } while (Date.now() < deadline);
    throw new Error('Программатор не ответил. Проверьте подключение и повторите.');
}

export function normalizeComPort(value) {
    const name = value.trim().toUpperCase();
    return /^COM[1-9][0-9]{0,3}$/.test(name) ? name : '';
}

export async function discoverC51Ports(port) {
    const result = await bridgeRequest('ports', { port }, 23000);
    return result.ports;
}

export function c51BridgePort(port) {
    return {
        async withExchange(operation) {
            const { session } = await bridgeRequest('open', { port });
            const exchange = (group, command, ...parameters) =>
                bridgeRequest('command', { session, group, command, parameters });
            exchange.bridgeSession = session;
            try {
                return await operation(exchange);
            } finally {
                await bridgeRequest('close', { session }).catch(() => {});
            }
        },
    };
}
