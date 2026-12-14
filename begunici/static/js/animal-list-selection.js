import {apiRequest} from "./utils.js";

export function createAnimalListSelection({endpoint, rowSelector, selection, save, updateActions, keyOf = (tag) => tag}) {
    let scope = "";
    let scopeVersion = 0;
    let pageVersion = 0;
    let total = 0;
    let matchingKeys = null;
    let selecting = false;

    function sync() {
        const selected = selection();
        const rows = [...document.querySelectorAll(rowSelector)];
        const visible = rows.map((row) => row.dataset.key || row.dataset.tag);
        rows.forEach((row, i) => { row.checked = selected.has(visible[i]); });
        const header = document.getElementById("select-all");
        if (header) {
            if (matchingKeys && visible.some((key) => !matchingKeys.has(key))) matchingKeys = null;
            const keys = matchingKeys ? [...matchingKeys] : visible;
            const matchingSelected = keys.filter((key) => selected.has(key)).length;
            header.checked = total > 0 && matchingSelected === total;
            header.indeterminate = !header.checked && matchingSelected > 0;
            header.disabled = selecting || total === 0;
            header.setAttribute("aria-busy", String(selecting));
        }
        const countLabel = document.getElementById("animal-selection-count");
        if (countLabel) {
            countLabel.hidden = !selected.size;
            countLabel.textContent = `Выбрано: ${selected.size}`;
        }
        const actions = document.getElementById("selected-actions");
        if (actions) actions.inert = selecting;
    }

    async function loadPage(params) {
        const nextScope = new URLSearchParams(params);
        nextScope.delete("page");
        nextScope.delete("page_size");
        nextScope.sort();
        if (scope !== nextScope.toString()) {
            scope = nextScope.toString();
            scopeVersion += 1;
            total = 0;
            matchingKeys = null;
            selecting = false;
            sync();
        }
        const version = ++pageVersion;
        const response = await apiRequest(`${endpoint}?${params}`)
            .finally(globalThis.serviceLoading?.begin('#select-all'));
        if (version !== pageVersion) return null;
        total = Number(response.count ?? response.results?.length ?? response.length ?? 0);
        if (matchingKeys?.size !== total) matchingKeys = null;
        return response;
    }

    async function toggle(checkbox) {
        if (selecting || total === 0) return;
        const checked = checkbox.checked;
        const version = scopeVersion;
        const params = new URLSearchParams(scope);
        params.set("selection", "1");
        selecting = true;
        sync();
        try {
            const {results} = await apiRequest(`${endpoint}?${params}`);
            if (version !== scopeVersion) return;
            const selected = selection();
            matchingKeys = new Set(results.map(keyOf));
            for (const result of results) {
                const key = keyOf(result);
                if (!checked) selected.delete(key);
                else if (selected instanceof Map) selected.set(key, result);
                else selected.add(key);
            }
            total = matchingKeys.size;
            save();
        } catch (error) {
            if (version === scopeVersion) {
                console.error(error);
                alert("Не удалось изменить выбор на всех страницах. Повторите попытку.");
            }
        } finally {
            if (version === scopeVersion) {
                selecting = false;
                updateActions();
            }
        }
    }

    return {loadPage, toggle, sync};
}
