"""sparephone: a single long-lived service that owns the phone (calls over
PipeWire's native HFP backend, texts over Bluetooth MAP) and a thin MCP front.

No third-party code is copied here. Several techniques follow open-source projects studied for this one (see NOTICE); each module says which.
"""

__version__ = "0.2.1"          # the one place the version lives: pyproject.toml reads it, so does `sparephone --version`
