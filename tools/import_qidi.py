#!/usr/bin/env python3
"""Convert the legacy QIDITechnology.ini (SuperSlicer 3x style) into a PrintStudio 3 vendor bundle.

Usage (defaults match the build machine):
    C:\\Python313\\python.exe tools\\import_qidi.py ^
        --ini "E:\\SuperSlicer-3x\\resources\\profiles\\QIDITechnology.ini" ^
        --assets-dir "E:\\SuperSlicer-3x\\resources\\profiles\\QIDITechnology" ^
        --source-root "E:\\PrintStudio\\source" ^
        --out "vendors\\\\QIDITechnology\\\\1.0.0"

What it does:
  * Parses the INI profiles and resolves `inherits` chains for printer/print/filament presets.
  * Splits the old config into the PrintStudio 3 boxes:
      - printer   -> kind: printer  preset values (Printer location)
      - print     -> kind: print    preset values (Print location)
      - printer's Print-located retract/nozzle settings -> kind: tool_print presets
        conditioned on printer.model + tool.nozzle_diameter
      - filament  -> kind: filament preset values (Filament location)
  * Translates legacy `compatible_printers` / `compatible_printers_condition` into the new
    expression conditions (`printer.model`, `tool.nozzle_diameter`).
  * Emits vendor.yaml with one hardware `kind: printer` per legacy printer model, the four
    nozzle `kind: tool`s, a `kind: sheet`, and one `kind: printer_config` per legacy
    printer + nozzle preset.
  * Copies the QIDI bed models, textures and thumbnails from the QIDI asset folder.

The config item names, locations and value types are read directly from the PrintStudio
domain sources (ConfigCommon.cpp / ConfigDefsFDM.cpp), so unsupported legacy keys are
skipped instead of producing a bundle that fails to load.
"""

from __future__ import annotations

import argparse
import configparser
import json
import re
import shutil
import struct
from collections import defaultdict
from pathlib import Path

VENDOR_ID = "QIDITechnology"
VENDOR_NAME = "QIDITechnology"
VENDOR_VERSION = "1.0.0"
ADAPTIVE_BED_MESH_KEYS = {
    "adaptive_bed_mesh",
    "bed_mesh_min",
    "bed_mesh_max",
    "bed_mesh_probe_distance",
    "adaptive_bed_mesh_margin",
    "bed_mesh_min_probe_count",
    "bed_mesh_max_probe_count",
}
DEFAULT_ASSET_DIRS = [
    r"E:\SuperSlicer-3x\resources\profiles\QIDITechnology",
]
# PrintStudio draws its textured plate quad at Z=0, so the top of a bed model must stay just
# below the origin plane or it hides the plate texture. QIDI bed STLs have their top at 0.0 to
# 0.8 mm, so shift each bed model down until its highest vertex sits at this Z.
BED_TOP_TARGET_Z = -0.08
NOZZLES = ["0.2", "0.4", "0.6", "0.8"]
SHEET_ID = "qidi"
META_SKIP = {
    "inherits",
    "name",
    "default_print_profile",
    "default_filament_profile",
    "printer_settings_id",
    "printer_variant",
    "compatible_printers",
    "compatible_printers_condition",
    "compatible_prints",
    "compatible_prints_condition",
}


# --------------------------------------------------------------------------- YAML output


def yaml_scalar(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(f"Unsupported scalar: {value!r}")


def yaml_key(key: str) -> str:
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
        return key
    return json.dumps(key, ensure_ascii=False)


def emit_yaml(value, indent: int = 0) -> list[str]:
    pad = " " * indent
    if isinstance(value, dict):
        if not value:
            return [pad + "{}"]
        lines = []
        for key, item in value.items():
            if isinstance(item, dict):
                if not item:
                    lines.append(f"{pad}{yaml_key(key)}: {{}}")
                else:
                    lines.append(f"{pad}{yaml_key(key)}:")
                    lines.extend(emit_yaml(item, indent + 2))
            elif isinstance(item, list) and item and any(isinstance(x, (dict, list)) for x in item):
                lines.append(f"{pad}{yaml_key(key)}:")
                lines.extend(emit_yaml(item, indent + 2))
            else:
                lines.append(f"{pad}{yaml_key(key)}: {emit_inline(item)}")
        return lines
    if isinstance(value, list):
        if not value:
            return [pad + "[]"]
        if all(not isinstance(x, (dict, list)) for x in value):
            if len(value) <= 16:
                return [pad + emit_inline(value)]
            return [pad + "- " + yaml_scalar(x) for x in value]
        lines = []
        for item in value:
            if isinstance(item, dict) and item:
                first = True
                for key, val in item.items():
                    prefix = f"{pad}- " if first else f"{pad}  "
                    first = False
                    if isinstance(val, (dict, list)) and val:
                        lines.append(f"{prefix}{yaml_key(key)}:")
                        lines.extend(emit_yaml(val, indent + 4))
                    else:
                        lines.append(f"{prefix}{yaml_key(key)}: {emit_inline(val)}")
            else:
                lines.append(f"{pad}- {emit_inline(item)}")
        return lines
    return [pad + yaml_scalar(value)]


def emit_inline(value) -> str:
    if isinstance(value, list):
        return "[" + ", ".join(emit_inline(x) for x in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{yaml_key(k)}: {emit_inline(v)}" for k, v in value.items()) + "}"
    return yaml_scalar(value)


def write_documents(path: Path, documents: list[dict]) -> None:
    chunks = ["\n".join(emit_yaml(doc)) for doc in documents]
    path.write_text("\n---\n".join(chunks) + "\n", encoding="utf-8", newline="\n")


# --------------------------------------------------------------------------- INI parsing


def unescape_c_style(value: str) -> str:
    out = []
    i = 0
    while i < len(value):
        c = value[i]
        if c == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            i += 2
            if nxt == "n":
                out.append("\n")
            elif nxt == "r":
                out.append("\r")
            elif nxt == "t":
                out.append("\t")
            else:
                out.append(nxt)
        else:
            out.append(c)
            i += 1
    return "".join(out)


class LegacyIni:
    def __init__(self, path: Path):
        self.cp = configparser.ConfigParser(interpolation=None, strict=False)
        self.cp.optionxform = str
        with path.open(encoding="utf-8-sig") as handle:
            self.cp.read_file(handle)

    def has(self, kind: str, name: str) -> bool:
        return f"{kind}:{name}" in self.cp

    def resolve(self, kind: str, name: str) -> dict[str, str]:
        """Resolve `inherits`; child values win over inherited ones. Values are unescaped."""
        values: dict[str, str] = {}
        current: str | None = name
        seen: set[str] = set()
        while current and current not in seen:
            seen.add(current)
            section = f"{kind}:{current}"
            if section not in self.cp:
                break
            data = dict(self.cp[section])
            for key, value in data.items():
                if key == "inherits":
                    continue
                if key not in values:
                    values[key] = unescape_c_style(value)
            current = data.get("inherits", "").strip() or None
        return values

    def sections(self, kind: str, concrete_only: bool = True):
        prefix = f"{kind}:"
        for section in self.cp.sections():
            if not section.startswith(prefix):
                continue
            name = section[len(prefix):]
            if concrete_only and name.startswith("*"):
                continue
            yield name


# --------------------------------------------------------------------------- Config defs


def load_config_defs(source_root: Path) -> dict[str, dict[str, str]]:
    """Read FFF config item definitions: name -> {type, loc}. FDM definitions win over common."""
    domain_dir = source_root / "src" / "slic3r-domain" / "src" / "Slic3r" / "Domain"
    defs: dict[str, dict[str, str]] = {}

    def norm_location(raw: str | None) -> str:
        if not raw:
            return "?"
        for prefix in ("FDMConfigLocation::", "SLAConfigLocation::"):
            if raw.startswith(prefix):
                raw = raw[len(prefix):]
        return {"printer": "Printer", "print": "Print", "filament": "Filament", "tool": "Tool"}.get(
            raw, raw
        )

    for filename in ("ConfigCommon.cpp", "ConfigDefsFDM.cpp"):
        text = (domain_dir / filename).read_text(encoding="utf-8", errors="replace")
        for part in re.split(r"(?=defs\.add\()", text)[1:]:
            match = re.match(r'defs\.add\(\s*"([^"]+)"\s*,\s*typeid\(([^)]+)\)\s*\)', part)
            if not match:
                continue
            name, type_name = match.group(1), match.group(2).strip()
            body = part[:4000]
            locations = re.findall(r"def->location\s*=\s*([A-Za-z_:]+)\s*;", body)
            defs[name] = {
                "type": type_name,
                "loc": norm_location(locations[-1] if locations else None),
            }
    if not defs:
        raise RuntimeError(f"No config definitions found under {domain_dir}")
    return defs


# --------------------------------------------------------------------------- Value conversion


def split_list(text: str) -> list[str]:
    return [item.strip() for item in text.split(",")]


def as_bool(text: str) -> bool:
    t = text.strip().lower()
    if t in ("1", "true", "yes", "on"):
        return True
    if t in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"not a bool: {text!r}")


def as_double(text: str) -> float:
    t = text.strip()
    if t.endswith("%"):
        t = t[:-1].strip()
    return float(t)


def as_int(text: str) -> int:
    return int(round(as_double(text)))


def as_percentage(text: str) -> str:
    t = text.strip()
    number = t[:-1].strip() if t.endswith("%") else t
    value = float(number)
    # Keep percentages as "<number>%" (the YAML PresetValue parser requires the percent sign).
    if value == int(value):
        return f"{int(value)}%"
    return f"{value:g}%"


def as_vec2d(text: str) -> str:
    t = text.strip()
    if "x" not in t and "," in t:
        x, y = split_list(t)[:2]
        t = f"{x}x{y}"
    return t


def convert_scalar(text: str, type_name: str):
    if type_name in ("double", "int", "bool", "std::optional<int>", "Percentage", "FloatOrPercentage") and "," in text:
        # Legacy INI stores per-extruder values as comma-separated lists even for items that
        # PrintStudio 3 models as one value per tool. Identical values collapse to one scalar.
        parts = split_list(text)
        converted = [convert_scalar(part, type_name) for part in parts]
        # PrintStudio 3 tool_print presets are keyed by nozzle diameter only, so per-tool
        # scalars that differ between two identical nozzles fall back to the first tool's
        # value here.
        return converted[0]
    if type_name == "double":
        return as_double(text)
    if type_name == "int":
        return as_int(text)
    if type_name == "bool":
        return as_bool(text)
    if type_name == "std::optional<int>":
        return None if text.strip() in ("", "nil", "none") else as_int(text)
    if type_name == "Percentage":
        return as_percentage(text)
    if type_name == "FloatOrPercentage":
        return as_percentage(text) if text.strip().endswith("%") else as_double(text)
    if type_name == "Vec2d":
        return as_vec2d(text)
    if type_name in ("std::string", "EnumWrapper"):
        return text
    raise ValueError(f"unsupported scalar type {type_name}")


def parse_typed_value(text: str, type_name: str):
    """Turn a legacy INI value into the YAML value matching the config item type."""
    inner = None
    if type_name.startswith("std::vector<") and type_name.endswith(">"):
        inner = type_name[len("std::vector<"):-1].strip()
    if inner is None:
        return convert_scalar(text, type_name)
    items = split_list(text)
    if inner == "EnumWrapper":
        return items  # EnumVectorWrapper style list
    if inner == "std::string":
        return items
    return [convert_scalar(item, inner) for item in items]


def normalize_legacy(key: str, text: str, values: dict[str, str]) -> str:
    """Apply the same legacy value migrations as PrintConfigDef::handle_legacy()."""
    if key == "gcode_flavor":
        if text == "makerbot":
            return "makerware"
        if text == "marlinfirmware":
            return "marlin2"
    elif key == "draft_shield" and text in ("0", "1"):
        return "enabled" if text == "1" else "disabled"
    elif key == "gcode_label_objects" and text in ("0", "1"):
        # Was a bool: 0 = nothing, 1 = OctoPrint comments.
        return "octoprint" if text == "1" else "disabled"
    elif key == "ensure_vertical_shell_thickness":
        if text == "1":
            return "enabled"
        if text == "0" or text not in ("disabled", "partial", "enabled"):
            return "partial"
    elif key == "support_material" and text in ("0", "1"):
        # Since PrintStudio 3 support_material is one enum replacing support_material + _auto.
        if text == "0":
            return "none"
        return "enforcers_only" if values.get("support_material_auto", "1").strip() == "0" else "everywhere"
    elif key in ("top_fill_pattern", "bottom_fill_pattern", "fill_pattern") and text == "monotonous":
        return "monotonic"
    return text


def config_values(
    values: dict[str, str],
    defs: dict[str, dict[str, str]],
    location: str,
    skip: set[str] | None = None,
) -> tuple[dict, list[str], int]:
    """Return (yaml_values, skipped_unknown_keys, conversion_errors)."""
    result: dict[str, object] = {}
    unknown: list[str] = []
    errors = 0
    skip = skip or set()
    for key in sorted(values):
        if key in skip:
            continue
        definition = defs.get(key)
        if definition is None or definition["loc"] != location:
            if definition is None:
                unknown.append(key)
            continue
        text = values[key].strip()
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            # Legacy INI quotes string values such as g-code templates.
            text = text[1:-1]
        text = normalize_legacy(key, text, values)
        try:
            if key == "thumbnails":
                # PresetValue stores a scalar "300x300" as Vec2d, so always emit the
                # thumbnail list as a sequence; it is joined into the string config item.
                result[key] = [item.strip() for item in text.split(",") if item.strip()]
            else:
                result[key] = parse_typed_value(text, definition["type"])
        except (ValueError, ZeroDivisionError):
            errors += 1
    return result, unknown, errors


# --------------------------------------------------------------------------- Conditions


def num_literal(text: str) -> str:
    return text if any(ch in text for ch in ".eE") else text


def translate_condition(expression: str, ini: LegacyIni) -> str:
    """Translate legacy SuperSlicer/Orca condition syntax to PrintStudio 3 expression syntax."""
    out = expression

    def model_eq(m):
        return f'printer.model == "{m.group(1)}"'

    out = re.sub(r'printer_model\s*==\s*"([^"]*)"', model_eq, out)
    out = re.sub(
        r"printer_model\s*=~\s*/([^/]*)/",
        lambda m: f"printer.model =~ /{m.group(1)}/",
        out,
    )

    def nozzle_eq(m):
        return f"tool.nozzle_diameter == {m.group(1)}"

    out = re.sub(r'nozzle_diameter\[0\]\s*==\s*"?([0-9]+(?:\.[0-9]+)?)"?', nozzle_eq, out)
    if re.search(r"printer_model|nozzle_diameter\[", out):
        raise ValueError(f"Untranslated legacy condition: {expression!r} -> {out!r}")
    return out.strip()


def condition_from_compatible_printers(text: str, ini: LegacyIni) -> str:
    """Translate compatible_printers = '"Q1 Pro 0.4 nozzle"' to an expression."""
    names = re.findall(r'"([^"]+)"', text)
    if not names:
        raise ValueError(f"Cannot parse compatible_printers: {text!r}")
    parts = []
    for name in names:
        values = ini.resolve("printer", name)
        model = values.get("printer_model")
        variant = values.get("printer_variant")
        if not model or not variant:
            raise ValueError(f"Cannot resolve legacy printer preset {name!r}")
        parts.append(f'(printer.model == "{model}" and tool.nozzle_diameter == {variant})')
    return " or ".join(parts)


def condition_for_section(ini: LegacyIni, kind: str, section_name: str) -> str | None:
    values = ini.resolve(kind, section_name)
    condition = values.get("compatible_printers_condition", "").strip()
    if condition:
        return translate_condition(condition, ini)
    compatible = values.get("compatible_printers", "").strip()
    if compatible:
        return condition_from_compatible_printers(compatible, ini)
    return None


# --------------------------------------------------------------------------- Conversion


def model_slug(model: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", model.lower()).strip("_")


def legacy_printer_section_name(display_name: str, variant: str) -> str:
    return f"{display_name} {variant} nozzle"


def printer_section_name(display_name: str, variant: str) -> str:
    return f"{display_name} ({variant} nozzle)"


def hardware_printer_id(slug: str, variant: str) -> str:
    # Keep the pre-1.0.2 id for the default 0.4 nozzle so saved selections and physical
    # printers created with older bundle versions migrate to the renamed hardware config.
    return slug if variant == "0.4" else f"{slug}_{variant.replace('.', '')}"


def find_asset(asset: str, asset_dirs: list[Path]) -> Path | None:
    for directory in asset_dirs:
        candidate = directory / asset
        if candidate.is_file():
            return candidate
    return None


def translate_stl_z(path: Path, top_target_z: float) -> float:
    """Shift all vertices of a binary or ASCII STL along Z so its top sits at top_target_z.

    Returns the applied delta (0 when the model is already low enough).
    """
    data = path.read_bytes()
    is_binary = len(data) >= 84
    count = struct.unpack_from("<I", data, 80)[0] if is_binary else 0
    is_binary = is_binary and len(data) == 84 + count * 50 and count > 0
    if is_binary:
        zs = []
        offset = 84
        for _ in range(count):
            for vertex in range(3):
                z = struct.unpack_from("<f", data, offset + 12 + vertex * 12 + 8)[0]
                zs.append(z)
            offset += 50
        delta = top_target_z - max(zs)
        if delta >= 0:
            return 0.0
        data = bytearray(data)
        for offset in range(84, len(data), 50):
            for vertex in range(3):
                pos = offset + 12 + vertex * 12
                x, y, z = struct.unpack_from("<3f", data, pos)
                struct.pack_into("<3f", data, pos, x, y, z + delta)
        path.write_bytes(data)
        return delta

    text = data.decode("ascii", errors="strict")
    vertex_re = re.compile(r"^(\s*vertex\s+\S+\s+\S+\s+)(\S+)(.*)$", re.MULTILINE)
    matches = list(vertex_re.finditer(text))
    if not matches:
        raise ValueError(f"Not an STL: {path}")
    delta = top_target_z - max(float(m.group(2)) for m in matches)
    if delta >= 0:
        return 0.0

    def shift(m):
        return f"{m.group(1)}{float(m.group(2)) + delta:.6f}{m.group(3)}"

    path.write_text(vertex_re.sub(shift, text), encoding="ascii", newline="")
    return delta


def convert(args: argparse.Namespace) -> int:
    ini_path = Path(args.ini)
    source_root = Path(args.source_root)
    asset_dirs = [Path(d) for d in (args.assets_dir or DEFAULT_ASSET_DIRS)]
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = Path(__file__).resolve().parent.parent / out_dir

    ini = LegacyIni(ini_path)
    defs = load_config_defs(source_root)

    out_dir.mkdir(parents=True, exist_ok=True)
    for stale in out_dir.glob("*.yaml"):
        stale.unlink()
    assets_out = out_dir / "assets"
    if assets_out.exists():
        shutil.rmtree(assets_out)

    # ---- Legacy printer models and their variants -------------------------------------
    models: list[str] = []
    for section in ini.cp.sections():
        if section.startswith("printer_model:"):
            models.append(section[len("printer_model:"):])
    if not models:
        raise RuntimeError(f"No printer_model sections found in {ini_path}")

    model_info: dict[str, dict] = {}
    unknown_by_kind: dict[str, set[str]] = defaultdict(set)
    errors_by_kind: dict[str, int] = defaultdict(int)

    for model in models:
        model_def = dict(ini.cp[f"printer_model:{model}"])
        variants = [v.strip() for v in model_def.get("variants", "").split(";") if v.strip()]
        if not variants:
            variants = list(NOZZLES)
        variants = sorted(variants, key=lambda v: float(v))

        per_variant: dict[str, dict[str, str]] = {}
        for variant in variants:
            section_name = legacy_printer_section_name(model_def.get("name", model), variant)
            if not ini.has("printer", section_name):
                raise RuntimeError(f"Missing printer preset {section_name!r} for model {model!r}")
            per_variant[variant] = ini.resolve("printer", section_name)

        # Legacy extruders_count is authoritative; fall back to the nozzle list length.
        tool_count = 1
        for values in per_variant.values():
            if "extruders_count" in values:
                try:
                    tool_count = max(tool_count, int(values["extruders_count"]))
                    continue
                except ValueError:
                    pass
            if "nozzle_diameter" in values:
                tool_count = max(tool_count, len(split_list(values["nozzle_diameter"])))

        visual = {}
        for old_key, new_key in (
            ("bed_model", "bed_model"),
            ("bed_texture", "bed_texture"),
            ("thumbnail", "thumbnail"),
        ):
            asset = model_def.get(old_key, "").strip()
            if asset and find_asset(asset, asset_dirs):
                visual[new_key] = asset
        if "thumbnail" not in visual:
            candidate = f'{model_def.get("name", model)}_thumbnail.png'
            if find_asset(candidate, asset_dirs):
                visual["thumbnail"] = candidate

        model_info[model] = {
            "slug": model_slug(model),
            "display_name": model_def.get("name", model),
            "variants": variants,
            "per_variant": per_variant,
            "tool_count": tool_count,
            "visual": visual,
            "model_def": model_def,
        }

    # Copy the referenced bed models, textures and thumbnails from the asset directories.
    assets_out.mkdir(parents=True, exist_ok=True)
    copied_assets = set()
    for info in model_info.values():
        for asset in info["visual"].values():
            if asset in copied_assets:
                continue
            source = find_asset(asset, asset_dirs)
            if source is None:
                continue
            shutil.copyfile(source, assets_out / asset)
            copied_assets.add(asset)

    aligned_beds: set[str] = set()
    for info in model_info.values():
        bed_model = info["visual"].get("bed_model", "")
        if bed_model.lower().endswith(".stl") and bed_model not in aligned_beds:
            aligned_beds.add(bed_model)
            delta = translate_stl_z(assets_out / bed_model, BED_TOP_TARGET_Z)
            if delta:
                print(f"  aligned {bed_model} top to Z={BED_TOP_TARGET_Z:g} (delta {delta:+.4f} mm)")

    # ---- vendor.yaml documents --------------------------------------------------------
    vendor_docs: list[dict] = []
    vendor_docs.append(
        {
            "kind": "vendor",
            "id": VENDOR_ID,
            "name": VENDOR_NAME,
            "version": VENDOR_VERSION,
            "features": {
                "printer": {
                    "multi_extruder": {"default": False},
                },
                "tool": {
                    "nozzle_diameter": {"default": 0.4},
                },
            },
        }
    )

    # One hardware printer definition per legacy printer preset (model + nozzle). PrintStudio
    # derives the short name shown in the Add Printer overview from this hardware name, so it
    # must contain the nozzle size; otherwise all four nozzles of a model look identical.
    for model, info in model_info.items():
        for variant in info["variants"]:
            printer_doc = {
                "kind": "printer",
                "technology": "FFF",
                "name": printer_section_name(info["display_name"], variant),
                "id": hardware_printer_id(info["slug"], variant),
                "model": {"base_model": model, "model": model},
                "tool_count": info["tool_count"],
            }
            if info["tool_count"] > 1:
                printer_doc["features"] = {"multi_extruder": {"default": True}}
            if info["visual"]:
                printer_doc["visual"] = dict(info["visual"])
            vendor_docs.append(printer_doc)

    for nozzle in NOZZLES:
        vendor_docs.append(
            {
                "kind": "tool",
                "technology": "FFF",
                "id": nozzle,
                "name": nozzle,
                "features": {"nozzle_diameter": {"default": float(nozzle)}},
            }
        )

    vendor_docs.append(
        {
            "kind": "sheet",
            "id": SHEET_ID,
            "name": "QIDI Build Plate",
            "type": SHEET_ID,
        }
    )

    for model, info in model_info.items():
        for variant in info["variants"]:
            vendor_docs.append(
                {
                    "kind": "printer_config",
                    "id": f'{info["slug"]}_{variant.replace(".", "")}',
                    "name": printer_section_name(info["display_name"], variant),
                    "printer": hardware_printer_id(info["slug"], variant),
                    "legacy_printer_model": [model],
                    "tool_count": info["tool_count"],
                    "tools": [{"tool": variant}],
                    "sheet": SHEET_ID,
                }
            )

    write_documents(out_dir / "vendor.yaml", vendor_docs)

    # ---- printer presets (values from Printer-located keys) ---------------------------
    printer_docs: list[dict] = []
    for model, info in model_info.items():
        # Use the 0.4 nozzle preset as the source for the printer box. The other nozzles only
        # differ in printer_variant / no-slip print settings, which are handled elsewhere.
        base_variant = "0.4" if "0.4" in info["per_variant"] else info["variants"][0]
        base_values = info["per_variant"][base_variant]
        values, unknown, errors = config_values(base_values, defs, "Printer", META_SKIP)
        unknown_by_kind["printer"].update(unknown)
        errors_by_kind["printer"] += errors
        # Keep the legacy printer model value (PresetEvaluator overwrites it from the hw config,
        # this only helps older projects/3MF snapshots).
        values["printer_model"] = model
        printer_docs.append(
            {
                "kind": "printer",
                "id": model,
                "name": info["display_name"],
                "condition": f'printer.model == "{model}"',
                "values": values,
            }
        )
    write_documents(out_dir / "preset-printer-qidi.yaml", printer_docs)

    # ---- tool_print presets (Print-located keys from the printer presets) ------------
    tool_docs: list[dict] = []
    for model, info in model_info.items():
        # PrintStudio rejects tool overrides on single-tool printers: single-tool retraction
        # defaults live in the print presets instead (see printer_print_fallback below).
        if info["tool_count"] <= 1:
            continue
        for variant in info["variants"]:
            values, unknown, errors = config_values(
                info["per_variant"][variant], defs, "Print", META_SKIP | ADAPTIVE_BED_MESH_KEYS
            )
            unknown_by_kind["tool_print"].update(unknown)
            errors_by_kind["tool_print"] += errors
            if not values:
                continue
            name = f'{info["display_name"]} ({variant} nozzle) tool'
            tool_docs.append(
                {
                    "kind": "tool_print",
                    "id": name,
                    "name": name,
                    "condition": (
                        f'printer.model == "{model}" and tool.nozzle_diameter == {variant}'
                    ),
                    "values": values,
                }
            )
    # A printer with more than one tool requires at least one tool_print preset per tool.
    write_documents(out_dir / "preset-tool-qidi.yaml", tool_docs)

    # ---- print presets ----------------------------------------------------------------
    # Map printer/model + nozzle -> Print-located printer values, to provide fallback values
    # in the print preset for the tool-overridable retraction/nozzle options.
    def printer_print_fallback(condition: str) -> dict:
        model_match = re.search(r'printer\.model\s*==\s*"([^"]+)"', condition)
        nozzle_match = re.search(r"tool\.nozzle_diameter\s*==\s*([0-9.]+)", condition)
        if model_match and model_match.group(1) in model_info:
            info = model_info[model_match.group(1)]
            variant = nozzle_match.group(1) if nozzle_match else "0.4"
            if variant in info["per_variant"]:
                values, _, _ = config_values(info["per_variant"][variant], defs, "Print", META_SKIP)
                return values
        return {}

    print_docs: list[dict] = []
    for name in ini.sections("print"):
        values_raw = ini.resolve("print", name)
        condition = condition_for_section(ini, "print", name)
        values = printer_print_fallback(condition) if condition else {}
        converted, unknown, errors = config_values(values_raw, defs, "Print", META_SKIP)
        unknown_by_kind["print"].update(unknown)
        errors_by_kind["print"] += errors
        values.update(converted)
        doc = {
            "kind": "print",
            "id": name,
            "name": name,
        }
        if condition:
            doc["condition"] = condition
        doc["values"] = values
        print_docs.append(doc)
    write_documents(out_dir / "preset-print-qidi.yaml", print_docs)

    # ---- filament presets -------------------------------------------------------------
    filament_docs: list[dict] = []
    for name in ini.sections("filament"):
        raw = ini.resolve("filament", name)
        condition = condition_for_section(ini, "filament", name)
        if not condition:
            # A few Generic PP presets in QIDITechnology.ini omit compatible_printers_condition;
            # derive it from the " @<printer> <nozzle> nozzle" suffix when it names a known
            # model + nozzle so they do not show up for unrelated printers.
            for model, info in model_info.items():
                for variant in info["variants"]:
                    if name.endswith(f' @{info["display_name"]} {variant} nozzle'):
                        condition = (
                            f'(printer.model == "{model}" and '
                            f'tool.nozzle_diameter == {variant})'
                        )
                        break
                if condition:
                    break
        values, unknown, errors = config_values(raw, defs, "Filament", META_SKIP)
        unknown_by_kind["filament"].update(unknown)
        errors_by_kind["filament"] += errors
        doc = {
            "kind": "filament",
            "id": name,
            "name": name,
        }
        if condition:
            doc["condition"] = condition
        doc["values"] = values
        filament_docs.append(doc)

    write_documents(out_dir / "preset-filament-qidi.yaml", filament_docs)

    # ---- report -----------------------------------------------------------------------
    print(f"Wrote QIDITechnology {VENDOR_VERSION} to {out_dir}")
    print(f"  printer models: {len(model_info)}")
    print(f"  printer configs: {sum(len(i['variants']) for i in model_info.values())}")
    print(f"  printer presets: {len(printer_docs)}")
    print(f"  tool_print presets: {len(tool_docs)}")
    print(f"  print presets: {len(print_docs)}")
    print(f"  filament presets: {len(filament_docs)}")
    print(f"  assets copied: {sorted(copied_assets)}")
    for kind in ("printer", "tool_print", "print", "filament"):
        if errors_by_kind[kind]:
            print(f"  {kind}: {errors_by_kind[kind]} value conversion error(s) skipped")
    if args.verbose:
        for kind, keys in unknown_by_kind.items():
            print(f"  {kind} unsupported legacy keys: {', '.join(sorted(keys))}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ini",
        default=r"E:\SuperSlicer-3x\resources\profiles\QIDITechnology.ini",
    )
    parser.add_argument(
        "--assets-dir",
        action="append",
        help="Directory with QIDI assets; may be repeated. Defaults to the "
        "SuperSlicer-3x QIDITechnology profile folder.",
    )
    parser.add_argument("--source-root", default=r"E:\PrintStudio\source")
    parser.add_argument("--out", default=r"vendors\QIDITechnology\1.0.0")
    parser.add_argument("--verbose", action="store_true")
    return convert(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
