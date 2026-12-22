# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the direct-file-write checker.

Run: pytest scripts/direct_file_write_check
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from direct_file_write_check import Analyzer  # noqa: E402
from direct_file_write_check.cli import main as cli_main  # noqa: E402


def _findings(source: str, name: str = "sample.py"):
    path = Path(name)
    return Analyzer().check_source(source, path)


def _codes(source: str) -> list[str]:
    return [finding.code for finding in _findings(source)]


def _count(source: str) -> int:
    return len(_findings(source))


# -- literal and module-global paths -----------------------------------------


def test_literal_path_write_flagged() -> None:
    assert _count("open('out.txt', 'w')\n") == 1
    assert _count("open('out.txt', 'wb')\n") == 1
    assert _count("open('out.txt', 'x')\n") == 1


def test_read_modes_not_flagged() -> None:
    assert _count("open('out.txt')\n") == 0
    assert _count("open('out.txt', 'r')\n") == 0
    assert _count("open('out.txt', 'rb')\n") == 0


def test_append_modes_excluded() -> None:
    assert _count("open('out.txt', 'a')\n") == 0
    assert _count("open('out.txt', 'ab')\n") == 0
    assert _count("open('out.txt', 'a+')\n") == 0


def test_update_modes_flagged() -> None:
    assert _count("open('out.txt', 'r+')\n") == 1
    assert _count("open('out.txt', 'w+')\n") == 1


def test_module_global_join_flagged() -> None:
    source = """
import os
BOOT_FILE = os.path.join("/run", "boottime")

def stamp():
    open(BOOT_FILE, "w")
"""
    assert _count(source) == 1


def test_module_global_reassigned_unstable_not_flagged() -> None:
    source = """
import os
TARGET = os.path.join("/run", "boottime")

def reset(name):
    global TARGET
    TARGET = name

def stamp():
    open(TARGET, "w")
"""
    assert _count(source) == 0


def test_module_global_augassign_not_flagged() -> None:
    source = """
TARGET = "out.txt"
TARGET += suffix

def stamp():
    open(TARGET, "w")
"""
    assert _count(source) == 0


def test_imported_path_name_flagged() -> None:
    source = """
from somewhere import CONFIG_PATH

def stamp():
    open(CONFIG_PATH, "w")
"""
    assert _count(source) == 1


# -- init-stable instance attributes ------------------------------------------


def test_init_only_self_attr_from_param_flagged() -> None:
    source = """
import os

class BootStamp:
    def __init__(self, directory):
        self.path = os.path.join(directory, "boottime")

    def stamp(self):
        open(self.path, "w")
"""
    assert _count(source) == 1


def test_init_only_self_attr_via_local_flagged() -> None:
    source = """
import os
BASE = "/state"

class Stamp:
    def __init__(self, name):
        path = os.path.join(BASE, name)
        self.path = path

    def stamp(self):
        open(self.path, "w")
"""
    # ``name`` is an __init__ parameter: an init atom.
    assert _count(source) == 1


def test_self_attr_assigned_outside_init_not_flagged() -> None:
    source = """
import os

class Stamp:
    def __init__(self, directory):
        self.path = os.path.join(directory, "boottime")

    def retarget(self, directory):
        self.path = os.path.join(directory, "boottime")

    def stamp(self):
        open(self.path, "w")
"""
    assert _count(source) == 0


def test_self_attr_augassign_not_flagged() -> None:
    source = """
class Stamp:
    def __init__(self):
        self.path = "out.txt"

    def grow(self, suffix):
        self.path += suffix

    def stamp(self):
        open(self.path, "w")
"""
    assert _count(source) == 0


def test_class_attribute_fallback_flagged() -> None:
    source = """
class Stamp:
    PATH = "out.txt"

    def stamp(self):
        open(self.PATH, "w")
"""
    assert _count(source) == 1


def test_dataclass_field_flagged() -> None:
    source = """
import dataclasses

@dataclasses.dataclass
class Stamp:
    path: str

    def stamp(self):
        open(self.path, "w")
"""
    assert _count(source) == 1


# -- locals --------------------------------------------------------------------


def test_stable_local_flagged() -> None:
    source = """
import os
BASE = "/state"

def stamp():
    path = os.path.join(BASE, "boottime")
    open(path, "w")
"""
    assert _count(source) == 1


def test_local_reassigned_from_param_not_flagged() -> None:
    source = """
def stamp(name):
    path = "out.txt"
    path = name
    open(path, "w")
"""
    assert _count(source) == 0


def test_param_path_not_flagged() -> None:
    source = """
import os

def stamp(directory):
    open(os.path.join(directory, "boottime"), "w")
"""
    assert _count(source) == 0


def test_unknown_mode_not_flagged() -> None:
    source = """
def stamp(mode):
    open("out.txt", mode)
"""
    assert _count(source) == 0


def test_mode_via_constant_flagged() -> None:
    source = """
MODE = "w"

def stamp():
    open("out.txt", MODE)
"""
    assert _count(source) == 1


# -- pathlib sinks ------------------------------------------------------------


def test_path_write_text_literal_flagged() -> None:
    assert _count('Path("out.txt").write_text("x")\n') == 1
    assert _count('Path("out.txt").write_bytes(b"x")\n') == 1


def test_path_open_and_division_flagged() -> None:
    source = """
from pathlib import Path
BASE = Path("/state")

def stamp():
    (BASE / "boottime").open("w")
"""
    assert _count(source) == 1


def test_file_relative_path_flagged() -> None:
    source = """
from pathlib import Path

def stamp():
    open(Path(__file__).parent / "boottime", "w")
"""
    assert _count(source) == 1


def test_param_pathlib_not_flagged() -> None:
    source = """
def stamp(path):
    path.write_text("x")
"""
    assert _count(source) == 0


# -- os.open ------------------------------------------------------------------


def test_os_open_trunc_flagged_and_append_excluded() -> None:
    source = """
import os

def stamp():
    os.open("out.txt", os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    os.open("log.txt", os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    os.open("in.txt", os.O_RDONLY)
"""
    assert _count(source) == 1


def test_os_open_flags_via_constant_flagged() -> None:
    source = """
import os
FLAGS = os.O_WRONLY | os.O_TRUNC

def stamp():
    os.open("out.txt", FLAGS)
"""
    assert _count(source) == 1


# -- temp-file + rename patterns ----------------------------------------------


def test_mkstemp_fdopen_not_flagged() -> None:
    source = """
import os
import tempfile

def write_atomic(destination, data):
    fd, temporary = tempfile.mkstemp(dir="/state")
    with os.fdopen(fd, "w") as handle:
        handle.write(data)
    os.replace(temporary, destination)
"""
    assert _count(source) == 0


def test_named_temporary_file_not_flagged() -> None:
    source = """
import tempfile

def write_atomic(data):
    with tempfile.NamedTemporaryFile("w", delete=False) as handle:
        handle.write(data)
        return handle.name
"""
    assert _count(source) == 0


def test_deterministic_tmp_then_replace_suppressed() -> None:
    source = """
import os
DEST = "/state/out.txt"
TMP = DEST + ".tmp"

def write_atomic():
    open(TMP, "w")
    os.replace(TMP, DEST)
"""
    assert _count(source) == 0


def test_deterministic_tmp_without_replace_flagged() -> None:
    source = """
import os
DEST = "/state/out.txt"
TMP = DEST + ".tmp"

def write_direct():
    open(TMP, "w")
"""
    assert _count(source) == 1


def test_random_suffix_tmp_not_flagged() -> None:
    source = """
import os
import tempfile

DEST = "/state/out.txt"

def write_atomic():
    temporary = DEST + tempfile.mktemp(suffix=".tmp")
    open(temporary, "w")
    os.replace(temporary, DEST)
"""
    assert _count(source) == 0


# -- pragma -------------------------------------------------------------------


def test_pragma_same_line_waives() -> None:
    source = (
        "open('out.txt', 'w')  # pragma: allow-direct-constant-file-write\n"
    )
    assert _count(source) == 0


def test_pragma_preceding_line_waives() -> None:
    source = (
        "# pragma: allow-direct-constant-file-write\nopen('out.txt', 'w')\n"
    )
    assert _count(source) == 0


def test_pragma_closing_line_of_multiline_call_waives() -> None:
    source = (
        "open(\n"
        "    'out.txt',\n"
        "    'w',\n"
        ")  # pragma: allow-direct-constant-file-write\n"
    )
    assert _count(source) == 0


def test_other_pragma_does_not_waive() -> None:
    source = "open('out.txt', 'w')  # pragma: allow-unsafe-traversal\n"
    assert _count(source) == 1


# -- misc ---------------------------------------------------------------------


def test_parse_error_reported() -> None:
    findings = _findings("def broken(:\n")
    assert [finding.code for finding in findings] == ["PARSE_ERROR"]


def test_finding_site_and_code() -> None:
    findings = _findings("open('out.txt', 'w')\n")
    assert findings[0].code == "DIRECT_CONSTANT_WRITE"
    assert findings[0].severity == "error"
    assert findings[0].site.line == 1
    assert findings[0].site.col == 0


def test_cli_text_exit_codes(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text("open('out.txt', 'w')\n", encoding="utf-8")
    good = tmp_path / "good.py"
    good.write_text("open('out.txt', 'a')\n", encoding="utf-8")
    assert cli_main([str(bad)]) == 1
    assert cli_main([str(good)]) == 0


def test_cli_json_format(tmp_path: Path, capsys) -> None:
    target = tmp_path / "sample.py"
    target.write_text("open('out.txt', 'w')\n", encoding="utf-8")
    assert cli_main(["--format", "json", str(target)]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["counts"]["error"] == 1
    assert payload["findings"][0]["code"] == "DIRECT_CONSTANT_WRITE"


def test_cli_directory_skips_test_files_but_explicit_file_scanned(
    tmp_path: Path,
) -> None:
    test_file = tmp_path / "test_sample.py"
    test_file.write_text("open('out.txt', 'w')\n", encoding="utf-8")
    assert cli_main([str(tmp_path)]) == 0
    assert cli_main([str(test_file)]) == 1


def test_cli_directory_skips_tests_tree_but_explicit_file_scanned(
    tmp_path: Path,
) -> None:
    support = tmp_path / "tests" / "support.py"
    support.parent.mkdir()
    support.write_text("open('out.txt', 'w')\n", encoding="utf-8")
    assert cli_main([str(tmp_path)]) == 0
    assert cli_main([str(support)]) == 1


def test_cli_missing_path_returns_2(tmp_path: Path) -> None:
    assert cli_main([str(tmp_path / "nope.py")]) == 2
