from datetime import datetime, timedelta
from io import StringIO

from django.core.management import call_command

from .management.commands._sql_backup import ENCRYPTED_NAME, available, backup_root
from .operation_errors import internal_error


class BackupManager:
    def _create(self, automatic):
        label = "Автобэкап" if automatic else "Бэкап"
        try:
            out = StringIO()
            call_command("create_backup", auto=automatic, stdout=out)
            if "Backup created successfully:" in out.getvalue():
                return True, f"{label} успешно создан"
            return False, f"{label} не создан"
        except Exception as exc:
            reference = internal_error(exc, __name__)["event_id"]
            return False, f"{label} не создан. Код события {reference}"

    def create_manual_backup(self):
        return self._create(False)

    def create_auto_backup(self):
        return self._create(True)

    def _files(self):
        # No writes at module import time, including in read-only web workers.
        try:
            return available(backup_root())
        except FileNotFoundError:
            return []

    def get_last_backup_info(self):
        files = self._files()
        if not files:
            return None
        path, info = files[0]
        return {
            "filename": path.name,
            "type": "Автоматический" if path.name.startswith("auto_backup_") else "Ручной",
            "date": datetime.fromtimestamp(info.st_ctime).strftime("%d.%m.%Y %H:%M"),
            "size": self._format_file_size(info.st_size),
            "encrypted": bool(ENCRYPTED_NAME.fullmatch(path.name)),
        }

    def should_create_auto_backup(self):
        # Legacy plaintext files must not defer the first encrypted backup.
        for path, info in self._files():
            if path.name.startswith("auto_backup_") and ENCRYPTED_NAME.fullmatch(path.name):
                return datetime.now() - datetime.fromtimestamp(info.st_ctime) >= timedelta(days=3)
        return True

    def _format_file_size(self, size_bytes):
        if size_bytes < 1024:
            return f"{size_bytes} B"
        if size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        return f"{size_bytes / (1024 * 1024):.1f} MB"


backup_manager = BackupManager()
