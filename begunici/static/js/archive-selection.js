// Only commit the result once all batches succeeded and the user still has the same selection.
export async function staleArchiveKeys(selected, request) {
    const snapshot = Array.from(selected.entries());
    const stale = [];
    const batchSize = 250;
    for (let offset = 0; offset < snapshot.length; offset += batchSize) {
        const batch = snapshot.slice(offset, offset + batchSize);
        const items = batch.map(([, {animalType, tagNumber}]) => ({animalType, tagNumber}));
        const result = await request("/animals/api/selection/active/", "POST", {items});
        if (!Array.isArray(result?.active) || result.active.length !== batch.length
                || !result.active.every(value => typeof value === "boolean")) {
            throw new Error("Не удалось проверить весь выбор.");
        }
        batch.forEach(([key], i) => { if (!result.active[i]) stale.push(key); });
    }
    if (selected.size !== snapshot.length || snapshot.some(([key, item]) => selected.get(key) !== item)) {
        throw new Error("Выбор изменился.");
    }
    return stale;
}
