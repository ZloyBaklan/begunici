import { apiRequest } from "./utils.js";

const pageSize = 10;
let currentPage = 1;

function getUrlParams() {
    return new URLSearchParams(window.location.search);
}

function setUrlParams(params) {
    const query = params.toString();
    window.history.replaceState({}, "", `${window.location.pathname}${query ? `?${query}` : ""}`);
}

function escapeHtml(value) {
    return String(value ?? "")
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
}

function downloadProgenyAct(actNumber) {
    const link = document.createElement("a");
    link.href = `/animals/api/acts/progeny/${encodeURIComponent(actNumber)}/`;
    link.target = "_blank";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
}

function displayProgenyActs(data) {
    const table = document.getElementById("progeny-acts-list");
    if (!table) return;

    table.innerHTML = "";

    if (!data.length) {
        table.innerHTML = `
            <tr>
                <td colspan="6" class="text-center py-4">
                    <p class="text-muted mb-0">Акты оприходования приплода не найдены.</p>
                </td>
            </tr>
        `;
        return;
    }

    data.forEach((act) => {
        const row = document.createElement("tr");
        row.innerHTML = `
            <td>${escapeHtml(act.act_number)}</td>
            <td>${escapeHtml(act.month_name || act.month)}</td>
            <td>${escapeHtml(act.year)}</td>
            <td>${escapeHtml(act.lambing_count ?? "-")}</td>
            <td>${escapeHtml(act.child_count ?? "-")}</td>
            <td>
                <button class="btn btn-outline-primary btn-sm"
                        onclick="downloadProgenyActFromActs('${escapeHtml(act.act_id ?? act.act_number)}')">
                    Скачать акт
                </button>
            </td>
        `;
        table.appendChild(row);
    });
}

function updatePagination(response) {
    renderServicePager(document.getElementById('pagination'), {
        page: response.page ?? currentPage, total: response.count, pageSize,
        onPage: fetchProgenyActs,
    });
}

async function fetchProgenyActs(page = 1) {
    currentPage = page;
    const params = getUrlParams();
    params.set("page", String(page));
    params.set("page_size", String(pageSize));
    setUrlParams(params);

    const response = await apiRequest(`/animals/api/acts/progeny/?${params.toString()}`)
        .finally(globalThis.serviceLoading?.begin('#progeny-acts-list'));
    displayProgenyActs(response.results || []);
    updatePagination(response);
}

function initializeFromUrl() {
    const params = getUrlParams();
    const page = Number.parseInt(params.get("page") || "1", 10) || 1;
    currentPage = Math.max(page, 1);
}

document.addEventListener("DOMContentLoaded", () => {
    initializeFromUrl();
    fetchProgenyActs(currentPage);
});

window.downloadProgenyActFromActs = downloadProgenyAct;
