"""Import indexes belong to the file set being resolved in one edge pass."""

from pathlib import Path
from unittest.mock import call, patch

import pytest

from codd.dag import DAG, builder


source_formats = pytest.mark.parametrize(
    ("suffix", "declaration", "reference"),
    [
        (".cs", "namespace {};", "using {};"),
        (".java", "package {};", "import {}.Item;"),
    ],
    ids=["namespace", "package"],
)


@source_formats
def test_plain_path_map_uses_current_declarations(tmp_path: Path, suffix, declaration, reference):
    item = tmp_path / f"Item{suffix}"
    reader = tmp_path / f"Reader{suffix}"
    paths = {item: item.name, reader: reader.name}

    # Keep identity, size and paths identical without relying on allocator reuse.
    for name in ("first.api", "second.api"):
        item.write_text(declaration.format(name) + "\nclass Item {}\n", encoding="utf-8")
        reader.write_text(reference.format(name) + "\nclass Reader {}\n", encoding="utf-8")
        (specifier,) = builder._extract_impl_imports(reader)
        assert builder._resolve_import_targets(specifier, reader, tmp_path, paths, {}) == [item.name]


@source_formats
def test_each_edge_pass_indexes_its_own_files_once(tmp_path: Path, suffix, declaration, reference):
    for directory in ("src/left", "src/right", "tests"):
        (tmp_path / directory).mkdir(parents=True)
    settings = builder.load_dag_settings(
        tmp_path, {"scan": {"source_dirs": ["src"], "test_dirs": ["tests"]}}
    )
    reader = f"src/Reader{suffix}"
    probe = f"tests/Probe{suffix}"
    imports = reference.format("current.api") + "\n" + reference.format("external.api") + "\n"
    (tmp_path / reader).write_text(imports + "class Reader {}\n", encoding="utf-8")
    (tmp_path / probe).write_text(imports + "class Probe {}\n", encoding="utf-8")

    left, right = f"src/left/Item{suffix}", f"src/right/Item{suffix}"
    for target, other in ((left, right), (right, left)):
        for path, name in ((target, "current.api"), (other, "other.api")):
            (tmp_path / path).write_text(declaration.format(name) + "\nclass Item {}\n", encoding="utf-8")

        dag = DAG()
        impl = builder._add_impl_files(dag, tmp_path, settings)
        tests = builder._add_test_files(dag, tmp_path, settings)
        # Count real reads after extraction, with multiple references in both passes.
        with patch.object(builder, "_read_source_text", wraps=builder._read_source_text) as read:
            builder._add_import_edges(dag, tmp_path, impl, tests, settings)
            assert read.call_args_list.count(call(tmp_path / target)) == 1
            builder._add_tested_by_edges(dag, tmp_path, impl, tests, settings)
            assert read.call_args_list.count(call(tmp_path / target)) == 2

        assert [(e.from_id, e.to_id, e.kind) for e in dag.edges] == [
            (reader, target, "imports"),
            (target, probe, "tested_by"),
        ]


@source_formats
def test_overlapping_path_maps_are_lazy_and_independent(tmp_path: Path, suffix, declaration, reference):
    def project(name, directory):
        root = tmp_path / name
        target = f"{directory}/Item{suffix}"
        (root / directory).mkdir(parents=True)
        (root / target).write_text(declaration.format("shared.api") + "\nclass Item {}\n", encoding="utf-8")
        probe = root / "tests" / f"Probe{suffix}"
        probe.parent.mkdir()
        probe.write_text(reference.format("shared.api") + "\nclass Probe {}\n", encoding="utf-8")
        return root, probe, target, builder._ImportPaths({target: root / target})

    with patch.object(builder, "_read_source_text", wraps=builder._read_source_text) as read:
        outer = project("outer", "left")
        inner = project("inner", "right")
        read.assert_not_called()
        for root, probe, target, paths in (outer, inner, outer):
            assert builder._infer_test_targets(probe, root, paths, {}) == {target}
            assert read.call_args_list.count(call(root / target)) == 1


@pytest.mark.parametrize(
    ("suffix", "declaration", "reference"),
    [
        (".cs", "namespace {0}.api{1};", "using {0}.api{1};"),
        (".java", "package {0}.api{1};", "import {0}.api{1}.Item{1};"),
    ],
)
def test_plain_map_reads_each_input_once_per_inference(tmp_path: Path, suffix, declaration, reference):
    items = [tmp_path / f"Item{i}{suffix}" for i in range(8)]
    # Two paths share an ID. Reversing the map would discard one of them.
    node_ids = ("a", "b", "c", "d", "e", "f", "g", "a")
    paths = dict(zip(items, node_ids))
    probe = tmp_path / f"Probe{suffix}"

    for name, start in (("first", 0), ("second", 4)):
        for i, item in enumerate(items):
            item.write_text(f"{declaration.format(name, i)}\npublic class Item{i} {{}}\n", encoding="utf-8")
        imports = "".join(reference.format(name, i) + "\n" for i in range(start, start + 4))
        probe.write_text(imports + "class Probe {}\n", encoding="utf-8")

        with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read:
            targets = builder._infer_test_targets(probe, tmp_path, paths, {})
        assert targets == set(node_ids[start : start + 4])
        reads = [entry.args[0] for entry in read.call_args_list]
        assert [reads.count(item) for item in items] == [1] * len(items)
