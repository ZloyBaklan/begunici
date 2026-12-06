import re
import sys
import time
from uuid import UUID, uuid4

from scanner_agent import AgentHttpError, ScannerError, api_post, read_service_config, wait_for_service_stop


IDENTITY = b"C51-EM4095-EM4305-Reader"
PORT = re.compile(r"COM[1-9][0-9]{0,3}\Z")


def xor(data):
    checksum = 0
    for value in data:
        checksum ^= value
    return checksum


def encode_command(group, command, args):
    body = bytes([group, command, *args])
    content = bytes([0, len(body) + 1]) + body + bytes([xor(body)])
    return b"\xaa\xdd" + content.replace(b"\xaa", b"\xaa\x00")


def invoke(serial, group, command, args=()):
    serial.reset_input_buffer()
    serial.write(encode_command(group, command, args))
    deadline = time.monotonic() + 0.9
    frame = bytearray()
    header = 0
    expected = 0
    escaped = False
    while time.monotonic() < deadline:
        chunk = serial.read(1)
        if not chunk:
            continue
        value = chunk[0]
        if header < 2:
            header = 2 if header == 1 and value == 0xDD else int(value == 0xAA)
            continue
        if escaped:
            if value != 0:
                raise ScannerError("Некорректный ответ C51.")
            value = 0xAA
            escaped = False
        elif value == 0xAA:
            escaped = True
            continue
        frame.append(value)
        if len(frame) == 2:
            expected = int.from_bytes(frame, "big") + 2
            if not 6 <= expected <= 66:
                raise ScannerError("Некорректная длина ответа C51.")
        if len(frame) == expected:
            if frame[2:4] != bytes([group, command]) or xor(frame[2:]):
                raise ScannerError("C51 вернул ответ на другую команду или повреждённые данные.")
            return {"status": frame[4], "data": list(frame[5:-1])}
    raise ScannerError("Программатор C51 не ответил.")


def valid_command(group, command, args):
    if not isinstance(args, list) or not all(type(item) is int and 0 <= item < 256 for item in [group, command, *args]):
        return False
    key = group, command
    return (
        (key in ((1, 2), (1, 11)) and not args)
        or (key == (1, 3) and args == [20])
        or (key == (1, 4) and args in ([0], [1], [2]))
        or (key == (3, 1) and len(args) == 5 and 5 <= args[0] <= 8)
        or (key == (3, 2) and len(args) == 1 and args[0] in (0, 1, 4, 5, 6, 7, 8, 14, 15))
        or (key == (3, 6) and args in ([0], [2]))
    )


class Programmer:
    def __init__(self):
        self.serial = None
        self.session = None
        self.last = 0

    @staticmethod
    def ports():
        from serial.tools.list_ports import comports

        return sorted({info.device.upper() for info in comports() if PORT.fullmatch(info.device.upper())})

    @staticmethod
    def open_port(port):
        import serial

        device = serial.Serial(port, baudrate=38400, timeout=0.085, write_timeout=0.9)
        try:
            device.dtr, device.rts = True, True
            time.sleep(0.5)
            identity = invoke(device, 1, 2)
            if identity["status"] != 0 or bytes(identity["data"]) != IDENTITY:
                raise ScannerError("Устройство не подтвердило модель C51.")
            return device
        except Exception:
            device.close()
            raise

    def close(self):
        if self.serial is None:
            return
        try:
            for group, command, args in ((3, 6, [0]), (1, 4, [1])):
                try:
                    invoke(self.serial, group, command, args)
                except (ScannerError, OSError):
                    pass
        finally:
            self.serial.close()
            self.serial = self.session = None

    def dispatch(self, action, data):
        try:
            return self.handle(action, data)
        except (ScannerError, OSError) as exc:
            return 502, {"error": str(exc)}

    def handle(self, action, data):
        if action in ("ports", "open"):
            if self.serial is not None:
                return 409, {"error": "Программатор уже работает."}
            available = self.ports()
            port = data.get("port")
            if action == "ports":
                found = []
                for candidate in ([port] if port in available else ([] if port else available[:8])):
                    try:
                        device = self.open_port(candidate)
                    except (ScannerError, OSError):
                        continue
                    device.close()
                    found.append(candidate)
                return 200, {"ports": found}
            if port not in available:
                return 404, {"error": "Указанный COM-порт не найден."}
            self.serial = self.open_port(port)
            self.session = uuid4().hex
            self.last = time.monotonic()
            return 200, {"device_session": self.session}
        if self.serial is None or data.get("device_session") != self.session:
            return 409, {"error": "Сеанс программатора завершён."}
        if action == "close":
            self.close()
            return 200, {"ok": True}
        group, command, args = data.get("group"), data.get("command"), data.get("parameters")
        if action != "command" or not valid_command(group, command, args):
            return 400, {"error": "Недопустимая команда программатора."}
        self.last = time.monotonic()
        if (group, command) == (3, 1):
            uid = data.get("uid")
            if type(uid) is not int or not 0 <= uid <= 0xFFFFFFFF:
                return 400, {"error": "Нет подтверждения записи для выбранной метки."}
            observed = invoke(self.serial, 3, 2, [1])
            if observed["status"] != 0 or len(observed["data"]) != 4 or int.from_bytes(bytes(observed["data"]), "little") != uid:
                return 409, {"error": "UID на площадке изменился. Запись остановлена."}
        return 200, invoke(self.serial, group, command, args)


def run(server, token, stopping):
    device = Programmer()
    pending = None
    try:
        while not stopping.is_set():
            if device.serial is not None and time.monotonic() - device.last > 25:
                device.close()
            try:
                if pending is None:
                    available = device.serial is not None or bool(device.ports())
                    job = api_post(server, "programmer/poll/", {"available": available}, token)
                    if job and not stopping.is_set():
                        route = f"programmer/results/{UUID(job['id'])}/"
                        status, result = device.dispatch(job["action"], job["payload"])
                        pending = (route, {"status": status, "body": result})
                if pending is not None:
                    api_post(server, pending[0], pending[1], token)
                    pending = None
            except AgentHttpError as exc:
                if exc.status in (401, 403, 404) or 300 <= exc.status < 400:
                    raise
                if exc.status in (400, 409):
                    pending = None
                print(exc, flush=True)
                stopping.wait(1)
            except (ScannerError, OSError) as exc:
                print(exc, flush=True)
                stopping.wait(2)
            stopping.wait(0.25 if device.serial is not None else 0.9)
    finally:
        device.close()


if __name__ == "__main__":
    try:
        server, token = read_service_config(sys.argv[1])
        run(server, token, wait_for_service_stop())
    except KeyboardInterrupt:
        pass
    except (ScannerError, OSError, IndexError) as error:
        print(error, flush=True)
        raise SystemExit(1)
