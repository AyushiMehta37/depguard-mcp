from depguard.validate import _junit, _test_args


def test_junit_parse(tmp_path):
    xml = tmp_path / "j.xml"
    xml.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="t" name="a"/>'
        '<testcase classname="t" name="b"><failure message="x"/></testcase>'
        '<testcase classname="t" name="c"><skipped/></testcase>'
        '<testcase classname="t" name="d"><error/></testcase>'
        "</testsuite></testsuites>"
    )
    assert _junit(xml) == {"t::a": "passed", "t::b": "failed", "t::c": "skipped", "t::d": "error"}


def test_test_args_maps_to_venv():
    args = _test_args(None, "/v/bin/python")
    assert args[:3] == ["/v/bin/python", "-m", "pytest"]
    assert "--junitxml=.depguard-junit.xml" in args
    assert _test_args(["pytest", "-x"], "/v/bin/python")[:4] == [
        "/v/bin/python",
        "-m",
        "pytest",
        "-x",
    ]
    assert _test_args(["make", "test"], "/v/bin/python") == ["make", "test"]
