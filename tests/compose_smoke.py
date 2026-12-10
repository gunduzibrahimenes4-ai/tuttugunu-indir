"""Linux Docker Compose kurulumu için ağsız işçi ve parola pilotu doğrulaması."""
from base64 import b64encode
import json
import os
import secrets
import socket
import subprocess
import time
from urllib.request import Request, urlopen


def main():
    origin = "ti-dogrulama.invalid"
    password = secrets.token_urlsafe(32)
    with socket.socket() as port_probe:
        port_probe.bind(("127.0.0.1", 0))
        port = port_probe.getsockname()[1]
    prefix = ["docker", "compose", "-p", "ti-dogrulama-"+secrets.token_hex(4)]
    env = {**os.environ, "TI_ORIGIN": f"https://{origin}", "TI_PASSWORD": password, "TI_COMPOSE_PORT": str(port),
           "TI_USERNAME": "videoal",
           "TI_ALLOWED_HOSTS": "commons.wikimedia.org,upload.wikimedia.org", "TI_PAGE_ASSETS": ""}

    def compose(*args, output=False, check=True):
        return subprocess.run(prefix+list(args), check=check, capture_output=output, text=True, env=env)

    auth = "Basic "+b64encode(("videoal:"+password).encode()).decode()

    def read(path, authenticated=False):
        headers = {"Host": origin}
        if authenticated:
            headers["Authorization"] = auth
        request = Request(f"http://127.0.0.1:{port}"+path, headers=headers)
        with urlopen(request, timeout=4) as response:
            return json.load(response)

    compose("config", "--quiet")
    try:
        compose("up", "-d", "--build")
        code = ("from analyzer import network_isolated; from resolver_wire import exchange; "
                "assert network_isolated(); "
                "assert exchange('/run/ti-analyzer/worker.sock', {'action': 'status'}, 2)['playwright']")
        compose("exec", "-T", "analyzer", "python", "-c", code)
        deadline = time.monotonic()+60
        while True:
            try:
                assert read("/ready")["status"] == "ok"
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
        assert read("/health")["status"] == "ok"
        engines = read("/api/config", authenticated=True)["engines"]
        assert engines == {"static": True, "yt-dlp": True, "playwright": True}, engines
        print("Docker ağsız işçi, Chromium sandbox ve parola pilotu doğrulandı.")
    finally:
        # Yalnızca yukarıda rastgele adla oluşturulan test kurulumu.
        compose("down", "--volumes", check=False)


if __name__ == "__main__":
    main()
