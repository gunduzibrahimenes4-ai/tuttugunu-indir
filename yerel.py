"""Windows ve diğer sistemlerde döngü adresinde başlatma ve tanılama."""
from __future__ import annotations

import argparse
from importlib.metadata import PackageNotFoundError, version
import os
import shutil
import socket
import subprocess
import sys
import threading
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
import webbrowser


def gerekli_araclar() -> bool:
    eksik = [ad for ad in ("ffmpeg", "ffprobe") if not shutil.which(ad)]
    if eksik:
        print(f"PATH üzerinde bulunamadı: {', '.join(eksik)}.", file=sys.stderr)
        return False
    return True


def denetle(port: int, yol: str) -> bool:
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}{yol}", timeout=2) as yanit:
            return yanit.status == 200
    except (URLError, OSError):
        return False


def calistir(port: int, *, tanilama: bool, tarayici: bool) -> int:
    try:
        import uvicorn
    except ImportError:
        print("Uygulama bağımlılıkları eksik. KUR.bat dosyasını çalıştır.", file=sys.stderr)
        return 1

    with socket.socket() as dinleyici:
        if os.name == "nt":
            dinleyici.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            dinleyici.bind(("127.0.0.1", port))
        except OSError:
            print(f"Yerel {port} portu açılamadı. Başka bir port için --port 8081 kullan.", file=sys.stderr)
            return 1
        port = dinleyici.getsockname()[1]
        config = uvicorn.Config(
            "app:app",
            host="127.0.0.1",
            port=port,
            access_log=False,
            proxy_headers=False,
            log_level="warning",
        )
        sunucu = uvicorn.Server(config)
        durdu = threading.Event()
        hazir = threading.Event()

        def hazirlik() -> None:
            while not sunucu.started:
                if durdu.wait(0.05):
                    return
            yollar = ("/health", "/ready")
            if not all(denetle(port, yol) for yol in yollar):
                print("Yerel sağlık veya hazırlık denetimi başarısız.", file=sys.stderr)
                sunucu.should_exit = True
                return
            hazir.set()
            if tanilama:
                print("Yerel HTTP denetimi geçti (/health ve /ready).")
                sunucu.should_exit = True
                return
            adres = f"http://127.0.0.1:{port}"
            print(f"Tuttuğunu İndir hazır. {adres}", flush=True)
            if tarayici:
                webbrowser.open(adres)

        izleyici = threading.Thread(target=hazirlik, daemon=True)
        izleyici.start()
        try:
            sunucu.run(sockets=[dinleyici])
        except KeyboardInterrupt:
            pass
        except (OSError, RuntimeError, SystemExit):
            print("Yerel sunucu başlatılamadı. Ortam ayarlarını ve kurulumunu denetle.", file=sys.stderr)
        finally:
            durdu.set()
            izleyici.join(timeout=3)
        return 0 if hazir.is_set() else 1


def surumleri_yaz() -> None:
    print(f"Python {sys.version.split()[0]}")
    for ad in ("fastapi", "uvicorn"):
        try:
            print(f"{ad} {version(ad)}")
        except PackageNotFoundError:
            print(f"{ad} kurulu değil.")
    for ad in ("ffmpeg", "ffprobe"):
        sonuc = subprocess.run([ad, "-version"], capture_output=True, text=True, timeout=5, check=True)
        print(sonuc.stdout.splitlines()[0])


def port_degeri(metin: str) -> int:
    try:
        port = int(metin)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("Port 1 ile 65535 arasında bir tam sayı olmalı.")
    return port


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, add_help=False)
    parser.add_argument("--yardim", action="help", help="Komut seçeneklerini göster.")
    parser.add_argument("komut", choices=("baslat", "tanilama"), metavar="Komut")
    parser.add_argument("--port", type=port_degeri, default=8080, help="Yerel sunucunun portu.")
    parser.add_argument("--tarayici-acma", action="store_true", help="Başlatınca tarayıcıyı açma.")
    args = parser.parse_args()
    if os.getenv("TI_WEB") == "1" or os.getenv("RENDER"):
        print("Bu komut yerel mod içindir. Ortamdan TI_WEB ve RENDER ayarlarını kaldır.", file=sys.stderr)
        return 1
    if not gerekli_araclar():
        return 1
    tanilama = args.komut == "tanilama"
    if tanilama:
        try:
            surumleri_yaz()
        except (OSError, subprocess.SubprocessError):
            print("FFmpeg veya FFprobe sürümü ölçülemedi.", file=sys.stderr)
            return 1
    return calistir(0 if tanilama else args.port, tanilama=tanilama, tarayici=not args.tarayici_acma)


if __name__ == "__main__":
    sys.exit(main())
