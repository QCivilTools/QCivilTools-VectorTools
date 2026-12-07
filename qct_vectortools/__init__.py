"""
__init__.py

classFactory() ONLY — no other logic. Evicts any stale cached
submodules from sys.modules before handing off to plugin.py, so a
reinstalled ZIP never runs stale bytecode without a full QGIS
restart (clearing __pycache__ on disk alone is not sufficient).
"""


def classFactory(iface):
    import sys
    for mod_name in [m for m in sys.modules if m.startswith("qct_vectortools")]:
        del sys.modules[mod_name]
    from .plugin import VectorToolsPlugin
    return VectorToolsPlugin(iface)
