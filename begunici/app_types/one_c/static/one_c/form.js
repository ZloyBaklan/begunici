(() => {
    const editor = document.querySelector("[data-one-c-editor]");
    if (!editor) return;
    const form = editor.querySelector("[data-one-c-form]");
    const field = (name) => document.getElementById("id_" + name);
    const visibleRows = (group) => Array.from(group.querySelectorAll("[data-one-c-line]:not([hidden])"));
    const prefix = (row) => row.nextElementSibling.id.replace("one-c-details-", "");
    const value = (name) => field(name)?.value.trim() || "";

    const requisites = editor.querySelector("#one-c-requisites");
    if (requisites) {
        editor.querySelector("[data-one-c-header-dialog]").addEventListener("click", () => requisites.showModal());
        requisites.querySelectorAll("[data-one-c-close-requisites]").forEach((button) => {
            button.addEventListener("click", () => requisites.close());
        });
    }
    editor.querySelectorAll("[data-one-c-when]").forEach((group) => {
        field(group.dataset.oneCWhen)?.addEventListener("change", (event) => {
            group.hidden = event.target.value !== group.dataset.oneCEquals;
        });
    });

    if (form?.dataset.oneCExpensesUrl) {
        const expenses = field("existing_consumption");
        const date = field("date");
        const error = form.querySelector("[data-one-c-expenses-error]");
        const blankLabel = expenses.options[0].text;
        const buttons = Array.from(form.elements).filter((input) => input.name === "action");
        let request;
        const lock = (pending) => {
            expenses.disabled = pending;
            buttons.forEach((button) => { button.disabled = pending; });
        };
        async function reloadExpenses() {
            request?.abort();
            const selected = expenses.value;
            error.hidden = true;
            if (!date.value) {
                expenses.replaceChildren(new Option(blankLabel, ""));
                lock(false);
                return;
            }
            const controller = new AbortController();
            request = controller;
            lock(true);
            try {
                const url = new URL(form.dataset.oneCExpensesUrl, location.href);
                url.searchParams.set("date", date.value);
                const response = await fetch(url, {signal: controller.signal});
                if (!response.ok) throw new Error("Cannot load feed expenses");
                const {results} = await response.json();
                if (controller.signal.aborted) return;
                expenses.replaceChildren(new Option(blankLabel, ""), ...results.map(({label, value}) => new Option(label, value)));
                if (results.some(({value}) => value === selected)) expenses.value = selected;
                lock(false);
            } catch {
                if (!controller.signal.aborted) error.hidden = false;
            }
        }
        form.addEventListener("submit", (event) => {
            if (expenses.disabled) event.preventDefault();
        });
        date.addEventListener("change", reloadExpenses);
        form.querySelector("[data-one-c-expenses-retry]").addEventListener("click", reloadExpenses);
    }

    editor.querySelectorAll("[data-one-c-tabset]").forEach((tabset) => {
        const tabs = Array.from(tabset.querySelectorAll("[data-one-c-tab]"));
        if (!tabs.length) return;
        const activate = (tab) => tabs.forEach((item) => {
            const active = item === tab;
            item.setAttribute("aria-selected", String(active));
            item.classList.toggle("active", active);
            item.tabIndex = active ? 0 : -1;
            document.getElementById(item.getAttribute("aria-controls")).hidden = !active;
        });
        activate(tabs.find((tab) => tab.hasAttribute("data-one-c-tab-error")) || tabs[0]);
        tabs.forEach((tab, index) => {
            tab.addEventListener("click", () => activate(tab));
            tab.addEventListener("keydown", (event) => {
                const next = {ArrowLeft: (index + tabs.length - 1) % tabs.length,
                    ArrowRight: (index + 1) % tabs.length, Home: 0, End: tabs.length - 1}[event.key];
                if (next === undefined) return;
                event.preventDefault();
                activate(tabs[next]);
                tabs[next].focus();
            });
        });
    });

    // Amounts stay in kopecks until display, matching the server's half-up rounding.
    const scaled = (text, digits) => {
        const parts = /^\+?(\d*)(?:[.,](\d+))?$/.exec(text);
        if (!parts || !(parts[1] || parts[2]) || (parts[2]?.length || 0) > digits) return null;
        return BigInt((parts[1] || "0") + (parts[2] || "").padEnd(digits, "0"));
    };
    const round = (numerator, denominator) => (numerator + denominator / 2n) / denominator;
    const times = (quantity, price) => quantity === null || price === null ? null : round(quantity * price, 1000n);
    const format = (amount, digits) => {
        if (amount === null) return "—";
        const raw = (amount < 0n ? -amount : amount).toString().padStart(digits + 1, "0");
        return (amount < 0n ? "−" : "") + raw.slice(0, -digits).replace(/\B(?=(\d{3})+(?!\d))/g, "\u00a0")
            + "," + raw.slice(-digits);
    };
    const write = (node, text) => { if (node) node.textContent = text; };

    function preview(group) {
        const mode = group.hasAttribute("data-one-c-retail") ? "true" : value("includes_vat");
        const taxDocument = group.hasAttribute("data-one-c-commercial");
        const optional = group.hasAttribute("data-one-c-optional-amount");
        const totals = {gross: 0n, vat: 0n, book: 0n};
        const filled = {gross: false, vat: false, book: false};
        for (const row of visibleRows(group)) {
            const output = (name) => row.querySelector('[data-one-c-output="' + name + '"]');
            const p = prefix(row);
            const val = (key) => value(p + "-" + key);
            const quantity = scaled(val("quantity"), 3);
            const bookQuantity = scaled(val("book_quantity"), 3);
            const price = scaled(val("price"), 2);
            const base = times(scaled(val("price_quantity") || val("quantity"), 3), price);
            const amount = val("line_sum") ? scaled(val("line_sum"), 2) : base;
            const rate = val("vat") === "none" ? 0n : scaled(val("vat"), 0);
            const computedVat = rate === 0n ? 0n : amount !== null && rate !== null && mode ?
                round(amount * rate, mode === "true" ? 100n + rate : 100n) : null;
            const vat = val("vat_sum") ? scaled(val("vat_sum"), 2) : computedVat;
            const gross = amount === null ? null : !taxDocument || mode === "true" ? amount :
                mode === "false" && vat !== null ? amount + vat : null;
            const book = val("book_sum") ? scaled(val("book_sum"), 2) : times(bookQuantity, price);
            write(output("consume_account"), value("expense_account") || "—");
            write(output("difference"), format(quantity !== null && bookQuantity !== null ? quantity - bookQuantity : null, 3));
            write(output("gross"), format(gross, 2));
            if (field(p + "-vat_sum")) field(p + "-vat_sum").placeholder = computedVat === null ? "" : format(computedVat, 2);
            if (field(p + "-line_sum")) field(p + "-line_sum").placeholder = base === null ? "" : format(base, 2);
            if (optional && !val("price") && !val("line_sum")) continue;
            for (const [key, number] of Object.entries({gross, vat, book})) {
                filled[key] ||= number !== null;
                totals[key] = totals[key] === null || number === null ? null : totals[key] + number;
            }
        }
        for (const [key, number] of Object.entries(totals)) {
            write(group.querySelector('[data-one-c-total="' + key + '"]'), format(filled[key] ? number : null, 2));
        }
    }

    function syncReference(input) {
        const target = field(input.dataset.oneCRef);
        const text = input.value.trim();
        const option = input.matches("select") ? input.selectedOptions[0] :
            Array.from(input.list?.options || []).find((choice) => choice.value === text);
        const name = field(target.name.replace(/_id$/, "_name"));
        const code = field(target.name.replace(/_id$/, "_code"));
        const bank = target.name === "bank_account_id" ? field("bank_account_number") : null;
        if (!target.disabled) {
            target.value = option?.dataset.uid || "";
            if (name) name.value = option?.dataset.name || text;
            if (code) code.value = option?.dataset.code || "";
            if (bank) bank.value = option?.dataset.code || "";
        }
    }

    function syncManualLine(row, changeQuantity) {
        const item = row.querySelector('[data-one-c-manual-ref="item"]');
        const unit = row.querySelector('[data-one-c-manual-ref="unit"]');
        if (!item || !unit) return;
        const known = item.selectedOptions[0]?.dataset;
        for (const option of unit.options) {
            option.disabled = Boolean(option.value && known?.unit && option.value !== known.unit && option.value !== unit.value);
        }
        if (changeQuantity) {
            unit.value = known?.unit || "";
            syncReference(unit);
            field(prefix(row) + "-quantity").value = known?.quantity || item.dataset.oneCOriginalQuantity;
            syncManualLine(row, false);
        }
    }

    function updateOutputs() {
        const choices = editor.querySelector("#one-c-label-output_item");
        if (!choices) return;
        const names = new Map();
        for (const row of visibleRows(editor.querySelector('[data-one-c-group="rows"]'))) {
            const p = prefix(row);
            if (value(p + "-item_id")) names.set(value(p + "-item_id"), value(p + "-item_name"));
        }
        const counts = new Map();
        for (const name of names.values()) counts.set(name, (counts.get(name) || 0) + 1);
        choices.replaceChildren(...Array.from(names, ([uid, name]) => {
            const option = document.createElement("option");
            option.value = counts.get(name) > 1 ? name + " · " + uid.slice(0, 8) : name;
            option.dataset.uid = uid;
            return option;
        }));
        editor.querySelectorAll('[data-one-c-ref-kind="output_item"]').forEach((input) => {
            const selected = Array.from(choices.options).find((option) => option.dataset.uid === value(input.dataset.oneCRef));
            if (selected) input.value = selected.value;
        });
    }

    const groups = Array.from(editor.querySelectorAll("[data-one-c-group]"));
    groups.forEach((group) => {
        const rows = group.querySelector("[data-one-c-lines]");
        const total = field(group.dataset.oneCGroup + "-TOTAL_FORMS");
        const add = group.querySelector("[data-one-c-add]");
        const deleted = () => rows.querySelector("[data-one-c-line][hidden]");
        const refresh = () => {
            const active = visibleRows(group);
            group.querySelector("[data-one-c-no-lines]").hidden = active.length > 0;
            active.forEach((row, i) => {
                write(row.querySelector("[data-one-c-row-number]"), i + 1);
            });
            if (add) add.disabled = Number(total.value) >= Number(group.dataset.maxRows) && !deleted();
            preview(group);
        };
        refresh();
        add?.addEventListener("click", () => {
            const old = deleted();
            const index = old ? prefix(old).split("-").at(-1) : total.value;
            const clone = group.querySelector("[data-one-c-empty]").content.cloneNode(true);
            clone.querySelectorAll("*").forEach((node) => {
                for (const attr of Array.from(node.attributes)) {
                    if (attr.value.includes("__prefix__")) node.setAttribute(attr.name, attr.value.replaceAll("__prefix__", index));
                }
            });
            const row = clone.firstElementChild;
            if (old) {
                old.nextElementSibling.remove();
                old.replaceWith(clone);
            } else {
                rows.insertBefore(clone, rows.querySelector("[data-one-c-no-lines]"));
                total.value = Number(index) + 1;
            }
            refresh();
            updateOutputs();
            row.querySelector(".one-c-item input")?.focus();
        });
        rows.addEventListener("click", (event) => {
            const button = event.target.closest("[data-one-c-details-button],[data-one-c-remove]");
            if (!button) return;
            const row = button.closest("[data-one-c-line]");
            const details = row.nextElementSibling;
            if (button.hasAttribute("data-one-c-details-button")) {
                const extra = details.querySelector("[data-one-c-row-extra]");
                extra.hidden = !extra.hidden;
                details.hidden = extra.hidden && !details.querySelector("[data-one-c-row-summary]");
                button.setAttribute("aria-expanded", String(!extra.hidden));
            } else {
                row.querySelector("[name$='-DELETE']").checked = true;
                row.hidden = details.hidden = true;
                refresh();
                updateOutputs();
                add.focus();
            }
        });
    });
    form?.addEventListener("input", (event) => {
        const target = event.target;
        if (target.matches("[data-one-c-ref]")) {
            syncReference(target);
            if (target.dataset.oneCManualRef === "item") syncManualLine(target.closest("[data-one-c-line]"), true);
        }
        else if (target.name?.endsWith("_id")) {
            const picker = Array.from(form.querySelectorAll("[data-one-c-ref]")).find((input) => input.dataset.oneCRef === target.name);
            const option = Array.from(picker?.list?.options || []).find((choice) => choice.dataset.uid === target.value.trim());
            if (picker && option) {
                picker.value = option.value;
                syncReference(picker);
            }
        }
        const group = target.closest("[data-one-c-group]");
        if (group) preview(group);
        else if (["includes_vat", "expense_account"].includes(target.name)) groups.forEach(preview);
        if (target.dataset.oneCRefKind === "item" || /-item_(id|name)$/.test(target.name || "")) updateOutputs();
    });
    form?.querySelectorAll("[data-one-c-line]").forEach((row) => syncManualLine(row, false));
    updateOutputs();
})();
