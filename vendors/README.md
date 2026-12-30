# Vendors

Put one folder per printer brand here, e.g. `vendors/Creality/1.0.0/`.

Each `<version>` folder is a complete PrintStudio 3 vendor bundle:

- `vendor.yaml` — `kind: vendor`, `id: <Vendor>` (must equal folder name), `name`, `version: <version>`
  (must equal folder name), `features`
- `preset-printer-*.yaml` — printers, tools, sheets, printer configs
- `preset-print-*.yaml` — print settings
- `preset-filament-*.yaml` — filament presets
- assets — bed models, textures, thumbnails referenced by the presets

Use `resources/presets/prusa-research-fff/PrusaResearch/` in the PrintStudio source as the
reference for the file format. Then run `tools/build_repo.py` to publish the bundle at the
repository root.
