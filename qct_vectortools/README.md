# QCT Vector Tools

Part of the [QCivilTools](https://github.com/QCivilTools) suite of QGIS
plugins for civil and hydraulic engineering.

A single, tab-free window for two related vector operations, chosen
automatically from the number of input layers:

- **Combine** (2+ input layers) — choose one of two output layer
  modes: merge them, in a user-controlled stacking order, into one
  output layer (attribute fields unioned across all inputs, a field
  missing from one layer NULL for its features; mixed geometry types
  can split into one output layer per geometry type, or error), or
  write one output layer per input layer, each kept as-is apart from
  reprojection and zone clipping. Crop/hide zones are optional in
  either mode — when set, they clip every output the same way Clip
  does.
- **Clip** (1 input layer) — clip it against **crop zones** (kept)
  and **hide zones** (excluded), each drawn live on the map as a box
  or polygon, or taken from an existing polygon layer, shown as red
  overlays while editing. Crop zones are unioned to form the kept
  area; hide zones are unioned and subtracted from it. At least one
  zone is required.

The result is written to either a GeoPackage layer or an Esri
Shapefile, with an option to add it to the map on completion.

## Installation

Download the latest release ZIP and install it via
**QGIS → Plugins → Manage and Install Plugins → Install from ZIP**.

## Usage

1. Open **QCivilTools → Vector Tools**.
2. Add 2 or more layers to Combine, or 1 layer to Clip.
3. Optionally (required for Clip) draw or import crop/hide zones.
4. For Combine: set how mixed geometry types should be handled, and
   the output CRS.
5. Choose the output format (GeoPackage or Shapefile), file, and
   layer name, then **Run**.

## Development

See `QCT-Plugin-Structure-Standard.md` in the QCivilTools organisation
for the shared conventions this plugin follows (menu/toolbar
registration, `metadata.txt` fields, icon branding, security
checklist, etc.).

## License

GPL-3.0-or-later. See `LICENSE`.
