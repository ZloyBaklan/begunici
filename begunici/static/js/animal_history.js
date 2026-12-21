import { apiRequest } from "./utils.js";

let weightChartInstance = null;
let maleFertilityInitialized = false;
const BODY_CONDITION_LABELS = {
    1: 'кахексия (истощение)',
    2: 'ниже средней',
    3: 'средняя',
    4: 'выше средней',
    5: 'высшая (ожирение)',
};

document.addEventListener('DOMContentLoaded', async () => {
    const analyticsDetail = document.getElementById("analytics-detail");
    
    if (!analyticsDetail) {
        console.error("Ошибка: Элемент #analytics-detail не найден!");
        return;
    }

    const tagNumber = analyticsDetail.dataset.tagNumber;
    const animalType = analyticsDetail.dataset.animalType;
    
    if (!tagNumber || !animalType) {
        console.error("Ошибка: tagNumber или animalType отсутствуют в dataset!");
        return;
    }

    console.log(`Загрузка аналитики для ${animalType} с биркой ${tagNumber}`);
    setupWeightChartToggle();
    document.getElementById('hide-archived-children')?.addEventListener('change', () => {
        loadChildren(animalType, tagNumber, 1);
    });

    try {
        await loadWeightHistory(animalType, tagNumber);
        await loadChildren(animalType, tagNumber);
        await loadVetCalendar(animalType, tagNumber);
        await loadStatusHistory(animalType, tagNumber);
        await loadPlaceHistory(animalType, tagNumber);
        await loadNoteHistory(animalType, tagNumber);
        await loadBodyConditionHistory(animalType, tagNumber);
        await initializeMaleFertilityCard(animalType, tagNumber);
        
    } catch (error) {
        console.error('Ошибка загрузки данных аналитики:', error);
    }
});

async function loadWeightHistory(animalType, tagNumber) {
    try {
        const response = await apiRequest(`/animals/${animalType}/${tagNumber}/weight_history/`);
        const weightData = response.map(record => ({
            date: new Date(record.weight_date),
            weight: parseFloat(record.weight),
        }));

        // Сортируем данные по дате от старых к новым
        weightData.sort((a, b) => a.date - b.date);

        renderWeightChart(weightData);
    } catch (error) {
        showWeightMessage('Не удалось загрузить график веса. Обновите страницу.');
        console.error('Ошибка загрузки истории веса:', error);
    }
}

function showWeightMessage(text) {
    const message = document.getElementById('weight-chart-message');
    if (!message) return;
    message.textContent = text;
    message.hidden = false;
    document.querySelector('#weight-chart-card .weight-chart-container').hidden = true;
    document.getElementById('toggle-weight-chart-btn').hidden = true;
}

function renderWeightChart(data) {
    if (!data.length && document.getElementById('weight-chart-message')) {
        showWeightMessage('Нет данных о взвешиваниях.');
        return;
    }
    const ctx = document.getElementById('weight-chart').getContext('2d');
    // Chart.js resolves scriptable colours again when appearance.js updates the theme.
    const accent = () => getComputedStyle(document.documentElement).getPropertyValue('--accent').trim();
    const chartData = {
        labels: data.map(item => item.date.toLocaleDateString()),
        datasets: [{
            label: 'Вес (кг)',
            data: data.map(item => item.weight),
            borderColor: accent,
            backgroundColor: accent,
            borderWidth: 2,
            pointRadius: 3,
            pointHoverRadius: 5,
        }],
    };
    if (weightChartInstance) {
        weightChartInstance.destroy();
    }

    weightChartInstance = new Chart(ctx, {
        type: 'line',
        data: chartData,
        options: {
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            plugins: {
                legend: {
                    display: true,
                },
            },
        },
    });
}

function setupWeightChartToggle() {
    const toggleButton = document.getElementById('toggle-weight-chart-btn');
    const chartCard = document.getElementById('weight-chart-card');

    if (!toggleButton || !chartCard) {
        return;
    }

    toggleButton.addEventListener('click', () => {
        const isCollapsed = chartCard.classList.contains('collapsed');
        chartCard.classList.toggle('collapsed', !isCollapsed);
        chartCard.classList.toggle('expanded', isCollapsed);
        toggleButton.setAttribute('aria-expanded', String(isCollapsed));
        toggleButton.textContent = isCollapsed ? 'Свернуть' : 'Развернуть';

        weightChartInstance?.resize();
    });
}

function updateMaleFertilityCard(data) {
    const fertilityValue = document.getElementById('male-fertility-value');
    const firstLambingsValue = document.getElementById('male-first-lambings-value');
    const yearSelect = document.getElementById('male-fertility-year');

    if (!fertilityValue || !firstLambingsValue || !yearSelect) {
        return;
    }

    if (Array.isArray(data.available_years) && data.available_years.length > 0 && !maleFertilityInitialized) {
        const currentSelection = String(data.year || '');
        yearSelect.innerHTML = data.available_years
            .map((year) => `<option value="${year}" ${String(year) === currentSelection ? 'selected' : ''}>${year}</option>`)
            .join('');
        maleFertilityInitialized = true;
    }

    fertilityValue.textContent = data.fertility === null ? '-' : Number(data.fertility).toFixed(2);
    firstLambingsValue.textContent = data.first_lambings_count ?? 0;
}

async function initializeMaleFertilityCard(animalType, tagNumber) {
    const isMale = animalType === 'maker' || animalType === 'ram';
    const yearSelect = document.getElementById('male-fertility-year');
    if (!isMale || !yearSelect) {
        return;
    }

    if (yearSelect.options.length === 0) {
        const currentYear = new Date().getFullYear();
        yearSelect.innerHTML = `<option value="${currentYear}">${currentYear}</option>`;
    }

    const selectedYear = yearSelect.value || String(new Date().getFullYear());
    await loadMaleFertilityStats(animalType, tagNumber, selectedYear);

    if (!yearSelect.dataset.bound) {
        yearSelect.addEventListener('change', async () => {
            await loadMaleFertilityStats(animalType, tagNumber, yearSelect.value);
        });
        yearSelect.dataset.bound = '1';
    }
}

async function loadMaleFertilityStats(animalType, tagNumber, year) {
    try {
        const response = await apiRequest(
            `/animals/lambing/father-analytics/?animal_type=${encodeURIComponent(animalType)}&tag_number=${encodeURIComponent(tagNumber)}&year=${encodeURIComponent(year)}`
        );
        updateMaleFertilityCard(response);
    } catch (error) {
        console.error('Ошибка загрузки плодовитости:', error);
    }
}

const analyticsPageSize = 3;

function showTableError(id) {
    const body = document.getElementById(id);
    if (!body || body.rows.length) return;
    const cell = body.insertRow().insertCell();
    cell.colSpan = body.closest('table').tHead.rows[0].cells.length;
    cell.textContent = 'Не удалось загрузить данные. Обновите страницу.';
}

let childrenRequest = 0;

async function loadChildren(animalType, tagNumber, page = 1) {
    const request = ++childrenRequest;
    try {
        const hideArchived = document.getElementById('hide-archived-children')?.checked || false;
        const url = `/animals/${animalType}/${tagNumber}/children/?page=${page}&page_size=${analyticsPageSize}${hideArchived ? "&hide_archived=1" : ""}`;
        const response = await apiRequest(url)
            .finally(globalThis.serviceLoading?.begin('#children-list'));
        if (request !== childrenRequest) return;

        const childrenList = document.getElementById('children-list');
        const pageNumbers = document.getElementById('children-page-numbers');

        childrenList.innerHTML = '';

        if (!response.results.length) {
            childrenList.innerHTML = '<tr><td colspan="4">Нет записей о потомстве</td></tr>';
        }
        response.results.forEach(child => {
            // Форматируем информацию о первом весе
            let firstWeightText = 'Нет данных';
            if (child.first_weight) {
                const weightDate = new Date(child.first_weight.date).toLocaleDateString('ru-RU');
                firstWeightText = `${child.first_weight.weight} кг (${weightDate})`;
            }
            
            const row = document.createElement('tr');
            const link = document.createElement(child.is_archived ? 'span' : 'a');
            link.textContent = child.tag_number || 'Нет бирки';
            if (child.is_archived) {
                link.className = 'archived-child';
                link.addEventListener('click', () => window.onChildClick(animalType, tagNumber, child.tag_number || 'unknown'));
            } else {
                link.href = /^\/animals\/(maker|ewe|ram|sheep)\/[^/?#\\]+\/info\/$/.test(child.link || '') ? child.link : '#';
            }
            row.insertCell().appendChild(link);
            row.insertCell().textContent = child.animal_type || 'Неизвестно';
            row.insertCell().textContent = child.age || '-';
            row.insertCell().textContent = firstWeightText;
            childrenList.appendChild(row);
        });

        renderServicePager(pageNumbers, {page, total: response.count, pageSize: analyticsPageSize,
            onPage: next => loadChildren(animalType, tagNumber, next)});

        document.getElementById('children-count').textContent = response.count;
    } catch (error) {
        if (request !== childrenRequest) return;
        showTableError('children-list');
        console.error('Ошибка загрузки детей:', error);
    }
}


async function loadVetCalendar(animalType, tagNumber, page = 1) {
    try {
        const response = await apiRequest(`/animals/${animalType}/${tagNumber}/vet_history/?page=${page}&page_size=${analyticsPageSize}`)
            .finally(globalThis.serviceLoading?.begin('#vet-calendar'));
        const Vetcalendar = document.getElementById('vet-calendar');
        const pageNumbers = document.getElementById('vet-calendar-page-numbers');

        Vetcalendar.innerHTML = '';

        if (response.results && response.results.length > 0) {
            response.results.forEach(entry => {
                // Форматируем только дату (без времени)
                const date = new Date(entry.date_of_care);
                const formattedDate = date.toLocaleDateString('ru-RU', {
                    year: 'numeric',
                    month: '2-digit',
                    day: '2-digit'
                });
                
                const row = document.createElement('tr');
                for (const value of [formattedDate, entry.veterinary_care?.care_type || 'Не указано', entry.veterinary_care?.medication || 'Нет препарата', entry.veterinary_care?.purpose || 'Нет цели', entry.comments || 'Нет комментария']) {
                    row.insertCell().textContent = value;
                }
                Vetcalendar.appendChild(row);
            });
        } else {
            Vetcalendar.innerHTML = '<tr><td colspan="5">Нет записей о ветобработках</td></tr>';
        }


        // Создаём номера страниц
        renderServicePager(pageNumbers, {page, total: response.count, pageSize: analyticsPageSize,
            onPage: next => loadVetCalendar(animalType, tagNumber, next)});

    } catch (error) {
        showTableError('vet-calendar');
        console.error('Ошибка загрузки календаря ветобработок:', error);
    }
}

async function loadStatusHistory(animalType, tagNumber, page = 1) {
    try {
        const response = await apiRequest(`/animals/${animalType}/${tagNumber}/status_history/?page=${page}&page_size=${analyticsPageSize}`)
            .finally(globalThis.serviceLoading?.begin('#status-history-list'));
        const statusHistoryList = document.getElementById('status-history-list');
        const pageNumbers = document.getElementById('status-history-page-numbers');

        statusHistoryList.innerHTML = '';

        if (response.results && response.results.length > 0) {
            response.results.forEach(record => {
                // Форматируем дату изменения статуса
                let formattedDateTime = '-';
                if (record.change_date) {
                    const dateTime = new Date(record.change_date);
                    formattedDateTime = dateTime.toLocaleDateString('ru-RU', {
                        year: 'numeric',
                        month: '2-digit',
                        day: '2-digit',
                    });
                }

                const oldStatus = animalStatuses.label(record.old_status?.status_type) || 'Не было статуса';
                const newStatus = animalStatuses.label(record.new_status?.status_type) || 'Не указано';
                
                const row = document.createElement('tr');
                for (const value of [formattedDateTime, oldStatus, newStatus]) {
                    row.insertCell().textContent = value;
                }
                statusHistoryList.appendChild(row);
            });
        } else {
            statusHistoryList.innerHTML = '<tr><td colspan="3">Нет истории изменения статусов</td></tr>';
        }


        // Создаём номера страниц
        renderServicePager(pageNumbers, {page, total: response.count, pageSize: analyticsPageSize,
            onPage: next => loadStatusHistory(animalType, tagNumber, next)});

    } catch (error) {
        showTableError('status-history-list');
        console.error('Ошибка загрузки истории статусов:', error);
    }
}


async function loadPlaceHistory(animalType, tagNumber, page = 1) {
    try {
        const response = await apiRequest(`/animals/${animalType}/${tagNumber}/place_history/?page=${page}&page_size=${analyticsPageSize}`)
            .finally(globalThis.serviceLoading?.begin('#place-history'));
        console.log('Ответ API:', response);
        const placeHistoryList = document.getElementById('place-history');
        const pageNumbers = document.getElementById('place-history-page-numbers');

        placeHistoryList.innerHTML = '';

        if (response.results && response.results.length > 0) {
            response.results.forEach(record => {
                // Форматируем дату для перемещения
                let formattedDateTime = '-';
                if (record.created_at) {
                    const dateTime = new Date(record.created_at);
                    formattedDateTime = dateTime.toLocaleDateString('ru-RU', {
                        year: 'numeric',
                        month: '2-digit',
                        day: '2-digit'
                    });
                }
                
                const row = document.createElement('tr');
                for (const value of [formattedDateTime, record.old_place?.sheepfold || 'Не указано', record.new_place?.sheepfold || 'Не указано']) {
                    row.insertCell().textContent = value;
                }
                placeHistoryList.appendChild(row);
            });
        } else {
            placeHistoryList.innerHTML = '<tr><td colspan="3">Нет истории перемещений</td></tr>';
        }


        // Создаём номера страниц
        renderServicePager(pageNumbers, {page, total: response.count, pageSize: analyticsPageSize,
            onPage: next => loadPlaceHistory(animalType, tagNumber, next)});

    } catch (error) {
        showTableError('place-history');
        console.error('Ошибка загрузки истории перемещений:', error);
    }
}

function escapeHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

function formatNoteValue(value) {
    const text = String(value || '').trim();
    return text ? escapeHtml(text) : 'Не указано';
}

function getBodyConditionLabel(index, label) {
    if (label) {
        return escapeHtml(label);
    }
    return BODY_CONDITION_LABELS[Number(index)] || '-';
}

async function loadNoteHistory(animalType, tagNumber, page = 1) {
    try {
        const response = await apiRequest(`/animals/${animalType}/${tagNumber}/note_history/?page=${page}&page_size=${analyticsPageSize}`)
            .finally(globalThis.serviceLoading?.begin('#note-history'));
        const noteHistoryList = document.getElementById('note-history');
        const pageNumbers = document.getElementById('note-history-page-numbers');

        if (!noteHistoryList || !pageNumbers) {
            return;
        }

        noteHistoryList.innerHTML = '';

        if (response.results && response.results.length > 0) {
            response.results.forEach(record => {
                let formattedDate = '-';
                if (record.change_date) {
                    const dateTime = new Date(record.change_date);
                    formattedDate = dateTime.toLocaleDateString('ru-RU', {
                        year: 'numeric',
                        month: '2-digit',
                        day: '2-digit',
                    });
                }

                const row = document.createElement('tr');
                row.innerHTML = `
                    <td>${formattedDate}</td>
                    <td><div class="note-history-text">${formatNoteValue(record.old_note)}</div></td>
                    <td><div class="note-history-text">${formatNoteValue(record.new_note)}</div></td>
                `;
                noteHistoryList.appendChild(row);
            });
        } else {
            noteHistoryList.innerHTML = '<tr><td colspan="3">Нет истории примечаний</td></tr>';
        }


        renderServicePager(pageNumbers, {page, total: response.count, pageSize: analyticsPageSize,
            onPage: next => loadNoteHistory(animalType, tagNumber, next)});
    } catch (error) {
        showTableError('note-history');
        console.error('Ошибка загрузки истории примечаний:', error);
    }
}

async function loadBodyConditionHistory(animalType, tagNumber, page = 1) {
    try {
        const response = await apiRequest(`/animals/${animalType}/${tagNumber}/body_condition_history/?page=${page}&page_size=${analyticsPageSize}`)
            .finally(globalThis.serviceLoading?.begin('#body-condition-history-list'));
        const historyList = document.getElementById('body-condition-history-list');
        const pageNumbers = document.getElementById('body-condition-page-numbers');

        if (!historyList || !pageNumbers) {
            return;
        }

        historyList.innerHTML = '';
        const records = response.results || response || [];

        if (records.length > 0) {
            records.forEach(record => {
                const row = document.createElement('tr');
                row.innerHTML = `
                    <td>${record.measurement_date ? new Date(record.measurement_date).toLocaleDateString('ru-RU') : '-'}</td>
                    <td>${record.condition_index || '-'}</td>
                    <td>${getBodyConditionLabel(record.condition_index, record.condition_label)}</td>
                    <td>${formatNoteValue(record.note)}</td>
                `;
                historyList.appendChild(row);
            });
        } else {
            historyList.innerHTML = '<tr><td colspan="4">Нет истории упитанности</td></tr>';
        }


        renderServicePager(pageNumbers, {page, total: response.count ?? records.length,
            pageSize: Array.isArray(response) ? Math.max(1, records.length) : analyticsPageSize,
            onPage: next => loadBodyConditionHistory(animalType, tagNumber, next)});
    } catch (error) {
        showTableError('body-condition-history-list');
        console.error('Ошибка загрузки истории упитанности:', error);
    }
}


// Делаем функцию глобальной
window.onChildClick = async function(animalType, tagNumber, childTagNumber) {
    try {
        // Делаем запрос на API для получения всех детей барана-производителя
        const response = await apiRequest(`/animals/${animalType}/${tagNumber}/children/`);

        // Ищем конкретного ребёнка по tag_number
        const child = response.results.find(c => c.tag_number === childTagNumber);

        if (!child) {
            console.error(`Ребёнок с биркой ${childTagNumber} не найден.`);
            return;
        }

        const isArchived = child.is_archived;  // Флаг архивированности
        const archiveStatus = child.archive_status; // Статус в архиве
        const archiveDate = child.archive_date; // Дата архивирования

        if (isArchived) {
            // Если ребёнок в архиве, показываем всплывающее окно
            showArchiveMessage(archiveStatus, archiveDate);
        } else {
            // Если не в архиве, перенаправляем пользователя
            if (/^\/animals\/(maker|ewe|ram|sheep)\/[^/?#\\]+\/info\/$/.test(child.link || '')) {
                window.location.href = child.link;
            }
        }
    } catch (error) {
        console.error('Ошибка при обработке ребёнка:', error);
    }
}

function showArchiveMessage(status, date) {
    // Создаём всплывающее окно
    const modal = document.createElement('div');
    modal.classList.add('modal');
    modal.innerHTML = `
        <div class="modal-content">
            <p>Данное животное перенесено в архив.</p>
            <p><strong>Статус:</strong> ${escapeHtml(animalStatuses.label(status) || 'Не указано')}</p>
            <p><strong>Дата архивирования:</strong> ${escapeHtml(date || 'Не указано')}</p>
            <button class="modal-close">Закрыть</button>
        </div>
    `;
    document.body.appendChild(modal);

    // Закрытие окна при клике
    const closeButton = modal.querySelector('.modal-close');
    closeButton.addEventListener('click', () => {
        modal.remove();
    });
}

// Функция для рендеринга номеров страниц


