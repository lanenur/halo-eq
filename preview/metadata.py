"""Shared control port layout and identifiers for the Live Preview LADSPA plugin."""

PLUGIN = "tanchjim_preview"
LABEL = "tanchjim_preview"
BAND_CONTROLS = (("type", 0, 0, 3), ("freq", 1000, 20, 20000),
                 ("gain", 0, -12, 12), ("q", 1, 0.1, 10))
CONTROLS = [("preamp", 0, -120, 0)] + [
    (f"{name}{band}", default, low, high)
    for band in range(1, 6) for name, default, low, high in BAND_CONTROLS
]
