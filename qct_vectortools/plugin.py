"""
plugin.py

QCT Vector Tools — Plugin class: initGui/unload, menu + toolbar
registration under the shared QCivilTools menu (see
qct_menu_helper.py).
"""
import os

from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction, QToolBar

from .qct_menu_helper import get_or_create_qct_menu, remove_action_from_qct_menu

PLUGIN_DIR = os.path.dirname(__file__)
TOOLBAR_OBJECT_NAME = "QCivilToolsToolbar"


def _get_or_create_qct_toolbar(iface):
    main_window = iface.mainWindow()
    for toolbar in main_window.findChildren(QToolBar):
        if toolbar.objectName() == TOOLBAR_OBJECT_NAME:
            return toolbar
    toolbar = iface.addToolBar("QCivilTools")
    toolbar.setObjectName(TOOLBAR_OBJECT_NAME)
    return toolbar


class VectorToolsPlugin:
    """QCT Vector Tools — combine or clip vector layers into a GeoPackage."""

    def __init__(self, iface):
        self.iface = iface
        self.action = None
        self.toolbar = None
        self.dialog = None

    def initGui(self):
        icon_path = os.path.join(PLUGIN_DIR, "icon.png")
        self.action = QAction(
            QIcon(icon_path), "Vector Tools", self.iface.mainWindow()
        )
        self.action.setStatusTip(
            "Combine or clip vector layers into a single GeoPackage layer"
        )
        self.action.triggered.connect(self.run)

        # Shared QCivilTools menu — finds the existing menu if another
        # QCT plugin created it first; never assume load order.
        menu = get_or_create_qct_menu(self.iface)
        menu.addAction(self.action)

        # Shared QCivilTools toolbar, same find-or-create pattern.
        self.toolbar = _get_or_create_qct_toolbar(self.iface)
        self.toolbar.addAction(self.action)

        self.iface.addPluginToVectorMenu("QCivilTools", self.action)

    def unload(self):
        remove_action_from_qct_menu(self.iface, self.action)
        self.iface.removePluginVectorMenu("QCivilTools", self.action)
        if self.toolbar:
            self.toolbar.removeAction(self.action)
        if self.dialog:
            self.dialog.close()
            self.dialog = None

    def run(self):
        # Re-use a single non-modal dialog instance so re-clicking the
        # menu action raises the existing window instead of opening
        # duplicates.
        if self.dialog is None:
            from .dialog import VectorToolsDialog
            self.dialog = VectorToolsDialog(self.iface, parent=self.iface.mainWindow())
            self.dialog.destroyed.connect(self._on_dialog_destroyed)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def _on_dialog_destroyed(self):
        self.dialog = None
