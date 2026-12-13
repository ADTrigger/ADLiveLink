"""Package ADLiveLink/addon/ad_live_link into ADLiveLink/addon/ad_live_link.zip."""

from __future__ import annotations

from pathlib import Path
import zipfile

HERE = Path(__file__).resolve().parent
ADDON_DIR = HERE / "ad_live_link"
OUTPUT_ZIP = HERE / "ad_live_link.zip"
EXCLUDED_PARTS = {"__pycache__"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo"}


def build_zip() -> Path:
    if not (ADDON_DIR / "__init__.py").is_file():
        raise FileNotFoundError(f"Addon source not found: {ADDON_DIR}")
    with zipfile.ZipFile(OUTPUT_ZIP, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(ADDON_DIR.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(HERE)
            if any(part in EXCLUDED_PARTS for part in rel.parts) or file_path.suffix in EXCLUDED_SUFFIXES:
                continue
            zf.write(file_path, arcname=rel.as_posix())
    return OUTPUT_ZIP


if __name__ == "__main__":
    out = build_zip()
    print(f"Packaged: {out} ({out.stat().st_size} bytes)")
