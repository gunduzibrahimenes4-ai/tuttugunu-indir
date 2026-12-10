"""Yalnızca sürüme ait, açıkça belirtilen kaynakları dağıtım ZIP'ine alır."""
import argparse
import hashlib
from pathlib import Path, PurePosixPath
import tempfile
import zipfile


ROOT = Path(__file__).resolve().parent
PREFIX = "tuttugunu-indir/"
FILES = tuple(sorted("""
    .dockerignore .env.example .github/workflows/dogrulama.yml .gitignore
    BASLAT.bat CHANGELOG.md Dockerfile Dockerfile.analyzer GUVENLIK.md HATA-ANALIZI.md
    KUR.bat MIMARI.md PLATFORM-DESTEK.md README.md TANILAMA.bat TEST-RAPORU.md YAYIN.md
    analysis_broker.py analyzer.py app.py compose.yaml jobs.py media.py paketle.py
    providers.py render.yaml requirements-analyzer.txt requirements-dev.txt requirements.txt
    resolver_wire.py resolvers.py yerel.py
    deploy/LICENSE-playwright.txt deploy/playwright-seccomp.json
    static/app.js static/brand.css static/favicon.svg static/index.html static/style.css
    tests/compose_smoke.py tests/docker_smoke.py tests/e2e_browser.py tests/e2e_dynamic.py
    tests/e2e_large.py tests/e2e_platforms.py tests/e2e_web.py
    tests/test_app.py tests/test_jobs.py tests/test_media_extra.py tests/test_resolvers.py
""".split()))


def check(archive):
    expected = {PREFIX+name for name in FILES}
    actual = archive.namelist()
    if len(actual) != len(expected) or set(actual) != expected:
        raise ValueError("Arşiv izin verilen kaynak listesiyle eşleşmiyor.")
    for name in actual:
        parts = PurePosixPath(name).parts
        if any(part.lower() in {".git", ".pytest_cache", "__pycache__", "node_modules", ".env", "artifacts"}
               or part.lower().startswith(".venv") for part in parts):
            raise ValueError("Arşivde yasaklanan çalışma dosyası bulunuyor.")
    if archive.testzip() is not None:
        raise ValueError("Paket bütünlük denetimi başarısız.")


def make_zip(destination):
    with tempfile.NamedTemporaryFile(dir=destination.parent, suffix=".zip", delete=False) as file:
        staging = Path(file.name)
    try:
        with zipfile.ZipFile(staging, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for filename in FILES:
                source = ROOT / filename
                if not source.is_file() or source.is_symlink() or not source.resolve().is_relative_to(ROOT):
                    raise ValueError(f"Paket kaynak dosyası geçersiz: {filename}")
                archive.write(source, PREFIX+filename)
        with zipfile.ZipFile(staging) as archive:
            check(archive)
        staging.replace(destination)
    finally:
        staging.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zip", nargs="?", type=Path, default=ROOT.parent / "Tuttugunu-Indir-1.3.zip")
    args = parser.parse_args()
    destination = args.zip.absolute()
    make_zip(destination)
    with destination.open("rb") as file:
        checksum = hashlib.file_digest(file, "sha256").hexdigest()
    print(f"Paket doğrulandı. {len(FILES)} dosya, {destination.stat().st_size} bayt. SHA-256 {checksum}")


if __name__ == "__main__":
    main()
