import hashlib
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event, Thread
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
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


class ConnectionFailure(ScannerError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def server_origin(value, *, allow_lan_name=False):
    if not isinstance(value, str):
        raise ScannerError("В установочном файле не указан адрес сервера.")
    try:
        url = urlsplit(value)
        port = url.port
        if (not url.hostname or port == 0 or url.path not in ("", "/") or url.query or url.fragment
                or not re.fullmatch(r"(?:[a-zA-Z0-9._-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?", url.netloc)):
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
        if ip is None and allow_lan_name:
            return origin, True
        if isinstance(ip, ipaddress.IPv4Address) and any(ip in network for network in PRIVATE_IPV4):
            return origin, True
    raise ScannerError("Вне локальной сети откройте учёт по HTTPS.")


def _http_target(origin):
    """Resolve a LAN name once and connect to the checked address, not a proxy."""
    url = urlsplit(origin)
    if url.scheme != "http" or url.hostname in ("localhost", "127.0.0.1", "::1"):
        return origin
    try:
        ipaddress.ip_address(url.hostname)
        return origin
    except ValueError:
        pass
    try:
        addresses = socket.getaddrinfo(url.hostname, url.port or 80, socket.AF_INET, socket.SOCK_STREAM)
    except OSError as exc:
        raise ConnectionFailure("Не найден адрес сервера. Проверьте сеть.") from exc
    for *_, (address, port) in addresses:
        if any(ipaddress.ip_address(address) in network for network in PRIVATE_IPV4):
            return f"http://{address}:{port}"
    raise ConnectionFailure("Адрес не в локальной сети. Откройте учёт по HTTPS.")


def _post(server, route, payload, token=None, *, target=None, timeout=8):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handlers = [NoRedirect()]
    if server.startswith("http://"):
        handlers.append(ProxyHandler({}))
        headers["Host"] = urlsplit(server).netloc
    request = Request((target or server) + API_PREFIX + route, body, headers, method="POST")
    try:
        with build_opener(*handlers).open(request, timeout=timeout) as response:
            if response.status == 204:
                return None
            data = json.loads(response.read(8192))
            if not isinstance(data, dict):
                raise ValueError
            return data
    except HTTPError as exc:
        try:
            message = json.loads(exc.read(8192)).get("error")
        except (ValueError, AttributeError):
            message = None
        if 300 <= exc.code < 400:
            raise ConnectionFailure("Сервер перенаправляет запросы. Проверьте адрес учёта.") from exc
        if exc.code >= 500 or exc.code == 404:
            raise ConnectionFailure(f"Сервис недоступен. Ошибка {exc.code}.") from exc
        if not isinstance(message, str) or len(message) > 120 or "\n" in message:
            message = None
        raise AgentHttpError(exc.code, message or f"Сервер отклонил запрос. Ошибка {exc.code}.") from exc
    except (OSError, HTTPException) as exc:
        if isinstance(getattr(exc, "reason", exc), ssl.SSLCertVerificationError):
            raise ScannerError("Сертификат сервера недействителен. Проверьте дату и адрес сайта.") from exc
        raise ConnectionFailure("Нет связи с сервером учёта. Проверьте сеть.") from exc
    except ValueError as exc:
        raise ConnectionFailure("Сервер не ответил на запрос службы. Проверьте доступ к учёту.") from exc


class ServiceConnection:
    def __init__(self, settings):
        self.instance = settings.get("instance")
        aliases = settings.get("alternates", [])
        if (not isinstance(self.instance, str) or not re.fullmatch(r"[\w-]{43}", self.instance, re.ASCII)
                or not isinstance(aliases, list) or len(aliases) > 2):
            raise ScannerError("Ошибка в установщике. Скачайте его заново.")
        self.servers = []
        rejected = None
        for value in [settings.get("server"), *aliases]:
            # A bad address must not disable the other routes. TLS verification
            # happens later and must still fail closed.
            try:
                origin, private_http = server_origin(value, allow_lan_name=True)
                if private_http and settings.get("private_http") is not True:
                    raise ScannerError("Подключение по локальной сети не подтверждено.")
            except ScannerError as exc:
                rejected = rejected or str(exc)
                continue
            if origin not in self.servers:
                self.servers.append(origin)
        if not self.servers:
            raise ScannerError(rejected)
        self.active = None

    def __str__(self):
        return self.active[0] if self.active else self.servers[0]

    def connect(self):
        failure = None
        for server in self.servers:
            try:
                target = _http_target(server)
                info = _post(server, "instance/", {}, target=target, timeout=3)
                if not info or info.get("instance") != self.instance:
                    raise ConnectionFailure("По этому адресу другой сервер. Проверьте сеть.")
            except (ConnectionFailure, AgentHttpError) as exc:
                failure = failure or exc
                continue
            self.active = (server, target)
            return
        raise failure

    def post(self, route, payload, token):
        if self.active is None:
            self.connect()
        server, target = self.active
        try:
            return _post(server, route, payload, token, target=target)
        except ConnectionFailure:
            # Do not replay a possibly accepted registration or device job.
            self.active = None
            self.servers.remove(server)
            self.servers.append(server)
            raise


def api_post(server, route, payload, token=None):
    if isinstance(server, ServiceConnection):
        return server.post(route, payload, token)
    return _post(server, route, payload, token)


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


def _connection(settings):
    if "instance" in settings:
        return ServiceConnection(settings)
    # Previously installed services had only a single server address.
    server, private_http = server_origin(settings.get("server"))
    if private_http and settings.get("private_http") is not True:
        raise ScannerError("Для работы по HTTP нужна установка из доверенной локальной сети.")
    return server


def read_service_config(filename):
    settings = _read_config(Path(filename))
    server = _connection(settings)
    token = settings.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ScannerError("Нет учётных данных службы. Запустите установщик заново.")
    return server, token


def provision_service(setup_path, config_path):
    setup = _read_config(Path(setup_path))
    server = _connection(setup)
    result = api_post(server, "register/", {"install": setup.get("install")})
    token = result.get("token") if isinstance(result, dict) else None
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ScannerError("Сервер не подтвердил установку служб.")
    config = {k: setup[k] for k in ("server", "private_http", "instance", "alternates") if k in setup}
    if isinstance(server, ServiceConnection):
        selected = server.active[0]
        config.update(server=selected, alternates=[s for s in server.servers if s != selected])
    config["token"] = token
    Path(config_path).write_text(json.dumps(config), encoding="utf-8")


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
                raise ScannerError(f"{exc} Скачайте установщик заново.") from exc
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
    except ScannerError as exc:
        print(exc, flush=True)
        return 1
    except (OSError, EOFError) as exc:
        message = "Не удалось сохранить подключение. Проверьте права на запись."
        print(message if "--provision" in sys.argv else exc, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
