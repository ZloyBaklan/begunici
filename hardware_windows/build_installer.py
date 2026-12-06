"""Build the Windows x64 setup template; the server adds a short-lived install ticket."""
import hashlib
import io
import os
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile

HERE = Path(__file__).resolve().parent
RUNTIME = (
    ("https://www.python.org/ftp/python/3.13.17/python-3.13.17-embed-amd64.zip",
     "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"),
    ("https://files.pythonhosted.org/packages/6a/a6/0d43ac0be00db25fb0c2c6125e15a3e3536196c9a7cd806d50ebfb37b375/"
     "hidapi-0.14.0.post4-cp313-cp313-win_amd64.whl",
     "87218eeba366c871adcc273407aacbabab781d6a964919712d5583eded5ca50f"),
    ("https://files.pythonhosted.org/packages/07/bc/587a445451b253b285629263eb51c2d8e9bcea4fc97826266d186f96f558/"
     "pyserial-3.5-py2.py3-none-any.whl",
     "c4451db6ba391ca6ca299fb3ec7bae67a5c55dde170964c7a14ceefec02f2cf0"),
)


def get_archive(url, digest):
    print(f"Fetching {url.rsplit('/', 1)[-1]}", flush=True)
    with urlopen(url, timeout=60) as response:
        data = response.read(30 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != digest:
        raise RuntimeError(f"Unexpected SHA-256 for {url}")
    return ZipFile(io.BytesIO(data))


def build():
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.is_file():
        raise RuntimeError("Build the Windows x64 installer on a Windows machine with .NET Framework 4.8.")
    with TemporaryDirectory(prefix="begunici-hardware-build-") as temp:
        work = Path(temp)
        source = work / "package"
        runtime = source / "runtime"
        runtime.mkdir(parents=True)
        for item in RUNTIME:
            with get_archive(*item) as archive:
                archive.extractall(runtime)
        (runtime / "python313._pth").write_text("python313.zip\n.\n..\n", encoding="ascii")
        shutil.copyfile(HERE.parent / "scanner_agent.py", source / "scanner_agent.py")
        shutil.copyfile(HERE / "programmer_service.py", source / "programmer_service.py")
        flags = [str(compiler), "/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/codepage:65001"]
        subprocess.run(flags + ["/r:System.ServiceProcess.dll", f"/out:{source / 'HardwareService.exe'}", str(HERE / "ServiceHost.cs")], check=True)
        payload = work / "hardware.zip"
        with ZipFile(payload, "w", ZIP_DEFLATED) as bundle:
            for path in sorted(source.rglob("*")):
                if path.is_file():
                    bundle.write(path, path.relative_to(source).as_posix())
        executable = work / "BeguniciHardware.exe"
        subprocess.run(flags + [
            "/r:System.ServiceProcess.dll", "/r:System.Windows.Forms.dll", "/r:System.Web.Extensions.dll",
            "/r:System.IO.Compression.dll", f"/resource:{payload},hardware.zip", f"/out:{executable}", str(HERE / "Installer.cs"),
        ], check=True)
        verification = work / "verify"
        subprocess.run([str(executable), "--verify-payload", str(verification)], check=True)
        if "payload OK" not in (verification / "verify.txt").read_text(encoding="utf-8-sig"):
            raise RuntimeError("The installer could not import its embedded hardware modules.")
        output = HERE / "dist" / executable.name
        output.parent.mkdir(exist_ok=True)
        shutil.copyfile(executable, output)
        print(f"Built {output} ({output.stat().st_size} bytes)")


if __name__ == "__main__":
    build()
