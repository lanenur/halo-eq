"""Generate the LV2 port declarations from the control layout used by the UI."""

URI = "urn:tanchjim-eq:live-preview"
BAND_CONTROLS = (("type", 0, 0, 3), ("freq", 1000, 20, 20000),
                 ("gain", 0, -12, 12), ("q", 1, 0.1, 10))
CONTROLS = [("preamp", 0, -120, 0)] + [
    (f"{name}{band}", default, low, high)
    for band in range(1, 6) for name, default, low, high in BAND_CONTROLS
]


def metadata():
    ports = []
    for index, name in enumerate(("in_l", "in_r", "out_l", "out_r")):
        direction = "Input" if index < 2 else "Output"
        ports.append(f'[ a lv2:{direction}Port, lv2:AudioPort ; lv2:index {index} ; '
                     f'lv2:symbol "{name}" ; lv2:name "{name}" ]')
    for index, (name, default, low, high) in enumerate(CONTROLS, start=4):
        ports.append(f'[ a lv2:InputPort, lv2:ControlPort ; lv2:index {index} ; '
                     f'lv2:symbol "{name}" ; lv2:name "{name}" ; lv2:default {default} ; '
                     f'lv2:minimum {low} ; lv2:maximum {high} ]')
    declarations = ",\n        ".join(ports)
    return f"""@prefix lv2: <http://lv2plug.in/ns/lv2core#> .
@prefix doap: <http://usefulinc.com/ns/doap#> .
<{URI}> a lv2:Plugin ;
    doap:name "Halo EQ Live Preview" ;
    lv2:optionalFeature lv2:hardRTCapable ;
    lv2:port {declarations} .
"""


if __name__ == "__main__":
    print(metadata(), end="")
