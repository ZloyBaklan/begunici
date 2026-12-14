function renderNoteContent(parent, note, className) {
    const box = document.createElement('div');
    box.className = className;
    const parts = Array.isArray(note.segments) ? note.segments : [{text: note.text ?? note.formatted_text ?? ''}];
    for (const part of parts) {
        let node;
        if (/^\/animals\/(maker|ram|ewe|sheep)\/[^/?#\\]+\/info\/$/.test(part.url || '')) {
            node = document.createElement('a');
            node.href = part.url;
            node.className = 'fw-bold text-primary';
        } else if (/^#[0-9a-f]{6}$/i.test(part.color || '')) {
            node = document.createElement('span');
            node.className = 'fw-bold rounded px-1';
            node.style.border = '1px solid ' + part.color;
            node.style.backgroundColor = part.color + '1a';
        } else {
            box.appendChild(document.createTextNode(part.text));
            continue;
        }
        node.textContent = part.text;
        box.appendChild(node);
    }
    parent.appendChild(box);
}

function calendarText(value) {
    const span = document.createElement('span');
    span.textContent = value ?? '';
    return span.innerHTML;
}

// Глобальные переменные
let currentDate = new Date();
let currentViewMode = 'week'; // 'week' или 'month'
let currentNoteId = null;
let currentNoteDate = null;
let allStatuses = [];

// ИСПРАВЛЕННАЯ функция для навигации
function navigateWeek(direction) {
    if (direction === 'next') {
        currentDate.setDate(currentDate.getDate() + 7);
    } else {
        currentDate.setDate(currentDate.getDate() - 7);
    }
    updateCalendar();
}

function navigateMonth(direction) {
    if (direction === 'next') {
        currentDate.setMonth(currentDate.getMonth() + 1);
    } else {
        currentDate.setMonth(currentDate.getMonth() - 1);
    }
    updateCalendar();
}

// Инициализация при загрузке страницы
document.addEventListener('DOMContentLoaded', function() {
    console.log('Инициализация календаря заметок...');
    
    // Загружаем данные
    loadAllStatuses();
    
    // Инициализируем календарь
    updateCalendar();
    
    // Проверяем наличие элементов перед привязкой событий
    const prevBtn = document.getElementById('prevPeriod');
    const nextBtn = document.getElementById('nextPeriod');
    const weekBtn = document.getElementById('weekViewBtn');
    const monthBtn = document.getElementById('monthViewBtn');
    const saveBtn = document.getElementById('saveNoteBtn');
    const insertBtn = document.getElementById('insertTagBtn');
    const searchInput = document.getElementById('tagSearch');
    
    console.log('Элементы найдены:', {
        prevBtn: !!prevBtn,
        nextBtn: !!nextBtn,
        weekBtn: !!weekBtn,
        monthBtn: !!monthBtn,
        saveBtn: !!saveBtn,
        insertBtn: !!insertBtn,
        searchInput: !!searchInput
    });
    
    // Обработчики событий навигации
    if (prevBtn) {
        prevBtn.addEventListener('click', () => {
            console.log('Клик по предыдущему периоду');
            if (currentViewMode === 'week') {
                navigateWeek('prev');
            } else {
                navigateMonth('prev');
            }
        });
    }
    
    if (nextBtn) {
        nextBtn.addEventListener('click', () => {
            console.log('Клик по следующему периоду');
            if (currentViewMode === 'week') {
                navigateWeek('next');
            } else {
                navigateMonth('next');
            }
        });
    }
    
    // Переключатель режима отображения
    if (weekBtn) {
        weekBtn.addEventListener('click', () => {
            console.log('Переключение на недельный режим');
            if (currentViewMode !== 'week') {
                currentViewMode = 'week';
                weekBtn.classList.add('active');
                if (monthBtn) monthBtn.classList.remove('active');
                updateCalendar();
            }
        });
    }
    
    if (monthBtn) {
        monthBtn.addEventListener('click', () => {
            console.log('Переключение на месячный режим');
            if (currentViewMode !== 'month') {
                currentViewMode = 'month';
                monthBtn.classList.add('active');
                if (weekBtn) weekBtn.classList.remove('active');
                updateCalendar();
            }
        });
    }
    
    // Обработчики модальных окон
    if (saveBtn) {
        saveBtn.addEventListener('click', saveNote);
    }
    
    const deleteBtn = document.getElementById('deleteNoteBtn');
    if (deleteBtn) {
        deleteBtn.addEventListener('click', deleteNote);
    }
    
    if (insertBtn) {
        insertBtn.addEventListener('click', showTagModal);
    }
    
    // Обработчик для кнопки поиска бирок
    const searchTagBtn = document.getElementById('searchTagBtn');
    if (searchTagBtn) {
        searchTagBtn.addEventListener('click', filterTags);
    }
    
    // Обработчик для поиска по Enter
    if (searchInput) {
        searchInput.addEventListener('keypress', function(e) {
            if (e.key === 'Enter') {
                filterTags();
            }
        });
    }
});

// Обновляет режим отображения
function updateViewMode() {
    const weekCalendar = document.getElementById('weekCalendar');
    const monthCalendar = document.getElementById('monthCalendar');
    const prevLabel = document.getElementById('prevLabel');
    const nextLabel = document.getElementById('nextLabel');
    
    if (currentViewMode === 'week') {
        weekCalendar.style.display = 'block';
        monthCalendar.style.display = 'none';
        prevLabel.textContent = 'Предыдущая неделя';
        nextLabel.textContent = 'Следующая неделя';
    } else {
        weekCalendar.style.display = 'none';
        monthCalendar.style.display = 'block';
        prevLabel.textContent = 'Предыдущий месяц';
        nextLabel.textContent = 'Следующий месяц';
    }
}

// Обновляет календарь в зависимости от режима
async function updateCalendar() {
    updateViewMode();
    
    if (currentViewMode === 'week') {
        await loadWeekData();
    } else {
        await loadMonthData();
    }
}

// Загружает данные для недели
async function loadWeekData() {
    const finish = globalThis.serviceLoading?.begin('#weekCalendar');
    try {
        // Находим понедельник для currentDate
        const today = new Date(currentDate.getTime());
        const dayOfWeek = today.getDay();
        const daysFromMonday = dayOfWeek === 0 ? 6 : dayOfWeek - 1;
        
        const monday = new Date(today.getTime());
        monday.setDate(today.getDate() - daysFromMonday);
        
        // Создаем массив всех 7 дней недели, начиная с понедельника
        const weekDays = [];
        
        for (let i = 0; i < 7; i++) {
            const day = new Date(monday.getFullYear(), monday.getMonth(), monday.getDate() + i);
            weekDays.push(day);
        }
        
        const url = `/animals/notes/by-week/?date=${formatDate(monday)}`;
        
        // Загружаем заметки для всей недели
        const response = await fetch(url);
        const data = await response.json();
        
        if (data.error) {
            console.error('Ошибка загрузки данных недели:', data.error);
            return;
        }
        
        // Передаем массив заметок из поля notes
        renderWeekCalendar(weekDays, data.notes || []);
        updateWeekHeader(weekDays);
    } catch (error) {
        console.error('Ошибка загрузки данных недели:', error);
    } finally {
        finish?.();
    }
}

// Загружает данные для месяца
async function loadMonthData() {
    const finish = globalThis.serviceLoading?.begin('#monthCalendar');
    try {
        const year = currentDate.getFullYear();
        const month = currentDate.getMonth() + 1;
        
        const response = await fetch(`/animals/notes/calendar-data/?year=${year}&month=${month}`);
        const data = await response.json();
        
        if (data.error) {
            console.error('Ошибка загрузки данных месяца:', data.error);
            return;
        }
        
        renderMonthCalendar(data);
        updateMonthHeader();
    } catch (error) {
        console.error('Ошибка загрузки данных месяца:', error);
    } finally {
        finish?.();
    }
}

// Отображает недельный календарь
function renderWeekCalendar(weekDays, notes) {
    const header = document.getElementById('weekDaysHeader');
    const body = document.getElementById('weekDaysBody');
    
    header.innerHTML = '';
    body.innerHTML = '';
    
    const dayNames = ['Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота', 'Воскресенье'];
    const shortDayNames = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'];
    
    // Создаем заголовки и ячейки для каждого дня
    for (let index = 0; index < weekDays.length; index++) {
        const date = weekDays[index];
        const dayName = dayNames[index];
        const dateStr = formatDate(date);
        
        // Заголовок
        const th = document.createElement('th');
        th.scope = 'col';
        th.setAttribute('aria-label', dayName);
        th.innerHTML = `
            <div class="day-name"><span class="day-name-full">${dayName}</span><span class="day-name-short" aria-hidden="true">${shortDayNames[index]}</span></div>
            <div class="day-number">${date.getDate()}</div>
        `;
        header.appendChild(th);
        
        // Ячейка дня
        const td = document.createElement('td');
        td.dataset.date = dateStr;
        
        // Ищем заметку для этого дня
        const dayNote = notes.find(note => {
            const noteDate = note.date;
            if (typeof noteDate === 'string') {
                return noteDate === dateStr || noteDate.split('T')[0] === dateStr;
            }
            return formatDate(new Date(noteDate)) === dateStr;
        });
        
        if (dayNote) {
            td.classList.add('has-notes');
            renderNoteContent(td, dayNote, 'note-preview');
        }
        
        // Добавляем обработчик события
        td.onclick = function() {
            openNoteModal(dateStr, dayNote);
        };
        
        body.appendChild(td);
    }
}

// Отображает месячный календарь
function renderMonthCalendar(notesData) {
    const year = currentDate.getFullYear();
    const month = currentDate.getMonth();
    
    const calendarBody = document.getElementById('monthCalendarBody');
    calendarBody.innerHTML = '';
    
    // Получаем первый день месяца и количество дней
    const firstDay = new Date(year, month, 1);
    const lastDay = new Date(year, month + 1, 0);
    const daysInMonth = lastDay.getDate();
    
    // Получаем день недели первого дня (0 = воскресенье, нужно сделать понедельник = 0)
    let startDay = firstDay.getDay();
    startDay = startDay === 0 ? 6 : startDay - 1;
    
    let date = 1;
    let nextMonthDate = 1;
    
    // Создаем 6 недель (строк)
    for (let week = 0; week < 6; week++) {
        const row = document.createElement('tr');
        
        // Создаем 7 дней (колонок)
        for (let day = 0; day < 7; day++) {
            const cell = document.createElement('td');
            
            if (week === 0 && day < startDay) {
                // Дни предыдущего месяца
                const prevMonth = new Date(year, month - 1, 0);
                const prevDate = prevMonth.getDate() - (startDay - day - 1);
                cell.textContent = prevDate;
                cell.classList.add('other-month');
            } else if (date > daysInMonth) {
                // Дни следующего месяца
                cell.textContent = nextMonthDate;
                cell.classList.add('other-month');
                nextMonthDate++;
            } else {
                // Дни текущего месяца
                const currentDateStr = `${year}-${String(month + 1).padStart(2, '0')}-${String(date).padStart(2, '0')}`;
                
                cell.innerHTML = `<div class="day-number">${date}</div>`;
                
                // Проверяем, есть ли заметки в этот день
                if (notesData[currentDateStr]) {
                    cell.classList.add('has-notes');
                    const firstNote = notesData[currentDateStr][0];
                    renderNoteContent(cell, firstNote, 'note-preview');
                    
                    // Добавляем обработчик клика
                    cell.addEventListener('click', () => {
                        openNoteModal(currentDateStr, firstNote);
                    });
                } else {
                    cell.addEventListener('click', () => openNoteModal(currentDateStr, null));
                }
                
                date++;
            }
            
            row.appendChild(cell);
        }
        
        calendarBody.appendChild(row);
        
        // Если все дни месяца отображены и мы не в первых 4 неделях, прекращаем
        if (date > daysInMonth && week >= 4) {
            break;
        }
    }
}

// Обновляет заголовок недели
function updateWeekHeader(weekDays) {
    if (weekDays.length === 0) return;
    
    const startStr = formatDateRussian(weekDays[0]);
    const endStr = formatDateRussian(weekDays[weekDays.length - 1]);
    
    document.getElementById('currentPeriod').textContent = `${startStr} - ${endStr}`;
}

// Обновляет заголовок месяца
function updateMonthHeader() {
    const monthNames = [
        'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
        'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь'
    ];
    
    const year = currentDate.getFullYear();
    const month = currentDate.getMonth();
    
    document.getElementById('currentPeriod').textContent = `${monthNames[month]} ${year}`;
}

// Открывает модальное окно для редактирования заметки
async function openNoteModal(date, existingNote = null) {
    console.log('Открытие модального окна для даты:', date);
    console.log('Существующая заметка:', existingNote);
    
    currentNoteDate = date;
    currentNoteId = existingNote ? existingNote.id : null;
    
    document.getElementById('noteDate').value = date;
    
    // Показываем/скрываем кнопку удаления
    const deleteBtn = document.getElementById('deleteNoteBtn');
    if (existingNote) {
        deleteBtn.style.display = 'inline-block';
        
        // Загружаем полные данные заметки с сервера
        try {
            const response = await fetch(`/animals/notes/${existingNote.id}/`);
            if (response.ok) {
                const fullNote = await response.json();
                document.getElementById('noteText').value = fullNote.text;
            } else {
                // Если не удалось загрузить, используем то что есть
                document.getElementById('noteText').value = existingNote.text;
            }
        } catch (error) {
            console.error('Ошибка загрузки полного текста заметки:', error);
            // Если не удалось загрузить, используем то что есть
            document.getElementById('noteText').value = existingNote.text;
        }
    } else {
        deleteBtn.style.display = 'none';
        document.getElementById('noteText').value = '';
    }
    
    const modal = new bootstrap.Modal(document.getElementById('noteModal'));
    modal.show();
}

// Открывает модальное окно для просмотра событий дня
function openDayEventsModal(date, events) {
    console.log('Открытие модального окна событий для даты:', date);
    console.log('События:', events);
    
    // Создаем модальное окно если его нет
    let modal = document.getElementById('dayEventsModal');
    if (!modal) {
        modal = document.createElement('div');
        modal.id = 'dayEventsModal';
        modal.className = 'modal fade';
        modal.innerHTML = `
            <div class="modal-dialog modal-lg">
                <div class="modal-content">
                    <div class="modal-header">
                        <h5 class="modal-title">События дня</h5>
                        <button type="button" class="btn-close" data-bs-dismiss="modal"></button>
                    </div>
                    <div class="modal-body">
                        <div id="dayEventsContent"></div>
                    </div>
                    <div class="modal-footer">
                        <button type="button" class="btn btn-secondary" data-bs-dismiss="modal">Закрыть</button>
                        <button type="button" class="btn btn-primary">Добавить заметку</button>
                    </div>
                </div>
            </div>
        `;
        document.body.appendChild(modal);
    }
    
    // Обновляем дату в кнопке
    const addNoteBtn = modal.querySelector('.btn-primary');
    addNoteBtn.onclick = () => {
        const dayModal = bootstrap.Modal.getInstance(modal);
        dayModal.hide();
        openNoteModal(date, null);
    };
    
    // Заполняем содержимое
    const content = document.getElementById('dayEventsContent');
    content.innerHTML = '';
    
    const dateObj = new Date(date);
    const formattedDate = dateObj.toLocaleDateString('ru-RU', { 
        year: 'numeric', 
        month: 'long', 
        day: 'numeric' 
    });
    
    content.innerHTML = `<h6>${formattedDate}</h6>`;
    
    events.forEach(event => {
        const eventDiv = document.createElement('div');
        eventDiv.className = 'event-item mb-3 p-3 border rounded';
        
        if (event.type === 'vet_treatments') {
            eventDiv.classList.add('vet-treatment-event');
            eventDiv.innerHTML = `
                <div class="d-flex align-items-center mb-2">
                    <div class="event-marker vet-treatment me-2"></div>
                    <strong>Ветобработка</strong>
                </div>
                <div class="animal-list" style="max-height: 200px; overflow-y: auto;">
                    ${event.data.map(vet => `
                        <div class="animal-item d-flex justify-content-between align-items-center py-1">
                            <div>
                                <a href="/animals/${getAnimalTypeRoute(vet.animal_type)}/${encodeURIComponent(vet.tag_number)}/info/" class="text-decoration-none">
                                    ${calendarText(vet.tag_number)}
                                </a>
                                <small class="text-muted ms-2">${calendarText(vet.animal_type)}</small>
                            </div>
                            <div class="text-end">
                                <div><strong>${calendarText(vet.care_name)}</strong></div>
                                <small class="text-muted">${calendarText(vet.care_type)}</small>
                            </div>
                        </div>
                    `).join('')}
                </div>
            `;
        } else if (event.type === 'vet_expiring') {
            eventDiv.classList.add('vet-expiring-event');
            eventDiv.innerHTML = `
                <div class="d-flex align-items-center mb-2">
                    <div class="event-marker vet-expiring me-2"></div>
                    <strong>Окончание срока действия ветобработки</strong>
                </div>
                <div class="animal-list" style="max-height: 200px; overflow-y: auto;">
                    ${event.data.map(vet => `
                        <div class="animal-item d-flex justify-content-between align-items-center py-1">
                            <div>
                                <a href="/animals/${getAnimalTypeRoute(vet.animal_type)}/${encodeURIComponent(vet.tag_number)}/info/" class="text-decoration-none">
                                    ${calendarText(vet.tag_number)}
                                </a>
                                <small class="text-muted ms-2">${calendarText(vet.animal_type)}</small>
                            </div>
                            <div class="text-end">
                                <div><strong>${calendarText(vet.care_name)}</strong></div>
                                <small class="text-muted">${calendarText(vet.care_type)}</small>
                            </div>
                        </div>
                    `).join('')}
                </div>
            `;
        } else {
            // Обычная заметка
            eventDiv.classList.add('note-event');
            eventDiv.innerHTML = `
                <div class="d-flex align-items-center mb-2">
                    <div class="event-marker note me-2"></div>
                    <strong>Заметка</strong>
                </div>
                <div class="event-text"></div>
                <div class="mt-2">
                    <button type="button" class="btn btn-sm btn-outline-primary edit-note">
                        Редактировать
                    </button>
                </div>
            `;
            renderNoteContent(eventDiv.querySelector('.event-text'), event, 'note-content');
            eventDiv.querySelector('.edit-note').addEventListener('click', () => editNote(event.id, date));
        }

        content.appendChild(eventDiv);
    });
    
    const bootstrapModal = new bootstrap.Modal(modal);
    bootstrapModal.show();
}

// Функция для редактирования заметки
function editNote(noteId, date) {
    // Закрываем модальное окно событий
    const dayModal = bootstrap.Modal.getInstance(document.getElementById('dayEventsModal'));
    if (dayModal) {
        dayModal.hide();
    }
    
    // Находим заметку и открываем модальное окно редактирования
    // Здесь нужно загрузить данные заметки по ID
    fetch(`/animals/notes/${noteId}/`)
        .then(response => response.json())
        .then(note => {
            openNoteModal(date, note);
        })
        .catch(error => {
            console.error('Ошибка загрузки заметки:', error);
            openNoteModal(date, null);
        });
}

// Вспомогательная функция для определения маршрута животного
function getAnimalTypeRoute(animalType) {
    const typeMap = {
        'Maker': 'maker',
        'Ram': 'ram', 
        'Ewe': 'ewe',
        'Sheep': 'sheep'
    };
    
    return Object.prototype.hasOwnProperty.call(typeMap, animalType) ? typeMap[animalType] : 'maker';
}

// Сохраняет заметку
function getCalendarNoteErrorFieldLabel(field) {
    const labels = {
        date: 'Дата',
        text: 'Заметка',
        non_field_errors: 'Общая ошибка',
    };

    return labels[field] || String(field).replaceAll('_', ' ');
}

function translateCalendarNoteErrorText(message) {
    const text = String(message || '').trim();
    const translations = {
        'This field is required.': 'Это поле обязательно для заполнения.',
        'This field may not be blank.': 'Это поле не может быть пустым.',
        'This field may not be null.': 'Это поле не может быть пустым.',
        'Enter a valid date.': 'Укажите корректную дату.',
        'Date has wrong format. Use one of these formats instead: YYYY-MM-DD.': 'Неверный формат даты. Используйте формат ДД.ММ.ГГГГ.',
        'This field must be unique.': 'Такое значение уже используется.',
    };
    if (translations[text]) return translations[text];
    if (text.includes('Invalid pk')) return 'Выбранное значение не найдено в базе.';
    return text;
}

function parseCalendarNoteErrorString(message) {
    const text = String(message || '').trim();
    if (!text) return '';

    const cleaned = text.replace(
        /ErrorDetail\(string=(['"])(.*?)\1,\s*code=(['"]).*?\3\)/g,
        (_, quote, errorMessage) => `'${String(errorMessage).replaceAll("'", "\\'")}'`
    );

    const fieldMessages = [];
    const fieldRegex = /['"]([^'"]+)['"]\s*:\s*(\[[\s\S]*?\]|['"][\s\S]*?['"])/g;
    let fieldMatch;
    while ((fieldMatch = fieldRegex.exec(cleaned)) !== null) {
        const field = fieldMatch[1];
        const rawValue = fieldMatch[2];
        const values = [];
        const valueRegex = /['"]([^'"]+)['"]/g;
        let valueMatch;
        while ((valueMatch = valueRegex.exec(rawValue)) !== null) {
            values.push(translateCalendarNoteErrorText(valueMatch[1]));
        }

        if (values.length) {
            fieldMessages.push(`${getCalendarNoteErrorFieldLabel(field)}: ${values.join(', ')}`);
        }
    }

    if (fieldMessages.length) return fieldMessages.join('\n');

    const detailMessages = [];
    const detailRegex = /ErrorDetail\(string=(['"])(.*?)\1,\s*code=(['"]).*?\3\)/g;
    let detailMatch;
    while ((detailMatch = detailRegex.exec(text)) !== null) {
        detailMessages.push(translateCalendarNoteErrorText(detailMatch[2]));
    }

    return detailMessages.length ? detailMessages.join('\n') : translateCalendarNoteErrorText(text);
}

function stringifyCalendarNoteErrorValue(value) {
    if (value === undefined || value === null || value === '') return '';
    if (typeof value === 'string') return parseCalendarNoteErrorString(value);
    if (typeof value === 'number' || typeof value === 'boolean') return String(value);
    if (Array.isArray(value)) {
        return value.map(stringifyCalendarNoteErrorValue).filter(Boolean).join(', ');
    }
    if (typeof value === 'object') {
        return Object.entries(value).map(([field, nestedValue]) => {
            const message = stringifyCalendarNoteErrorValue(nestedValue);
            if (!message) return '';
            if (['error', 'detail', 'non_field_errors'].includes(field)) return message;
            return `${getCalendarNoteErrorFieldLabel(field)}: ${message}`;
        }).filter(Boolean).join('\n');
    }
    return String(value);
}

function getCalendarNoteErrorMessage(errorData) {
    if (!errorData) return 'Неизвестная ошибка';
    if (typeof errorData === 'string') return parseCalendarNoteErrorString(errorData);
    if (typeof errorData.error === 'string') return parseCalendarNoteErrorString(errorData.error);
    if (typeof errorData.detail === 'string') return parseCalendarNoteErrorString(errorData.detail);

    const messages = Object.entries(errorData).map(([field, value]) => {
        const message = stringifyCalendarNoteErrorValue(value);
        if (!message) return '';
        if (['error', 'detail', 'non_field_errors'].includes(field)) return message;
        return `${getCalendarNoteErrorFieldLabel(field)}: ${message}`;
    }).filter(Boolean);

    return messages.length ? messages.join('\n') : 'Неизвестная ошибка';
}

async function saveNote() {
    const text = document.getElementById('noteText').value.trim();
    
    if (!text) {
        alert('Введите текст заметки');
        return;
    }
    
    console.log('Сохранение заметки:');
    console.log('  Дата:', currentNoteDate);
    console.log('  Текст:', text);
    console.log('  ID заметки:', currentNoteId);
    
    try {
        const url = currentNoteId ? `/animals/notes/${currentNoteId}/` : '/animals/notes/';
        const method = currentNoteId ? 'PUT' : 'POST';
        
        const requestData = {
            date: currentNoteDate,
            text: text
        };
        
        console.log('Отправляем запрос:', { url, method, data: requestData });
        
        const response = await fetch(url, {
            method: method,
            headers: {
                'Content-Type': 'application/json',
                'X-CSRFToken': getCsrfToken()
            },
            body: JSON.stringify(requestData)
        });
        
        console.log('Ответ сервера:', response.status);
        
        if (response.ok) {
            const responseData = await response.json();
            console.log('Данные ответа:', responseData);
            
            const modal = bootstrap.Modal.getInstance(document.getElementById('noteModal'));
            if (modal) {
                modal.hide();
            }
            updateCalendar(); // Перезагружаем календарь
        } else {
            const errorData = await response.json();
            console.error('Ошибка ответа:', errorData);
            alert('Ошибка сохранения: ' + getCalendarNoteErrorMessage(errorData));
        }
    } catch (error) {
        console.error('Ошибка сохранения заметки:', error);
        alert('Ошибка сохранения заметки: ' + (error.message || 'Неизвестная ошибка'));
    }
}

// Загружает все статусы
async function loadAllStatuses() {
    try {
        const response = await fetch('/animals/api/all-statuses/');
        const data = await response.json();
        
        if (data.error) {
            console.error('Ошибка загрузки статусов:', data.error);
            return;
        }
        
        allStatuses = data;
    } catch (error) {
        console.error('Ошибка загрузки статусов:', error);
    }
}

// Показывает модальное окно выбора бирки
function showTagModal() {
    // Очищаем поле поиска и результаты
    document.getElementById('tagSearch').value = '';
    document.getElementById('tagsList').innerHTML = `
        <div class="text-muted text-center py-3">
            Введите бирку или РСХН и нажмите "Поиск" для отображения результатов
        </div>
    `;
    
    const modal = new bootstrap.Modal(document.getElementById('tagModal'));
    modal.show();
}

// Отображает список бирок
function renderTags(tags) {
    const container = document.getElementById('tagsList');
    container.innerHTML = '';
    
    tags.forEach(tag => {
        const div = document.createElement('div');
        div.className = `tag-item ${tag.is_active ? 'active' : 'inactive'}`;
        div.innerHTML = `
            <span class="tag-number">${calendarText(tag.tag_number)}</span>
            ${!tag.is_active ? '<small>(архив)</small>' : ''}
        `;
        
        div.addEventListener('click', () => insertTag(tag));
        container.appendChild(div);
    });
}

// Фильтрует бирки по поисковому запросу
async function filterTags() {
    const search = document.getElementById('tagSearch').value.trim();
    
    if (!search) {
        document.getElementById('tagsList').innerHTML = `
            <div class="text-muted text-center py-3">
                Введите бирку или РСХН для поиска
            </div>
        `;
        return;
    }
    
    // Показываем индикатор загрузки
    document.getElementById('tagsList').innerHTML = `
        <div class="text-center py-3">
            <div class="spinner-border spinner-border-sm" role="status">
                <span class="visually-hidden">Поиск...</span>
            </div>
            <div class="mt-2">Поиск бирок...</div>
        </div>
    `;
    
    try {
        // Загружаем теги с поиском
        const response = await fetch(`/animals/api/all-tags/?search=${encodeURIComponent(search)}`);
        const data = await response.json();
        
        if (data.error) {
            console.error('Ошибка поиска бирок:', data.error);
            document.getElementById('tagsList').innerHTML = `
                <div class="text-danger text-center py-3">
                    Ошибка поиска: ${calendarText(data.error)}
                </div>
            `;
            return;
        }
        
        // Ограничиваем до 50 результатов
        const limitedTags = data.slice(0, 50);
        
        if (limitedTags.length === 0) {
            document.getElementById('tagsList').innerHTML = `
                <div class="text-muted text-center py-3">
                    Бирки не найдены
                </div>
            `;
        } else {
            renderTags(limitedTags);
            
            // Показываем информацию о количестве результатов
            if (data.length > 50) {
                const container = document.getElementById('tagsList');
                const info = document.createElement('div');
                info.className = 'text-muted text-center mt-2 small';
                info.textContent = `Показано первых 50 из ${data.length} результатов`;
                container.appendChild(info);
            }
        }
    } catch (error) {
        console.error('Ошибка поиска бирок:', error);
        document.getElementById('tagsList').innerHTML = `
            <div class="text-danger text-center py-3">
                Ошибка соединения
            </div>
        `;
    }
}

// Вставляет бирку в текст заметки
function insertTag(tag) {
    const textarea = document.getElementById('noteText');
    const linkText = tag.tag_number; // Просто номер бирки без скобок
    
    // Вставляем текст в позицию курсора
    const start = textarea.selectionStart;
    const end = textarea.selectionEnd;
    const text = textarea.value;
    
    textarea.value = text.substring(0, start) + linkText + text.substring(end);
    textarea.selectionStart = textarea.selectionEnd = start + linkText.length;
    textarea.focus();
    
    // Закрываем модальное окно
    const modal = bootstrap.Modal.getInstance(document.getElementById('tagModal'));
    if (modal) {
        modal.hide();
    }
}

// Вспомогательные функции
function formatDate(date) {
    // ИСПРАВЛЕНИЕ: Используем локальные значения вместо UTC
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, '0');
    const day = String(date.getDate()).padStart(2, '0');
    return `${year}-${month}-${day}`;
}

function formatDateRussian(date) {
    const months = [
        'января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
        'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря'
    ];
    
    return `${date.getDate()} ${months[date.getMonth()]}`;
}

function getCsrfToken() {
    // Сначала пробуем получить из мета-тега
    const metaToken = document.querySelector('meta[name="csrf-token"]');
    if (metaToken) {
        return metaToken.getAttribute('content');
    }
    
    // Затем из cookies
    const cookies = document.cookie.split(';');
    for (let cookie of cookies) {
        const [name, value] = cookie.trim().split('=');
        if (name === 'csrftoken') {
            return value;
        }
    }
    
    // Если не найден, пробуем получить из скрытого поля формы
    const csrfInput = document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (csrfInput) {
        return csrfInput.value;
    }
    
    return '';
}

// Удаляет заметку
async function deleteNote() {
    if (!currentNoteId) {
        alert('Нет заметки для удаления');
        return;
    }
    
    if (!confirm('Вы уверены, что хотите удалить эту заметку?')) {
        return;
    }
    
    try {
        const response = await fetch(`/animals/notes/${currentNoteId}/`, {
            method: 'DELETE',
            headers: {
                'X-CSRFToken': getCsrfToken()
            }
        });
        
        if (response.ok) {
            const modal = bootstrap.Modal.getInstance(document.getElementById('noteModal'));
            if (modal) {
                modal.hide();
            }
            updateCalendar(); // Перезагружаем календарь
        } else {
            const errorData = await response.json();
            alert('Ошибка удаления: ' + getCalendarNoteErrorMessage(errorData));
        }
    } catch (error) {
        console.error('Ошибка удаления заметки:', error);
        alert('Ошибка удаления заметки: ' + (error.message || 'Неизвестная ошибка'));
    }
}


