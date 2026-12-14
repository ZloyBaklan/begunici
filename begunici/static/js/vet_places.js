import { apiRequest } from "./utils.js";

// Переменные для пагинации
let currentPage = 1;
const pageSize = 10;

// Получаем права пользователя из глобальной переменной
function getUserPermissions() {
    return window.userPermissions || {
        can_delete_vet_data: true
    };
}

document.addEventListener('DOMContentLoaded', function () {
    fetchPlaces();  // Загружаем список овчарен при загрузке страницы
    
    const createPlaceButton = document.querySelector('#add-place-button');
    if (createPlaceButton) {
        // Назначаем событие для создания/обновления овчарни
        createPlaceButton.onclick = handleCreateOrUpdatePlace;
    }

    // Добавляем обработчики для поиска по номерам
    const searchBarnInput = document.getElementById('search-barn');
    const searchSectionInput = document.getElementById('search-section');
    
    if (searchBarnInput) {
        searchBarnInput.addEventListener('input', function() {
            performPlaceSearch();
        });
    }
    
    if (searchSectionInput) {
        searchSectionInput.addEventListener('input', function() {
            performPlaceSearch();
        });
    }
});

// Функция, которая переключается между созданием и обновлением
function handleCreateOrUpdatePlace() {
    const createPlaceButton = document.getElementById('add-place-button');
    const placeId = createPlaceButton.getAttribute('data-id');
    if (placeId) {
        updatePlace(placeId);  // Если есть data-id, выполняем обновление
    } else {
        createPlace();  // Иначе создаем новую овчарню
    }
}

// Функция отмены редактирования
function cancelEdit() {
    document.getElementById('create-place-form').reset();
    resetButton();
    document.getElementById('form-title').textContent = 'Создать овчарню';
    document.getElementById('cancel-edit-button').style.display = 'none';
}
window.cancelEdit = cancelEdit; // Делаем функцию глобальной

// Функция создания овчарни через API
async function createPlace() {
    const barnNumber = document.getElementById('place-sheepfold-barn').value;
    const sectionNumber = document.getElementById('place-sheepfold-section').value;

    if (!barnNumber || !sectionNumber) {
        alert('Пожалуйста, введите номер овчарни и отсека');
        return;
    }

    // Формируем название в формате "Овчарня X Отсек Y"
    const placeSheepfold = `Овчарня ${barnNumber} Отсек ${sectionNumber}`;

    const data = {
        sheepfold: placeSheepfold
    };

    console.log('Creating place with data:', data);

    try {
        await apiRequest('/veterinary/api/place/', 'POST', data);
        showMessage('Овчарня успешно создана', 'success');
        
        // Очищаем поля формы
        document.getElementById('place-sheepfold-barn').value = '';
        document.getElementById('place-sheepfold-section').value = '';
        
        fetchPlaces(currentPage);  // Обновляем текущую страницу
        resetButton();  // Сбрасываем состояние кнопки на "Создать"
    } catch (error) {
        console.error('Ошибка:', error);
        showMessage(`Произошла ошибка при создании овчарни: ${error.message}`, 'danger');
    }
}

// Функция для поиска овчарен по номерам
function performPlaceSearch() {
    const barnNumber = document.getElementById('search-barn').value;
    const sectionNumber = document.getElementById('search-section').value;
    
    currentPage = 1; // Сбрасываем на первую страницу при поиске
    fetchPlaces(1, barnNumber, sectionNumber);
}
window.performPlaceSearch = performPlaceSearch; // Делаем функцию глобальной

// Функция для загрузки списка овчарен
let listRequest = 0;

async function fetchPlaces(page = 1, searchBarn = document.getElementById("search-barn")?.value || "", searchSection = document.getElementById("search-section")?.value || "") {
    const request = ++listRequest;
    try {
        const params = new URLSearchParams({page, page_size: pageSize});
        if (searchBarn.trim()) params.set("barn", searchBarn.trim());
        if (searchSection.trim()) params.set("section", searchSection.trim());
        const response = await apiRequest(`/veterinary/api/place/?${params}`)
            .finally(globalThis.serviceLoading?.begin('#place-list'));
        if (request !== listRequest) return;
        if (page === 'last') page = Math.max(1, Math.ceil(response.count / pageSize));
        const startIndex = (page - 1) * pageSize;
        const paginatedPlaces = response.results;
        currentPage = page;

        const placeTable = document.getElementById('place-list');
        placeTable.innerHTML = '';  // Очищаем старый список

        if (paginatedPlaces && paginatedPlaces.length > 0) {
            paginatedPlaces.forEach((place, index) => {
                const row = document.createElement('tr');
                
                // Создаем кнопки действий с проверкой прав
                const permissions = getUserPermissions();
                let actionsHtml = `
                    <div class="btn-group btn-group-sm" role="group">
                        <button class="btn btn-outline-primary edit-place-btn" data-id="${place.id}">Редактировать</button>`;
                
                if (permissions.can_delete_vet_data) {
                    actionsHtml += `
                        <button class="btn btn-outline-danger delete-place-btn" data-id="${place.id}">Удалить</button>`;
                }
                
                actionsHtml += `</div>`;
                
                // Вычисляем номер записи с учетом пагинации
                const recordNumber = startIndex + index + 1;
                
                row.insertCell().textContent = recordNumber;
                row.insertCell().textContent = place.sheepfold;
                row.insertCell().innerHTML = actionsHtml;
                
                // Добавляем обработчики событий
                row.querySelector('.edit-place-btn').addEventListener('click', () => editPlace(place.id));
                
                const deleteBtn = row.querySelector('.delete-place-btn');
                if (deleteBtn) {
                    deleteBtn.addEventListener('click', () => deletePlace(place.id));
                }
                
                placeTable.appendChild(row);
            });
        } else {
            placeTable.innerHTML = '<tr><td colspan="3" class="text-center">Овчарни не найдены</td></tr>';
        }
        
        // Обновляем пагинацию для отфильтрованных данных
        updatePlacesPagination(response.count, page, searchBarn, searchSection);
    } catch (error) {
        if (request !== listRequest) return;
        if (error.status === 404 && page > 1) return fetchPlaces('last', searchBarn, searchSection);
        document.getElementById('pagination').replaceChildren();
        console.error('Ошибка при загрузке овчарен:', error);
        const placeTable = document.getElementById('place-list');
        placeTable.innerHTML = '<tr><td colspan="3" class="text-center text-danger">Ошибка загрузки данных</td></tr>';
    }
}

// Функция удаления овчарни
async function deletePlace(placeId) {
        const confirmDelete = confirm('Вы уверены, что хотите удалить эту овчарню?');
    if (!confirmDelete) return;

    try {
        await apiRequest(`/veterinary/api/place/${placeId}/`, 'DELETE');
        showMessage('Овчарня успешно удалена', 'success');
        fetchPlaces(currentPage);  // Обновляем текущую страницу
    } catch (error) {
        console.error('Ошибка при удалении овчарни:', error);
        showMessage(`Ошибка при удалении овчарни: ${error.message}`, 'danger');
    }
}

// Функция для редактирования овчарни
async function editPlace(placeId) {
    try {
        const place = await apiRequest(`/veterinary/api/place/${placeId}/`);

        // Парсим название овчарни для извлечения номеров
        const match = place.sheepfold.match(/Овчарня (\d+) Отсек (\d+)/);
        if (match) {
            document.getElementById('place-sheepfold-barn').value = match[1];
            document.getElementById('place-sheepfold-section').value = match[2];
        } else {
            // Если формат не соответствует, показываем как есть
            document.getElementById('place-sheepfold-barn').value = '';
            document.getElementById('place-sheepfold-section').value = '';
            alert('Неизвестный формат названия овчарни. Введите номера заново.');
        }
        
        const createPlaceButton = document.getElementById('add-place-button');
        createPlaceButton.innerText = 'Сохранить изменения';
        createPlaceButton.setAttribute('data-id', placeId);
        
        document.getElementById('form-title').textContent = 'Редактировать овчарню';
        document.getElementById('cancel-edit-button').style.display = 'block';
    } catch (error) {
        console.error('Ошибка при редактировании овчарни:', error);
        showMessage(`Ошибка при загрузке данных овчарни: ${error.message}`, 'danger');
    }
}

// Функция для обновления овчарни
async function updatePlace(placeId) {
    const barnNumber = document.getElementById('place-sheepfold-barn').value;
    const sectionNumber = document.getElementById('place-sheepfold-section').value;

    if (!barnNumber || !sectionNumber) {
        alert('Пожалуйста, введите номер овчарни и отсека');
        return;
    }

    // Формируем название в формате "Овчарня X Отсек Y"
    const placeSheepfold = `Овчарня ${barnNumber} Отсек ${sectionNumber}`;

    const data = {
        sheepfold: placeSheepfold
    };

    try {
        await apiRequest(`/veterinary/api/place/${placeId}/`, 'PUT', data);
        showMessage('Овчарня успешно обновлена', 'success');
        resetButton();  // Сбрасываем состояние кнопки на "Создать"
        cancelEdit();
        fetchPlaces(currentPage);  // Обновляем текущую страницу
    } catch (error) {
        console.error('Ошибка при обновлении овчарни:', error);
        showMessage(`Произошла ошибка при обновлении овчарни: ${error.message}`, 'danger');
    }
}

// Функция обновления пагинации


// Функция обновления пагинации для локальной фильтрации
function updatePlacesPagination(totalItems, currentPage, searchBarn, searchSection) {
    renderServicePager(document.getElementById('pagination'), {
        page: currentPage, total: totalItems, pageSize,
        onPage: page => fetchPlaces(page, searchBarn, searchSection),
    });
}

// Функция для сброса кнопки в режим создания
function resetButton() {
    const createPlaceButton = document.getElementById('add-place-button');
    createPlaceButton.innerText = 'Создать овчарню';
    createPlaceButton.removeAttribute('data-id');
    createPlaceButton.onclick = handleCreateOrUpdatePlace;  // Назначаем обработчик для создания/обновления
    
    // Очищаем поля формы
    document.getElementById('place-sheepfold-barn').value = '';
    document.getElementById('place-sheepfold-section').value = '';
}

// Функция для отображения сообщений
function showMessage(message, type) {
    const messageDiv = document.getElementById('place-message');
    messageDiv.className = `alert alert-${type}`;
    messageDiv.textContent = message;
    messageDiv.style.display = 'block';
    
    // Автоматически скрываем сообщение через 5 секунд
    setTimeout(() => {
        messageDiv.style.display = 'none';
    }, 5000);
}

// Делаем функцию глобальной для использования в HTML
window.handleCreateOrUpdatePlace = handleCreateOrUpdatePlace;
