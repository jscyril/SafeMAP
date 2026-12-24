import json
from pathlib import Path

from safemap.analysis.c_analyzer import analyze_c_project
from safemap.artifacts import ArtifactStore
from safemap.ingestion.file_discovery import corpus_projects
from safemap.ingestion.project_loader import ingest_project


def _library(root: Path) -> None:
    (root / "src").mkdir(parents=True)
    (root / "include").mkdir()
    (root / "include" / "list.h").write_text("typedef unsigned short item_t;\n", encoding="utf-8")
    (root / "src" / "list.c").write_text(
        "#include <list.h>\nint twice(item_t x) { return 2 * x; }\n", encoding="utf-8")


def test_corpus_projects_are_library_directories(tmp_path: Path) -> None:
    _library(tmp_path / "list.c")  # a directory named like a C file
    (tmp_path / "flat").mkdir()
    (tmp_path / "flat" / "flat.c").write_text("int f(void) { return 0; }\n", encoding="utf-8")
    assert corpus_projects(tmp_path) == [tmp_path / "flat", tmp_path / "list.c"]
    assert corpus_projects(tmp_path / "flat") == [tmp_path / "flat"]


def test_headers_in_a_separate_directory_are_found(tmp_path: Path) -> None:
    _library(tmp_path / "list.c")
    project = ingest_project(tmp_path / "list.c", ArtifactStore.create(tmp_path / "out", "list"))
    include = str(tmp_path / "list.c" / "include")
    assert project.include_dirs == [include]
    assert f"-I{include}" in json.loads(Path(project.compile_commands).read_text())[0]["arguments"]
    analysis = analyze_c_project(project)
    assert not [item for item in analysis.diagnostics if "not found" in item]


def test_every_configuration_gets_a_valid_package_name(tmp_path: Path) -> None:
    from safemap.translation.c2rust_runner import ensure_cargo_project
    from safemap.translation.signature_generator import crate_name

    assert [crate_name(n) for n in ("list.c", "color-sh", "3d")] == ["list_c", "color_sh", "c_3d"]
    ensure_cargo_project(tmp_path, "list.c")
    assert 'name = "list_c"' in (tmp_path / "Cargo.toml").read_text(encoding="utf-8")
