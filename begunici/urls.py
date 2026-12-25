"""
URL configuration for begunici project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/4.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.contrib import admin
from django.urls import path, include
from django.contrib.auth import views as auth_views
from django.views.generic import RedirectView
from .views import index, internal_login  # Импортируем view для главной страницы
from begunici.app_types.veterinary.vet_views import places_map, barn_calculator_page
from begunici.app_types.animals.views_admin import admin_panel, admin_logs_api  # Импортируем admin views
from begunici.app_types.animals.views_scanner import (
    programmer_archive_page,
    programmer_convert_api,
    programmer_finish_api,
    programmer_prepare_api,
    scanner_export_excel,
    scanner_page,
)
from begunici.app_types.animals.scanner_workstations import (
    scanner_agent_finish,
    scanner_agent_install,
    scanner_agent_instance,
    scanner_agent_poll,
    scanner_agent_register,
    scanner_read_api,
    scanner_read_status,
)
from begunici.app_types.animals.programmer_bridge import (
    programmer_bridge_start,
    programmer_bridge_status,
    programmer_v1_finish,
    programmer_v1_poll,
)

urlpatterns = [
    # CLINICAL BRIDGE: самостоятельный журнал, до общего animals router.
    path("animals/treatment/", include("begunici.app_types.clinical.urls")),
    path("animals/1c/", include("begunici.app_types.one_c.urls")),
    # CATALOG BRIDGE: общие справочники, доступные из технической информации.
    path("catalog/", include("begunici.app_types.inventory.catalog_urls")),
    # FEED BRIDGE: приход и расход кормов не меняют учёт животных и продукции.
    path("inventory/feeds/", include("begunici.app_types.feed_inventory.urls")),
    # INVENTORY BRIDGE: все сценарии склада принадлежат отдельному приложению.
    path("inventory/", include("begunici.app_types.inventory.urls")),
    path("admin/", admin.site.urls),  # Панель администратора Django
    # VET BRIDGE: самостоятельный склад препаратов, без зависимости от кормов.
    path("inventory/vet/", include("begunici.app_types.vet_inventory.urls")),
    path("", index, name="index"),  # Главная страница
    path("places/map/", places_map, name="places_map"),  # Карта овчарен
    path("places/map/kalkulyator/", barn_calculator_page, name="barn_calculator"),
    path("login/", internal_login, name="login"),  # Вход во внутреннюю часть
    path("login", RedirectView.as_view(url="/login/", permanent=False)),  # Поддержка /login без слеша
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),  # Выход
    path("accounts/login/", RedirectView.as_view(url="/login/", permanent=False)),  # Старый URL логина
    # Панель администратора для логов
    path("admin-panel/", admin_panel, name="admin_panel"),  # Панель администратора
    path("admin-panel/logs/api/", admin_logs_api, name="admin_logs_api"),  # API для логов
    path("scanner/", scanner_page, name="scanner"),  # Страница сканера
    path("scanner/programmer/", scanner_page, {"programmer": True}, name="programmer"),
    path("scanner/programmer/convert/", programmer_convert_api, name="programmer_convert_api"),
    path("scanner/programmer/history/", programmer_archive_page, name="programmer_archive"),
    path("scanner/programmer/prepare/", programmer_prepare_api, name="programmer_prepare_api"),
    path("scanner/programmer/operations/<int:operation_id>/finish/", programmer_finish_api, name="programmer_finish_api"),
    path("scanner/programmer/bridge/start/<str:action>/", programmer_bridge_start, name="programmer_bridge_start"),
    path("scanner/programmer/bridge/results/<uuid:batch>/", programmer_bridge_status, name="programmer_bridge_status"),
    path("scanner/read/api/", scanner_read_api, name="scanner_read_api"),  # Чтение данных сканера
    path("scanner/read/<uuid:request_id>/", scanner_read_status, name="scanner_read_status"),
    path("scanner/setup/download/", scanner_agent_install, name="scanner_agent_install"),
    path("api/scanner/v1/instance/", scanner_agent_instance, name="scanner_agent_instance"),
    path("api/scanner/v1/register/", scanner_agent_register, name="scanner_agent_register"),
    path("api/scanner/v1/poll/", scanner_agent_poll, name="scanner_agent_poll"),
    path("api/scanner/v1/results/<uuid:request_id>/", scanner_agent_finish, name="scanner_agent_finish"),
    path("api/scanner/v1/programmer/poll/", programmer_v1_poll, name="programmer_v1_poll"),
    path("api/scanner/v1/programmer/results/<uuid:job_id>/", programmer_v1_finish, name="programmer_v1_finish"),
    path("scanner/export/", scanner_export_excel, name="scanner_export_excel"),  # Экспорт данных сканера
    path(
        "site/",
        include(("begunici.app_types.public_site.urls", "public_site"), namespace="public_site"),
    ),  # Публичный сайт
    path(
        "veterinary/",
        include(
            ("begunici.app_types.veterinary.vet_urls", "veterinary"),
            namespace="veterinary",
        ),
    ),  # Подключаем urls для veterinary с namespace
    path(
        "animals/",
        include(("begunici.app_types.animals.urls", "animals"), namespace="animals"),
    ),  # Подключаем urls для animals с namespace
    path(
        "api/scales/v1/",
        include(
            (
                "begunici.app_types.animals.scales_api_urls",
                "scales_api",
            ),
            namespace="scales_api",
        ),
    ),
]
