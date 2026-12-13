class LambingCalendar {
    constructor() {
        this.currentDate = new Date();
        this.lambingData = {};
        this.notesData = {};
        this.vetData = {};
        this.weighingData = {};
        this.ramRemovalData = {};
        this.monthNames = [
            'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
            'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь'
        ];
        this.eventColors = {
            lambing: '#dc3545',
            notes: '#57ad68',
            vet_treatments: '#d9902f',
            vet_expiring: '#ffeb3b',
            weighing: '#007bff',
            weighing_completed: '#003f8c',
            shearing: '#9b5cf6',
            shearing_treatments: '#3b1d6d',
            ram_removal: '#ead8b8'
        };
        
        this.init();
    }
    
    init() {
        this.bindEvents();
        this.updateUpcomingExportLink();
        // Загружаем данные параллельно
        Promise.all([
            this.loadLambingData(),
            this.loadNotesData(),
            this.loadVetData(),
            this.loadWeighingData(),
            this.loadRamRemovalData()
        ]).then(() => {
            // После загрузки всех данных рендерим календарь
            this.renderCalendar();
        }).catch(error => {
            console.error('Ошибка инициализации календаря:', error);
            // Рендерим календарь даже если данные не загрузились
            this.renderCalendar();
        });
    }
    
    bindEvents() {
        const prevBtn = document.getElementById('prevMonth');
        const nextBtn = document.getElementById('nextMonth');
        const fullCalendarBtn = document.getElementById('fullCalendarBtn');
        
        if (prevBtn) {
            prevBtn.addEventListener('click', async () => {
                this.currentDate.setDate(1);
                this.currentDate.setMonth(this.currentDate.getMonth() - 1);
                this.updateUpcomingExportLink();
                await Promise.all([
                    this.loadNotesData(),
                    this.loadVetData(),
                    this.loadWeighingData(),
                    this.loadRamRemovalData()
                ]);
                this.renderCalendar();
            });
        }
        
        if (nextBtn) {
            nextBtn.addEventListener('click', async () => {
                this.currentDate.setDate(1);
                this.currentDate.setMonth(this.currentDate.getMonth() + 1);
                this.updateUpcomingExportLink();
                await Promise.all([
                    this.loadNotesData(),
                    this.loadVetData(),
                    this.loadWeighingData(),
                    this.loadRamRemovalData()
                ]);
                this.renderCalendar();
            });
        }
        
        if (fullCalendarBtn) {
            // Обработчик для кнопки "Открыть полный календарь"
            fullCalendarBtn.addEventListener('click', async () => {
                // Перезагружаем все данные
                await Promise.all([
                    this.loadLambingData(),
                    this.loadNotesData(),
                    this.loadVetData(),
                    this.loadWeighingData(),
                    this.loadRamRemovalData()
                ]);
                this.renderCalendar();
            });
        }
    }
    
    updateUpcomingExportLink() {
        const link = document.getElementById('calendarUpcomingExport');
        if (!link) return;
        const params = new URLSearchParams({
            year: this.currentDate.getFullYear(),
            month: this.currentDate.getMonth() + 1
        });
        link.href = `/animals/notes/calendar-upcoming-export-excel/?${params}`;
    }

    async loadLambingData() {
        try {
            const response = await fetch('/animals/lambing/calendar/');
            if (response.ok) {
                this.lambingData = await response.json();
            } else {
                console.error('Ошибка загрузки данных календаря:', response.statusText);
            }
        } catch (error) {
            console.error('Ошибка загрузки данных календаря:', error);
        }
    }
    
    async loadNotesData() {
        try {
            const year = this.currentDate.getFullYear();
            const month = this.currentDate.getMonth() + 1;
            const response = await fetch(`/animals/notes/calendar-data/?year=${year}&month=${month}`);
            if (response.ok) {
                this.notesData = await response.json();
            } else {
                console.error('Ошибка загрузки заметок календаря:', response.statusText);
            }
        } catch (error) {
            console.error('Ошибка загрузки заметок календаря:', error);
        }
    }
    
    async loadVetData() {
        try {
            const year = this.currentDate.getFullYear();
            const month = this.currentDate.getMonth() + 1;
            const response = await fetch(`/animals/notes/vet-calendar-data/?year=${year}&month=${month}`);
            if (response.ok) {
                this.vetData = await response.json();
            } else {
                console.error('Ошибка загрузки ветеринарных данных календаря:', response.statusText);
            }
        } catch (error) {
            console.error('Ошибка загрузки ветеринарных данных календаря:', error);
        }
    }
    async loadWeighingData() {
        try {
            const year = this.currentDate.getFullYear();
            const month = this.currentDate.getMonth() + 1;
            const response = await fetch(`/animals/notes/weighing-calendar-data/?year=${year}&month=${month}`);
            if (response.ok) {
                this.weighingData = await response.json();
            } else {
                console.error('Ошибка загрузки данных взвешиваний календаря:', response.statusText);
                this.weighingData = {};
            }
        } catch (error) {
            console.error('Ошибка загрузки данных взвешиваний календаря:', error);
            this.weighingData = {};
        }
    }

    async loadRamRemovalData() {
        const requestId = (this.ramRemovalRequestId || 0) + 1;
        this.ramRemovalRequestId = requestId;
        try {
            const params = new URLSearchParams({
                year: this.currentDate.getFullYear(),
                month: this.currentDate.getMonth() + 1
            });
            const response = await fetch(`/animals/notes/ram-removal-calendar-data/?${params}`);
            if (!response.ok) throw new Error(response.statusText);
            const data = await response.json();
            if (requestId === this.ramRemovalRequestId) this.ramRemovalData = data;
        } catch (error) {
            console.error('Ошибка загрузки напоминаний о снятии барана:', error);
            if (requestId === this.ramRemovalRequestId) this.ramRemovalData = {};
        }
    }

    isShearingDate(month, day) {
        return (month === 3 && day === 15) || (month === 9 && day === 15);
    }

    getEventColor(eventType) {
        const type = this.eventColors[eventType] ? eventType : 'notes';
        return `var(--cal-${type.replaceAll('_', '-')}, ${this.eventColors[type]})`;
    }

    splitWeighings(weighings) {
        const pending = [];
        const completed = [];
        for (const weighing of weighings || []) {
            (weighing.is_completed ? completed : pending).push(weighing);
        }
        return { pending, completed };
    }
    
    renderCalendar() {
        const year = this.currentDate.getFullYear();
        const month = this.currentDate.getMonth();
        
        // Проверяем, что элементы календаря существуют
        const currentMonthElement = document.getElementById('currentMonth');
        const calendarBody = document.getElementById('calendarBody');
        
        if (!currentMonthElement || !calendarBody) {
            console.warn('Элементы календаря не найдены на странице');
            return;
        }
        
        // Обновляем заголовок
        currentMonthElement.textContent = `${this.monthNames[month]} ${year}`;
        
        // Получаем первый день месяца и количество дней
        const firstDay = new Date(year, month, 1);
        const lastDay = new Date(year, month + 1, 0);
        const daysInMonth = lastDay.getDate();
        
        // Получаем день недели первого дня (0 = воскресенье, нужно сделать понедельник = 0)
        let startDay = firstDay.getDay();
        startDay = startDay === 0 ? 6 : startDay - 1; // Преобразуем в понедельник = 0
        
        // Очищаем календарь
        calendarBody.innerHTML = '';
        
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
                    
                    const hasLambing = this.lambingData[currentDateStr];
                    const hasNotes = this.notesData[currentDateStr];
                    const hasVet = this.vetData[currentDateStr];
                    const hasWeighing = this.weighingData && this.weighingData[currentDateStr];
                    const { pending, completed } = this.splitWeighings(hasWeighing);
                    const hasShearing = this.isShearingDate(month, date);
                    const shearingReminders = (hasVet && hasVet.shearing_reminders) || [];
                    const ramRemovalReminders = (this.ramRemovalData && this.ramRemovalData[currentDateStr]) || [];
                    const hasRamRemoval = ramRemovalReminders.length > 0;
                    
                    // Определяем типы событий
                    const eventTypes = [];
                    if (hasLambing) eventTypes.push('lambing');
                    if (hasNotes) eventTypes.push('notes');
                    if (hasVet && hasVet.vet_treatments && hasVet.vet_treatments.length > 0) eventTypes.push('vet_treatments');
                    if (hasVet && hasVet.vet_expiring && hasVet.vet_expiring.length > 0) eventTypes.push('vet_expiring');
                    if (hasVet && hasVet.shearing_treatments && hasVet.shearing_treatments.length > 0) eventTypes.push('shearing_treatments');
                    if (pending.length) eventTypes.push('weighing');
                    if (completed.length) eventTypes.push('weighing_completed');
                    if (hasShearing) eventTypes.push('shearing');
                    if (hasRamRemoval) eventTypes.push('ram_removal');
                    
                    let totalCount = 0;
                    if (hasLambing) totalCount += hasLambing.length;
                    if (hasNotes) totalCount += hasNotes.length;
                    if (hasVet && hasVet.vet_treatments) totalCount += hasVet.vet_treatments.length;
                    if (hasVet && hasVet.vet_expiring) totalCount += hasVet.vet_expiring.length;
                    if (hasVet && hasVet.shearing_treatments) totalCount += hasVet.shearing_treatments.length;
                    totalCount += pending.length + completed.length;
                    if (pending.length || completed.length) {
                        cell.title = `Взвешивания: не выполнено ${pending.length}, выполнено ${completed.length}`;
                    }
                    if (hasShearing) totalCount += shearingReminders.length || 1;
                    totalCount += ramRemovalReminders.length;
                    
                    if (eventTypes.length > 1) {
                        // Многоцветная ячейка - делим на части
                        cell.classList.add('has-multiple-events');
                        
                        // Создаем градиент в зависимости от количества типов событий
                        const gradientColors = [];
                        
                        const partSize = 100 / eventTypes.length;
                        
                        eventTypes.forEach((type, index) => {
                            const color = this.getEventColor(type);
                            
                            const startPercent = index * partSize;
                            const endPercent = (index + 1) * partSize;
                            
                            gradientColors.push(`${color} ${startPercent}%`);
                            gradientColors.push(`${color} ${endPercent}%`);
                        });
                        
                        // Применяем градиент как фон
                        cell.style.background = `linear-gradient(to right, ${gradientColors.join(', ')})`;
                        cell.style.color = 'white';
                        cell.style.fontWeight = 'bold';
                        
                        cell.innerHTML += `<div class="lambing-count">${totalCount}</div>`;
                    } else if (eventTypes.length === 1) {
                        // Одноцветная ячейка
                        const eventType = eventTypes[0];
                        
                        if (eventType === 'lambing') {
                            cell.classList.add('has-lambing');
                        } else if (eventType === 'notes') {
                            cell.classList.add('has-notes');
                        } else if (eventType === 'vet_treatments') {
                            cell.classList.add('has-vet-treatment');
                        } else if (eventType === 'vet_expiring') {
                            cell.classList.add('has-vet-expiring');
                        } else if (eventType === 'shearing_treatments') {
                            cell.classList.add('has-shearing-treatment');
                        } else if (eventType === 'weighing') {
                            cell.classList.add('has-weighing');
                        } else if (eventType === 'weighing_completed') {
                            cell.classList.add('has-weighing-completed');
                        } else if (eventType === 'shearing') {
                            cell.classList.add('has-shearing');
                        } else if (eventType === 'ram_removal') {
                            cell.classList.add('has-ram-removal');
                        }
                        
                        cell.innerHTML += `<div class="lambing-count">${totalCount}</div>`;
                    }
                    
                    // Добавляем обработчик клика
                    if (eventTypes.length > 0) {
                        cell.addEventListener('click', async () => {
                            if (hasShearing) {
                                await this.loadVetData();
                            }
                            if (hasRamRemoval) await this.loadRamRemovalData();
                            if (hasShearing || hasRamRemoval) this.renderCalendar();
                            const currentVetData = hasShearing ? this.vetData[currentDateStr] : hasVet;
                            const currentRamRemovalData = this.ramRemovalData[currentDateStr] || [];
                            this.showDayDetails(currentDateStr, hasLambing, hasNotes, currentVetData, hasWeighing, hasShearing, currentRamRemovalData);
                        });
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
    
    showDayDetails(dateStr, lambings, notes, vetData, weighingData, hasShearing = false, ramRemovalReminders = []) {
        const modalElement = document.getElementById('lambingModal');
        if (!modalElement) {
            console.warn('Модальное окно календаря не найдено на странице');
            return;
        }
        
        const modal = new bootstrap.Modal(modalElement);
        const modalBody = document.getElementById('lambingModalBody');
        const modalTitle = document.getElementById('lambingModalLabel');
        
        if (!modalBody || !modalTitle) {
            console.warn('Элементы модального окна не найдены');
            return;
        }
        
        // Форматируем дату для заголовка
        const date = new Date(dateStr);
        const formattedDate = date.toLocaleDateString('ru-RU', {
            day: 'numeric',
            month: 'long',
            year: 'numeric'
        });
        
        modalTitle.textContent = `События на ${formattedDate}`;
        
        let content = '';

        if (ramRemovalReminders.length > 0) {
            content += this.renderEventHeading('Напоминание о снятии барана', 'ram_removal', ramRemovalReminders.length);
            content += '<div class="list-group mb-3" style="max-height: 300px; overflow-y: auto;">';
            ramRemovalReminders.forEach(reminder => {
                content += `
                    <div class="list-group-item">
                        <div>
                            <a href="${this.escapeHtml(reminder.url)}" class="text-decoration-none">${this.escapeHtml(reminder.display_name)}</a>
                            <span class="text-muted ms-2">${this.escapeHtml(reminder.animal_type_display)}</span>
                        </div>
                        <small>Дата постановки барана: ${this.escapeHtml(reminder.placement_date_display)}</small>
                    </div>
                `;
            });
            content += '</div>';
        }

        if (hasShearing) {
            const animals = (vetData && vetData.shearing_reminders) || [];
            content += this.renderEventHeading('Напоминание о стрижке', 'shearing', animals.length || 1);
            content += `
                <div class="list-group mb-3">
                    <div class="list-group-item">Произвести стрижку</div>
                </div>
            `;
            if (animals.length > 0) {
                content += '<div class="list-group mb-3" style="max-height: 300px; overflow-y: auto;">';
                animals.forEach(animal => {
                    content += `
                        <div class="list-group-item">
                            <div>
                                <a href="${this.escapeHtml(animal.url)}" class="text-decoration-none">${this.escapeHtml(animal.display_name)}</a>
                                <span class="text-muted ms-2">${this.escapeHtml(animal.animal_type_display)}</span>
                            </div>
                            <small>Последняя стрижка: ${this.escapeHtml(animal.last_shearing_date_display)}</small>
                        </div>
                    `;
                });
                content += '</div>';
            } else {
                content += '<p class="text-muted">Нет животных, которым требуется стрижка</p>';
            }
        }
        
        // Показываем роды
        if (lambings && lambings.length > 0) {
            content += this.renderEventHeading('Ожидаемые роды', 'lambing', lambings.length);
            content += '<div class="list-group mb-3" style="max-height: 300px; overflow-y: auto;">';
            
            lambings.forEach(lambing => {
                // Создаем ссылку для матери
                let motherDisplay = `${this.escapeHtml(lambing.mother_type)}: `;
                if (this.isAnimalUrl(lambing.mother_url)) {
                    motherDisplay += `<a href="${this.escapeHtml(lambing.mother_url)}" class="text-decoration-none" style="color: #007bff; text-decoration: underline; font-weight: bold;">${this.escapeHtml(lambing.mother_tag)}</a>`;
                } else {
                    motherDisplay += `<strong>${this.escapeHtml(lambing.mother_tag)}</strong>`;
                }
                
                // Создаем ссылку для отца
                let fatherDisplay = `<strong>Отец:</strong> ${this.escapeHtml(lambing.father_type)} `;
                if (this.isAnimalUrl(lambing.father_url)) {
                    fatherDisplay += `<a href="${this.escapeHtml(lambing.father_url)}" class="text-decoration-none" style="color: #007bff; text-decoration: underline; font-weight: bold;">${this.escapeHtml(lambing.father_display_name || lambing.father_tag)}</a>`;
                } else {
                    fatherDisplay += `<strong>${this.escapeHtml(lambing.father_display_name || lambing.father_tag)}</strong>`;
                }
                
                content += `
                    <div class="list-group-item">
                        <div class="d-flex w-100 justify-content-between">
                            <h6 class="mb-1">
                                ${motherDisplay}
                            </h6>
                        </div>
                        <p class="mb-1">
                            ${fatherDisplay}
                        </p>
                        <small>
                            <strong>Дата случки:</strong> ${new Date(lambing.start_date).toLocaleDateString('ru-RU')}
                        </small>
                    </div>
                `;
            });
            
            content += '</div>';
        }

        // Показываем выполненную стрижку отдельно от обычных ветобработок
        if (vetData && vetData.shearing_treatments && vetData.shearing_treatments.length > 0) {
            content += this.renderEventHeading('Стрижка', 'shearing_treatments', vetData.shearing_treatments.length);
            content += '<div class="list-group mb-3" style="max-height: 300px; overflow-y: auto;">';

            vetData.shearing_treatments.forEach(vet => {
                const medicationText = (vet.medication || '').trim() || 'Не указан препарат';
                const purposeText = (vet.purpose || '').trim() || 'Не указана цель';
                content += `
                    <div class="list-group-item">
                        <div class="d-flex w-100 justify-content-between">
                            <h6 class="mb-1">
                                <a href="/animals/${this.getAnimalTypeRoute(vet.animal_type)}/${encodeURIComponent(vet.tag_number)}/info/" class="text-decoration-none">
                                    ${this.escapeHtml(vet.tag_number)}
                                </a>
                                <span class="text-muted ms-2">${this.escapeHtml(medicationText)} - ${this.escapeHtml(purposeText)}</span>
                            </h6>
                        </div>
                        <small>
                            Дата обработки: ${new Date(vet.date_of_care).toLocaleDateString('ru-RU')}
                        </small>
                    </div>
                `;
            });

            content += '</div>';
        }
        
        // Показываем ветобработки
        if (vetData && vetData.vet_treatments && vetData.vet_treatments.length > 0) {
            content += this.renderEventHeading('Ветобработки', 'vet_treatments', vetData.vet_treatments.length);
            content += '<div class="list-group mb-3" style="max-height: 300px; overflow-y: auto;">';
            
            vetData.vet_treatments.forEach(vet => {
                const medicationText = (vet.medication || '').trim() || 'Не указан препарат';
                const purposeText = (vet.purpose || '').trim() || 'Не указана цель';
                content += `
                    <div class="list-group-item">
                        <div class="d-flex w-100 justify-content-between">
                            <h6 class="mb-1">
                                <a href="/animals/${this.getAnimalTypeRoute(vet.animal_type)}/${encodeURIComponent(vet.tag_number)}/info/" class="text-decoration-none">
                                    ${this.escapeHtml(vet.tag_number)}
                                </a>
                                <span class="text-muted ms-2">${this.escapeHtml(medicationText)} - ${this.escapeHtml(purposeText)}</span>
                            </h6>
                        </div>
                        <small>
                            Срок действия: ${vet.duration_days === 0 ? 'Бессрочно' : this.escapeHtml(vet.duration_days) + ' дней'}
                            ${vet.expiry_date ? ` (до ${new Date(vet.expiry_date).toLocaleDateString('ru-RU')})` : ''}
                        </small>
                    </div>
                `;
            });
            
            content += '</div>';
        }
        
        // Показываем истекающие ветобработки
        if (vetData && vetData.vet_expiring && vetData.vet_expiring.length > 0) {
            content += this.renderEventHeading(
                'Окончание срока действия ветобработки', 'vet_expiring', vetData.vet_expiring.length
            );
            content += '<div class="list-group mb-3" style="max-height: 300px; overflow-y: auto;">';
            
            vetData.vet_expiring.forEach(vet => {
                const medicationText = (vet.medication || '').trim() || 'Не указан препарат';
                const purposeText = (vet.purpose || '').trim() || 'Не указана цель';
                content += `
                    <div class="list-group-item">
                        <div class="d-flex w-100 justify-content-between">
                            <h6 class="mb-1">
                                <a href="/animals/${this.getAnimalTypeRoute(vet.animal_type)}/${encodeURIComponent(vet.tag_number)}/info/" class="text-decoration-none">
                                    ${this.escapeHtml(vet.tag_number)}
                                </a>
                                <span class="text-muted ms-2">${this.escapeHtml(medicationText)} - ${this.escapeHtml(purposeText)}</span>
                            </h6>
                        </div>
                        <small>
                            Дата обработки: ${new Date(vet.date_of_care).toLocaleDateString('ru-RU')}
                        </small>
                    </div>
                `;
            });
            
            content += '</div>';
        }
        
        // Показываем заметки
        if (notes && notes.length > 0) {
            content += this.renderEventHeading('Заметки', 'notes', notes.length);
            content += '<div class="list-group mb-3">';
            
            notes.forEach(note => {
                content += `
                    <div class="list-group-item">
                        <div class="mb-2">${this.renderNote(note)}</div>
                    </div>
                `;
            });
            
            content += '</div>';
        }
        
        const { pending, completed } = this.splitWeighings(weighingData);
        content += this.renderWeighingSection('Невыполненные взвешивания', 'weighing', pending);
        content += this.renderWeighingSection('Выполненные взвешивания', 'weighing_completed', completed);
        
        if (!content) {
            content = '<p>Нет событий на эту дату.</p>';
        } else {
            const exportUrl = `/animals/notes/calendar-export-excel/?date=${encodeURIComponent(dateStr)}`;
            content = `
                <div class="d-flex justify-content-end mb-3">
                    <a href="${exportUrl}" class="btn btn-outline-success btn-sm btn-export">
                        Экспорт
                    </a>
                </div>
            ` + content;
        }
        
        modalBody.innerHTML = content;
        modal.show();
    }

    renderEventHeading(title, eventType, count) {
        return `
            <h6 class="calendar-event-heading">
                <span class="legend-color flex-shrink-0" style="background-color: ${this.getEventColor(eventType)};" aria-hidden="true"></span>
                <span>${this.escapeHtml(title)}:&nbsp;${count}</span>
            </h6>
        `;
    }

    renderWeighingSection(title, eventType, weighings) {
        if (!weighings.length) return '';

        const stageNames = {
            primary: 'Первичное',
            secondary: 'Вторичное',
            final: 'Заключительное',
        };
        const stages = new Map(Object.entries(stageNames).map(([type, name]) => [type, { name, rows: [] }]));
        for (const weighing of weighings) {
            if (!stages.has(weighing.weighing_type)) {
                stages.set(weighing.weighing_type, { name: weighing.weighing_type_display || 'Взвешивание', rows: [] });
            }
            stages.get(weighing.weighing_type).rows.push(weighing);
        }

        const dateLabel = value => value ? new Date(value).toLocaleDateString('ru-RU') : 'Не указана';
        const stageLists = [...stages.values()].filter(stage => stage.rows.length).map(({ name, rows }) => `
            <p class="small fw-semibold text-muted mb-1">${this.escapeHtml(name)}: ${rows.length}</p>
            <div class="list-group mb-2 overflow-auto" style="max-height: 300px;">
                ${rows.map(animal => `
                    <div class="list-group-item">
                        <a href="${this.escapeHtml(animal.url)}" class="fw-semibold">${this.escapeHtml(animal.display_name)}</a>
                        <br><small>
                            Дата рождения: ${dateLabel(animal.birth_date)}
                            <br>Плановая дата: ${dateLabel(animal.original_weighing_date)}
                            ${animal.is_completed ? `<br><strong>Выполнено:</strong> ${this.escapeHtml(animal.completed_date_display)}: ${this.escapeHtml(animal.completed_weight)} кг` : ''}
                        </small>
                    </div>
                `).join('')}
            </div>
        `).join('');

        return `
            <section class="mb-3" data-calendar-weighings="${eventType}">
                ${this.renderEventHeading(title, eventType, weighings.length)}
                ${stageLists}
            </section>
        `;
    }
    
    isAnimalUrl(url) {
        return typeof url === 'string' && /^\/animals\/(?:maker|ram|ewe|sheep)\/[^/?#\\]+\/info\/$/.test(url);
    }

    renderNote(note) {
        if (!Array.isArray(note.segments)) return this.escapeHtml(note.text ?? note.formatted_text);
        return note.segments.map(part => {
            const text = this.escapeHtml(part.text);
            if (this.isAnimalUrl(part.url)) {
                return `<a href="${this.escapeHtml(part.url)}" class="fw-bold text-primary">${text}</a>`;
            }
            if (/^#[0-9a-f]{6}$/i.test(part.color || '')) {
                return `<span class="fw-bold rounded px-1" style="border:1px solid ${part.color};background-color:${part.color}1a">${text}</span>`;
            }
            return text;
        }).join('');
    }

    escapeHtml(value) {
        const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
        return String(value ?? '').replace(/[&<>"']/g, character => entities[character]);
    }

    getAnimalTypeRoute(animalType) {
        const typeMap = {
            // Английские названия
            'Maker': 'maker',
            'Ram': 'ram', 
            'Ewe': 'ewe',
            'Sheep': 'sheep',
            // Русские названия
            'Производитель': 'maker',
            'Баран-Производитель': 'maker',
            'Баран': 'ram',
            'Баранчик': 'ram',
            'Ярка': 'ewe',
            'Овца': 'sheep',
            'Овцематка': 'sheep'
        };
        
        return Object.prototype.hasOwnProperty.call(typeMap, animalType) ? typeMap[animalType] : 'maker';
    }
    
    showLambingDetails(dateStr, lambings) {
        // Оставляем старый метод для совместимости
        this.showDayDetails(dateStr, lambings, null);
    }
}

// Инициализируем календарь после загрузки страницы
document.addEventListener('DOMContentLoaded', () => {
    // Проверяем, есть ли элементы календаря на странице
    const calendarBody = document.getElementById('calendarBody');
    const currentMonth = document.getElementById('currentMonth');
    
    if (calendarBody && currentMonth) {
        new LambingCalendar();
    } else {
        console.log('Элементы календаря не найдены на странице - календарь не инициализирован');
    }
});

