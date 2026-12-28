import os

import wasm_kegs


class Loader(wasm_kegs.PluginLoader):
    plugin_type = "kaithem.chandler.lighting-generator"


os.environ["WASMTIME_BACKTRACE_DETAILS"] = "1"


def test_plugin():
    ps = wasm_kegs.packages.PackageStore(
        [
            os.path.normpath(
                os.path.join(os.path.dirname(__file__), "../../../..")
            )
        ]
    )
    with ps:
        p = Loader("kaithem.builtin.lighting-generator-fx:function-eval", {})

        # Only green (typecode 2) has an expression.
        p.call_plugin("set_config", b'{"green": "60*2"}')

        # Channel layout (typecode, input value):
        #   0..7  green, missing -> expression value 120, opaque
        #   8     blue,  missing, no expression -> transparent
        #   9     green, explicit 42 -> passed through, opaque
        channels = [(2, -1000_001)] * 8 + [(3, -1000_001), (2, 42)]

        for i, (typecode, value) in enumerate(channels):
            pl = wasm_kegs.Payload(b"")
            pl.write_i64(i)  # ch num
            pl.write_i64(i)  # fixture
            pl.write_i64(typecode)
            pl.write_bytes(b"")  # Extra data
            p.call_plugin("set_channel_metadata", pl.data)

            pl = wasm_kegs.Payload(b"")
            pl.write_i64(i)  # ch num
            pl.write_f32(value)
            p.call_plugin("set_input_values", pl.data)

        pl = wasm_kegs.Payload(b"")
        pl.write_i64(10)  # ch num
        pl.write_i64(-1)  # fixture
        pl.write_i64(-1)  # g
        pl.write_bytes(b"")  # Extra data
        p.call_plugin("set_channel_metadata", pl.data)

        pl = wasm_kegs.Payload(b"")
        pl.write_i64(0)  # start
        pl.write_i64(10)  # len
        pl.write_i64(0)  # time

        x = p.call_plugin("process", pl.data)

        # Output is N values followed by N alphas.
        pl = wasm_kegs.Payload(x)
        outputs = []
        while pl.data:
            outputs.append(pl.read_f32())

        assert len(outputs) == 20
        values, alphas = outputs[:10], outputs[10:]

        assert values == [120.0] * 8 + [0.0, 42.0]
        assert alphas == [1.0] * 8 + [0.0, 1.0]


if __name__ == "__main__":
    test_plugin()
