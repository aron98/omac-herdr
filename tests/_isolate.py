"""Imported first by every test module: tests must never reach a live herdr TUI or Herdr Core.

The developer's own shell may run inside herdr or a Herdr Core terminal (HERDR_*, HC_*),
and front-end detection would then drive the real one (it once opened a real dialog).
"""
import os

for _name in list(os.environ):
    if _name.startswith(("HC_", "HERDR_", "OMAC_")):
        del os.environ[_name]
