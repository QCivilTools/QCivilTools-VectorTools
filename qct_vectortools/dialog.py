"""
dialog.py

QCT Vector Tools UI — a non-modal QDialog wiring the map-drawn crop
/ hide zones and the input-layer stack to core.py. Left column:
Input Layers, Crop / Hide Zones, Combine Options, Output, and a
progress bar + status log, each in its own QGroupBox, top-to-bottom.
Right column: a QTextBrowser Help/About panel.
"""
import configparser
import os

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSplitter,
    QTextBrowser,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsMapLayerProxyModel,
    QgsProject,
    QgsWkbTypes,
)
from qgis.gui import QgsMapLayerComboBox

from . import core
from .maptool import ZoneDrawMapTool, ZoneOverlayManager

PLUGIN_DIR = os.path.dirname(__file__)


def _plugin_version():
    metadata_path = os.path.join(PLUGIN_DIR, "metadata.txt")
    parser = configparser.ConfigParser()
    parser.read(metadata_path)
    try:
        return parser.get("general", "version")
    except (configparser.NoSectionError, configparser.NoOptionError):
        return "?"


HELP_HTML = """
<h3>QCT Vector Tools __VERSION__</h3>
<p>Combine or clip vector layers into a single output layer — a
GeoPackage layer or an Esri Shapefile. Part of the QCivilTools
suite.</p>

<h4>Mode</h4>
<p>The mode is chosen automatically from how many layers are in the
<b>Input Layers</b> list:</p>
<ul>
<li><b>Combine</b> — 2 or more input layers. Choose one of two output
layer modes: merge them, in the listed order (top of list = last
written), into one output layer — attribute fields are unioned
across all inputs (a field missing from one layer is left NULL for
its features), and if the inputs mix geometry types
(points/lines/polygons), choose whether to write one output layer
per geometry type or stop with an error — or write one output layer
per input layer, unchanged except for reprojection and zone
clipping (mixed geometry types are never a problem in this mode,
since nothing is merged).</li>
<li><b>Clip</b> — exactly 1 input layer. It is clipped against
<b>crop zones</b> (kept) and <b>hide zones</b> (excluded). At least
one zone is required.</li>
</ul>

<h4>Crop / Hide zones</h4>
<p>Available in both modes — a Combine can be clipped to an area just
like a single-layer Clip, applied to the merged result. Draw a box
(click-drag) or a polygon (click to add each vertex, double-click,
Enter, or right-click to finish, Escape to cancel), or take a zone
from an existing polygon layer. Crop zones are unioned to form the
kept area; hide zones are unioned and subtracted from it. Zones are
shown as red overlays on the canvas — solid for crop, dashed for
hide — while this window is open. In Combine mode, zones are
optional; in Clip mode, at least one is required.</p>

<h4>Output</h4>
<p>Choose GeoPackage or Esri Shapefile. For GeoPackage, an existing
layer of the same name in the chosen .gpkg file is overwritten. For
Shapefile, each output layer is its own .shp file (a mixed-geometry
Combine split into several layers writes several .shp files, named
with a _points/_lines/_polygons suffix). Leave the output file blank
to write to a temporary file instead — useful for a quick one-off
result; tick "Add result to map" (on by default) to make sure you
can still get to it afterwards.</p>
"""


class VectorToolsDialog(QDialog):
    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.setWindowTitle("QCT Vector Tools")
        self.resize(1040, 780)
        self.setMinimumSize(760, 560)

        self._input_layers = []  # ordered list of QgsVectorLayer
        self._zones = []  # list of dicts: id, kind, geometry(project CRS), source
        self._next_zone_id = 1
        self._active_draw_tool = None
        self._overlay_manager = ZoneOverlayManager(self.canvas)

        self.session_layer_ids = []
        self.session_group_names = []

        self._build_ui()
        self._refresh_mode()
        self._center_on_main_window()

    def _center_on_main_window(self):
        # Qt's default placement for a non-modal child dialog is not
        # reliable (it can land off-screen or tucked behind the QGIS
        # window, especially over remote desktop/VMs) — centre it over
        # the QGIS main window explicitly instead.
        main_window = self.iface.mainWindow()
        if main_window is None:
            return
        parent_geom = main_window.frameGeometry()
        x = parent_geom.x() + (parent_geom.width() - self.width()) // 2
        y = parent_geom.y() + (parent_geom.height() - self.height()) // 2
        self.move(max(x, 0), max(y, 0))

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        outer = QHBoxLayout(self)
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        outer.addWidget(splitter)

        left = QVBoxLayout()
        left.setSpacing(8)
        left_widget = QWidget()
        left_widget.setLayout(left)

        left_scroll = QScrollArea()
        left_scroll.setWidget(left_widget)
        left_scroll.setWidgetResizable(True)
        left_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        splitter.addWidget(left_scroll)

        left.addWidget(self._build_input_layers_group())
        left.addWidget(self._build_zones_group())
        left.addWidget(self._build_combine_options_group())
        left.addWidget(self._build_output_group())
        left.addWidget(self._build_run_group())

        right = self._build_help_panel()
        splitter.addWidget(right)
        splitter.setSizes([680, 360])
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)

    def _build_input_layers_group(self):
        group = QGroupBox("Input Layers")
        layout = QVBoxLayout(group)

        self.mode_label = QLabel("Mode: —")
        self.mode_label.setStyleSheet("font-weight: bold;")
        layout.addWidget(self.mode_label)

        self.layer_list = QListWidget()
        self.layer_list.setMinimumHeight(110)
        self.layer_list.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        layout.addWidget(self.layer_list)

        picker_row = QHBoxLayout()
        self.layer_picker = QgsMapLayerComboBox()
        self.layer_picker.setFilters(QgsMapLayerProxyModel.Filter.VectorLayer)
        picker_row.addWidget(self.layer_picker, 1)
        add_btn = QPushButton("Add")
        add_btn.clicked.connect(self._add_layer_from_picker)
        picker_row.addWidget(add_btn)
        layout.addLayout(picker_row)

        btn_row = QHBoxLayout()
        remove_btn = QPushButton("Remove")
        remove_btn.clicked.connect(self._remove_selected_layer)
        up_btn = QPushButton("Move Up")
        up_btn.clicked.connect(self._move_layer_up)
        down_btn = QPushButton("Move Down")
        down_btn.clicked.connect(self._move_layer_down)
        for b in (remove_btn, up_btn, down_btn):
            btn_row.addWidget(b)
        layout.addLayout(btn_row)

        return group

    def _build_zones_group(self):
        self.zones_group = QGroupBox("Crop / Hide Zones")
        layout = QVBoxLayout(self.zones_group)

        self.zones_hint = QLabel(
            "Optional in Combine mode; required in Clip mode."
        )
        self.zones_hint.setStyleSheet("color: gray;")
        layout.addWidget(self.zones_hint)

        self.zone_list = QListWidget()
        self.zone_list.setMinimumHeight(90)
        layout.addWidget(self.zone_list)

        draw_row = QHBoxLayout()
        crop_box_btn = QPushButton("Draw Crop Zone (Box)")
        crop_box_btn.clicked.connect(lambda: self._start_draw("crop", "box"))
        crop_poly_btn = QPushButton("Draw Crop Zone (Polygon)")
        crop_poly_btn.clicked.connect(lambda: self._start_draw("crop", "polygon"))
        for b in (crop_box_btn, crop_poly_btn):
            draw_row.addWidget(b)
        layout.addLayout(draw_row)

        draw_row2 = QHBoxLayout()
        hide_box_btn = QPushButton("Draw Hide Zone (Box)")
        hide_box_btn.clicked.connect(lambda: self._start_draw("hide", "box"))
        hide_poly_btn = QPushButton("Draw Hide Zone (Polygon)")
        hide_poly_btn.clicked.connect(lambda: self._start_draw("hide", "polygon"))
        for b in (hide_box_btn, hide_poly_btn):
            draw_row2.addWidget(b)
        layout.addLayout(draw_row2)

        from_layer_row = QHBoxLayout()
        self.zone_layer_picker = QgsMapLayerComboBox()
        self.zone_layer_picker.setFilters(QgsMapLayerProxyModel.Filter.PolygonLayer)
        from_layer_row.addWidget(self.zone_layer_picker, 1)
        self.zone_layer_kind = QComboBox()
        self.zone_layer_kind.addItems(["Crop", "Hide"])
        from_layer_row.addWidget(self.zone_layer_kind)
        from_layer_btn = QPushButton("Add From Layer")
        from_layer_btn.clicked.connect(self._add_zone_from_layer)
        from_layer_row.addWidget(from_layer_btn)
        layout.addLayout(from_layer_row)

        zone_btn_row = QHBoxLayout()
        remove_zone_btn = QPushButton("Remove Selected Zone")
        remove_zone_btn.clicked.connect(self._remove_selected_zone)
        clear_zones_btn = QPushButton("Clear All Zones")
        clear_zones_btn.clicked.connect(self._clear_zones)
        zone_btn_row.addWidget(remove_zone_btn)
        zone_btn_row.addWidget(clear_zones_btn)
        layout.addLayout(zone_btn_row)

        return self.zones_group

    def _build_combine_options_group(self):
        self.combine_group = QGroupBox("Combine Options")
        layout = QVBoxLayout(self.combine_group)

        layout.addWidget(QLabel("Output layers:"))
        self.output_mode_merge_radio = QRadioButton(
            "Merge into one layer (or split by geometry type)"
        )
        self.output_mode_merge_radio.setChecked(True)
        self.output_mode_separate_radio = QRadioButton(
            "Write one output layer per input layer"
        )
        self.output_mode_merge_radio.toggled.connect(self._on_output_mode_toggled)
        layout.addWidget(self.output_mode_merge_radio)
        layout.addWidget(self.output_mode_separate_radio)

        self.mixed_geom_label = QLabel("If input layers mix geometry types:")
        layout.addWidget(self.mixed_geom_label)
        self.mixed_split_radio = QRadioButton(
            "Write one output layer per geometry type"
        )
        self.mixed_split_radio.setChecked(True)
        self.mixed_error_radio = QRadioButton("Stop with an error")
        layout.addWidget(self.mixed_split_radio)
        layout.addWidget(self.mixed_error_radio)

        crs_row = QHBoxLayout()
        crs_row.addWidget(QLabel("Output CRS:"))
        self.crs_combo = QComboBox()
        self.crs_combo.addItem("Same as first input layer", None)
        self.crs_combo.addItem(
            f"Project CRS ({QgsProject.instance().crs().authid()})",
            QgsProject.instance().crs(),
        )
        crs_row.addWidget(self.crs_combo, 1)
        layout.addLayout(crs_row)

        self._on_output_mode_toggled()
        return self.combine_group

    def _on_output_mode_toggled(self):
        # The mixed-geometry-handling choice only matters when
        # merging; in "one output layer per input layer" mode, each
        # input stays independent, so mixed geometry types are never
        # a problem.
        merging = self.output_mode_merge_radio.isChecked()
        self.mixed_geom_label.setEnabled(merging)
        self.mixed_split_radio.setEnabled(merging)
        self.mixed_error_radio.setEnabled(merging)

    def _build_output_group(self):
        group = QGroupBox("Output")
        layout = QVBoxLayout(group)

        format_row = QHBoxLayout()
        format_row.addWidget(QLabel("Format:"))
        self.output_format_combo = QComboBox()
        self.output_format_combo.addItem("GeoPackage (.gpkg)", "GPKG")
        self.output_format_combo.addItem("Esri Shapefile (.shp)", "ESRI Shapefile")
        self.output_format_combo.currentIndexChanged.connect(
            self._on_output_format_changed
        )
        format_row.addWidget(self.output_format_combo, 1)
        layout.addLayout(format_row)

        path_row = QHBoxLayout()
        self.output_path_label = QLabel("GeoPackage:")
        path_row.addWidget(self.output_path_label)
        self.output_path_edit = QLineEdit()
        self.output_path_edit.setPlaceholderText(
            "Leave blank to write to a temporary file"
        )
        path_row.addWidget(self.output_path_edit, 1)
        browse_btn = QPushButton("Browse…")
        browse_btn.clicked.connect(self._browse_output_file)
        path_row.addWidget(browse_btn)
        layout.addLayout(path_row)

        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("Output layer name:"))
        self.output_layer_name_edit = QLineEdit("combined")
        name_row.addWidget(self.output_layer_name_edit, 1)
        layout.addLayout(name_row)

        self.add_to_map_checkbox = QCheckBox("Add result to map when done")
        self.add_to_map_checkbox.setChecked(True)
        layout.addWidget(self.add_to_map_checkbox)

        return group

    def _on_output_format_changed(self):
        driver = self.output_format_combo.currentData()
        ext = core.OUTPUT_DRIVERS.get(driver, "")
        label = "GeoPackage:" if driver == "GPKG" else "Shapefile:"
        self.output_path_label.setText(label)

        path = self.output_path_edit.text().strip()
        if path:
            root, current_ext = os.path.splitext(path)
            if current_ext.lower() in core.OUTPUT_DRIVERS.values():
                self.output_path_edit.setText(root + ext)

    def _build_run_group(self):
        group = QGroupBox("Run")
        layout = QVBoxLayout(group)

        self.run_button = QPushButton("Run")
        self.run_button.clicked.connect(self._run)
        layout.addWidget(self.run_button)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)

        self.status_log = QTextEdit()
        self.status_log.setReadOnly(True)
        self.status_log.setMinimumHeight(100)
        self.status_log.setMaximumHeight(140)
        layout.addWidget(self.status_log)

        return group

    def _build_help_panel(self):
        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        browser.setHtml(HELP_HTML.replace("__VERSION__", _plugin_version()))
        return browser

    # ------------------------------------------------------------------
    # Input layer list
    # ------------------------------------------------------------------

    def _add_layer_from_picker(self):
        layer = self.layer_picker.currentLayer()
        if layer is None:
            return
        if layer in self._input_layers:
            self._log(f"'{layer.name()}' is already in the input list.")
            return
        self._input_layers.append(layer)
        self._refresh_layer_list_widget()
        self._refresh_mode()

    def _remove_selected_layer(self):
        row = self.layer_list.currentRow()
        if row < 0:
            return
        del self._input_layers[row]
        self._refresh_layer_list_widget()
        self._refresh_mode()

    def _move_layer_up(self):
        row = self.layer_list.currentRow()
        if row <= 0:
            return
        self._input_layers[row - 1], self._input_layers[row] = (
            self._input_layers[row],
            self._input_layers[row - 1],
        )
        self._refresh_layer_list_widget()
        self.layer_list.setCurrentRow(row - 1)

    def _move_layer_down(self):
        row = self.layer_list.currentRow()
        if row < 0 or row >= len(self._input_layers) - 1:
            return
        self._input_layers[row + 1], self._input_layers[row] = (
            self._input_layers[row],
            self._input_layers[row + 1],
        )
        self._refresh_layer_list_widget()
        self.layer_list.setCurrentRow(row + 1)

    def _refresh_layer_list_widget(self):
        self.layer_list.clear()
        for layer in self._input_layers:
            geom_name = QgsWkbTypes.geometryDisplayString(
                QgsWkbTypes.geometryType(layer.wkbType())
            )
            item = QListWidgetItem(
                f"{layer.name()}  [{geom_name}, {layer.featureCount()} features]"
            )
            self.layer_list.addItem(item)

    def _refresh_mode(self):
        count = len(self._input_layers)
        if count >= 2:
            self.mode_label.setText("Mode: Combine (2+ input layers)")
            self.combine_group.setEnabled(True)
        elif count == 1:
            self.mode_label.setText("Mode: Clip (1 input layer)")
            self.combine_group.setEnabled(False)
        else:
            self.mode_label.setText("Mode: — (add 2+ layers to Combine, or 1 to Clip)")
            self.combine_group.setEnabled(False)
        # Crop/hide zones apply to either mode — optional for Combine,
        # required for Clip — so the group stays enabled once there's
        # at least one input layer to apply them to.
        self.zones_group.setEnabled(count >= 1)

    # ------------------------------------------------------------------
    # Zones
    # ------------------------------------------------------------------

    def _start_draw(self, kind, shape):
        if self._active_draw_tool is not None:
            self.canvas.unsetMapTool(self._active_draw_tool)
        tool = ZoneDrawMapTool(self.canvas, shape=shape)
        tool.zoneFinished.connect(lambda geom: self._on_zone_drawn(geom, kind))
        tool.zoneCancelled.connect(self._on_zone_draw_cancelled)
        self._active_draw_tool = tool
        self.canvas.setMapTool(tool)
        self._log(
            f"Draw a {shape} on the map for the new {kind} zone "
            "(Escape to cancel)."
        )

    def _on_zone_drawn(self, geometry, kind):
        zone_id = self._next_zone_id
        self._next_zone_id += 1
        self._zones.append(
            {
                "id": zone_id,
                "kind": kind,
                "geometry": geometry,
                "crs": self.canvas.mapSettings().destinationCrs(),
                "source": "drawn",
            }
        )
        self._overlay_manager.add_zone(zone_id, geometry, kind)
        self._refresh_zone_list_widget()
        self.canvas.unsetMapTool(self._active_draw_tool)
        self._active_draw_tool = None
        self._log(f"Added {kind} zone #{zone_id} (drawn).")

    def _on_zone_draw_cancelled(self):
        if self._active_draw_tool is not None:
            self.canvas.unsetMapTool(self._active_draw_tool)
            self._active_draw_tool = None
        self._log("Zone drawing cancelled.")

    def _add_zone_from_layer(self):
        layer = self.zone_layer_picker.currentLayer()
        if layer is None:
            self._log("Pick a polygon layer first.")
            return
        kind = "crop" if self.zone_layer_kind.currentText() == "Crop" else "hide"
        geometries = [f.geometry() for f in layer.getFeatures() if f.geometry()]
        if not geometries:
            self._log(f"'{layer.name()}' has no usable features.")
            return
        from qgis.core import QgsGeometry

        unioned = QgsGeometry.unaryUnion(geometries)
        zone_id = self._next_zone_id
        self._next_zone_id += 1
        self._zones.append(
            {
                "id": zone_id,
                "kind": kind,
                "geometry": unioned,
                "crs": layer.crs(),
                "source": f"layer:{layer.name()}",
            }
        )
        self._overlay_manager.add_zone(zone_id, unioned, kind)
        self._refresh_zone_list_widget()
        self._log(f"Added {kind} zone #{zone_id} (from layer '{layer.name()}').")

    def _remove_selected_zone(self):
        row = self.zone_list.currentRow()
        if row < 0:
            return
        zone = self._zones.pop(row)
        self._overlay_manager.remove_zone(zone["id"])
        self._refresh_zone_list_widget()

    def _clear_zones(self):
        self._zones = []
        self._overlay_manager.clear()
        self._refresh_zone_list_widget()

    def _refresh_zone_list_widget(self):
        self.zone_list.clear()
        for zone in self._zones:
            label = f"#{zone['id']}  {zone['kind'].upper()}  ({zone['source']})"
            self.zone_list.addItem(QListWidgetItem(label))

    # ------------------------------------------------------------------
    # Output / run
    # ------------------------------------------------------------------

    def _browse_output_file(self):
        driver = self.output_format_combo.currentData()
        if driver == "GPKG":
            caption, file_filter, default_ext = (
                "Choose output GeoPackage", "GeoPackage (*.gpkg)", ".gpkg"
            )
        else:
            caption, file_filter, default_ext = (
                "Choose output Shapefile", "Esri Shapefile (*.shp)", ".shp"
            )
        path, _ = QFileDialog.getSaveFileName(self, caption, "", file_filter)
        if path:
            if not path.lower().endswith(default_ext):
                path += default_ext
            self.output_path_edit.setText(path)

    def _log(self, message):
        self.status_log.append(message)

    def _run(self):
        output_path = self.output_path_edit.text().strip()
        output_name = self.output_layer_name_edit.text().strip()
        output_driver = self.output_format_combo.currentData()
        count = len(self._input_layers)

        if not output_path:
            output_path = core.make_temp_output_path(output_driver)
            self.output_path_edit.setText(output_path)
            self._log(f"No output file chosen — writing to a temporary file: {output_path}")

        if not output_name:
            output_name = "combined" if count >= 2 else "clipped"
            self.output_layer_name_edit.setText(output_name)

        self.run_button.setEnabled(False)
        self.progress_bar.setVisible(True)
        try:
            if count >= 2:
                self._run_combine(output_path, output_name, output_driver)
            elif count == 1:
                self._run_clip(output_path, output_name, output_driver)
            else:
                QMessageBox.warning(
                    self, "QCT Vector Tools",
                    "Add 2+ layers to Combine, or 1 layer to Clip.",
                )
        except core.VectorToolsError as e:
            self._log(f"ERROR: {e}")
            QMessageBox.critical(self, "QCT Vector Tools", str(e))
        finally:
            self.run_button.setEnabled(True)
            self.progress_bar.setVisible(False)

    def _pump_progress(self, item_id, ok, message):
        prefix = "OK" if ok else "SKIP"
        self._log(f"[{prefix}] {item_id}: {message}")
        QApplication.processEvents()

    def _run_combine(self, output_path, output_name, output_driver):
        crs = self.crs_combo.currentData()
        if not isinstance(crs, QgsCoordinateReferenceSystem):
            crs = None
        dest_crs = crs or self._input_layers[0].crs()
        handling = "error" if self.mixed_error_radio.isChecked() else "separate_layers"
        output_mode = (
            "separate" if self.output_mode_separate_radio.isChecked() else "merge"
        )

        crop_geoms = [
            core.transform_geometry(z["geometry"], z["crs"], dest_crs)
            for z in self._zones
            if z["kind"] == "crop"
        ]
        hide_geoms = [
            core.transform_geometry(z["geometry"], z["crs"], dest_crs)
            for z in self._zones
            if z["kind"] == "hide"
        ]

        self._log(f"Combining {len(self._input_layers)} layers into '{output_path}'…")
        results = core.combine_layers(
            self._input_layers,
            output_path,
            output_name,
            mixed_geometry_handling=handling,
            output_crs=crs,
            crop_zones=crop_geoms,
            hide_zones=hide_geoms,
            output_driver=output_driver,
            output_mode=output_mode,
            progress_callback=self._pump_progress,
        )
        for layer_name, written in results.items():
            self._log(f"Wrote {written} features to '{layer_name}'.")
            if self.add_to_map_checkbox.isChecked():
                suffix = layer_name[len(output_name):]
                file_path = core.resolve_output_path(output_path, suffix, output_driver)
                self._add_result_to_map(file_path, layer_name, output_driver)
        self._log("Combine complete.")

    def _run_clip(self, output_path, output_name, output_driver):
        layer = self._input_layers[0]
        crop_geoms = [
            core.transform_geometry(z["geometry"], z["crs"], layer.crs())
            for z in self._zones
            if z["kind"] == "crop"
        ]
        hide_geoms = [
            core.transform_geometry(z["geometry"], z["crs"], layer.crs())
            for z in self._zones
            if z["kind"] == "hide"
        ]
        self._log(f"Clipping '{layer.name()}' into '{output_path}'…")
        written = core.clip_layer(
            layer,
            crop_geoms,
            hide_geoms,
            output_path,
            output_name,
            output_driver=output_driver,
            progress_callback=self._pump_progress,
        )
        self._log(f"Wrote {written} features to '{output_name}'.")
        if self.add_to_map_checkbox.isChecked():
            self._add_result_to_map(output_path, output_name, output_driver)
        self._log("Clip complete.")

    def _add_result_to_map(self, file_path, layer_name, output_driver):
        from qgis.core import QgsVectorLayer

        if output_driver == "GPKG":
            uri = f"{file_path}|layername={layer_name}"
        else:
            uri = file_path
        new_layer = QgsVectorLayer(uri, layer_name, "ogr")
        if not new_layer.isValid():
            self._log(f"Could not load '{layer_name}' back onto the map.")
            return
        QgsProject.instance().addMapLayer(new_layer)
        self.session_layer_ids.append(new_layer.id())

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def closeEvent(self, event):
        if self._active_draw_tool is not None:
            self.canvas.unsetMapTool(self._active_draw_tool)
            self._active_draw_tool = None
        self._overlay_manager.clear()

        if self.session_layer_ids:
            reply = QMessageBox.question(
                self,
                "QCT Vector Tools",
                "Remove the layer(s) this window added to the map before closing?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes:
                QgsProject.instance().removeMapLayers(self.session_layer_ids)
            self.session_layer_ids = []

        super().closeEvent(event)
