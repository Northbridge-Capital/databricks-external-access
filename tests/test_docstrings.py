"""Docstrings and comments follow the code rules: NumPy style, no types, short.

ruff checks section formatting; this checks the rest, for the package and the tests.
"""

from __future__ import annotations

import ast
import builtins
import io
import itertools
import re
import tokenize
from pathlib import Path

import pytest

import databricks_external_access as package

SOURCE = Path(package.__file__).parent
TESTS = Path(__file__).parent
FUNCTION_SECTIONS = ["Parameters", "Returns", "Yields", "Raises"]
CLASS_SECTIONS = ["Parameters", "Attributes", "Methods", "Raises"]
TOOL_DIRECTIVE = re.compile(r"#\s*(noqa|type:|fmt:)")
DESCRIPTION_LINES = 3
MODULE_DESCRIPTION_LINES = 2
ENTRY_LINES = 2
PRIVATE_LENGTH = 100

Definition = ast.FunctionDef | ast.ClassDef


def _modules() -> list[tuple[str, str, bool, bool]]:
    """Return every module to check as (id, source, public, is a test)."""
    found: list[tuple[str, str, bool, bool]] = []
    for path in sorted(SOURCE.rglob("*.py")):
        parts = path.relative_to(SOURCE).with_suffix("").parts
        found.append(
            (f"src/{path.relative_to(SOURCE).as_posix()}", path.read_text(), _public(parts), False)
        )
    for path in sorted(TESTS.rglob("*.py")):
        found.append((f"tests/{path.relative_to(TESTS).as_posix()}", path.read_text(), False, True))
    return found


def _public(parts: tuple[str, ...]) -> bool:
    """Whether a module path is public: no ``_``-prefixed package or module on the way."""
    return not any(part.startswith("_") and not _is_dunder(part) for part in parts)


def _is_dunder(name: str) -> bool:
    """Whether a name is a dunder, such as ``__init__``."""
    return name.startswith("__") and name.endswith("__")


MODULES = _modules()
# Re-exported names are public API wherever they are defined.
EXPORTED = {
    (getattr(package, name).__module__, name)
    for name in package.__all__
    if hasattr(getattr(package, name), "__module__")
}


def _models() -> set[str]:
    """Return the names of every pydantic model class in the checked code, by inheritance."""
    bases = {"BaseModel"}
    classes = [
        node
        for _, text, _, _ in MODULES
        for node in ast.walk(ast.parse(text))
        if isinstance(node, ast.ClassDef)
    ]
    while True:
        grown = bases | {
            node.name
            for node in classes
            if any(isinstance(base, ast.Name) and base.id in bases for base in node.bases)
        }
        if grown == bases:
            return bases - {"BaseModel"}
        bases = grown


MODELS = _models()


def _definitions(
    body: list[ast.stmt], prefix: str, private: bool, module: str = ""
) -> list[tuple[str, Definition, bool, ast.ClassDef | None]]:
    """Return every function and class under some statements as (id, node, private, owner)."""
    found: list[tuple[str, Definition, bool, ast.ClassDef | None]] = []
    for node in body:
        if isinstance(node, ast.FunctionDef | ast.ClassDef):
            hidden = private or (node.name.startswith("_") and not _is_dunder(node.name))
            if not prefix and (module, node.name) in EXPORTED:
                hidden = False
            found.append((f"{prefix}{node.name}", node, hidden, None))
            if isinstance(node, ast.ClassDef):
                for member in node.body:
                    if isinstance(member, ast.FunctionDef):
                        member_hidden = hidden or (
                            member.name.startswith("_") and not _is_dunder(member.name)
                        )
                        identifier = f"{prefix}{node.name}.{member.name}"
                        found.append((identifier, member, member_hidden, node))
                        found += _definitions(member.body, f"{identifier}.", True)
            else:
                found += _definitions(node.body, f"{prefix}{node.name}.", True)
    return found


def _sections(docstring: str) -> dict[str, list[tuple[str, list[str]]]]:
    """Map each section title to its entries: the unindented line and its description lines."""
    lines = docstring.splitlines()
    found: dict[str, list[tuple[str, list[str]]]] = {}
    current: str | None = None
    for index, line in enumerate(lines):
        underline = lines[index + 1] if index + 1 < len(lines) else ""
        if line and underline and set(underline) == {"-"} and len(underline) == len(line):
            current = line
            found[current] = []
        elif current and line and set(line) != {"-"}:
            if line.startswith(" ") and found[current]:
                found[current][-1][1].append(line)
            elif not line.startswith(" "):
                found[current].append((line, []))
    return found


def _description(docstring: str) -> list[str]:
    """Return the lines between the summary and the first section."""
    lines = docstring.splitlines()[1:]
    end = next(
        (i for i, line in enumerate(lines[:-1]) if lines[i + 1] and set(lines[i + 1]) == {"-"}),
        len(lines),
    )
    return [line for line in lines[:end] if line.strip()]


def _parameters(function: ast.FunctionDef) -> list[str]:
    """Return a function's parameter names, without ``self`` and ``cls``."""
    args = function.args
    names = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]
    names += [a.arg for a in (args.vararg, args.kwarg) if a is not None]
    return [name for name in names if name not in {"self", "cls"}]


def _yields(function: ast.FunctionDef) -> bool:
    """Whether a function's own body yields."""
    stack: list[ast.AST] = list(function.body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Yield | ast.YieldFrom):
            return True
        if not isinstance(node, ast.FunctionDef | ast.Lambda | ast.ClassDef):
            stack.extend(ast.iter_child_nodes(node))
    return False


def _returns_a_value(function: ast.FunctionDef) -> bool:
    """Whether a function's return annotation is something other than ``None``."""
    annotation = function.returns
    return not (isinstance(annotation, ast.Constant) and annotation.value is None)


def _is_property(function: ast.FunctionDef) -> bool:
    """Whether a function is a property."""
    return any(isinstance(d, ast.Name) and d.id == "property" for d in function.decorator_list)


def _is_exception(name: str) -> bool:
    """Whether a ``Raises`` entry names a built-in exception or one this package exports."""
    found = getattr(builtins, name, None) or getattr(package, name, None)
    return isinstance(found, type) and issubclass(found, BaseException)


def _lengths(docstring: str) -> list[str]:
    """Return the length limits a docstring breaks."""
    problems: list[str] = []
    if len(_description(docstring)) > DESCRIPTION_LINES:
        problems.append(f"the description has more than {DESCRIPTION_LINES} lines")
    for title, entries in _sections(docstring).items():
        if title in {"Returns", "Yields"}:
            if len(entries) > ENTRY_LINES:
                problems.append(f"{title} has more than {ENTRY_LINES} lines")
            continue
        problems += [
            f"{title} entry {name!r} has more than {ENTRY_LINES} lines"
            for name, lines in entries
            if len(lines) > ENTRY_LINES
        ]
    return problems


def _check_function(node: ast.FunctionDef, docstring: str) -> list[str]:
    """Return what a public function's docstring gets wrong."""
    found = _sections(docstring)
    problems = [f"unknown section {name!r}" for name in found if name not in FUNCTION_SECTIONS]
    order = [name for name in found if name in FUNCTION_SECTIONS]
    if order != [name for name in FUNCTION_SECTIONS if name in found]:
        problems.append(f"sections must be in the order {FUNCTION_SECTIONS}, got {order}")
    listed = [name for name, _ in found.get("Parameters", [])]
    if listed != _parameters(node):
        problems.append(f"Parameters {listed} != signature {_parameters(node)}")
    expected = "Yields" if _yields(node) else "Returns" if _returns_a_value(node) else None
    present = [name for name in ("Returns", "Yields") if name in found]
    if present != ([expected] if expected else []):
        problems.append(f"expected {expected or 'no Returns or Yields'}, found {present}")
    unknown = [name for name, _ in found.get("Raises", []) if not _is_exception(name)]
    if unknown:
        problems.append(f"Raises lists unknown exceptions {unknown}")
    problems += [f"{name!r} must not state a type" for name in listed if " : " in name]
    return problems


def _check_class(node: ast.ClassDef, docstring: str) -> list[str]:
    """Return what a public class's docstring gets wrong."""
    found = _sections(docstring)
    problems = [f"unknown section {name!r}" for name in found if name not in CLASS_SECTIONS]
    order = [name for name in found if name in CLASS_SECTIONS]
    if order != [name for name in CLASS_SECTIONS if name in found]:
        problems.append(f"sections must be in the order {CLASS_SECTIONS}, got {order}")
    init = next(
        (m for m in node.body if isinstance(m, ast.FunctionDef) and m.name == "__init__"), None
    )
    expected_parameters = _parameters(init) if init else []
    listed = [name for name, _ in found.get("Parameters", [])]
    if listed != expected_parameters:
        problems.append(f"Parameters {listed} != constructor {expected_parameters}")
    attributes: list[str] = []
    for member in node.body:
        if (
            isinstance(member, ast.AnnAssign)
            and isinstance(member.target, ast.Name)
            and (node.name not in MODELS or "ClassVar" in ast.unparse(member.annotation))
        ):
            attributes.append(member.target.id)
    if init:
        attributes += [
            target.attr
            for statement in ast.walk(init)
            if isinstance(statement, ast.Assign | ast.AnnAssign)
            for target in (
                statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            )
            if isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
            and not target.attr.startswith("_")
        ]
    attributes += [
        m.name
        for m in node.body
        if isinstance(m, ast.FunctionDef) and _is_property(m) and not m.name.startswith("_")
    ]
    if [name for name, _ in found.get("Attributes", [])] != attributes:
        problems.append(f"Attributes {[n for n, _ in found.get('Attributes', [])]} != {attributes}")
    methods = [
        m.name
        for m in node.body
        if isinstance(m, ast.FunctionDef) and not m.name.startswith("_") and not _is_property(m)
    ]
    if [name for name, _ in found.get("Methods", [])] != methods:
        problems.append(f"Methods {[n for n, _ in found.get('Methods', [])]} != {methods}")
    unknown = [name for name, _ in found.get("Raises", []) if not _is_exception(name)]
    if unknown:
        problems.append(f"Raises lists unknown exceptions {unknown}")
    return problems


def _check_definition(node: Definition, private: bool, owner: ast.ClassDef | None) -> list[str]:
    """Return what a definition's docstring gets wrong."""
    docstring = ast.get_docstring(node)
    if isinstance(node, ast.FunctionDef) and _is_dunder(node.name) and owner is not None:
        return [] if docstring is None else ["a dunder method has no docstring of its own"]
    if docstring is None:
        return ["has no docstring"]
    if not docstring.splitlines()[0].endswith("."):
        return ["the summary must end with a period"]
    if isinstance(node, ast.FunctionDef) and _is_property(node):
        return [] if len(docstring.splitlines()) == 1 else ["a property gets one line"]
    if private:
        if len(docstring.splitlines()) != 1 or len(docstring) > PRIVATE_LENGTH:
            return [f"private names get one line of at most {PRIVATE_LENGTH} characters"]
        return []
    if isinstance(node, ast.ClassDef):
        return _check_class(node, docstring) + _lengths(docstring)
    return _check_function(node, docstring) + _lengths(docstring)


def _field_problems(tree: ast.Module) -> list[str]:
    """Return every pydantic field without a ``Field(description=...)`` ending with a period."""
    problems: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ClassDef) and node.name in MODELS):
            continue
        for member in node.body:
            if not (isinstance(member, ast.AnnAssign) and isinstance(member.target, ast.Name)):
                continue
            if "ClassVar" in ast.unparse(member.annotation):
                continue
            value = member.value
            description = (
                next((k.value for k in value.keywords if k.arg == "description"), None)
                if isinstance(value, ast.Call) and ast.unparse(value.func) == "Field"
                else None
            )
            if not (isinstance(description, ast.Constant) and str(description.value).endswith(".")):
                problems.append(f"{node.name}.{member.target.id}")
    return problems


def _long_comments(text: str) -> list[int]:
    """Return the lines where a comment continues onto the next line."""
    comments = [
        token.start[0]
        for token in tokenize.generate_tokens(io.StringIO(text).readline)
        if token.type == tokenize.COMMENT and not TOOL_DIRECTIVE.match(token.string)
    ]
    return [line for line, after in itertools.pairwise(comments) if after == line + 1]


def _dotted(module: str) -> str:
    """Return the import name of a checked source module, e.g. ``package.fetch``."""
    if not module.startswith("src/"):
        return ""
    dotted = module.removeprefix("src/").removesuffix(".py").replace("/", ".")
    return f"{package.__name__}.{dotted}"


def _cases() -> list[pytest.ParameterSet]:
    """Return one case per definition in the package."""
    return [
        pytest.param(node, private, owner, id=f"{module}::{name}")
        for module, text, public, is_test in MODULES
        if not is_test
        for name, node, private, owner in _definitions(
            ast.parse(text).body, "", not public, _dotted(module)
        )
    ]


@pytest.mark.parametrize(("text", "is_test"), [pytest.param(m[1], m[3], id=m[0]) for m in MODULES])
def test_every_module_has_a_short_docstring(text: str, is_test: bool) -> None:
    docstring = ast.get_docstring(ast.parse(text))
    assert docstring, "add a module docstring"
    assert len(_description(docstring)) <= MODULE_DESCRIPTION_LINES, "a module description is short"


@pytest.mark.parametrize(("node", "private", "owner"), _cases())
def test_definition_follows_the_convention(
    node: Definition, private: bool, owner: ast.ClassDef | None
) -> None:
    problems = _check_definition(node, private, owner)
    assert not problems, problems


@pytest.mark.parametrize("text", [pytest.param(m[1], id=m[0]) for m in MODULES if m[3]])
def test_test_docstrings_stay_within_the_limits(text: str) -> None:
    problems = [
        f"{node.name}: {_lengths(docstring)}"
        for node in ast.walk(ast.parse(text))
        if isinstance(node, Definition)
        and (docstring := ast.get_docstring(node))
        and _lengths(docstring)
    ]
    assert not problems, problems


@pytest.mark.parametrize("text", [pytest.param(m[1], id=m[0]) for m in MODULES])
def test_pydantic_fields_have_descriptions(text: str) -> None:
    assert not _field_problems(ast.parse(text)), "describe each field in Field(description=...)"


@pytest.mark.parametrize("text", [pytest.param(m[1], id=m[0]) for m in MODULES])
def test_comments_are_one_line(text: str) -> None:
    assert not _long_comments(text), "a comment is one line"
