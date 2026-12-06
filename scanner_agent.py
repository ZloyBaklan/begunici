import hashlib
import ipaddress
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Thread
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


VID = 0x28E9
PID = 0x028B
REPORT_OUT = 0x03
MAX_HISTORY_RECORDS = 256
DIGITAL_CHIP_RE = re.compile(r"^\d{15}$")
API_PREFIX = "/api/scanner/v1/"
PRIVATE_IPV4 = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
SETUP_FILE = Path(__file__).with_name("scanner_agent_setup.json")


class ScannerError(RuntimeError):
    pass


@dataclass(frozen=True)
class ScannerHistoryRecord:
    index: int
    chip: str
    scanner_timestamp: str


def hx(data):
    return " ".join(f"{byte:02X}" for byte in data)


def load_hid_module():
    try:
        import hid
    except ImportError as exc:
        raise ScannerError(
            "Библиотека hidapi не установлена в Python, где запущен scanner_agent.py."
        ) from exc
    return hid


def find_mi03_device_path(hid):
    for device_info in hid.enumerate(VID, PID):
        path = device_info.get("path")
        if isinstance(path, str):
            path_bytes = path.encode(errors="ignore")
        else:
            path_bytes = path or b""

        if b"MI_03" in path_bytes.upper():
            return path
    return None


def receive(dev, timeout=0.8):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            data = dev.read(64)
        except Exception as exc:
            raise ScannerError(f"Ошибка чтения данных со сканера: {exc}") from exc

        if data:
            return bytes(data)

        time.sleep(0.002)

    return None


def read_record(dev, index):
    packet = bytearray(64)
    packet[0] = REPORT_OUT
    packet[1] = 0x02
    packet[2] = 0x02
    packet[3] = 0x00
    packet[4] = index

    try:
        dev.write(list(packet))
    except Exception as exc:
        raise ScannerError(f"Ошибка отправки запроса сканеру: {exc}") from exc

    return receive(dev)


def parse_history_record(rx, index):
    if not rx:
        return None

    if len(rx) < 3:
        raise ValueError(f"Слишком короткий ответ сканера: {hx(rx)}")
    if rx[0] != 0x04:
        raise ValueError(f"Неожиданный report ID: {rx[0]:02X}")
    if rx[1] != 0x02:
        raise ValueError(f"Неожиданная команда: {rx[1]:02X}")

    payload_len = rx[2]
    payload = rx[3:3 + payload_len]
    if payload_len != 46:
        raise ValueError(f"Неожиданная длина payload: {payload_len}")
    if len(payload) != payload_len:
        raise ValueError("Ответ сканера обрезан")

    chip = payload[3:18].decode("ascii", errors="strict")
    timestamp = payload[19:38].decode("ascii", errors="strict")

    if not DIGITAL_CHIP_RE.fullmatch(chip):
        raise ValueError(f"Некорректный номер чипа: {chip!r}")

    datetime.strptime(timestamp, "%Y/%m/%d %H:%M:%S")
    return ScannerHistoryRecord(index=index, chip=chip, scanner_timestamp=timestamp)


def read_scanner_history(max_records=MAX_HISTORY_RECORDS):
    hid = load_hid_module()
    path = find_mi03_device_path(hid)
    if path is None:
        raise ScannerError(
            "Сканер DEJ-380 не найден в Windows. Проверьте подключение устройства."
        )

    dev = hid.device()
    records = []
    warnings = []
    deadline = time.monotonic() + 70

    try:
        dev.open_path(path)
        dev.set_nonblocking(True)

        for index in range(max_records):
            if time.monotonic() >= deadline:
                raise ScannerError("Сканер слишком долго отвечает. Подключите его заново и повторите чтение.")
            rx = read_record(dev, index)
            if not rx:
                break
            if b"ERRoR" in rx:
                break

            try:
                record = parse_history_record(rx, index)
            except Exception as exc:
                warnings.append(f"Запись #{index + 1} пропущена: {exc}")
                time.sleep(0.05)
                continue

            if record:
                records.append(record)
            time.sleep(0.05)
    finally:
        try:
            dev.close()
        except Exception:
            pass

    return records, warnings


class AgentHttpError(ScannerError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def server_origin(value):
    if not isinstance(value, str):
        raise ScannerError("В установочном файле не указан адрес сервера.")
    try:
        url = urlsplit(value)
        port = url.port
        if not url.hostname or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment:
            raise ValueError
    except ValueError as exc:
        raise ScannerError("В установочном файле задан некорректный адрес сервера.") from exc
    host = url.hostname
    address = f"[{host}]" if ":" in host else host
    origin = f"{url.scheme}://{address}" + (f":{port}" if port is not None else "")
    if url.scheme == "https":
        return origin, False
    if url.scheme == "http":
        if host == "localhost":
            return origin, False
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip and ip.is_loopback:
            return origin, False
        if isinstance(ip, ipaddress.IPv4Address) and any(ip in network for network in PRIVATE_IPV4):
            return origin, True
    raise ScannerError("Откройте учёт по HTTPS или по локальному IP-адресу сервера и скачайте архив заново.")


def api_post(server, route, payload, token=None):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(server + API_PREFIX + route, body, headers, method="POST")
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            return None if response.status == 204 else json.loads(response.read(8192))
    except HTTPError as exc:
        try:
            message = json.loads(exc.read(8192)).get("error")
        except (ValueError, AttributeError):
            message = None
        raise AgentHttpError(exc.code, message or f"Сервер вернул HTTP {exc.code}.") from exc
    except (URLError, TimeoutError, ValueError) as exc:
        raise ScannerError("Нет связи с сервером учёта. Проверьте сеть и адрес сервера.") from exc


def _read_config(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def load_connection(setup_file=SETUP_FILE):
    setup = _read_config(setup_file)
    install = setup.get("install")
    if not isinstance(install, str) or not install:
        raise ScannerError("Скачайте архив помощника из учёта и распакуйте все файлы в одну папку.")
    server, private_http = server_origin(setup.get("server"))
    local_app = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Begunici" / "Scanner"
    local_app.mkdir(parents=True, exist_ok=True)
    config = local_app / (hashlib.sha256(server.encode()).hexdigest()[:20] + ".json")
    install_digest = hashlib.sha256(install.encode()).hexdigest()
    saved = _read_config(config)
    if saved.get("install_digest") == install_digest and isinstance(saved.get("token"), str):
        return server, saved["token"]

    if private_http:
        print(f"Сервер {server} использует HTTP без шифрования. Продолжайте только в доверенной локальной сети.")
        if input("Продолжить? [y/N]: ").strip().lower() not in ("y", "yes", "д", "да"):
            raise ScannerError("Подключение отменено.")
    result = api_post(server, "register/", {"install": install})
    token = result.get("token") if isinstance(result, dict) else None
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ScannerError("Сервер не подтвердил установку помощника.")
    with NamedTemporaryFile("w", dir=local_app, encoding="utf-8", delete=False) as handle:
        json.dump({"install_digest": install_digest, "token": token}, handle)
        temp_config = Path(handle.name)
    temp_config.replace(config)
    return server, token


def read_service_config(filename):
    settings = _read_config(Path(filename))
    server, private_http = server_origin(settings.get("server"))
    if private_http and settings.get("private_http") is not True:
        raise ScannerError("Для работы по HTTP нужна установка из доверенной локальной сети.")
    token = settings.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ScannerError("Нет учётных данных службы. Запустите установщик заново.")
    return server, token


def provision_service(setup_path, config_path):
    setup = _read_config(Path(setup_path))
    server, private_http = server_origin(setup.get("server"))
    if private_http and setup.get("private_http") is not True:
        raise ScannerError("Подключение без шифрования не подтверждено.")
    result = api_post(server, "register/", {"install": setup.get("install")})
    token = result.get("token") if isinstance(result, dict) else None
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ScannerError("Сервер не подтвердил установку служб.")
    Path(config_path).write_text(json.dumps({"server": server, "private_http": private_http, "token": token}), encoding="utf-8")


def _read_job():
    try:
        records, warnings = read_scanner_history()
    except ScannerError as exc:
        return {"error": str(exc)}
    except OSError:
        return {"error": "Не удалось открыть сканер. Проверьте USB-подключение."}
    return {"records": [asdict(record) for record in records], "warnings": warnings}


def wait_for_service_stop():
    stopping = Event()

    def watch():
        try:
            sys.stdin.readline()
        finally:
            stopping.set()

    Thread(target=watch, daemon=True).start()
    return stopping


def run_agent(server, token, stopping=None):
    hid = load_hid_module()
    last_message = None
    pending = None
    while stopping is None or not stopping.is_set():
        try:
            if pending is None:
                connected = find_mi03_device_path(hid) is not None
                job = api_post(server, "poll/", {"connected": connected}, token)
                message = "Сканер подключён. Можно читать из учёта." if connected else "Ожидаю сканер по USB."
                if message != last_message:
                    print(message, flush=True)
                    last_message = message
                if isinstance(job, dict) and job.get("request_id") and (stopping is None or not stopping.is_set()):
                    route = f"results/{UUID(job['request_id'])}/"
                    pending = (route, _read_job())
            if pending is not None:
                api_post(server, pending[0], pending[1], token)
                pending = None
        except AgentHttpError as exc:
            if exc.status in (401, 403, 404) or 300 <= exc.status < 400:
                raise ScannerError(f"{exc} Откройте страницу учёта и скачайте актуальный архив помощника.") from exc
            if pending and exc.status in (400, 409):
                pending = None
            message = str(exc)
            if message != last_message:
                print(message, flush=True)
                last_message = message
        except (ScannerError, OSError) as exc:
            message = str(exc)
            if message != last_message:
                print(message, flush=True)
                last_message = message
        if stopping is None:
            time.sleep(2)
        else:
            stopping.wait(2)


def main():
    try:
        stopping = None
        if len(sys.argv) == 4 and sys.argv[1] == "--provision":
            provision_service(sys.argv[2], sys.argv[3])
            return 0
        if len(sys.argv) == 3 and sys.argv[1] == "--service":
            server, token = read_service_config(sys.argv[2])
            stopping = wait_for_service_stop()
        else:
            server, token = load_connection()
        print(f"Помощник сканера подключается к {server}", flush=True)
        run_agent(server, token, stopping)
    except KeyboardInterrupt:
        return 0
    except (ScannerError, OSError, EOFError) as exc:
        print(exc, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
