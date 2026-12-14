import { apiRequest, formatDateToOutput } from "./utils.js";

const pageSize = 10;
let currentPage = 1;
const actTypeNames = {
    weekly: "За неделю",
    separate: "Отдельное перемещение",
    group: "Перевод в другую группу",
};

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

function downloadTransferAct(actNumber) {
    const link = document.createElement("a");
    link.href = `/animals/api/acts/transfer/${encodeURIComponent(actNumber)}/`;
    link.target = "_blank";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
}

function getFilterValues() {
    return {
        transferDate: document.getElementById("transfer-date-filter")?.value || "",
        month: document.getElementById("transfer-month-filter")?.value || "",
        year: document.getElementById("transfer-year-filter")?.value || "",
    };
}

function setFilterParams(params) {
    const filters = getFilterValues();

    if (filters.transferDate) {
        params.set("transfer_date", filters.transferDate);
    } else {
        params.delete("transfer_date");
    }

    if (filters.month) {
        params.set("month", filters.month);
    } else {
        params.delete("month");
    }

    if (filters.year) {
        params.set("year", filters.year);
    } else {
        params.delete("year");
    }
}

function populateYearFilter(years = []) {
    const yearSelect = document.getElementById("transfer-year-filter");
    if (!yearSelect) return;

    const params = getUrlParams();
    const selectedYear = yearSelect.value || params.get("year") || "";

    yearSelect.innerHTML = '<option value="">Все годы</option>';
    years.forEach((year) => {
        const option = document.createElement("option");
        option.value = String(year);
        option.textContent = String(year);
        yearSelect.appendChild(option);
    });

    if (selectedYear && !years.map(String).includes(String(selectedYear))) {
        const option = document.createElement("option");
        option.value = String(selectedYear);
        option.textContent = String(selectedYear);
        yearSelect.appendChild(option);
    }

    yearSelect.value = selectedYear;
}

function displayTransferActs(data) {
    const table = document.getElementById("transfer-acts-list");
    if (!table) return;

    table.innerHTML = "";

    if (!data.length) {
        table.innerHTML = `
            <tr>
                <td colspan="7" class="text-center py-4">
                    <p class="text-muted mb-0">Акты перевода не найдены.</p>
                </td>
            </tr>
        `;
        return;
    }

    data.forEach((act) => {
        const row = document.createElement("tr");
        const transferDate = formatDateToOutput(act.transfer_date) || "Не указана";
        const period = act.period_start && act.period_end
            ? `${formatDateToOutput(act.period_start)} – ${formatDateToOutput(act.period_end)}`
            : transferDate;
        const oldPlace = act.old_place || "-";
        const newPlace = act.new_place || "-";
        const animalCount = act.animal_count ?? "-";
        const movements = act.movement_count > animalCount
            ? `<small class="d-block text-muted">Перемещений: ${escapeHtml(act.movement_count)}</small>`
            : "";

        row.innerHTML = `
            <td>${escapeHtml(act.act_number)}</td>
            <td>${escapeHtml(period)}</td>
            <td>${escapeHtml(actTypeNames[act.kind] || "")}</td>
            <td>${escapeHtml(oldPlace)}</td>
            <td>${escapeHtml(newPlace)}</td>
            <td>${escapeHtml(animalCount)}${movements}</td>
            <td>
                <button class="btn btn-outline-primary btn-sm"
                        onclick="downloadTransferActFromActs('${escapeHtml(act.act_id ?? act.act_number)}')">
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
        onPage: fetchTransferActs,
    });
}

async function fetchTransferActs(page = 1) {
    currentPage = page;
    const params = getUrlParams();
    params.set("page", String(page));
    params.set("page_size", String(pageSize));
    setFilterParams(params);
    setUrlParams(params);

    const response = await apiRequest(`/animals/api/acts/transfer/?${params.toString()}`)
        .finally(globalThis.serviceLoading?.begin('#transfer-acts-list'));
    populateYearFilter(response.years || []);
    displayTransferActs(response.results || []);
    updatePagination(response);
}

function initializeFromUrl() {
    const params = getUrlParams();
    const page = Number.parseInt(params.get("page") || "1", 10) || 1;
    const transferDateInput = document.getElementById("transfer-date-filter");
    const monthSelect = document.getElementById("transfer-month-filter");

    if (transferDateInput) transferDateInput.value = params.get("transfer_date") || "";
    if (monthSelect) monthSelect.value = params.get("month") || "";
    currentPage = Math.max(page, 1);
}

function applyTransferActFilters() {
    fetchTransferActs(1);
}

function resetTransferActFilters() {
    const transferDateInput = document.getElementById("transfer-date-filter");
    const monthSelect = document.getElementById("transfer-month-filter");
    const yearSelect = document.getElementById("transfer-year-filter");

    if (transferDateInput) transferDateInput.value = "";
    if (monthSelect) monthSelect.value = "";
    if (yearSelect) yearSelect.value = "";

    fetchTransferActs(1);
}

document.addEventListener("DOMContentLoaded", () => {
    initializeFromUrl();
    fetchTransferActs(currentPage);
});

window.downloadTransferActFromActs = downloadTransferAct;
window.applyTransferActFilters = applyTransferActFilters;
window.resetTransferActFilters = resetTransferActFilters;
