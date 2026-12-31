# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Michael Gardner, A Bit of Help, Inc.
"""Tests for the Go per-layer module layout (issue #24) in ``arch_guard``
and ``brand_project``.

The Go standards give every layer its own module, keep the domain's
``go.mod`` free of requirements, and allow the domain to import only the
standard library.

Coverage:
- arch_guard: the domain import rule (standard library only), the
  requirement parser (single lines, several blocks, comments), and the
  whole guard on a per-layer project, valid and with planted violations.
- brand_project: the verification of the application and library layouts,
  and the module-path rewrite across every layer module.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from arch_guard.adapters.go import GoAdapter as GuardGoAdapter
from arch_guard.arch_guard import ArchitectureGuard
from brand_project.adapters.go import GoAdapter as BrandGoAdapter
from brand_project.brand_project import validate_generated_project
from brand_project.models import Language

MODULE = "github.com/abitofhelp/sample_go"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _gomod(module: str, requires: tuple[str, ...] = ()) -> str:
    text = f"module {module}\n\ngo 1.27.0\n"
    if requires:
        text += "\nrequire (\n" + "".join(f"\t{r} v0.0.0\n" for r in requires) + ")\n"
    return text


def _go_file(package: str, imports: tuple[str, ...] = ()) -> str:
    text = f"package {package}\n"
    if imports:
        text += "\nimport (\n" + "".join(f'\t_ "{i}"\n' for i in imports) + ")\n"
    return text


def _application(root: Path) -> Path:
    """A minimal per-layer application that satisfies the layer rules."""
    _write(root / "go.mod", _gomod(MODULE))
    layers = {
        "domain": (),
        "application": (f"{MODULE}/domain",),
        "infrastructure": (f"{MODULE}/application", f"{MODULE}/domain"),
        "presentation": (f"{MODULE}/application",),
        "bootstrap": (f"{MODULE}/application", f"{MODULE}/infrastructure",
                      f"{MODULE}/presentation"),
    }
    for layer, deps in layers.items():
        _write(root / layer / "go.mod", _gomod(f"{MODULE}/{layer}", deps))
        _write(root / layer / "pkg" / "pkg.go",
               _go_file("pkg", tuple(f"{d}/pkg" for d in deps)))
    return root


def _guard(root: Path) -> ArchitectureGuard:
    GuardGoAdapter._module_path_cache.clear()
    return ArchitectureGuard(root, GuardGoAdapter())


# ---------------------------------------------------------------------------
# arch_guard: the domain import rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["fmt", "errors", "encoding/json", "unicode/utf8"])
def test_domain_allows_the_standard_library(path: str) -> None:
    assert GuardGoAdapter().is_domain_allowed_import(path)


@pytest.mark.parametrize("path", [
    "golang.org/x/text/language",       # was allowed as "extended stdlib"
    "github.com/someone/domain",        # was allowed by its last element
    "github.com/someone/domain/types",  # was allowed by "/domain/"
    "github.com/someone/app_config",    # was allowed by the "_config" suffix
    "github.com/abitofhelp/functional_go/try",
    "gopkg.in/yaml.v3",
])
def test_domain_refuses_every_module(path: str) -> None:
    assert not GuardGoAdapter().is_domain_allowed_import(path)


# ---------------------------------------------------------------------------
# arch_guard: the requirement parser
# ---------------------------------------------------------------------------


def test_required_modules_reads_lines_blocks_and_comments() -> None:
    content = (
        "module example.com/m\n\ngo 1.27.0\n\n"
        "require example.com/single v1.0.0 // a comment\n\n"
        "require (\n"
        "\t// a comment line\n"
        "\texample.com/direct v1.2.3\n"
        ")\n\n"
        "require (\n"
        "\texample.com/indirect v0.1.0 // indirect\n"
        ")\n"
    )
    assert GuardGoAdapter.required_modules(content) == {
        "example.com/single", "example.com/direct", "example.com/indirect",
    }


def test_required_modules_of_a_bare_gomod_is_empty() -> None:
    assert GuardGoAdapter.required_modules("module example.com/m\n\ngo 1.27.0\n") == set()


# ---------------------------------------------------------------------------
# arch_guard: the whole guard on a per-layer project
# ---------------------------------------------------------------------------


def test_a_per_layer_application_passes(tmp_path: Path) -> None:
    guard = _guard(_application(tmp_path))
    assert guard.validate_all(), [v.details for v in guard.violations]


def test_a_requirement_in_the_domain_gomod_fails(tmp_path: Path) -> None:
    root = _application(tmp_path)
    _write(root / "domain" / "go.mod",
           _gomod(f"{MODULE}/domain", ("golang.org/x/text",)))
    guard = _guard(root)
    assert not guard.validate_all()
    assert not guard.config_valid


def test_an_indirect_requirement_in_the_domain_gomod_fails(tmp_path: Path) -> None:
    root = _application(tmp_path)
    _write(root / "domain" / "go.mod",
           _gomod(f"{MODULE}/domain")
           + "\nrequire (\n\tgolang.org/x/text v0.41.0 // indirect\n)\n")
    guard = _guard(root)
    assert not guard.validate_all()
    assert not guard.config_valid


def test_a_module_import_in_the_domain_fails(tmp_path: Path) -> None:
    root = _application(tmp_path)
    _write(root / "domain" / "pkg" / "pkg.go",
           _go_file("pkg", ("golang.org/x/text/language",)))
    guard = _guard(root)
    assert not guard.validate_all()
    assert [v.violation_type for v in guard.violations] == ["DOMAIN_EXTERNAL_DEPENDENCY"]


def test_a_forbidden_layer_requirement_still_fails(tmp_path: Path) -> None:
    root = _application(tmp_path)
    _write(root / "presentation" / "go.mod",
           _gomod(f"{MODULE}/presentation",
                  (f"{MODULE}/application", f"{MODULE}/infrastructure")))
    guard = _guard(root)
    assert not guard.validate_all()
    assert not guard.config_valid


def test_a_direct_layer_requirement_in_a_second_block_is_read(tmp_path: Path) -> None:
    root = _application(tmp_path)
    _write(root / "presentation" / "go.mod",
           _gomod(f"{MODULE}/presentation", (f"{MODULE}/application",))
           + f"\nrequire (\n\t{MODULE}/infrastructure v0.0.0\n)\n")
    guard = _guard(root)
    assert not guard.validate_all()
    assert not guard.config_valid


def test_an_indirect_layer_requirement_is_not_a_dependency(tmp_path: Path) -> None:
    """Presentation's go.mod lists domain as indirect, because application
    requires it; presentation itself never imports domain (the reference
    application has exactly this go.mod)."""
    root = _application(tmp_path)
    _write(root / "presentation" / "go.mod",
           _gomod(f"{MODULE}/presentation", (f"{MODULE}/application",))
           + f"\nrequire (\n\t{MODULE}/domain v0.0.0 // indirect\n)\n")
    guard = _guard(root)
    assert guard.validate_all(), [v.details for v in guard.violations]


def test_required_modules_direct_only_skips_indirect() -> None:
    content = ("module example.com/m\n\nrequire (\n\texample.com/direct v1.0.0\n"
               "\texample.com/indirect v1.0.0 // indirect\n)\n"
               "require example.com/single v1.0.0 // indirect\n")
    assert GuardGoAdapter.required_modules(content, direct_only=True) == {"example.com/direct"}


# ---------------------------------------------------------------------------
# brand_project: verification of the generated layout
# ---------------------------------------------------------------------------


def _layout_failures(root: Path) -> list[str]:
    """The verification failures that concern the Go layout.

    The shared checks for docs and submodules are outside this issue.
    """
    _, failures = validate_generated_project(root, Language.GO)
    unrelated = ("docs", "submodule", "scripts/python", "test/scripts")
    return [f for f in failures if not any(u in f for u in unrelated)
            and not f.endswith((": README.md", ": CHANGELOG.md", ": LICENSE",
                                ": .gitignore", ": .gitmodules", ": Makefile"))]


def _layout(root: Path, dirs: list[str]) -> Path:
    _write(root / "go.mod", _gomod(MODULE))
    _write(root / "go.work", "go 1.27.0\n")
    for d in dirs:
        (root / d).mkdir(parents=True, exist_ok=True)
        if not d.startswith(("test/", "cmd")):
            _write(root / d / "go.mod", _gomod(f"{MODULE}/{d}"))
    return root


APP_DIRS = ["domain", "application", "infrastructure", "presentation",
            "bootstrap", "cmd", "tools", "test/integration", "test/e2e"]
LIB_DIRS = ["domain", "application", "infrastructure", "api", "tools",
            "test/integration"]


def test_the_application_layout_verifies(tmp_path: Path) -> None:
    assert _layout_failures(_layout(tmp_path, APP_DIRS)) == []


def test_the_library_layout_verifies(tmp_path: Path) -> None:
    assert _layout_failures(_layout(tmp_path, LIB_DIRS)) == []


def test_the_old_internal_layout_fails(tmp_path: Path) -> None:
    root = _layout(tmp_path, [])
    for d in ("internal/domain", "internal/application", "internal/infrastructure"):
        (root / d).mkdir(parents=True)
    failures = _layout_failures(root)
    assert "Missing directory: domain" in failures


@pytest.mark.parametrize("missing", ["presentation", "bootstrap", "tools"])
def test_a_missing_application_layer_fails(tmp_path: Path, missing: str) -> None:
    root = _layout(tmp_path, [d for d in APP_DIRS if d != missing])
    assert f"Missing directory: {missing}" in _layout_failures(root)


def test_a_missing_layer_gomod_fails(tmp_path: Path) -> None:
    root = _layout(tmp_path, APP_DIRS)
    (root / "domain" / "go.mod").unlink()
    assert "Missing file: domain/go.mod" in _layout_failures(root)


def test_a_missing_gowork_fails(tmp_path: Path) -> None:
    root = _layout(tmp_path, APP_DIRS)
    (root / "go.work").unlink()
    assert "Missing file: go.work" in _layout_failures(root)


# ---------------------------------------------------------------------------
# brand_project: the module-path rewrite covers every layer module
# ---------------------------------------------------------------------------


def test_the_module_path_rewrite_covers_every_layer(tmp_path: Path) -> None:
    source = _application(tmp_path / "source")
    target = tmp_path / "target"
    _application(target)
    _write(target / "go.work", "go 1.27.0\n\nuse (\n\t.\n\t./domain\n\t./application\n)\n")
    new_module = "github.com/abitofhelp/branded_go"
    config = SimpleNamespace(source_dir=source, target_dir=target, dry_run=False,
                             new_repo=SimpleNamespace(module_path=new_module))

    BrandGoAdapter().update_config_files(config)

    for gomod in target.rglob("go.mod"):
        text = gomod.read_text(encoding="utf-8")
        assert MODULE not in text, gomod
        assert text.startswith(f"module {new_module}"), gomod
    assert (target / "bootstrap" / "go.mod").read_text(encoding="utf-8").count(new_module) == 4
    assert "./domain" in (target / "go.work").read_text(encoding="utf-8")
