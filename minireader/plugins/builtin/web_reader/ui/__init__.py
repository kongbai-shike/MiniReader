"""On-demand UI subpackage for the ``web_reader`` plugin.

Keep this initializer free of Qt and WebEngine imports: plugin discovery must
remain headless and pure Python.  Import the dialog only when the host opens
the panel.
"""

__all__: tuple[str, ...] = ()
