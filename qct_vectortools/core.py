"""
core.py

QCT Vector Tools business logic — no PyQt widget imports. Functions
take plain data in (QGIS core objects, plain Python values) and
return plain data / QGIS core objects out, accepting an optional
progress_callback instead of touching any UI directly.

Two operations, chosen by the caller based on input layer count:

- combine_layers(): 2+ input layers -> output layer(s), chosen by
  output_mode: "merge" (default) merges them into one layer, or one
  layer per geometry-type family if the inputs mix types and the
  caller asked for that instead of erroring; "separate" skips
  merging and writes one output layer per input layer, unchanged
  except for reprojection and zone clipping. Crop / hide zones are
  optional here — when given, every output is clipped against them
  the same way clip_layer() clips a single layer.
- clip_layer(): 1 input layer -> clipped against crop zones (keep)
  and/or hide zones (exclude), unioned and combined the same way the
  QCT Raster Tools crop/hide-zone system works for rasters. At least
  one zone is required here.

Both write to either a GeoPackage layer or an Esri Shapefile —
output_driver is "GPKG" (default) or "ESRI Shapefile".

progress_callback, where accepted, is called as
progress_callback(item_id, ok, message) — item_id is a feature id or
layer name, ok is a bool, message is a short human string.
"""
import os
import re
import tempfile

from qgis.core import (
    QgsFeature,
    QgsFields,
    QgsField,
    QgsGeometry,
    QgsCoordinateTransform,
    QgsCoordinateTransformContext,
    QgsProject,
    QgsVectorFileWriter,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QVariant

# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


class VectorToolsError(Exception):
    """Base error for combine/clip failures the dialog should surface."""


class MixedGeometryError(VectorToolsError):
    """Raised when combine_layers() is asked to error on mixed geometry
    types (rather than split into per-family output layers)."""


class NoZonesError(VectorToolsError):
    """Raised when clip_layer() is called with no crop and no hide
    zones — there is nothing to clip against."""


# --------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------

# Widening order for reconciling attribute field types across layers.
# Anything that doesn't match cleanly falls back to String, which can
# always represent the value. Keyed/valued by QVariant.Type constants
# — _resolve_variant_type() below translates the final choice into
# whatever QgsField's constructor actually wants on the running QGIS
# version before a new field is built from it.
_TYPE_WIDENING = {
    QVariant.Int: {QVariant.Int, QVariant.LongLong, QVariant.Double},
    QVariant.LongLong: {QVariant.Int, QVariant.LongLong, QVariant.Double},
    QVariant.Double: {QVariant.Int, QVariant.LongLong, QVariant.Double},
}

# QGIS 3.38+ (every QGIS 4.x release included) wants QgsField's type
# argument as a QMetaType.Type; QGIS 3.36 and earlier only accepts the
# older QVariant.Type overload. The QGIS version number alone can't
# decide which to use (PyQt5 exposes QMetaType.Type on older QGIS
# too — it's QgsField's own constructor that differs), so each type
# actually used here is probed once, on first use, and cached.
_RESOLVED_FIELD_TYPES = {}
_METATYPE_NAMES = {
    QVariant.Int: "Int",
    QVariant.LongLong: "LongLong",
    QVariant.Double: "Double",
    QVariant.String: "QString",
}


def _resolve_variant_type(variant_type):
    """Translate a hardcoded QVariant.Type constant (Int/LongLong/
    Double/String — the only ones this module constructs new
    QgsFields with) into whatever QgsField's constructor accepts on
    the running QGIS version. Anything else is passed through
    unchanged (field types read back from an existing layer's own
    fields are already in whatever form this QGIS install expects)."""
    if variant_type in _RESOLVED_FIELD_TYPES:
        return _RESOLVED_FIELD_TYPES[variant_type]

    metatype_name = _METATYPE_NAMES.get(variant_type)
    resolved = variant_type
    if metatype_name is not None:
        try:
            from qgis.PyQt.QtCore import QMetaType
            metatype_value = getattr(QMetaType.Type, metatype_name)
            QgsField("__qct_probe__", metatype_value)
            resolved = metatype_value
        except (TypeError, ImportError, AttributeError):
            resolved = variant_type

    _RESOLVED_FIELD_TYPES[variant_type] = resolved
    return resolved


# Recognised output driver names and the file extension each one uses.
OUTPUT_DRIVERS = {
    "GPKG": ".gpkg",
    "ESRI Shapefile": ".shp",
}


def geometry_family(wkb_type):
    """Return the geometry family for a QGIS WKB type, as a plain int.

    QgsWkbTypes.geometryType() returns QgsWkbTypes.GeometryType on
    QGIS 3.36 and earlier and Qgis.GeometryType on QGIS 3.36+/4.x —
    the same integer codes, but different enum classes, which can
    fail equality/dict-key comparisons against a literal written
    against the other class. Normalising to int() here avoids that
    split entirely rather than comparing enum instances.
    """
    return int(QgsWkbTypes.geometryType(wkb_type))


def group_layers_by_geometry_family(layers):
    """Group input vector layers by geometry family (Point/Line/Polygon).

    Returns a dict {int geometry family code: [layers...]} (see
    geometry_family() for why these are plain ints), preserving the
    input order within each group.
    """
    groups = {}
    for layer in layers:
        family = geometry_family(layer.wkbType())
        groups.setdefault(family, []).append(layer)
    return groups


def _widen_type(existing_type, new_type):
    if existing_type == new_type:
        return existing_type
    widenable = _TYPE_WIDENING.get(existing_type)
    if widenable and new_type in widenable:
        # Prefer Double over Int/LongLong if they ever mix.
        if QVariant.Double in (existing_type, new_type):
            return QVariant.Double
        return existing_type
    # Anything else (string vs date, string vs number, etc.) -> String,
    # which can always hold the value.
    return QVariant.String


def reconcile_field_schema(layers):
    """Build the union field schema across layers for combine_layers().

    Fields are matched by name (case-sensitive). Where the same field
    name appears with different types across layers, the type is
    widened (int/longlong/double mix -> double; anything else ->
    string) so no value is lost.
    """
    order = []
    types = {}
    lengths = {}
    for layer in layers:
        for field in layer.fields():
            name = field.name()
            if name not in types:
                order.append(name)
                types[name] = field.type()
                lengths[name] = field.length()
            else:
                types[name] = _widen_type(types[name], field.type())
                lengths[name] = max(lengths[name], field.length())

    out_fields = QgsFields()
    for name in order:
        field_type = _resolve_variant_type(types[name])
        length = lengths[name] if lengths[name] > 0 else 255
        out_fields.append(QgsField(name, field_type, len=length))
    return out_fields


def _remap_attributes(feature, source_fields, out_fields):
    """Return an attribute list in out_fields order, NULL where the
    source feature has no matching field."""
    values = []
    for out_field in out_fields:
        idx = source_fields.indexOf(out_field.name())
        if idx == -1:
            values.append(None)
        else:
            values.append(feature.attributes()[idx])
    return values


def _promote_to_multi(geometry):
    """Return a copy of geometry converted to its multi-part type."""
    geom = QgsGeometry(geometry)
    geom.convertToMultiType()
    return geom


def transform_geometry(geometry, source_crs, dest_crs):
    """Return a copy of geometry reprojected from source_crs to
    dest_crs (a no-op copy if the CRSes already match). Public so
    dialog.py can reproject zone geometries into a layer's (or the
    combine output's) CRS before calling clip_layer() / combine_layers()."""
    if source_crs == dest_crs:
        return QgsGeometry(geometry)
    xform = QgsCoordinateTransform(
        source_crs, dest_crs, QgsCoordinateTransformContext()
    )
    geom = QgsGeometry(geometry)
    geom.transform(xform)
    return geom


def union_zones(zones):
    """Union a list of QgsGeometry into one geometry, or None if the
    list is empty."""
    if not zones:
        return None
    unioned = QgsGeometry.unaryUnion(list(zones))
    if unioned is None or unioned.isEmpty():
        return None
    return unioned


def apply_zones(geometry, keep_area, exclude_area):
    """Clip one geometry against a keep area (intersection, from
    unioned crop zones) and an exclude area (difference, from unioned
    hide zones). Either may be None to skip that step. Returns the
    clipped geometry, or None if nothing of it survives."""
    if keep_area is not None:
        geometry = geometry.intersection(keep_area)
        if geometry is None or geometry.isEmpty():
            return None
    if exclude_area is not None:
        geometry = geometry.difference(exclude_area)
        if geometry is None or geometry.isEmpty():
            return None
    return geometry


def _sanitize_layer_name(name):
    """Turn an input layer's display name into something safe to use
    as a GeoPackage layer name / Shapefile filename fragment."""
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", name.strip())
    cleaned = cleaned.strip("_")
    return cleaned or "layer"


def make_temp_output_path(driver_name):
    """Return a path to a new, unique temp file for when the user
    hasn't chosen an output location. Uses tempfile.mkstemp() — never
    the insecure, race-prone tempfile.mktemp() — purely to get a
    guaranteed-unique path; the placeholder file it creates is removed
    immediately afterwards, since the vector writer needs to create
    the real output fresh itself (GPKG in particular treats a
    pre-existing, non-empty-but-not-really-a-GeoPackage file as
    corrupt rather than as "doesn't exist yet")."""
    ext = OUTPUT_DRIVERS.get(driver_name, "")
    fd, path = tempfile.mkstemp(prefix="qct_vectortools_", suffix=ext)
    os.close(fd)
    os.remove(path)
    return path


def resolve_output_path(base_path, suffix, driver_name):
    """Return the file path to write to for one output layer.

    With no suffix (the single-output case), this is just base_path.
    With a suffix (combine_layers() splitting mixed geometry types
    into several outputs), a GeoPackage keeps one file and
    distinguishes outputs by layer name instead, so the path is
    unchanged; a Shapefile is one file per layer, so the suffix is
    inserted before the extension. Public so dialog.py can work out
    the same paths again afterwards (e.g. to add results to the map).
    """
    if not suffix or driver_name == "GPKG":
        return base_path
    root, ext = os.path.splitext(base_path)
    if not ext:
        ext = OUTPUT_DRIVERS.get(driver_name, "")
    return f"{root}{suffix}{ext}"


def _create_vector_writer(fields, wkb_type, crs, file_path, layer_name, driver_name):
    """Create (or overwrite) one output vector layer using the current
    QgsVectorFileWriter API (writeAsVectorFormatV3 requires a
    SaveVectorOptions object via create(); the old positional-args
    constructor is removed in current QGIS).

    A GeoPackage can hold several distinct layers in one file, so an
    existing file gets a new/overwritten layer rather than being
    replaced outright. A Shapefile is one layer per file, so an
    existing file is simply overwritten.
    """
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = driver_name
    options.layerName = layer_name
    options.fileEncoding = "UTF-8"
    if driver_name == "GPKG" and os.path.exists(file_path):
        options.actionOnExistingFile = (
            QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
        )
    else:
        options.actionOnExistingFile = (
            QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
        )

    writer = QgsVectorFileWriter.create(
        file_path,
        fields,
        wkb_type,
        crs,
        QgsProject.instance().transformContext(),
        options,
    )
    if writer.hasError() != QgsVectorFileWriter.WriterError.NoError:
        message = writer.errorMessage()
        del writer
        raise VectorToolsError(
            f"Could not create output layer '{layer_name}' in "
            f"{file_path}: {message}"
        )
    return writer


# --------------------------------------------------------------------------
# Combine (2+ input layers)
# --------------------------------------------------------------------------

# QgsWkbTypes.GeometryType is kept around as a deprecated-but-present
# alias on every QGIS 4.x build (see the QCT Standard §8.1), so this
# always resolves at import time regardless of version; keyed by
# int() to match geometry_family()'s normalised return value.
_FAMILY_LABELS = {
    int(QgsWkbTypes.GeometryType.PointGeometry): "points",
    int(QgsWkbTypes.GeometryType.LineGeometry): "lines",
    int(QgsWkbTypes.GeometryType.PolygonGeometry): "polygons",
}


def combine_layers(
    layers,
    output_path,
    output_layer_name,
    mixed_geometry_handling="separate_layers",
    output_crs=None,
    crop_zones=None,
    hide_zones=None,
    output_driver="GPKG",
    output_mode="merge",
    progress_callback=None,
):
    """Combine 2+ vector layers, in the given stacking order (first =
    bottom), into output layer(s).

    layers: ordered list of QgsVectorLayer (2 or more).
    output_mode: "merge" (default) writes one output layer (or one
      per geometry-type family — see mixed_geometry_handling);
      "separate" skips merging entirely and writes one output layer
      per input layer, named "<output_layer_name>_<input layer
      name>", each keeping its own field schema untouched. In
      "separate" mode, mixed_geometry_handling is ignored — each
      input layer is independent, so mixing geometry types across
      inputs is never a problem.
    mixed_geometry_handling: only used when output_mode="merge" —
      "separate_layers" writes one output layer per geometry family,
      suffixed "_points"/"_lines"/"_polygons"; "error" raises
      MixedGeometryError instead.
    output_crs: QgsCoordinateReferenceSystem to write in; defaults to
      the first layer's CRS.
    crop_zones / hide_zones: optional lists of QgsGeometry, already
      in output_crs, applied to every output exactly like
      clip_layer() — crop zones unioned and intersected (kept), hide
      zones unioned and subtracted (excluded). Both are optional for
      combine; leave both empty/None to combine without clipping.
    output_driver: "GPKG" (default) or "ESRI Shapefile".
    Returns a dict {output_layer_name_used: feature_count_written}.
    """
    if len(layers) < 2:
        raise VectorToolsError("combine_layers() needs at least 2 input layers")
    if output_driver not in OUTPUT_DRIVERS:
        raise VectorToolsError(f"Unknown output driver '{output_driver}'")
    if output_mode not in ("merge", "separate"):
        raise VectorToolsError(f"Unknown output_mode '{output_mode}'")

    dest_crs = output_crs or layers[0].crs()
    keep_area = union_zones(crop_zones)
    exclude_area = union_zones(hide_zones)

    if output_mode == "separate":
        return _combine_separate(
            layers,
            output_path,
            output_layer_name,
            dest_crs,
            keep_area,
            exclude_area,
            output_driver,
            progress_callback,
        )

    groups = group_layers_by_geometry_family(layers)

    if len(groups) > 1 and mixed_geometry_handling == "error":
        family_names = ", ".join(
            _FAMILY_LABELS.get(f, str(f)) for f in groups
        )
        raise MixedGeometryError(
            f"Input layers mix geometry types ({family_names}); combining "
            "them into one layer would drop or corrupt geometry. Choose "
            "'write one layer per geometry type' instead, or pick "
            "layers that share a geometry type."
        )

    results = {}
    multi_family = len(groups) > 1
    for family, family_layers in groups.items():
        suffix = f"_{_FAMILY_LABELS.get(family, 'geom')}" if multi_family else ""
        layer_name = f"{output_layer_name}{suffix}"
        file_path = resolve_output_path(output_path, suffix, output_driver)

        out_fields = reconcile_field_schema(family_layers)
        sample_wkb = QgsWkbTypes.multiType(family_layers[0].wkbType())
        writer = _create_vector_writer(
            out_fields, sample_wkb, dest_crs, file_path, layer_name, output_driver
        )

        written = 0
        try:
            for layer in family_layers:
                source_fields = layer.fields()
                source_crs = layer.crs()
                for feature in layer.getFeatures():
                    try:
                        geom = feature.geometry()
                        if geom is None or geom.isEmpty():
                            continue
                        geom = transform_geometry(geom, source_crs, dest_crs)

                        geom = apply_zones(geom, keep_area, exclude_area)
                        if geom is None:
                            continue

                        geom = _promote_to_multi(geom)

                        out_feature = QgsFeature(out_fields)
                        out_feature.setGeometry(geom)
                        out_feature.setAttributes(
                            _remap_attributes(feature, source_fields, out_fields)
                        )
                        writer.addFeature(out_feature)
                        written += 1
                    except Exception as e:  # noqa: BLE001 — one bad
                        # feature in a batch must not abort the whole
                        # combine; log it and keep going.
                        if progress_callback:
                            progress_callback(
                                f"{layer.name()}:{feature.id()}",
                                False,
                                f"skipped — {e}",
                            )
                if progress_callback:
                    progress_callback(
                        layer.name(), True, f"merged into '{layer_name}'"
                    )
        finally:
            del writer

        results[layer_name] = written

    return results


def _combine_separate(
    layers,
    output_path,
    output_layer_name,
    dest_crs,
    keep_area,
    exclude_area,
    output_driver,
    progress_callback,
):
    """output_mode="separate" path for combine_layers(): one output
    layer per input layer, no merging, each keeping its own field
    schema. Crop/hide zones (already unioned) and reprojection to
    dest_crs still apply, same as the merge path."""
    used_names = set()
    results = {}
    for layer in layers:
        base_suffix = f"_{_sanitize_layer_name(layer.name())}"
        suffix = base_suffix
        n = 2
        while suffix in used_names:
            suffix = f"{base_suffix}_{n}"
            n += 1
        used_names.add(suffix)

        layer_name = f"{output_layer_name}{suffix}"
        file_path = resolve_output_path(output_path, suffix, output_driver)

        fields = layer.fields()
        wkb_type = QgsWkbTypes.multiType(layer.wkbType())
        source_crs = layer.crs()
        writer = _create_vector_writer(
            fields, wkb_type, dest_crs, file_path, layer_name, output_driver
        )

        written = 0
        try:
            for feature in layer.getFeatures():
                try:
                    geom = feature.geometry()
                    if geom is None or geom.isEmpty():
                        continue
                    geom = transform_geometry(geom, source_crs, dest_crs)

                    geom = apply_zones(geom, keep_area, exclude_area)
                    if geom is None:
                        continue

                    geom = _promote_to_multi(geom)

                    out_feature = QgsFeature(fields)
                    out_feature.setGeometry(geom)
                    out_feature.setAttributes(feature.attributes())
                    writer.addFeature(out_feature)
                    written += 1
                except Exception as e:  # noqa: BLE001 — one bad feature
                    # must not abort the whole layer; log it and continue.
                    if progress_callback:
                        progress_callback(
                            f"{layer.name()}:{feature.id()}",
                            False,
                            f"skipped — {e}",
                        )
            if progress_callback:
                progress_callback(layer.name(), True, f"written as '{layer_name}'")
        finally:
            del writer

        results[layer_name] = written

    return results


# --------------------------------------------------------------------------
# Clip (1 input layer, crop / hide zones)
# --------------------------------------------------------------------------


def clip_layer(
    layer,
    crop_zones,
    hide_zones,
    output_path,
    output_layer_name,
    output_driver="GPKG",
    progress_callback=None,
):
    """Clip a single vector layer against crop zones (keep) and hide
    zones (exclude), writing the result to one output layer.

    crop_zones / hide_zones: lists of QgsGeometry, already in the
    layer's CRS (the caller — dialog.py — reprojects zones drawn on
    the map canvas or taken from a layer in a different CRS before
    calling this). Crop zones are unioned to form the area kept;
    hide zones are unioned and subtracted from it. At least one zone
    (of either kind) is required.
    output_driver: "GPKG" (default) or "ESRI Shapefile".
    Returns the number of features written.
    """
    if output_driver not in OUTPUT_DRIVERS:
        raise VectorToolsError(f"Unknown output driver '{output_driver}'")

    keep_area = union_zones(crop_zones)
    exclude_area = union_zones(hide_zones)

    if keep_area is None and exclude_area is None:
        raise NoZonesError(
            "No crop or hide zones were given — draw at least one zone "
            "on the map, or load one from a layer, before clipping."
        )

    fields = layer.fields()
    wkb_type = layer.wkbType()
    crs = layer.crs()

    writer = _create_vector_writer(
        fields, wkb_type, crs, output_path, output_layer_name, output_driver
    )

    written = 0
    try:
        for feature in layer.getFeatures():
            try:
                geom = feature.geometry()
                if geom is None or geom.isEmpty():
                    continue

                geom = apply_zones(geom, keep_area, exclude_area)
                if geom is None:
                    continue

                out_feature = QgsFeature(fields)
                out_feature.setGeometry(geom)
                out_feature.setAttributes(feature.attributes())
                writer.addFeature(out_feature)
                written += 1
                if progress_callback:
                    progress_callback(feature.id(), True, "clipped")
            except Exception as e:  # noqa: BLE001 — one bad feature
                # must not abort the whole clip; log it and continue.
                if progress_callback:
                    progress_callback(feature.id(), False, f"skipped — {e}")
    finally:
        del writer

    return written
