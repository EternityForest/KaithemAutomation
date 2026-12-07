import time

from kaithem.src import scriptbindings


def test_onchange():
    ctx = scriptbindings.BaseChandlerScriptContext()

    b = scriptbindings.OnChangeBlock(ctx)

    assert b.call(78778) is None
    assert b.call(78778) is None
    assert b.call(78780) == 78780
    assert b.call(78781) == 78781
    assert b.call(78781) is None


def test_on_rising_edge():
    ctx = scriptbindings.BaseChandlerScriptContext()

    b = scriptbindings.OnRisingEdgeBlock(ctx)

    assert b.call(1) is None
    assert b.call(1) is None
    assert b.call(0) is None
    assert b.call(0) is None
    assert b.call(1) == 1
    assert b.call(1) is None
    assert b.call(0) is None
    assert b.call(1) == 1


def test_on_counter_block():
    ctx = scriptbindings.BaseChandlerScriptContext()

    b = scriptbindings.OnCounterIncreaseBlock(ctx)

    assert b.call(0) is None
    assert b.call(0) is None
    assert b.call(1) == 1
    assert b.call(1) is None
    assert b.call(0) is None

    assert b.call(1) == 1
    assert b.call(2) == 2
    assert b.call(3) == 3

    assert b.call(2) is None
    # Large increase
    assert b.call(1000000) == 1000000
    #  Very large decrease assumed to be wraparound
    assert b.call(1) == 1


def test_hysteresis_block():
    ctx = scriptbindings.BaseChandlerScriptContext()
    b = scriptbindings.HysteresisBlock(ctx)
    assert b.get_script_context() is ctx

    assert b.call(0, window=1) is None
    assert b.call(0, window=1) is None
    assert b.call(0.1, window=1) is None
    assert b.call(0.6, window=1) == 0.6
    assert b.call(0.7, window=1) == 0.7
    assert b.call(0.8, window=1) == 0.8
    assert b.call(0.6, window=1) is None
    assert b.call(0.1, window=0.4) == 0.1
    assert b.call(0, window=0.4) == 0
    assert b.call(49, window=50) is None

    assert b.call(55, window=50) == 55
    assert b.call(56, window=50) == 56
    assert b.call(55, window=0.1) == 55
    assert b.call(56, window=0.1) == 56

    assert b.call(30, window=100) is None

    assert b.call(-100, window=100) == -100


def test_cooldown_block():
    ctx = scriptbindings.BaseChandlerScriptContext()
    b = scriptbindings.CooldownBlock(ctx)

    ctx.setVar("_", 1)
    time.sleep(1)

    assert b.call(1, window=0.1)
    assert b.call(1, window=0.1) is None
    time.sleep(0.11)
    assert b.call(1, window=0.1)
    time.sleep(0.001)
    assert b.call(1, window=0.1) is None
    time.sleep(0.01)
    assert b.call(1, window=0.0001)

    ctr = 0
    for i in range(100):
        if b.call(1, window=0.1) is not None:
            ctr += 1
        time.sleep(0.01)

    assert abs(ctr - 10) < 2
