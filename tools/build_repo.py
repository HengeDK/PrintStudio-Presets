#!/usr/bin/env python3
"""Pack vendors/<Vendor>/<version>/ into the static preset repository layout.

Run from anywhere:
    C:\\Python313\\python.exe tools\\build_repo.py

The repository root is the served root:
  vendor_indices.zip
  manifest.json
  <Vendor>.idx (inside vendor_indices.zip)
  <Vendor>/<version>/manifest.json + all vendor files
  printstudio-presets-<Vendor>-<version>.zip
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

REPO_ID = "printstudio-presets"
REPO_NAME = "PrintStudio Presets"
REPO_DESCRIPTION = "Printers and presets from other vendors, maintained by PrintStudio"
RAW_BASE_URL = "https://raw.githubusercontent.com/HengeDK/PrintStudio-Presets/main/"
DEFAULT_MIN_SLIC3R_VERSION = "3.0.0-beta1"

ROOT = Path(__file__).resolve().parent.parent
VENDORS_DIR = ROOT / "vendors"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def read_vendor_header(vendor_yaml: Path) -> tuple[str | None, str | None]:
    """Read the top-level id and version from the `kind: vendor` document.

    vendor.yaml is a multi-document YAML file (vendor, printer, tool, sheet,
    printer_config documents), so only the vendor document must be inspected.
    """
    vendor_id = None
    version = None
    text = vendor_yaml.read_text(encoding="utf-8")
    for document in re.split(r"(?m)^---\s*$", text):
        lines = document.splitlines()
        kind = None
        doc_id = None
        doc_version = None
        for line in lines:
            if line.startswith("kind:"):
                kind = line.split(":", 1)[1].strip().strip("'\"")
            elif line.startswith("id:"):
                doc_id = line.split(":", 1)[1].strip().strip("'\"")
            elif line.startswith("version:"):
                doc_version = line.split(":", 1)[1].strip().strip("'\"")
        if kind == "vendor":
            vendor_id = doc_id
            version = doc_version
            break
    return vendor_id, version


def version_sort_key(version: str) -> tuple:
    """Sort 1.2.10 after 1.2.9; pre-release suffixes sort before the release."""
    main, _, prerelease = version.partition("-")
    numbers = tuple(int(part) for part in re.findall(r"\d+", main))
    return (numbers, 1 if prerelease else 0, prerelease)


def is_version_dir(path: Path) -> bool:
    return path.is_dir() and (path / "vendor.yaml").is_file()


def build_vendor_index(vendor_id: str, vendor_dir: Path, versions: list[str]) -> str:
    """Return the contents of <Vendor>.idx."""
    custom = vendor_dir / "index.idx"
    if custom.is_file():
        return custom.read_text(encoding="utf-8")

    lines = []
    for version in sorted(versions, key=version_sort_key, reverse=True):
        lines.append(f"min_slic3r_version = {DEFAULT_MIN_SLIC3R_VERSION}")
        lines.append(f"{version} PrintStudio preset release")
    return "\n".join(lines) + ("\n" if lines else "")


def publish_vendor_version(vendor_id: str, version: str, source_dir: Path) -> None:
    dest_dir = ROOT / vendor_id / version
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True)

    for source in sorted(source_dir.rglob("*")):
        if not source.is_file():
            continue
        relative = source.relative_to(source_dir)
        target = dest_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)

    manifest = []
    for file_path in sorted(dest_dir.rglob("*")):
        if not file_path.is_file() or file_path.name == "manifest.json" and file_path.parent == dest_dir:
            continue
        relative = file_path.relative_to(dest_dir).as_posix()
        manifest.append(
            {
                "filename": relative,
                "filehash": sha256_file(file_path),
            }
        )
    (dest_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=4) + "\n", encoding="utf-8", newline="\n"
    )

    # Bulk download: contains its own <Vendor>/<version>/ prefix (see
    # download_vendor_files in PresetUpdaterRepositorySync.cpp).
    bundle_path = ROOT / f"{REPO_ID}-{vendor_id}-{version}.zip"
    with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for file_path in sorted(dest_dir.rglob("*")):
            if not file_path.is_file():
                continue
            relative = file_path.relative_to(dest_dir).as_posix()
            archive.write(file_path, f"{vendor_id}/{version}/{relative}")


def main() -> int:
    if not VENDORS_DIR.is_dir():
        print(f"Missing vendors directory: {VENDORS_DIR}", file=sys.stderr)
        return 1

    # Drop previously generated bulk bundles; they are rebuilt from vendors/ below.
    for stale in ROOT.glob(f"{REPO_ID}-*.zip"):
        stale.unlink()

    indices: dict[str, str] = {}

    for vendor_dir in sorted(p for p in VENDORS_DIR.iterdir() if p.is_dir()):
        vendor_id = vendor_dir.name
        version_dirs = sorted(
            (p for p in vendor_dir.iterdir() if is_version_dir(p)),
            key=lambda p: version_sort_key(p.name),
        )
        if not version_dirs:
            print(f"Skipping {vendor_id}: no <version>/vendor.yaml found")
            continue

        versions = []
        for version_dir in version_dirs:
            version = version_dir.name
            declared_id, declared_version = read_vendor_header(version_dir / "vendor.yaml")
            if declared_id != vendor_id:
                print(
                    f"ERROR: {version_dir / 'vendor.yaml'} declares id '{declared_id}', expected '{vendor_id}'",
                    file=sys.stderr,
                )
                return 1
            if declared_version != version:
                print(
                    f"ERROR: {version_dir / 'vendor.yaml'} declares version '{declared_version}', expected '{version}'",
                    file=sys.stderr,
                )
                return 1
            publish_vendor_version(vendor_id, version, version_dir)
            versions.append(version)
            print(f"Packed {vendor_id} {version}")

        indices[vendor_id] = build_vendor_index(vendor_id, vendor_dir, versions)

        # Write the unpacked <Vendor>.idx next to the vendor folder as well, useful on its own.
        (ROOT / f"{vendor_id}.idx").write_text(indices[vendor_id], encoding="utf-8", newline="\n")

    indices_zip = ROOT / "vendor_indices.zip"
    with zipfile.ZipFile(indices_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for vendor_id in sorted(indices):
            archive.writestr(f"{vendor_id}.idx", indices[vendor_id])

    descriptor = {
        "name": REPO_NAME,
        "description": REPO_DESCRIPTION,
        "visibility": "",
        "id": REPO_ID,
        "url": RAW_BASE_URL,
        "index_url": RAW_BASE_URL + "vendor_indices.zip",
    }
    (ROOT / "manifest.json").write_text(
        json.dumps(descriptor, indent=4) + "\n", encoding="utf-8", newline="\n"
    )

    print(f"Wrote {indices_zip.name} with {len(indices)} vendor(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
