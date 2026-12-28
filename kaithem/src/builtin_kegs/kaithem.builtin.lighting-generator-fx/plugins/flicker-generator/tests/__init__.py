import os

import wasm_kegs


class Loader(wasm_kegs.PluginLoader):
    plugin_type = "kaithem.chandler.lighting-generator"


os.environ["WASMTIME_BACKTRACE_DETAILS"] = "1"


def _process(p, time_us):
    pl = wasm_kegs.Payload(b"")
    pl.write_i64(0)  # start
    pl.write_i64(5)  # len
    pl.write_i64(time_us)  # time
    x = p.call_plugin("process", pl.data)
    pl = wasm_kegs.Payload(x)
    outputs = []
    while pl.data:
        outputs.append(pl.read_f32())
    assert len(outputs) == 10
    return outputs[:5], outputs[5:]


def test_plugin():
    ps = wasm_kegs.packages.PackageStore(
        [
            os.path.normpath(
                os.path.join(os.path.dirname(__file__), "../../../..")
            )
        ]
    )
    with ps:
        p = Loader(
            "kaithem.builtin.lighting-generator-fx:flicker-generator", {}
        )

        p.call_plugin("set_config", b"{}")
        p.call_plugin("reset_state", b"")

        # (fixture_id, typecode, input value)
        # Fixture 1: three channels sharing a fixture group.
        # Fixture 2: one channel.
        # Fixture 3: one missing (sentinel) channel.
        channels = [
            (1, 1, 100),
            (1, 2, 150),
            (1, 3, 200),
            (2, 1, 80),
            (3, 2, -1000_001),
        ]
        for i, (fixture_id, typecode, value) in enumerate(channels):
            pl = wasm_kegs.Payload(b"")
            pl.write_i64(i)  # ch num
            pl.write_i64(fixture_id)
            pl.write_i64(typecode)
            pl.write_bytes(b"")  # Extra data
            p.call_plugin("set_channel_metadata", pl.data)

            pl = wasm_kegs.Payload(b"")
            pl.write_i64(i)  # ch num
            pl.write_f32(value)
            p.call_plugin("set_input_values", pl.data)

        pl = wasm_kegs.Payload(b"")
        pl.write_i64(5)  # ch num
        pl.write_i64(-1)  # fixture
        pl.write_i64(-1)  # g
        pl.write_bytes(b"")  # Extra data
        p.call_plugin("set_channel_metadata", pl.data)

        min_fixture_alpha = 1.0
        time_us = 0
        for _ in range(600):
            values, alphas = _process(p, time_us)
            time_us += 16666

            # Values are the constant inputs; missing is 0.
            assert values == [100.0, 150.0, 200.0, 80.0, 0.0]
            # Missing input is always transparent.
            assert alphas[4] == 0.0
            # Fixture channels flicker equally.
            assert alphas[0] == alphas[1] == alphas[2]
            assert 0.0 <= alphas[0] <= 1.0
            assert 0.0 <= alphas[3] <= 1.0
            min_fixture_alpha = min(min_fixture_alpha, alphas[0])

        # The flicker actually dips alpha over 600 frames.
        assert min_fixture_alpha < 0.95

        # A global flicker amount of 0 is perfectly steady.
        p.call_plugin("reset_state", b"")
        p.call_plugin("set_config", b'{"amount": 0}')
        time_us = 0
        for _ in range(120):
            values, alphas = _process(p, time_us)
            time_us += 16666
            assert values == [100.0, 150.0, 200.0, 80.0, 0.0]
            assert alphas == [1.0, 1.0, 1.0, 1.0, 0.0]


if __name__ == "__main__":
    test_plugin()
