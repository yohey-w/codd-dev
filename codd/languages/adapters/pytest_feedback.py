"""Observe individual test outcomes without changing the verify command."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
from collections import Counter, defaultdict
from collections.abc import Collection
from copy import copy
from dataclasses import dataclass
from itertools import chain, product
from math import prod
from pathlib import Path
from shlex import quote


_PROBE = Path(__file__).with_name("_pytest_feedback_probe.py")
_ASSERTION_OMISSION = re.compile(
    r"(?:E[ \t]+)?(?:Use -v to get more diff|"
    r"(?:Omitting \d+ identical items|Skipping \d+ identical (?:leading|trailing) characters in diff),"
    r" use -vv? to show|\.\.\.Full output truncated(?: \(\d+ lines? hidden\))?, use '-vv' to show)",
    re.IGNORECASE,
)
_MAX_ASSERTION_COPIES = 256
_MAX_NAME_EXPANSION_DEPTH = 64
_MAX_EXPANDED_FORM_NODES = 2_000
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCTIONS, ast.ClassDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
_NAMED_BINDINGS = (*_FUNCTIONS, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)
_TRY_NODES = (ast.Try, getattr(ast, "TryStar", ast.Try))


@dataclass(frozen=True)
class PytestFeedbackAdapter:
    def instrument_command(self, command, scratch: Path):
        if not isinstance(command, str):
            return command
        from codd.repair.verify_runner import _SHELL_ASSIGNMENT, _shell_word_end
        # Leading shell assignments take precedence over the spawn environment.
        # Prepend without evaluating or re-quoting the user's original value.
        pieces = []
        end = 0
        while assignment := _SHELL_ASSIGNMENT.match(command, end):
            value = assignment.end()
            name = assignment.group().strip()[:-1]
            next_end = _shell_word_end(command, value)
            prefix = quote(str(scratch) + os.pathsep) if name == "PYTHONPATH" else ""
            pieces.extend((command[end:value], prefix, command[value:next_end]))
            end = next_end
        return "".join((*pieces, command[end:]))

    def environment(
        self, env: dict[str, str], scratch: Path, project_root: Path,
        source_dirs: list[str], case: str | None, *, detailed: bool = False,
        excluded: Collection[str] = (),
    ) -> dict[str, str]:
        # The project's provisioned interpreter need not have CoDD installed.
        shutil.copyfile(_PROBE, scratch / _PROBE.name)
        if excluded:
            # A file: the list can exceed the limit on one environment value.
            (scratch / "excluded.json").write_text(json.dumps(sorted(excluded)), encoding="utf-8")
        return {
            **env,
            "PYTHONPATH": os.pathsep.join(filter(None, (str(scratch), env.get("PYTHONPATH")))),
            # A snapshot can replace source bytes without changing size or mtime at
            # Python's cache resolution. Default to a private cache for this run.
            "PYTHONPYCACHEPREFIX": str(scratch / "pycache"),
            "PYTEST_PLUGINS": ",".join(filter(None, (env.get("PYTEST_PLUGINS"), _PROBE.stem))),
            "CODD_TEST_FEEDBACK_CACHE_DIR": str(scratch / "pytest-cache"),
            "CODD_TEST_FEEDBACK_ROOT": str(project_root),
            "CODD_TEST_FEEDBACK_SOURCES": json.dumps(source_dirs),
            "CODD_TEST_FEEDBACK_REPORT": str(scratch),
            "CODD_TEST_FEEDBACK_CASE": case or "",
            "CODD_TEST_FEEDBACK_DETAILED": "1" if detailed else "",
            "CODD_TEST_FEEDBACK_EXCLUDED": str(scratch / "excluded.json") if excluded else "",
        }

    def needs_failure_replay(self, detail: str) -> bool:
        return any(_ASSERTION_OMISSION.fullmatch(line.strip()) for line in detail.splitlines())

    @staticmethod
    def exception_message(detail: str) -> str:
        """Keep exception lines from both decorated and plain tracebacks."""
        message = []
        for line in detail.splitlines():
            if re.match(r"^(?:E\s+)?(?:\w+\.)*[A-Z]\w*:\s", line.lstrip()):
                message = [line]
            elif line.startswith(("E ", "E\t")):
                message.append(line)
        return "\n".join(message)

    def has_unreported_launch(self, scratch: Path) -> bool:
        return next(scratch.glob("unreported-*"), None) is not None

    def running_case(self, scratch: Path) -> dict | None:
        """The case a launch is running, with the monotonic time it started."""
        for path in sorted(scratch.glob("running-*.json")):
            try:
                running = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if running["case"] not in _journal_report(path.with_name(
                "journal-" + path.name.removeprefix("running-").removesuffix(".json") + ".jsonl",
            ))["cases"]:
                return running
        return None

    def read(
        self, scratch: Path, returncode: int, output: str, *,
        stopped: dict | None = None, limit: float | None = None,
    ) -> tuple[dict[str, str], list[dict], str | None, dict[str, str]]:
        """Read the launch's reports. ``stopped`` is the running case at which
        the launch was stopped after ``limit`` seconds; it is reported failed."""
        try:
            reports = [
                json.loads(path.read_text(encoding="utf-8"))
                for path in sorted(scratch.glob("report-*.json"))
            ]
            if stopped is not None:
                # Only a stopped launch reports through its journal.
                reports.extend(map(_journal_report, sorted(scratch.glob("journal-*.jsonl"))))
            elif not reports:
                raise ValueError("missing reports")
        except (OSError, ValueError):
            reason = {
                126: "permission denied starting the test command",
                127: "test executable unavailable",
            }.get(returncode, "test command did not produce a case-level report")
            return {}, [], f"{reason}\n{output}".rstrip(), {}

        cases = {}
        failures = []
        unavailable = None
        collection_errors = {}
        collection_interrupted = False
        precedence = {"passed": 0, "skipped": 1, "failed": 2}
        for report in reports:
            for case, status in report["cases"].items():
                if case not in cases or precedence[status] > precedence[cases[case]]:
                    cases[case] = status
            failures.extend(report["failures"])
            collection_errors.update(report["collection_errors"])
            if report["environment"]:
                unavailable = unavailable or report["environment"][0]
            if report["exitstatus"] is None:
                continue
            if report["exitstatus"] == 2 and report["collection_errors"] and not report["cases"]:
                collection_interrupted = True
            elif report["exitstatus"] not in (0, 1, 5):
                unavailable = unavailable or (
                    f"test command could not complete (exit {report['exitstatus']})\n{output}"
                )
        if stopped is not None and stopped["case"] not in cases:
            # Never passed or skipped: the case was stopped while still running.
            cases[stopped["case"]] = "failed"
            failures.append({
                "case": stopped["case"], "file": stopped["file"], "origin": stopped["file"],
                "origins": [stopped["file"]], "paths": [stopped["file"]], "phase": stopped["phase"],
                "location": None,
                "detail": f"{stopped['case']} did not finish within {limit:g}s and was stopped "
                          f"during its {stopped['phase']} phase. A wait in the test or its fixtures did not end.",
            })
        failures = [failure for failure in failures if failure["file"] not in collection_errors]
        completed = stopped is not None or returncode in (0, 1, 5) or returncode == 2 and collection_interrupted
        if unavailable:
            return cases, failures, unavailable, collection_errors
        if f'Error importing plugin "{_PROBE.stem}"' in output:
            unavailable = f"test command could not load the feedback probe\n{output}"
        elif not completed or (returncode == 1 and not (failures or collection_errors)):
            unavailable = f"test command could not complete (exit {returncode})\n{output}"
        return cases, failures, unavailable, collection_errors

    def test_metrics(
        self, path: str, content: bytes, *, callable_assertions: Collection[str],
    ) -> tuple[int, int, int] | None:
        from codd.vb_marker_authenticity import PythonTestBlockProfile, _python_test_function_nodes

        if not PythonTestBlockProfile().handles_file(path):
            return None
        tree = ast.parse(content, filename=path)
        nodes = list(ast.walk(tree))
        # Count skip/xfail in helpers as well as in test bodies and decorators.
        disabled = sum(
            isinstance(node, (ast.Attribute, ast.Name))
            and (node.attr if isinstance(node, ast.Attribute) else node.id)
            in {"skip", "skipif", "skipUnless", "skipIf", "skipTest", "xfail", "expectedFailure", "importorskip"}
            for node in nodes
        )
        functions = _python_test_function_nodes(ast.unparse(tree))
        assertions = _assertion_nodes(nodes, nodes, callable_assertions)
        return len(functions), sum(1 for _ in assertions), disabled

    def preserves_file_assertions(
        self, path: str, before: bytes, after: bytes, *, callable_assertions: Collection[str],
        shared_setup: bool = False,
    ) -> bool:
        """Match each assertion in the original file to a distinct candidate assertion."""
        from codd.vb_marker_authenticity import PythonTestBlockProfile

        if not PythonTestBlockProfile().handles_file(path):
            return False

        def forms(content):
            tree = ast.parse(content, filename=path)
            nodes = list(ast.walk(tree))
            assertions = list(_assertion_nodes(nodes, nodes, callable_assertions))
            expanded = _expanded_forms(assertions, nodes)
            if not shared_setup:
                return expanded, Counter()
            return expanded, _shared_setup_forms(assertions, nodes, callable_assertions)

        try:
            old_forms, old_checks = forms(before)
            new_forms, new_checks = forms(after)
            return not (old_checks - new_checks) and _match_assertions(old_forms, new_forms)
        except (SyntaxError, ValueError, RecursionError):
            return False

    def preserves_case_assertions(
        self, path: str, case: str, before: bytes, after: bytes, *, callable_assertions: Collection[str],
    ) -> bool:
        """Match each assertion in the collected test to a distinct candidate assertion."""
        from codd.vb_marker_authenticity import PythonTestBlockProfile

        if not PythonTestBlockProfile().handles_file(path):
            return True
        _, delimiter, selection = case.partition("::")
        names = selection.partition("[")[0].split("::")
        if not delimiter or not names[-1].startswith("test_") or not all(n.isidentifier() for n in names):
            return True
        try:
            old_tree = ast.parse(before, filename=path)
            new_tree = ast.parse(after, filename=path)
        except (SyntaxError, ValueError):
            return True

        def assertions(tree, nodes):
            body = tree.body
            kinds_by_name = [ast.ClassDef] * (len(names) - 1) + [_FUNCTIONS]
            for name, kinds in zip(names, kinds_by_name):
                definition = next((node for node in reversed(body) if isinstance(node, kinds) and node.name == name), None)
                if definition is None:
                    return []
                body = definition.body
            return list(_assertion_nodes(list(_test_body_nodes(body)), nodes, callable_assertions))

        old_nodes, new_nodes = list(ast.walk(old_tree)), list(ast.walk(new_tree))
        old_assertions, new_assertions = assertions(old_tree, old_nodes), assertions(new_tree, new_nodes)

        try:
            return _match_assertions(
                _expanded_forms(old_assertions, old_nodes), _expanded_forms(new_assertions, new_nodes),
            )
        except RecursionError:
            return not (Counter(map(_written_form, old_assertions)) - Counter(map(_written_form, new_assertions)))


def _journal_report(path: Path) -> dict:
    """The cases a launch finished before it was stopped, as a report."""
    report = {"cases": {}, "failures": [], "environment": [], "collection_errors": {}, "exitstatus": None}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # cut short by the stop
        report["cases"][entry["case"]] = entry["status"]
        report["failures"].extend(entry["failures"])
        report["environment"].extend(entry["environment"])
        report["collection_errors"].update(entry["collection_errors"])
    return report


def _test_body_nodes(body):
    pending = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, _SCOPES):
            continue
        yield node
        pending.extend(ast.iter_child_nodes(node))


def _bound_names(nodes):
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            yield node.id
        elif isinstance(node, ast.arg):
            yield node.arg
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            yield from (alias.asname or alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, _NAMED_BINDINGS) and node.name is not None:
            yield node.name
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            yield node.rest
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            yield from node.names


def _target_names(target):
    pending = [target]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Name):
            yield node
        elif isinstance(node, (ast.Tuple, ast.List)):
            pending.extend(node.elts)
        elif isinstance(node, ast.Starred):
            pending.append(node.value)


def _lambda_local_names(node):
    names = set(_bound_names(ast.iter_child_nodes(node.args)))
    pending = [node.body]
    while pending:
        child = pending.pop()
        if isinstance(child, ast.NamedExpr):
            names.add(child.target.id)
        # A nested lambda's defaults run in the enclosing scope.
        pending.extend(ast.iter_child_nodes(child.args if isinstance(child, ast.Lambda) else child))
    return names


def _remaining_reads(node):
    """Collect loads that are free relative to the assertion's inner scopes."""
    reads = set()
    pending = [(node, frozenset())]
    while pending:
        node, local_names = pending.pop()
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in local_names:
                reads.add(node.id)
        elif isinstance(node, ast.Lambda):
            pending.append((node.args, local_names))
            pending.append((node.body, local_names | _lambda_local_names(node)))
        elif isinstance(node, _COMPREHENSIONS):
            first = node.generators[0]
            pending.append((first.iter, local_names))
            local_names = local_names | {name.id for gen in node.generators for name in _target_names(gen.target)}
            pending.extend((child, local_names) for child in ast.iter_child_nodes(first) if child is not first.iter)
            pending.extend((child, local_names) for child in ast.iter_child_nodes(node) if child is not first)
        else:
            pending.extend((child, local_names) for child in ast.iter_child_nodes(node))
    return reads


def _function_bindings(function):
    # Count descendants, including nested scopes. Comprehension targets and
    # lambda parameters are local to expressions where substitution is blocked.
    nodes = list(ast.walk(function))[1:]
    local_bindings = set()
    for_bindings = defaultdict(list)
    for node in nodes:
        if isinstance(node, ast.comprehension):
            local_bindings.update(_target_names(node.target))
        elif isinstance(node, ast.Lambda):
            local_bindings.update(arg for arg in ast.iter_child_nodes(node.args) if isinstance(arg, ast.arg))
        elif isinstance(node, ast.For):
            for target in _target_names(node.target):
                for_bindings[target.id].append(node)
    counts = Counter(_bound_names(node for node in nodes if node not in local_bindings))
    assignments = {
        node.targets[0].id: node.value
        for node in _test_body_nodes(function.body)
        if isinstance(node, ast.Assign) and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name) and counts[node.targets[0].id] == 1
    }
    locals_except_parameters = counts.keys() - _bound_names(ast.iter_child_nodes(function.args))
    return counts, assignments, for_bindings, locals_except_parameters


class _AssertionExpansions:
    def __init__(self, nodes):
        self.parents = {child: parent for parent in nodes for child in ast.iter_child_nodes(parent)}
        self.function_bindings = {}
        self.loop_values = {}
        self.locations = {}

    def location(self, node):
        if node not in self.locations:
            self.locations[node] = self._locate(node)
        return self.locations[node]

    def _locate(self, node):
        """Find the function and loop bodies that enclose the original node."""
        enclosing_loops = []
        child = node
        while (parent := self.parents.get(child)) is not None:
            if isinstance(parent, _SCOPES):
                if isinstance(parent, _FUNCTIONS) and child in parent.body:
                    return parent, enclosing_loops
                break
            if isinstance(parent, ast.For) and child in parent.body:
                enclosing_loops.append(parent)
            child = parent
        return None, []

    def can_substitute(self, node):
        """Check the scope of an assertion surfaced inside an expression."""
        previous = None
        while (parent := self.parents.get(node)) is not None:
            if isinstance(parent, ast.Lambda):
                return False
            if isinstance(parent, _COMPREHENSIONS) and (
                node is not parent.generators[0] or previous is not node.iter
            ):
                return False
            if isinstance(parent, _SCOPES):
                break
            previous, node = node, parent
        return True

    def _ancestors(self, node):
        while (node := self.parents.get(node)) is not None:
            yield node

    def _loop_values(self, loop, counts, assignments, for_bindings):
        if loop.orelse or not isinstance(loop.target, ast.Name):
            return None
        name = loop.target.id
        if counts[name] != 1:
            # Reusing the name in an unrelated for does not rebind this loop.
            bindings = for_bindings[name]
            if len(bindings) != counts[name]:
                return None
            ancestors = set(self._ancestors(loop))
            if any(other in ancestors or loop in self._ancestors(other) for other in bindings if other is not loop):
                return None

        iterable = loop.iter
        if isinstance(iterable, ast.Name):
            iterable = assignments.get(iterable.id)
        if not isinstance(iterable, (ast.Tuple, ast.List)) or any(isinstance(item, ast.Starred) for item in iterable.elts):
            return None
        return iterable.elts

    def for_assertion(self, node):
        """Find the enclosing loops and single assignments eligible for substitution."""
        function, enclosing_loops = self.location(node)
        if function is None:
            return [], {}, set()

        if function not in self.function_bindings:
            self.function_bindings[function] = _function_bindings(function)
        counts, assignments, for_bindings, local_names = self.function_bindings[function]
        loops = []
        for loop in reversed(enclosing_loops):
            if loop not in self.loop_values:
                self.loop_values[loop] = self._loop_values(loop, counts, assignments, for_bindings)
            values = self.loop_values[loop]
            if values is not None:
                loops.append((loop, values))
        if prod(len(values) for _, values in loops) > _MAX_ASSERTION_COPIES:
            loops = []
        return loops, assignments, local_names


class _SubstituteNames(ast.NodeTransformer):
    """Substitute loads while keeping the input tree available for other copies."""

    def __init__(self, assignments, loop_bindings, expansions):
        self.assignments = assignments
        self.loop_bindings = loop_bindings
        self.expansions = expansions
        self.active_loops = {loop for loop, _ in loop_bindings.values()}
        self.expanding = set()
        self.remaining_nodes = _MAX_EXPANDED_FORM_NODES

    def _count_node(self):
        self.remaining_nodes -= 1
        if self.remaining_nodes < 0:
            raise RecursionError("assertion expansion exceeds the node limit")

    def _count_unchanged(self, node, *, except_subtree=None):
        pending = [node]
        while pending:
            child = pending.pop()
            if child is not except_subtree:
                self._count_node()
                pending.extend(ast.iter_child_nodes(child))
        return node

    def generic_visit(self, node):
        self._count_node()
        result = copy(node)
        for field, value in ast.iter_fields(node):
            if isinstance(value, ast.AST):
                setattr(result, field, self.visit(value))
            elif isinstance(value, list):
                setattr(result, field, [self.visit(item) if isinstance(item, ast.AST) else item for item in value])
        return result

    def visit_Name(self, node):
        name = node.id
        if (
            not isinstance(node.ctx, ast.Load) or name in self.expanding
            or len(self.expanding) >= _MAX_NAME_EXPANSION_DEPTH
        ):
            return self._count_unchanged(node)
        loop, value = self.loop_bindings.get(name, (None, self.assignments.get(name)))
        if value is None or (loop is not None and loop not in self.active_loops):
            return self._count_unchanged(node)

        # Resolve each replacement where its expression was written. A loop's
        # elements can refer only to loops that enclose its iterable.
        active_loops = self.active_loops
        if active_loops:
            self.active_loops = active_loops.intersection(self.expansions.location(value)[1])
            if loop is not None:
                self.active_loops.intersection_update(self.expansions.location(loop)[1])
        self.expanding.add(name)
        try:
            return self.visit(value)
        finally:
            self.expanding.remove(name)
            self.active_loops = active_loops

    def visit_Lambda(self, node):
        return self._count_unchanged(node)

    def _visit_comprehension(self, node):
        # Only the first iterable runs outside the comprehension's scope.
        result = copy(node)
        first = copy(node.generators[0])
        self._count_unchanged(node, except_subtree=first.iter)
        first.iter = self.visit(first.iter)
        result.generators = [first, *node.generators[1:]]
        return result

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _visit_comprehension


def _expanded_forms(assertions, nodes):
    expansions = _AssertionExpansions(nodes)
    return [form for node in assertions for form in _assertion_forms(node, expansions)]


def _assertion_forms(node, expansions):
    loops, assignments, local_names = expansions.for_assertion(node)
    substitute = bool(loops or assignments) and expansions.can_substitute(node)
    while True:
        targets = {loop.target.id for loop, _ in loops}
        unexpanded = set()
        copies = []
        for elements in product(*(values for _, values in loops)):
            variants = [node]
            if substitute:
                bindings = {loop.target.id: (loop, element) for (loop, _), element in zip(loops, elements)}
                if bindings:
                    variants[0] = _SubstituteNames({}, bindings, expansions).visit(node)
                if assignments:
                    variants.append(_SubstituteNames(assignments, bindings, expansions).visit(node))
            if targets:
                expanded_reads = _remaining_reads(variants[-1])
                if expanded_reads & local_names:
                    unexpanded = targets
                    break
                unexpanded.update(targets & expanded_reads)
                if len(variants) > 1:
                    unexpanded.update(targets & _remaining_reads(variants[0]))
            copies.append({ast.dump(variant) for variant in variants})
        if not unexpanded:
            return copies
        # A copy only stands for an iteration when neither form retains its
        # target. Rebuild the copies with the remaining enclosing loops.
        loops = [(loop, values) for loop, values in loops if loop.target.id not in unexpanded]


def _written_form(node):
    """Use the same syntax fields as ast.dump without recursing through the tree."""
    tokens, pending = [], [node]
    while pending:
        value = pending.pop()
        if isinstance(value, ast.AST):
            tokens.append(type(value))
            pending.extend(reversed([child for _, child in ast.iter_fields(value)]))
        elif isinstance(value, list):
            tokens.append((list, len(value)))
            pending.extend(reversed(value))
        else:
            tokens.append(repr(value))
    return tuple(tokens)


def _match_assertions(before, after):
    if len(before) > len(after):
        return False
    by_form = defaultdict(list)
    for candidate, forms in enumerate(after):
        for form in forms:
            by_form[form].append(candidate)

    owners = {}
    matches = {}
    for original in range(len(before)):
        # Search for an unused candidate, allowing earlier matches to move.
        pending = [original]
        reached_from = {}
        for current in pending:
            candidates = chain.from_iterable(by_form.get(form, ()) for form in before[current])
            for candidate in candidates:
                if candidate in reached_from:
                    continue
                reached_from[candidate] = current
                if candidate not in owners:
                    break
                pending.append(owners[candidate])
            else:
                continue
            break
        else:
            return False

        while candidate is not None:
            current = reached_from[candidate]
            owners[candidate] = current
            candidate, matches[current] = matches.get(current), candidate
    return True


def _setup_bindings(scope):
    body = list(_test_body_nodes(scope.body))
    counts = Counter(_bound_names(body))
    if isinstance(scope, _FUNCTIONS):
        counts.update(_bound_names(ast.iter_child_nodes(scope.args)))
    values = {}
    for node in body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target = node.target
        else:
            continue
        if isinstance(target, ast.Name) and counts[target.id] == 1:
            values[target.id] = node.value
    return counts, values


def _shared_setup_forms(assertions, nodes, callable_assertions):
    """Preserve the written check and the syntax that governs its execution."""
    from codd.vb_marker_authenticity import _WITH_ASSERT_CONTEXT_CALLEES, _looks_like_assertion_helper

    expansions = _AssertionExpansions(nodes)
    _, globals_ = _setup_bindings(nodes[0])
    bindings = {None: globals_}

    def resolved(expr, *, manager=False):
        # Follow single assignments to flags and exception contexts. A
        # resource's factory may change without changing a check on it.
        function, _ = expansions.location(expr)
        if function not in bindings:
            names, local = _setup_bindings(function)
            bindings[function] = {k: v for k, v in globals_.items() if k not in names} | local
        values = bindings[function]
        if not manager:
            values = {k: v for k, v in values.items() if isinstance(
                v, (ast.Constant, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.Tuple, ast.List)
            )}
        if values and expansions.can_substitute(expr):
            return _SubstituteNames(values, {}, expansions).visit(expr)
        return expr

    parents = {}
    for node in nodes:
        for field, value in ast.iter_fields(node):
            if isinstance(value, ast.AST):
                parents[value] = node, field, ()
            elif isinstance(value, list):
                transfers = ()
                for child in value:
                    if isinstance(child, ast.AST):
                        parents[child] = node, field, transfers
                    if isinstance(child, ast.stmt):
                        transfers += _suite_transfers((child,), resolved)

    aliases = _assertion_import_aliases(nodes)
    exception_contexts = _WITH_ASSERT_CONTEXT_CALLEES.union(callable_assertions)
    defined = {node.name for node in nodes if isinstance(node, _FUNCTIONS)}
    checks = set(assertions)
    calls = defaultdict(set)
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        callees = set(_assertion_callee_names(node.func, aliases))
        names = {callee.rsplit(".", 1)[-1] for callee in callees}
        for name in names & defined:
            calls[name].add(node)
        parent = parents[node][0]
        if isinstance(parent, ast.Await):
            parent = parents[parent][0]
        if (
            not callees.isdisjoint(callable_assertions)
            or any(name.lstrip("_").startswith("assert") for name in names)
            or (isinstance(parent, ast.Expr) and any(map(_looks_like_assertion_helper, names - defined)))
        ):
            checks.add(node)

    # A local helper is a check when it contains one, even through another
    # helper. A name alone need not turn a resource factory into a check.
    pending = list(checks)
    while pending:
        child = pending.pop()
        while child in parents:
            parent, field, _ = parents[child]
            if isinstance(parent, _FUNCTIONS) and field == "body":
                callers = calls.pop(parent.name, set()) - checks
                checks.update(callers)
                pending.extend(callers)
                break
            child = parent

    def exception_context(item):
        expr = resolved(item.context_expr, manager=True)
        if isinstance(expr, ast.Call) and any(
            name in exception_contexts or name.rpartition(".")[-1] == "suppress"
            for name in _assertion_callee_names(expr.func, aliases)
        ):
            return ast.dump(expr)
        return None

    def form(check):
        context = []
        child = check
        while child in parents:
            parent, field, transfers = parents[child]
            if transfers:
                context.append(transfers)
            if isinstance(parent, (*_FUNCTIONS, ast.ClassDef)):
                context.append((type(parent), field, parent.name, _setup_decorators(parent, aliases)))
            elif isinstance(parent, (ast.If, ast.While)):
                context.append((type(parent), field, ast.dump(resolved(parent.test))))
            elif isinstance(parent, (ast.For, ast.AsyncFor)):
                context.append((type(parent), field, ast.dump(parent.target), ast.dump(resolved(parent.iter))))
            elif isinstance(parent, (ast.With, ast.AsyncWith)):
                handlers = tuple(filter(None, map(exception_context, parent.items)))
                if field == "body" and handlers:
                    context.append((type(parent), handlers))
                if field == "items" and exception_context(child):
                    context.append((type(parent), field, tuple(map(ast.dump, parent.body))))
            elif isinstance(parent, _TRY_NODES):
                if field == "handlers":
                    context.append((field, parent.handlers.index(child), ast.dump(child)))
                exits = _suite_transfers(parent.finalbody, resolved)
                # Releasing the resource and re-raising the original exception
                # leaves failures visible. A conditional exit can hide them.
                handlers = tuple(ast.dump(h) for h in parent.handlers if not (
                    isinstance(h.body[-1], ast.Raise) and h.body[-1].exc is None
                    and not _suite_transfers(h.body[:-1], resolved)
                ))
                if not handlers and not exits and field == "finalbody":
                    # Moving a teardown check into a finally after the same
                    # yield still performs the check when the resource closes.
                    if transfers := _suite_transfers(parent.body, resolved):
                        context.append(transfers)
                elif handlers or exits or field != "body":
                    context.append((type(parent), field, handlers, exits))
            elif isinstance(parent, ast.Match):
                cases = tuple((ast.dump(case.pattern), ast.dump(resolved(case.guard)) if case.guard else None)
                              for case in parent.cases)
                context.append((type(parent), ast.dump(resolved(parent.subject)), cases))
            elif isinstance(parent, ast.match_case):
                context.append((type(parent), parents[parent][0].cases.index(parent), field))
            elif isinstance(parent, (ast.IfExp, ast.BoolOp, ast.Compare, ast.Lambda, ast.Await, *_COMPREHENSIONS)):
                context.append((type(parent), field, ast.dump(resolved(parent))))
            child = parent
        return ast.dump(check), ast.dump(resolved(check)), tuple(context)

    return Counter(map(form, checks))


def _setup_decorators(scope, aliases):
    forms = []
    for decorator in scope.decorator_list:
        callee = decorator.func if isinstance(decorator, ast.Call) else decorator
        if any(name.rpartition(".")[-1] == "fixture" for name in _assertion_callee_names(callee, aliases)):
            args = decorator.args if isinstance(decorator, ast.Call) else ()
            keywords = decorator.keywords if isinstance(decorator, ast.Call) else ()
            forms.append((ast.dump(callee), tuple(map(ast.dump, args)),
                          tuple(ast.dump(keyword) for keyword in keywords if keyword.arg != "scope")))
        else:
            forms.append(ast.dump(decorator))
    return tuple(forms)


def _suite_transfers(statements, resolved):
    """Capture exits that can bypass a check and yields that delimit its phase."""
    forms = []
    for statement in statements:
        body = list(_test_body_nodes([statement]))
        if any(isinstance(node, (ast.Return, ast.Break, ast.Continue)) for node in body):
            forms.append(ast.dump(resolved(statement)))
        else:
            forms.extend(type(node) for node in body if isinstance(node, (ast.Yield, ast.YieldFrom)))
    return tuple(forms)


def _assertion_import_aliases(nodes):
    # Keep every meaning of an alias in this file. An unrelated import
    # in another scope must not hide a possible assertion.
    aliases = defaultdict(set)
    for node in nodes:
        if isinstance(node, ast.Import):
            for name in node.names:
                if name.asname:
                    aliases[name.asname].add(name.name)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for name in node.names:
                aliases[name.asname or name.name].add(f"{node.module}.{name.name}")
    return aliases


def _assertion_callee_names(node, aliases):
    from codd.vb_marker_authenticity import _py_callee_name

    callee = _py_callee_name(node)
    name, dot, member = callee.partition(".")
    yield callee
    yield from (alias + dot + member for alias in aliases.get(name, ()))


def _assertion_nodes(nodes, alias_nodes, callable_assertions):
    from codd.vb_marker_authenticity import _WITH_ASSERT_CONTEXT_CALLEES, _is_py_primitive_assert_node

    aliases = _assertion_import_aliases(alias_nodes)

    def matches(call, known_assertions):
        return any(name in known_assertions for name in _assertion_callee_names(call.func, aliases))

    context_calls = {
        item.context_expr
        for node in nodes if isinstance(node, (ast.With, ast.AsyncWith))
        for item in node.items if isinstance(item.context_expr, ast.Call)
    }
    for node in nodes:
        if not isinstance(node, (ast.With, ast.AsyncWith)) and _is_py_primitive_assert_node(node):
            yield node
        if isinstance(node, ast.Call) and node not in context_calls and len(node.args) >= 2:
            if matches(node, callable_assertions):
                yield node
    yield from (call for call in context_calls if matches(call, _WITH_ASSERT_CONTEXT_CALLEES))
