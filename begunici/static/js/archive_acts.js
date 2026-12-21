import { apiRequest, formatDateToOutput } from "./utils.js";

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

function buildAnimalInfo(animal) {
    const tagNumber = animal.tag_number;
    const animalTypeCode = animal.animal_type;

    if (animalTypeCode === "Maker") {
        return { detailUrl: `/animals/maker/${encodeURIComponent(tagNumber)}/info/` };
    }
    if (animalTypeCode === "Ram") {
        return { detailUrl: `/animals/ram/${encodeURIComponent(tagNumber)}/info/` };
    }
    if (animalTypeCode === "Ewe") {
        return { detailUrl: `/animals/ewe/${encodeURIComponent(tagNumber)}/info/` };
    }
    if (animalTypeCode === "Sheep") {
        return { detailUrl: `/animals/sheep/${encodeURIComponent(tagNumber)}/info/` };
    }

    return { detailUrl: "#" };
}

function buildAnimalLink(animal) {
    const animalInfo = buildAnimalInfo(animal);
    const label = animal.display_name || animal.tag_number || "-";
    return `<a href="${animalInfo.detailUrl}">${escapeHtml(label)}</a>`;
}

function buildAnimalLinksCell(animal) {
    if (Array.isArray(animal.group_animals) && animal.group_animals.length > 1) {
        return animal.group_animals.map(buildAnimalLink).join(", ");
    }
    return buildAnimalLink(animal);
}

function downloadArchiveAct(animalType, tagNumber) {
    const link = document.createElement("a");
    link.href = `/animals/api/archive/act/${encodeURIComponent(animalType)}/${encodeURIComponent(tagNumber)}/`;
    link.target = "_blank";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
}

function buildActionsCell(animal) {
    if (!animal.can_download_act) {
        return '<span class="text-muted">Акт недоступен</span>';
    }

    return `
        <button class="btn btn-outline-primary btn-sm"
                onclick="downloadArchiveActFromActs('${escapeHtml(animal.animal_type)}', '${escapeHtml(animal.tag_number)}')">
            Скачать акт
        </button>
    `;
}

function displayArchiveActs(data) {
    const table = document.getElementById("archive-acts-list");
    if (!table) return;

    table.innerHTML = "";

    if (!data.length) {
        table.innerHTML = `
            <tr>
                <td colspan="5" class="text-center py-4">
                    <p class="text-muted mb-0">Архивированные животные не найдены.</p>
                </td>
            </tr>
        `;
        return;
    }

    data.forEach((animal) => {
        const row = document.createElement("tr");
        const tagNumber = animal.tag_number || "-";
        const status = animalStatuses.label(animal.status) || "Не указан";
        const statusColor = animal.status_color || "#FFFFFF";
        const archivedDate = formatDateToOutput(animal.archived_date) || "Не указана";

        row.innerHTML = `
            <td>${escapeHtml(animal.act_number || "-")}</td>
            <td>${buildAnimalLinksCell(animal)}</td>
            <td class="animal-status-cell" style="--animal-status-color:${escapeHtml(statusColor)}">${escapeHtml(status)}</td>
            <td>${escapeHtml(archivedDate)}</td>
            <td>${buildActionsCell(animal)}</td>
        `;
        table.appendChild(row);
    });
}

function updatePagination(response) {
    renderServicePager(document.getElementById('pagination'), {
        page: response.page ?? currentPage, total: response.count, pageSize,
        onPage: fetchArchiveActs,
    });
}

async function fetchArchiveActs(page = 1) {
    currentPage = page;
    const params = getUrlParams();
    const search = document.getElementById("archive-acts-search")?.value?.trim() || "";

    params.set("page", String(page));
    params.set("page_size", String(pageSize));
    params.delete("acts_view");
    if (search) {
        params.set("search", search);
    } else {
        params.delete("search");
    }
    setUrlParams(params);

    const response = await apiRequest(`/animals/api/acts/archive/?${params.toString()}`)
        .finally(globalThis.serviceLoading?.begin('#archive-acts-list'));
    displayArchiveActs(response.results || []);
    updatePagination(response);
}

function initializeFromUrl() {
    const params = getUrlParams();
    const search = params.get("search") || "";
    const page = Number.parseInt(params.get("page") || "1", 10) || 1;
    const searchInput = document.getElementById("archive-acts-search");
    if (searchInput) searchInput.value = search;
    currentPage = Math.max(page, 1);
}

function performArchiveActsSearch() {
    fetchArchiveActs(1);
}

document.addEventListener("DOMContentLoaded", () => {
    initializeFromUrl();
    fetchArchiveActs(currentPage);

    const searchInput = document.getElementById("archive-acts-search");
    if (searchInput) {
        searchInput.addEventListener("keypress", (event) => {
            if (event.key === "Enter") {
                performArchiveActsSearch();
            }
        });
    }
});

window.performArchiveActsSearch = performArchiveActsSearch;
window.downloadArchiveActFromActs = downloadArchiveAct;
