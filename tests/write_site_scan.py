"""Static scan of the code that can write `project.json`, for the write registry test.

`tests/test_project_write_registry.py` uses it to check `server/project_write_registry.py`
against the code. It parses modules into a reference graph keyed by qualified
function name (``module:Outer.inner``, so two nested ``apply`` functions under
different handlers stay distinct) and answers two questions:

* which functions reference a **sink** (`save_project`, `write_project_root`),
  and how many times;
* which sinks, loader repair saves and registered commits a route handler can
  reach.

What counts as a reference:

* Any load of a name, not only a call, so a callable handed to `run_project_io`,
  `submit`, `create_task` or `functools.partial`, or wrapped in a lambda, counts
  where it is named.
* Names resolve through enclosing scopes, module definitions and imports
  (module-level, function-local, relative and aliased).
* A module-level assignment (``_COMMIT = commit``, ``_OPS = {"x": commit}``) is a
  node of its own, ``module:NAME``, so a function that names it reaches what it
  holds.
* ``SomeClass(...)`` assigned at module level is a singleton of the class, in its
  own module and wherever it is imported. ``self.method``, ``cls.method`` and a
  singleton's methods resolve through the class and its bases.
* Any attribute named like a sink (``x.save_project``, ``a.b.write_project_root``)
  counts as a sink reference, whatever the object, so a module passed around or
  re-bound cannot hide one.
* An attribute the scan cannot resolve, ``obj.method``, counts as reaching every
  same-named method of a class whose methods reach a writer, transitively, except
  the generic names in `GENERIC_METHOD_NAMES` (each with its reason). The check
  over-approximates rather than missing a write.
* A top-level class body's statements count as module-level references.

Two functions are opaque, because the registry checks them another way:

* ``_load_project_from_request``: a call (or a callable handed on with its
  arguments) without ``repair_missing_frames=False`` or ``version_checked=False``
  reaches the loader's repair save, reported as `LOADER_REPAIR` (the loader refuses
  a version-unchecked load that repairs, so ``version_checked=False`` turns the repair
  off too). One without ``version_checked=False`` is a version-checked load, reported
  as `LOADER_CHECKED`: a read-shaped POST must not have one.
* ``_commit_registered_write``: reported as `HELPER`; the registry record decides
  how it commits.

Limits, stated because this is a tripwire, not a proof: a callable fetched with
``getattr`` by string, a dynamic import, a method of a generic name called on an
object the scan cannot type, and a class attribute bound in a class body and
called through the class are not seen as reachable (the last still counts as a
sink site when it names a sink).
"""

from __future__ import annotations

import ast
import os
from collections import defaultdict, deque
from dataclasses import dataclass, field

SINKS = frozenset({
    "server.project_manager:save_project",
    "server.project_manager:write_project_root",
})
LOADER = "server.routes:_load_project_from_request"
HELPER = "server.routes:_commit_registered_write"
LOADER_REPAIR = "<loader repair save>"
LOADER_CHECKED = "<version-checked load>"
MODULE_SCOPE = "<module>"

# Method names too generic to over-approximate: an unresolved ``x.start()`` is far
# more often a thread, a regex match or a timer than the export manager, and every
# real call site of these on a writer-reaching class resolves (a singleton or
# ``self``), which the tests check. Each entry says which class made it necessary.
GENERIC_METHOD_NAMES = {
    "start": "TimelineExportManager.start; threads and regex matches share the name",
    "__init__": "SonderIsChangedCache.__init__; every constructor shares the name",
}


@dataclass
class Function:
    qual: str
    module: str
    parent: str | None
    cls: str | None  # qualified class name when this is a method
    nodes: list = field(default_factory=list)
    children: dict = field(default_factory=dict)
    local_imports: dict = field(default_factory=dict)


@dataclass
class Module:
    name: str
    tree: ast.Module
    path: str
    is_package: bool = False
    imports: dict = field(default_factory=dict)  # alias -> ("mod", name) | ("sym", mod, name)
    toplevel: set = field(default_factory=set)
    assigned: set = field(default_factory=set)  # module-level assignment nodes
    classes: dict = field(default_factory=dict)  # class name -> qual
    singletons: dict = field(default_factory=dict)  # name -> class qual


class Scan:
    def __init__(self, sources: dict[str, tuple[str, str]], *, sinks=SINKS,
                 loader=LOADER, helper=HELPER):
        """``sources`` maps a dotted module name to ``(path, source text)``."""
        self.sinks = frozenset(sinks)
        self.sink_names = frozenset(sink.split(":", 1)[1] for sink in self.sinks)
        self.loader = loader
        self.helper = helper
        self.modules: dict[str, Module] = {}
        self.functions: dict[str, Function] = {}
        self.class_methods: dict[str, dict[str, str]] = defaultdict(dict)
        self.class_bases: dict[str, list] = {}  # class qual -> (module, base expr names)
        for name, (path, text) in sources.items():
            self.modules[name] = Module(name, ast.parse(text, path), path,
                                        is_package=os.path.basename(path) == "__init__.py")
        for module in self.modules.values():
            _Collector(self, module).visit(module.tree)
            scope = f"{module.name}:{MODULE_SCOPE}"
            self.functions[scope] = Function(scope, module.name, None, None, [module.tree])
            self._collect_assignments(module)
        for module in self.modules.values():
            self._collect_singletons(module)
        self.edges: dict[str, set] = defaultdict(set)
        self.sink_sites: dict[str, int] = defaultdict(int)
        self.unresolved_attrs: dict[str, set] = defaultdict(set)
        self.literal_sites: dict[str, list] = defaultdict(list)
        for qual in self.functions:
            _BodyScan(self, qual).run()
        self._resolve_over_approximation()

    # -- collection -----------------------------------------------------------------

    def _collect_assignments(self, module: Module) -> None:
        for stmt in module.tree.body:
            targets, value = [], None
            if isinstance(stmt, ast.Assign):
                targets, value = stmt.targets, stmt.value
            elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                targets, value = [stmt.target], stmt.value
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in module.toplevel:
                    qual = f"{module.name}:{target.id}"
                    function = self.functions.get(qual)
                    if function is None:
                        function = Function(qual, module.name, None, None)
                        self.functions[qual] = function
                    function.nodes.append(value)
                    module.assigned.add(target.id)

    def _collect_singletons(self, module: Module) -> None:
        for stmt in module.tree.body:
            if (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Name)):
                cls = self.lookup_class(module.name, stmt.value.func.id)
                if cls:
                    for target in stmt.targets:
                        if isinstance(target, ast.Name):
                            module.singletons[target.id] = cls

    # -- resolution ---------------------------------------------------------------

    def _lookup(self, module_name: str, symbol: str, attr: str, depth: int = 0):
        module = self.modules.get(module_name)
        if module is None or depth > 6:
            return None
        value = getattr(module, attr)
        if symbol in value:
            return value[symbol] if isinstance(value, dict) else f"{module_name}:{symbol}"
        entry = module.imports.get(symbol)
        if entry and entry[0] == "sym":
            return self._lookup(entry[1], entry[2], attr, depth + 1)
        return None

    def lookup_symbol(self, module_name: str, symbol: str) -> str | None:
        return (self._lookup(module_name, symbol, "toplevel")
                or self._lookup(module_name, symbol, "assigned"))

    def lookup_class(self, module_name: str, symbol: str) -> str | None:
        return self._lookup(module_name, symbol, "classes")

    def lookup_singleton(self, module_name: str, symbol: str) -> str | None:
        return self._lookup(module_name, symbol, "singletons")

    def method_of(self, cls: str, name: str, depth: int = 0) -> str | None:
        """``name`` on ``cls`` or the first base that defines it."""
        if depth > 8:
            return None
        method = self.class_methods[cls].get(name)
        if method:
            return method
        module_name, bases = self.class_bases.get(cls, (None, []))
        for base in bases:
            base_cls = self.lookup_class(module_name, base)
            if base_cls:
                found = self.method_of(base_cls, name, depth + 1)
                if found:
                    return found
        return None

    def _scope_entry(self, qual: str, name: str):
        current = qual
        while current:
            function = self.functions[current]
            if name in function.children:
                return ("func", function.children[name])
            if name in function.local_imports:
                return ("import", function.local_imports[name])
            current = function.parent
        return None

    def resolve_name(self, qual: str, name: str) -> str | None:
        found = self._scope_entry(qual, name)
        if found:
            kind, value = found
            if kind == "func":
                return value
            return self.lookup_symbol(value[1], value[2]) if value[0] == "sym" else None
        return self.lookup_symbol(self.functions[qual].module, name)

    def resolve_module_alias(self, qual: str, name: str) -> str | None:
        found = self._scope_entry(qual, name)
        if found:
            kind, value = found
            return value[1] if kind == "import" and value[0] == "mod" else None
        entry = self.modules[self.functions[qual].module].imports.get(name)
        return entry[1] if entry and entry[0] == "mod" else None

    def _object_class(self, qual: str, name: str) -> str | None:
        function = self.functions[qual]
        if name in ("self", "cls") and function.cls:
            return function.cls
        found = self._scope_entry(qual, name)
        if found:
            kind, value = found
            if kind == "import" and value[0] == "sym":
                return (self.lookup_singleton(value[1], value[2])
                        or self.lookup_class(value[1], value[2]))
            return None
        module = function.module
        return self.lookup_singleton(module, name) or self.lookup_class(module, name)

    def resolve_attribute(self, qual: str, node: ast.Attribute) -> tuple[str | None, bool]:
        """Return (target, resolvable). ``resolvable`` False means an unknown object."""
        value = node.value
        if not isinstance(value, ast.Name):
            return None, False
        module_name = self.resolve_module_alias(qual, value.id)
        if module_name:
            target = self.lookup_symbol(module_name, node.attr)
            return target, target is not None
        cls = self._object_class(qual, value.id)
        if cls:
            target = self.method_of(cls, node.attr)
            return target, target is not None
        return None, False

    def _resolve_over_approximation(self) -> None:
        """An unresolved ``obj.attr`` reaches every same-named method of a class whose
        methods reach a writer, transitively, until nothing more is added."""
        while True:
            reaching = {qual for qual in self.functions
                        if self.functions[qual].cls and self._reaches_writer(qual)}
            candidates = defaultdict(set)
            for qual in reaching:
                name = qual.rsplit(".", 1)[-1].split("#")[0]
                if name not in GENERIC_METHOD_NAMES:
                    candidates[name].add(qual)
            added = False
            for qual, attrs in self.unresolved_attrs.items():
                for attr in attrs:
                    new = candidates.get(attr, set()) - self.edges[qual]
                    if new:
                        self.edges[qual] |= new
                        added = True
            if not added:
                return

    def _reaches_writer(self, start: str) -> bool:
        return bool(self.reach(start)["writers"])

    # -- queries ------------------------------------------------------------------

    def writers(self) -> dict[str, int]:
        """Qualified function -> number of sink references in its own body."""
        return {qual: count for qual, count in self.sink_sites.items() if count}

    def reach(self, start: str) -> dict:
        """What ``start`` can reach: writer functions, the loader repair, a
        version-checked load, the helper."""
        seen = {start}
        queue = deque([start])
        writers, repair, checked, helper = set(), False, False, False
        while queue:
            qual = queue.popleft()
            if self.sink_sites.get(qual):
                writers.add(qual)
            for target in self.edges.get(qual, ()):
                if target == LOADER_REPAIR:
                    repair = True
                    continue
                if target == LOADER_CHECKED:
                    checked = True
                    continue
                if target == self.helper:
                    helper = True
                    continue
                if target in self.sinks or target == self.loader or target in seen:
                    continue
                seen.add(target)
                queue.append(target)
        return {"writers": writers, "repair": repair, "checked_load": checked, "helper": helper}

    def function_at(self, path: str, line: int) -> str | None:
        """The function defined at ``line`` of ``path`` (its first decorator or ``def``)."""
        target = os.path.normcase(os.path.realpath(path))
        for qual, function in self.functions.items():
            module = self.modules[function.module]
            if os.path.normcase(os.path.realpath(module.path)) != target:
                continue
            for node in function.nodes:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    first = min([d.lineno for d in node.decorator_list] + [node.lineno])
                    if line in (first, node.lineno):
                        return qual
        return None


class _Collector(ast.NodeVisitor):
    def __init__(self, scan: Scan, module: Module):
        self.scan = scan
        self.module = module
        self.stack: list[tuple[str, str, str | None]] = []  # (kind, name, qual)

    def _function_scope(self) -> str | None:
        for kind, _name, qual in reversed(self.stack):
            if kind == "func":
                return qual
        return None

    def visit_Import(self, node):
        scope = self._function_scope()
        for alias in node.names:
            # `import a.b.c` binds `a`; `import a.b.c as x` binds the module itself.
            entry = ("mod", alias.name if alias.asname else alias.name.split(".")[0])
            name = alias.asname or alias.name.split(".")[0]
            if scope:
                self.scan.functions[scope].local_imports[name] = entry
            elif not self.stack:
                self.module.imports[name] = entry

    def visit_ImportFrom(self, node):
        parts = self.module.name.split(".")
        if node.level:
            # A module's own package is its name minus the last part; a package's
            # `__init__` is its own package.
            drop = node.level - 1 if self.module.is_package else node.level
            base = parts[: len(parts) - drop]
            target = ".".join(base + ([node.module] if node.module else []))
        else:
            target = node.module or ""
        scope = self._function_scope()
        for alias in node.names:
            sub = f"{target}.{alias.name}"
            entry = ("mod", sub) if sub in self.scan.modules else ("sym", target, alias.name)
            name = alias.asname or alias.name
            if scope:
                self.scan.functions[scope].local_imports[name] = entry
            elif not self.stack:
                self.module.imports[name] = entry

    def visit_ClassDef(self, node):
        prefix = ".".join(name for _kind, name, _q in self.stack)
        local = f"{prefix}.{node.name}" if prefix else node.name
        qual = f"{self.module.name}:{local}"
        if not self.stack:
            self.module.classes[node.name] = qual
        self.scan.class_bases[qual] = (
            self.module.name, [base.id for base in node.bases if isinstance(base, ast.Name)])
        self.stack.append(("class", node.name, qual))
        self.generic_visit(node)
        self.stack.pop()

    def _function(self, node):
        prefix = ".".join(name for _kind, name, _q in self.stack)
        local = f"{prefix}.{node.name}" if prefix else node.name
        qual = f"{self.module.name}:{local}"
        parent = self._function_scope()
        cls = self.stack[-1][2] if self.stack and self.stack[-1][0] == "class" else None
        function = self.scan.functions.get(qual)
        if function is None:
            function = Function(qual, self.module.name, parent, cls)
            self.scan.functions[qual] = function
        # A second definition with the same qualified name (if/else branches) is
        # unioned into the first: either may be the one that runs.
        function.nodes.append(node)
        if parent:
            self.scan.functions[parent].children.setdefault(node.name, qual)
        elif not self.stack:
            self.module.toplevel.add(node.name)
        if cls:
            self.scan.class_methods[cls].setdefault(node.name, qual)
        self.stack.append(("func", node.name, qual))
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function


class _BodyScan(ast.NodeVisitor):
    """References in one node's own body; nested definitions are their own nodes."""

    def __init__(self, scan: Scan, qual: str):
        self.scan = scan
        self.qual = qual
        self.handled_loader_refs: set[int] = set()

    def run(self) -> None:
        function = self.scan.functions[self.qual]
        module = self.scan.modules[function.module]
        for node in function.nodes:
            if isinstance(node, ast.Module):
                for stmt in node.body:
                    self._module_statement(stmt, module)
                continue
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.visit(node)  # a module-level assignment's value
                continue
            for decorator in node.decorator_list:
                self.visit(decorator)
            for default in node.args.defaults + node.args.kw_defaults:
                if default is not None:
                    self.visit(default)
            for stmt in node.body:
                self.visit(stmt)

    def _module_statement(self, stmt, module: Module) -> None:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in stmt.decorator_list:
                self.visit(decorator)
            return
        if isinstance(stmt, ast.ClassDef):
            for decorator in stmt.decorator_list:
                self.visit(decorator)
            for inner in stmt.body:
                if not isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.visit(inner)
            return
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            if all(isinstance(t, ast.Name) and t.id in module.assigned for t in targets):
                return  # scanned as its own node
        self.visit(stmt)

    def visit_FunctionDef(self, node):
        # Decorators and defaults are evaluated in this scope; the body is not.
        for decorator in node.decorator_list:
            self.visit(decorator)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        for stmt in node.body:
            if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.visit(stmt)

    def _reference(self, target: str | None, node) -> None:
        if not target:
            return
        if target in self.scan.sinks:
            self.scan.sink_sites[self.qual] += 1
        if target == self.scan.loader:
            if id(node) not in self.handled_loader_refs:
                # Handed on with no arguments the scan can read: assume the defaults,
                # repair on and version-checked.
                self.scan.edges[self.qual].add(LOADER_REPAIR)
                self.scan.edges[self.qual].add(LOADER_CHECKED)
            return
        self.scan.edges[self.qual].add(target)

    def _target(self, node) -> str | None:
        if isinstance(node, ast.Name):
            return self.scan.resolve_name(self.qual, node.id)
        if isinstance(node, ast.Attribute):
            return self.scan.resolve_attribute(self.qual, node)[0]
        return None

    def visit_Call(self, node):
        # A loader call, or the loader handed to a runner with the call's arguments.
        loader_refs = [ref for ref in [node.func, *node.args]
                       if self._target(ref) == self.scan.loader]
        if loader_refs:
            def off(name):
                return any(
                    keyword.arg == name
                    and isinstance(keyword.value, ast.Constant) and keyword.value.value is False
                    for keyword in node.keywords)
            unchecked = off("version_checked")
            for ref in loader_refs:
                self.handled_loader_refs.add(id(ref))
            if not (off("repair_missing_frames") or unchecked):
                self.scan.edges[self.qual].add(LOADER_REPAIR)
            if not unchecked:
                self.scan.edges[self.qual].add(LOADER_CHECKED)
        self.generic_visit(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Load):
            self._reference(self.scan.resolve_name(self.qual, node.id), node)

    def visit_Attribute(self, node):
        if isinstance(node.ctx, ast.Load):
            target, resolvable = self.scan.resolve_attribute(self.qual, node)
            if target:
                self._reference(target, node)
            else:
                if node.attr in self.scan.sink_names:
                    # Named like a sink on an object the scan cannot type: count it.
                    self.scan.sink_sites[self.qual] += 1
                if not resolvable:
                    self.scan.unresolved_attrs[self.qual].add(node.attr)
        if not isinstance(node.value, ast.Name):
            self.visit(node.value)

    def visit_Constant(self, node):
        if node.value == "project.json":
            self.scan.literal_sites[self.qual].append(node.lineno)


def repo_sources(root: str, packages=("server", "nodes")) -> dict[str, tuple[str, str]]:
    sources = {}
    for package in packages:
        directory = os.path.join(root, package)
        for filename in sorted(os.listdir(directory)):
            if filename.endswith(".py"):
                path = os.path.join(directory, filename)
                with open(path, encoding="utf-8") as handle:
                    module = f"{package}.{filename[:-3]}"
                    if filename == "__init__.py":
                        module = package
                    sources[module] = (path, handle.read())
    return sources
