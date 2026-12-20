import time

import pytest
import stamina


def test_type_conversion():
    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/type_test_tag")
    t.value = "89"  # type: ignore
    assert t.value == 89


def test_unit_conversion():
    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/unit_test_tag")
    t.unit = "cm"

    t.default_claim.set_as(50, "in")
    assert abs(t.value - 50 * 2.54) < 0.00001

    t.default_claim.set_as(50, "cm")
    assert t.value == 50

    assert abs(t.convert_to("in") - 50 / 2.54) < 0.00001

    t.set_as(4, "in")
    assert abs(t.value - 4 * 2.54) < 0.00001


def test_normalize_tag_names():
    from kaithem.src import tagpoints

    assert tagpoints.Tag("=1") is tagpoints.Tag("/=1")
    assert tagpoints.Tag("foo1234") is tagpoints.Tag("/foo1234")
    assert tagpoints.Tag("/foo-1234") is tagpoints.Tag("/foo_1234")


def test_tag_override_resource():
    import time

    from kaithem.api import modules as modulesapi
    from kaithem.src import alerts, modules, tagpoints

    n = "test" + str(time.time()).replace(".", "_")
    modules.newModule(n)

    tp = tagpoints.Tag("/system/unit_test_tag_override_resource")

    with modulesapi.modules_lock:
        modulesapi.insert_resource(
            n,
            "test_resource",
            {
                "resource": {"type": "tag_override", "modified": 1777171067},
                "tag": "/system/unit_test_tag_override_resource",
                "tag_type": "numeric",
                "priority": 60,
                "alert": True,
                "value": 7878,
            },
        )

        assert tp.value == 7878
        assert tp.active_claim and tp.active_claim.priority == 60

        time.sleep(0.2)

        found = False
        for alert in alerts.active.values():
            if "unit_test_tag_override_resource" in alert().name:
                found = True
                break
        assert found

        modulesapi.delete_resource(n, "test_resource")
        time.sleep(0.2)
        found = False
        for alert in alerts.active.values():
            if "unit_test_tag_override_resource" in alert().name:
                found = True
                break
        assert not found
        assert tp.value == 0


def test_trigger():
    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/unit_test_tag_trigger")
    x = t.value
    t.trigger()
    assert t.value == x + 1


def test_tags_fail():
    from kaithem.src import tagpoints

    # Numeric tag make sure it doesn't take strings
    t = tagpoints.Tag("/system/unit_test_tag_fail")

    assert isinstance(t.value, float)

    with pytest.raises(TypeError):
        t.claim(10, "TestClaim", "wrong")

    assert isinstance(t.value, float)

    with pytest.raises(ValueError):
        t.claim(89, "PriorityTooHigh101", priority=101)

    assert isinstance(t.value, float)

    with pytest.raises(ValueError):
        t.add_alias("/multiple/forward/slashes/in/alias")

    with pytest.raises(ValueError):
        # Empty name
        t.set_alarm("", "value < 10", priority="debug")

    assert isinstance(t.value, float)

    with pytest.raises(RuntimeError):
        # Normally we never get this far and the getter function
        # Would return the existing one, but lets test the low
        # level feature of ensuring no duplicate tgs with the same name
        tagpoints.NumericTagPointClass("/system/unit_test_tag_fail")

    # Empty tag
    with pytest.raises(ValueError):
        tagpoints.Tag("")

    # All numbers
    with pytest.raises(ValueError):
        tagpoints.Tag("907686")

    # Has a non allowed special char
    with pytest.raises(ValueError):
        tagpoints.Tag("fail #")

    # Have to set unit to blank before you can change it, to prevent
    # mistakes
    t.unit = "in"
    with pytest.raises(ValueError):
        t.unit = "cm"

    t.unit = ""
    t.unit = "cm"
    assert t.unit == "cm"


def test_tag_getter_error():
    import time

    from kaithem.src import logviewer, tagpoints

    t = tagpoints.Tag("/system/unit_test_tag_getter")

    err_once = [True]
    t.interval = 0.4

    def f(claim: tagpoints.Claim[float]):
        if err_once[0]:
            err_once[0] = False
            raise RuntimeError("Test Error")
        claim.set(6)

    t.default_claim.getter = f

    t.pull()
    time.sleep(0.2)
    assert t.value == 0
    t.pull()

    time.sleep(0.3)
    assert t.value == 6

    # Ensure that it ws logged.
    logviewer.expect_log(
        "Error getting tag value for /system/unit_test_tag_getter"
    )


def test_aliases():
    import gc

    from kaithem.src import tagpoints

    t = tagpoints.Tag("/foo1234")

    t = tagpoints.Tag("/system/unit_test_tag_alias")
    t.value = 30

    assert t.value == 30

    with pytest.raises(RuntimeError):
        t.add_alias("foo1234")
    with pytest.raises(ValueError):
        t.add_alias("")
    with pytest.raises(ValueError):
        t.add_alias(" ")
    with pytest.raises(ValueError):
        t.add_alias("foo #")

    t.add_alias("tag_alias_1")
    t.add_alias("tag_alias_2")

    assert tagpoints.Tag("tag_alias_1").value == 30
    assert tagpoints.Tag("tag_alias_2").value == 30

    t.remove_alias("tag_alias_2")
    assert tagpoints.Tag("tag_alias_2").value == 0

    tagpoints.Tag("tag_alias_1").value = 40

    assert t.value == 40

    del t
    gc.collect()
    gc.collect()

    assert tagpoints.Tag("/system/unit_test_tag_alias").value == 0
    assert tagpoints.Tag("tag_alias_1").value == 0


def test_tags_basic():
    import time

    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/unit_test_tag_5457647")

    with pytest.raises(TypeError):
        tagpoints.StringTag(t.name)

    # Default sets value if the value has never been actually set
    t.default = 50
    assert t.value == 50

    t.default = None
    assert t.default == t.default_data
    assert t.value == t.default_data

    # TODO should probably actualluly do some assertions here,
    # but at least we can check that it doesn't block up.
    t._testForDeadlock()

    ts = time.time()

    gotTagValue = []
    got_tag_error = []

    def onError(tag, function, val):
        got_tag_error.append((tag, function, val))

    tagpoints.subscriber_error_handlers.append(onError)

    def f(value, timestamp, annotation):
        gotTagValue.append((value, timestamp, annotation))

    t.subscribe(f)

    t.set_claim_val("default", 50, ts, "TestAnnotation")

    # Makr sure subscribers work
    assert len(gotTagValue) == 1
    assert len(got_tag_error) == 0
    assert gotTagValue[0] == (50, ts, "TestAnnotation")

    assert t.value == 50
    assert t.timestamp == ts
    assert t.annotation == "TestAnnotation"

    assert t.get_vta() == (50, ts, "TestAnnotation")

    # Make sure setting None uses the time
    t.set_claim_val("default", 50, None, "TestAnnotation")
    assert abs(t.timestamp - time.time()) < 0.1

    t.interval = None
    assert t.interval == 0

    t.interval = 0.1
    assert t.interval == 0.1


def test_tag_alarm_error():
    from kaithem.src import messagebus, tagpoints

    t = tagpoints.Tag("/system/unit_test_tag_545j7647")

    found = []

    def error(topic, m):
        if t.name in m:
            found.append(m)

    messagebus.subscribe("/system/notifications/errors", error)
    time.sleep(0.1)

    t.set_alarm("bad", "namerr < 390")

    for attempt in stamina.retry_context(on=AssertionError, attempts=20):
        with attempt:
            assert len(found) > 0

    assert len(found) < 5


def test_tags_claim_release():
    import time

    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/unit_test_tag_545j7647")
    claim1 = t.claim(51, "c1", 51, time.time(), "TestAnnotation")
    claim2 = t.claim(52, "c2", 52, time.time(), "TestAnnotation2")

    assert t.value == 52
    t.set_claim_val("c2", 40, time.time(), "TestAnnotation")
    assert t.value == 40

    claim2.release()
    assert t.value == 51
    claim1.release()
    assert t.value == 0


def test_tags_claim_release_after_set_while_not_active():
    import time

    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/unit_test_tag_545j7647")
    claim1 = t.claim(51, "c1", 51, time.time(), "TestAnnotation")
    claim2 = t.claim(52, "c2", 52, time.time(), "TestAnnotation2")

    assert t.value == 52
    t.set_claim_val("c2", 40, time.time(), "TestAnnotation")
    assert t.value == 40
    assert t.annotation == "TestAnnotation"

    t.set_claim_val("c1", 123, time.time(), annotation="TestAnnotation3")
    assert t.value == 40

    claim2.release()
    assert t.value == 123
    assert t.annotation == "TestAnnotation3"
    claim1.release()
    assert t.value == 0


def test_tags_claim_change_active_claim_priority():
    import time

    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/unit_test_tag_545j7647")
    claim1 = t.claim(51, "c1", 51, time.time(), "TestAnnotation")
    claim2 = t.claim(52, "c2", 52, time.time(), "TestAnnotation2")

    assert t.value == 52
    t.set_claim_val("c2", 40, time.time(), "TestAnnotation")
    assert t.value == 40

    claim2.set_priority(49)
    assert t.value == 51
    claim1.release()
    assert t.value == 0


def test_tags_permission_conf():
    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/unit_test_tag_545j764ere7")

    assert not t._data_source_widget

    # Any falsy value for read perms disables it
    t.expose("", "dummy")

    assert not t._data_source_widget
    assert t.get_effective_permissions()[0] == ""

    t = tagpoints.Tag("/system/unit_test_tag_545j764erre7")
    # Make sure spaces don't do anything
    t.expose("   ", "dummy")

    assert not t._data_source_widget
    assert t.get_effective_permissions()[0] == ""

    t = tagpoints.Tag("/system/unit_test_tag_544erre7")
    # Make sure never works the same
    t.expose("__never__", "dummy")

    assert not t._data_source_widget
    assert t.get_effective_permissions()[0] == ""


def test_tags_error():
    import time

    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/unit_test_tag_545j7647")
    ts = time.time()

    got_tag_error = []

    def onError(tag, function, val):
        got_tag_error.append((tag, function, val))

    tagpoints.subscriber_error_handlers.append(onError)

    def f(value, timestamp, annotation):
        raise RuntimeError("Test Error")

    t.subscribe(f)
    t.set_claim_val("default", 50, ts, "TestAnnotation")

    # Makr sure subscribers work
    assert len(got_tag_error) == 1
    assert got_tag_error[0] == (t, f, 50)

    assert t.value == 50
    assert t.timestamp == ts
    assert t.annotation == "TestAnnotation"
    assert t.get_vta() == (50, ts, "TestAnnotation")


def test_no_alarm_on_default():
    import time

    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/unit_test_tag_545j7647b")
    assert t.value == 0
    t.set_alarm("test", "value < 10")
    time.sleep(1)
    assert t._alerts["test"].sm.state == "normal"
    t.value = 9
    time.sleep(1)
    assert t._alerts["test"].sm.state != "normal"


def test_tags():
    import gc
    import time

    from kaithem.src import tagpoints

    t = tagpoints.Tag("/system/unit_test_tag")

    t.value = 30

    tester = [0]

    assert t.value == 30

    def f(value, timestamp, annotation):
        tester[0] = value

    t.subscribe(f)

    t.value = 80
    assert tester[0] == 80

    c = t.claim(50, "TestClaim", 60)

    assert tester[0] == 50

    del f
    gc.collect()
    c.set(8)
    assert tester[0] == 50

    assert t.value == 8

    c2 = t.claim(5, "TestClaim2", 55)

    assert t.value == 8

    c.release()
    assert t.value == 5

    # Now test the StringTags
    t = tagpoints.StringTag("/system/unit_test_tag2")

    t.value = "str"

    tester = [0]

    assert t.value == "str"

    def f(value, timestamp, annotation):
        tester[0] = value

    t.subscribe(f)

    t.value = "str2"
    assert tester[0] == "str2"

    c = t.claim("50", "TestClaim", 60)

    assert tester[0] == "50"

    del f
    gc.collect()
    c.set("8")
    gc.collect()
    assert tester[0] == "50"

    assert t.value == "8"

    c2 = t.claim("5", "TestClaim2", 55)  # noqa

    assert t.value == "8"

    c.release()
    assert t.value == "5"

    t1 = tagpoints.Tag("/system/unit_test_tag")

    t2 = tagpoints.Tag("=tv('/system/unit_test_tag') + 7")

    c3 = t1.claim(1, "testClaim3", 80)

    assert t2.value == 1 + 7

    c3.set(2)
    assert t2.value == 2 + 7

    # Test tag point values derived from other values
    t = tagpoints.Tag("testTagPointSelftestA")
    t.value = 90

    t2 = tagpoints.Tag("=tv('/testTagPointSelftestA')+10")

    assert t2.value == 100

    t.value = 40

    assert t2.value == 50

    t2.set_alarm("TestTagAlarm", "value>40", priority="debug")

    time.sleep(0.5)
    assert t2._alerts["TestTagAlarm"].sm.state == "active"

    t.value = 0
    time.sleep(1)
    assert t2._alerts["TestTagAlarm"].sm.state == "cleared"

    t2._alerts["TestTagAlarm"].acknowledge()

    assert t2._alerts["TestTagAlarm"].sm.state == "normal"

    t2.set_alarm("TestTagAlarm", None)
    assert "TestTagAlarm" not in t2._alerts

    gc.collect()
    gc.collect()

    t1 = tagpoints.StringTag("/system/unit_test_tag/sync1Str")
    t2 = tagpoints.StringTag("/system/unit_test_tag/sync2Str")

    # Make sure the old tag is gone
    gc.collect()
    gc.collect()

    t1 = tagpoints.Tag("/system/unit_test_tag/minmax")

    t1.value = 40
    t1.min = 50

    assert t1.value == 50

    t1.value = -1000
    assert t1.value == 50


# -- /tagpoints/<path:path> page (specific_tagpoint in tags_ui.py) -------


async def test_specific_tagpoint_page_for_existing_tag():
    from kaithem.src import tagpoints

    from .helpers import make_client

    # allTags holds weakrefs, so keep a strong reference for the test.
    tag = tagpoints.Tag("/system/unit_test_tagpoint_page")
    client = await make_client()

    response = await client.get("/tagpoints/system/unit_test_tagpoint_page")
    assert response.status_code == 200
    assert b"unit_test_tagpoint_page" in await response.get_data()

    # POST is accepted too (the page is also reached from forms).
    response = await client.post("/tagpoints/system/unit_test_tagpoint_page")
    assert response.status_code == 200
    assert tag.name == "/system/unit_test_tagpoint_page"


async def test_specific_tagpoint_page_normalizes_bare_name():
    from kaithem.src import tagpoints

    from .helpers import make_client

    # allTags holds weakrefs, so keep a strong reference for the test.
    tag = tagpoints.Tag("/system/unit_test_tagpoint_bare")
    client = await make_client()

    # No leading slash: the handler prepends one before lookup.
    response = await client.get("/tagpoints/system/unit_test_tagpoint_bare")
    assert response.status_code == 200
    assert tag.name == "/system/unit_test_tagpoint_bare"


async def test_specific_tagpoint_page_unknown_tag_is_404():
    from .helpers import make_client

    client = await make_client()
    response = await client.get("/tagpoints/system/no_such_tag_zzz123")
    assert response.status_code == 404


async def test_specific_tagpoint_page_requires_admin():
    from kaithem.src import quart_app

    client = quart_app.app.test_client(use_cookies=True)
    response = await client.get("/tagpoints/system/unit_test_tagpoint_page")
    # Guests are bounced to the login page, not shown the tag page.
    assert response.status_code in (301, 302, 303)
    assert "/login" in response.headers.get("Location", "")
