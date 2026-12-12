"""Collect conservative Python call relationships without executing source."""

import ast
from collections import defaultdict, deque
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
import sqlite3

from .read_budget import read_connection

RULE_VERSION = "python-calls-v6"
MAX_CALLS = 100_000
SCHEMA = """
CREATE UNIQUE INDEX IF NOT EXISTS evidence_version_id ON evidence(version, id);
CREATE TABLE IF NOT EXISTS call_builds (
    version TEXT PRIMARY KEY REFERENCES snapshots(version)
);
CREATE TABLE IF NOT EXISTS call_scopes (
    version TEXT NOT NULL REFERENCES snapshots(version),
    scope INTEGER NOT NULL, path TEXT NOT NULL, name TEXT, definition_line INTEGER,
    evidence_id TEXT,
    PRIMARY KEY (version, scope),
    FOREIGN KEY (version, evidence_id) REFERENCES evidence(version, id)
);
CREATE INDEX IF NOT EXISTS call_scope_name ON call_scopes(version, path, name, definition_line);
CREATE TABLE IF NOT EXISTS call_sites (
    version TEXT NOT NULL REFERENCES snapshots(version),
    caller INTEGER NOT NULL, callee INTEGER, evidence_id TEXT NOT NULL,
    start_line INTEGER NOT NULL, start_col INTEGER NOT NULL,
    end_line INTEGER NOT NULL, end_col INTEGER NOT NULL,
    expr_start_line INTEGER NOT NULL, expr_start_col INTEGER NOT NULL,
    expr_end_line INTEGER NOT NULL, expr_end_col INTEGER NOT NULL,
    expression TEXT, status TEXT NOT NULL, reason TEXT NOT NULL,
    CHECK (status IN ('resolved', 'ambiguous', 'unresolved')),
    CHECK ((callee IS NOT NULL) = (status = 'resolved')),
    FOREIGN KEY (version, caller) REFERENCES call_scopes(version, scope),
    FOREIGN KEY (version, callee) REFERENCES call_scopes(version, scope),
    FOREIGN KEY (version, evidence_id) REFERENCES evidence(version, id)
);
CREATE INDEX IF NOT EXISTS call_outgoing ON call_sites(version, caller, start_line, start_col);
CREATE INDEX IF NOT EXISTS call_incoming ON call_sites(version, callee) WHERE callee IS NOT NULL;
"""


def position(node):
    return node.lineno, node.col_offset, node.end_lineno, node.end_col_offset


def dotted_name(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return (node.id, *reversed(parts))
    return ()


@dataclass
class Binding:
    kind: str
    end: tuple
    target: object = None


@dataclass
class Scope:
    number: int
    path: str
    name: str | None = None
    line: int | None = None
    evidence_line: int = 1
    kind: str = "module"
    bindings: dict = field(default_factory=lambda: defaultdict(list))
    declarations: set = field(default_factory=set)
    attributes: set = field(default_factory=set)
    namespace_dynamic: bool = False
    imported_namespaces: set = field(default_factory=set)
    calls: list = field(default_factory=list)
    enclosing_function: bool = False


class Collect(ast.NodeVisitor):
    def __init__(self, graph, path):
        self.graph = graph
        self.module = self.scope = graph.scope(path)
        self.statement = None
        self.class_statement = None
        self.nested_expression = False
        self.postponed_annotations = False
        self.global_writes = set()
        self.function_depth = 0

    def visit_Module(self, node):
        self.postponed_annotations = any(
            isinstance(item, ast.ImportFrom) and item.module == "__future__"
            and any(alias.name == "annotations" for alias in item.names)
            for item in node.body
        )
        for item in node.body:
            self.statement = item
            self.visit(item)
        for name in self.global_writes:
            self.module.bindings[name].append(Binding("dynamic", (0, 0)))

    def bind(self, name, node, kind="dynamic", target=None):
        if name is not None:
            end = position(node)[2:]
            if self.scope is self.module and kind == "dynamic":
                # A compound statement can bind a name before revisiting a call in its body.
                end = position(self.statement)[:2]
            if self.scope.kind == "plain_class":
                end = position(self.class_statement)[:2]
            self.scope.bindings[name].append(Binding(kind, end, target))

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bind(node.id, node)

    def visit_Attribute(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            parts = dotted_name(node)
            if parts:
                self.scope.attributes.add(parts)
        if node.attr == "__dict__":
            self.record_namespace_access(node.value)
        self.generic_visit(node)

    def record_namespace_access(self, node):
        root = dotted_name(node)
        if root:
            self.scope.attributes.add((*root, "*"))
        else:
            self.module.namespace_dynamic = True

    def visit_AnnAssign(self, node):
        self.visit(node.target)
        if node.value is not None:
            self.visit(node.value)
        if not self.postponed_annotations and self.scope.kind in {"module", "class", "plain_class"}:
            self.visit(node.annotation)

    def visit_ExceptHandler(self, node):
        self.bind(node.name, node)
        self.generic_visit(node)

    def visit_MatchAs(self, node):
        self.bind(node.name, node)
        self.generic_visit(node)

    visit_MatchStar = visit_MatchAs

    def visit_MatchMapping(self, node):
        self.bind(node.rest, node)
        self.generic_visit(node)

    def visit_Global(self, node):
        self.scope.declarations.update(node.names)
        if self.scope is not self.module:
            self.global_writes.update(node.names)

    def visit_Nonlocal(self, node):
        self.scope.declarations.update(node.names)

    def visit_Import(self, node):
        for alias in node.names:
            parts = tuple(alias.name.split("."))
            local = alias.asname or parts[0]
            suffix = () if alias.asname else parts[1:]
            if self.scope is self.module and node is self.statement:
                self.bind(local, node, "module", (parts, suffix))
            else:
                self.bind(local, node)

    def visit_ImportFrom(self, node):
        for alias in node.names:
            local = alias.asname or alias.name
            if alias.name == "__dict__":
                self.scope.imported_namespaces.add((node.level, node.module))
            if self.scope is self.module and node is self.statement and local != "*":
                self.bind(local, node, "from", (node.level, node.module, alias.name))
            else:
                self.bind(local, node)

    def enter_definition(self, node, kind):
        parent = self.scope
        name = f"{parent.name}.{node.name}" if parent.name else node.name
        first = min([node.lineno, *(item.lineno for item in node.decorator_list)])
        scope = self.graph.scope(parent.path, name, node.lineno, first, kind)
        if kind == "function" and node is self.statement and not node.decorator_list:
            self.bind(node.name, node, "function", scope.number)
        else:
            self.bind(node.name, node)
        self.scope = scope
        return parent

    def visit_FunctionDef(self, node):
        args = node.args
        parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs]
        parameters.extend(arg for arg in (args.vararg, args.kwarg) if arg is not None)
        expressions = [*node.decorator_list, *args.defaults, *args.kw_defaults]
        if not self.postponed_annotations:
            expressions.extend([*(arg.annotation for arg in parameters), node.returns])
        for expression in expressions:
            if expression is not None:
                self.visit(expression)
        if self.scope is self.module:
            kind = "function"
        elif self.scope.kind in {"class", "plain_class"}:
            kind = "method"
        else:
            kind = "nested"
        parent = self.enter_definition(node, kind)
        if kind == "method":
            self.scope.enclosing_function = self.function_depth > 0
        self.function_depth += 1
        for arg in parameters:
            self.bind(arg.arg, arg)
        for item in node.body:
            self.visit(item)
        self.function_depth -= 1
        self.scope = parent

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        for expression in (*node.decorator_list, *node.bases, *node.keywords):
            self.visit(expression)
        plain = (self.scope is self.module and node is self.statement
                 and not (node.bases or node.keywords or node.decorator_list))
        parent = self.enter_definition(node, "plain_class" if plain else "class")
        saved = self.class_statement
        for item in node.body:
            if plain:
                self.class_statement = item
            self.visit(item)
        self.class_statement = saved
        self.scope = parent

    def visit_Lambda(self, node):
        for expression in (*node.args.defaults, *node.args.kw_defaults):
            if expression is not None:
                self.visit(expression)
        saved = self.nested_expression
        self.nested_expression = True
        self.visit(node.body)
        self.nested_expression = saved

    def visit_ListComp(self, node):
        saved = self.nested_expression
        self.nested_expression = True
        for generator in node.generators:
            self.visit(generator.iter)
            self.visit_comprehension_target(generator.target)
            for condition in generator.ifs:
                self.visit(condition)
        for field_name in ("elt", "key", "value"):
            if hasattr(node, field_name):
                self.visit(getattr(node, field_name))
        self.nested_expression = saved

    visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_ListComp

    def visit_comprehension_target(self, node):
        if isinstance(node, (ast.Tuple, ast.List)):
            for item in node.elts:
                self.visit_comprehension_target(item)
        elif isinstance(node, ast.Starred):
            self.visit_comprehension_target(node.value)
        elif not isinstance(node, ast.Name):
            self.visit(node)

    def visit_Call(self, node):
        parts = dotted_name(node.func)
        if parts in {("exec",), ("globals",)} or (parts == ("vars",) and not node.args):
            self.module.namespace_dynamic = True
        elif parts == ("locals",):
            self.scope.namespace_dynamic = True
        elif parts == ("vars",) and node.args:
            self.record_namespace_access(node.args[0])
        if parts in {("setattr",), ("delattr",)} and len(node.args) >= 2:
            root = dotted_name(node.args[0])
            member = node.args[1]
            if root:
                name = "*"
                if isinstance(member, ast.Constant) and isinstance(member.value, str):
                    name = member.value
                self.scope.attributes.add((*root, name))
        self.graph.count += 1
        if self.graph.count > MAX_CALLS:
            raise ValueError(f"Repository exceeds call site limit ({MAX_CALLS})")
        self.scope.calls.append((position(node), position(node.func), parts,
                                 self.nested_expression))
        # A direct dictionary get does not let the namespace mapping escape.
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr == "get"
                and isinstance(func.value, ast.Attribute) and func.value.attr == "__dict__"):
            self.visit(func.value.value)
            for argument in (*node.args, *node.keywords):
                self.visit(argument)
        else:
            self.generic_visit(node)


def module_paths(paths):
    indexed = set(paths)
    modules = defaultdict(set)
    names = defaultdict(set)
    for path in paths:
        parts = PurePosixPath(path).parts
        starts = (0, 1) if parts[0] == "src" and len(parts) > 1 else (0,)
        for start in starts:
            stem = PurePosixPath(parts[-1]).stem
            package = parts[start:-1]
            if not all("/".join((*parts[:end], "__init__.py")) in indexed
                       for end in range(start + 1, len(parts))):
                continue
            name = package if stem == "__init__" else (*package, stem)
            if name and all(part.isidentifier() for part in name):
                modules[name].add(path)
                names[path].add(name)
    return modules, names


def choose_binding(scope, name, before=None):
    def visible(binding):
        return before is None or binding.end <= before

    if (scope.namespace_dynamic or name in scope.declarations
            or any(visible(item) for item in scope.bindings.get("*", ()))):
        return None, "unresolved", "dynamic_binding"
    candidates = [item for item in scope.bindings.get(name, ()) if visible(item)]
    if len(candidates) > 1:
        if all(item.kind != "dynamic" for item in candidates):
            return None, "ambiguous", "multiple_bindings"
        return None, "unresolved", "possible_rebinding"
    if not candidates:
        return None, "unresolved", "unknown_name"
    if candidates[0].kind == "dynamic":
        return None, "unresolved", "unsupported_binding"
    return candidates[0], "resolved", ""


class CallGraph:
    def __init__(self):
        self.scopes = []
        self.files = {}
        self.file_scopes = defaultdict(list)
        self.count = 0

    def scope(self, path, *definition):
        scope = Scope(len(self.scopes), path, *definition)
        self.scopes.append(scope)
        self.file_scopes[path].append(scope)
        return scope

    def collect(self, path, tree):
        collector = Collect(self, path)
        self.files[path] = collector.module
        if tree is not None:
            collector.visit(tree)

    def file_cache(self, path):
        scopes = self.file_scopes.get(path, ())
        if not scopes or self.files.get(path) is not scopes[0]:
            raise ValueError("Cannot cache an incomplete call graph file")
        local_numbers = {scope.number: index for index, scope in enumerate(scopes)}
        cached_scopes = []
        for scope in scopes:
            bindings = {}
            for name, entries in scope.bindings.items():
                cached_entries = []
                for binding in entries:
                    item = {"kind": binding.kind, "end": list(binding.end)}
                    if binding.kind == "function":
                        if binding.target not in local_numbers:
                            raise ValueError("Call graph binding escaped its file")
                        item["target"] = local_numbers[binding.target]
                    elif binding.kind == "module":
                        module, suffix = binding.target
                        item["module"] = list(module)
                        item["suffix"] = list(suffix)
                    elif binding.kind == "from":
                        level, module, member = binding.target
                        item.update(level=level, module=module, member=member)
                    elif binding.kind != "dynamic" or binding.target is not None:
                        raise ValueError("Unsupported call graph binding")
                    cached_entries.append(item)
                bindings[name] = cached_entries
            cached_scopes.append({
                "name": scope.name,
                "line": scope.line,
                "evidence_line": scope.evidence_line,
                "kind": scope.kind,
                "bindings": bindings,
                "declarations": sorted(scope.declarations),
                "attributes": [list(item) for item in sorted(scope.attributes)],
                "namespace_dynamic": scope.namespace_dynamic,
                "enclosing_function": scope.enclosing_function,
                "imported_namespaces": [list(item) for item in sorted(scope.imported_namespaces,
                                                                        key=lambda value: (value[0], value[1] or ""))],
                "calls": [[list(span), list(expression), list(parts), nested]
                          for span, expression, parts, nested in scope.calls],
            })
        return {"format": 2, "scopes": cached_scopes}

    def restore_file(self, path, cached):
        def integer(value, minimum=0):
            return type(value) is int and value >= minimum

        def string_list(value):
            return isinstance(value, list) and all(isinstance(part, str) for part in value)

        def position(value):
            return (isinstance(value, list) and len(value) == 4
                    and integer(value[0], 1) and integer(value[1])
                    and integer(value[2], 1) and integer(value[3]))

        if (not isinstance(cached, dict) or set(cached) != {"format", "scopes"}
                or type(cached["format"]) is not int or cached["format"] != 2
                or not isinstance(cached["scopes"], list)
                or not cached["scopes"]):
            raise ValueError("Invalid call graph cache envelope")
        raw_scopes = cached["scopes"]
        if (not isinstance(raw_scopes[0], dict)
                or raw_scopes[0].get("kind") != "module"
                or raw_scopes[0].get("name") is not None):
            raise ValueError("Invalid cached module scope")
        kinds = {"module", "function", "method", "nested", "plain_class", "class"}
        prepared = []
        call_count = 0
        for raw in raw_scopes:
            expected = {"name", "line", "evidence_line", "kind", "bindings", "declarations",
                        "attributes", "namespace_dynamic", "enclosing_function",
                        "imported_namespaces", "calls"}
            if not isinstance(raw, dict) or set(raw) != expected or raw["kind"] not in kinds:
                raise ValueError("Invalid cached call scope")
            if (raw["name"] is not None and not isinstance(raw["name"], str)):
                raise ValueError("Invalid cached scope name")
            if raw["line"] is not None and not integer(raw["line"], 1):
                raise ValueError("Invalid cached definition line")
            if (not integer(raw["evidence_line"], 1)
                    or type(raw["namespace_dynamic"]) is not bool
                    or type(raw["enclosing_function"]) is not bool):
                raise ValueError("Invalid cached scope metadata")
            if not isinstance(raw["bindings"], dict):
                raise ValueError("Invalid cached bindings")
            scope = Scope(len(prepared), path, raw["name"], raw["line"],
                          raw["evidence_line"], raw["kind"])
            scope.enclosing_function = raw["enclosing_function"]
            for name, entries in raw["bindings"].items():
                if not isinstance(name, str) or not isinstance(entries, list):
                    raise ValueError("Invalid cached binding name")
                for item in entries:
                    if not isinstance(item, dict) or item.get("kind") not in {
                            "dynamic", "function", "module", "from"}:
                        raise ValueError("Invalid cached binding")
                    kind = item["kind"]
                    end = item.get("end")
                    if (not isinstance(end, list) or len(end) != 2
                            or not all(integer(value) for value in end)):
                        raise ValueError("Invalid cached binding position")
                    target = None
                    if kind == "function":
                        if (set(item) != {"kind", "end", "target"}
                                or not integer(item["target"]) or item["target"] >= len(raw_scopes)):
                            raise ValueError("Invalid cached function binding")
                        target = item["target"]
                    elif kind == "module":
                        if (set(item) != {"kind", "end", "module", "suffix"}
                                or not string_list(item["module"]) or not string_list(item["suffix"])):
                            raise ValueError("Invalid cached module binding")
                        target = tuple(item["module"]), tuple(item["suffix"])
                    elif kind == "from":
                        if (set(item) != {"kind", "end", "level", "module", "member"}
                                or not integer(item["level"])
                                or (item["module"] is not None and not isinstance(item["module"], str))
                                or not isinstance(item["member"], str)):
                            raise ValueError("Invalid cached from binding")
                        target = item["level"], item["module"], item["member"]
                    elif set(item) != {"kind", "end"}:
                        raise ValueError("Invalid cached dynamic binding")
                    scope.bindings[name].append(Binding(kind, tuple(item["end"]), target))
            if (not isinstance(raw["declarations"], list)
                    or not all(isinstance(value, str) for value in raw["declarations"])):
                raise ValueError("Invalid cached declarations")
            scope.declarations = set(raw["declarations"])
            if (not isinstance(raw["attributes"], list)
                    or any(not isinstance(value, list) or not value
                           or not all(isinstance(part, str) for part in value)
                           for value in raw["attributes"])):
                raise ValueError("Invalid cached attributes")
            scope.attributes = {tuple(value) for value in raw["attributes"]}
            if not isinstance(raw["imported_namespaces"], list):
                raise ValueError("Invalid cached namespace imports")
            for value in raw["imported_namespaces"]:
                if (not isinstance(value, list) or len(value) != 2 or not integer(value[0])
                        or (value[1] is not None and not isinstance(value[1], str))):
                    raise ValueError("Invalid cached namespace import")
                scope.imported_namespaces.add(tuple(value))
            if not isinstance(raw["calls"], list):
                raise ValueError("Invalid cached call sites")
            for value in raw["calls"]:
                if (not isinstance(value, list) or len(value) != 4
                        or not position(value[0]) or not position(value[1])
                        or not isinstance(value[2], list)
                        or not all(isinstance(part, str) for part in value[2])
                        or type(value[3]) is not bool):
                    raise ValueError("Invalid cached call site")
                scope.calls.append((tuple(value[0]), tuple(value[1]), tuple(value[2]), value[3]))
            call_count += len(scope.calls)
            prepared.append(scope)
        if prepared[0].kind != "module" or any(scope.kind == "module" for scope in prepared[1:]):
            raise ValueError("Invalid cached scope order")
        for scope in prepared:
            for entries in scope.bindings.values():
                for binding in entries:
                    if binding.kind == "function" and prepared[binding.target].kind != "function":
                        raise ValueError("Invalid cached function target")
        if self.count + call_count > MAX_CALLS:
            raise ValueError(f"Repository exceeds call site limit ({MAX_CALLS})")

        base = len(self.scopes)
        for scope in prepared:
            scope.number += base
            for entries in scope.bindings.values():
                for binding in entries:
                    if binding.kind == "function":
                        binding.target += base
        self.scopes.extend(prepared)
        self.file_scopes[path].extend(prepared)
        self.files[path] = prepared[0]
        self.count += call_count

    def imported_name(self, path, level, module):
        suffix = tuple(module.split(".")) if module else ()
        if not level:
            return suffix
        candidates = self.module_names[path]
        if len(candidates) != 1:
            return ()
        name = next(iter(candidates))
        package = name if path.endswith("/__init__.py") else name[:-1]
        if level > len(package):
            return ()
        return (*package[:len(package) + 1 - level], *suffix)

    def exported_function(self, module, name):
        paths = self.modules.get(module, ())
        if any(len(self.modules.get(module[:end], ())) > 1 for end in range(1, len(module) + 1)):
            return None, "ambiguous", "multiple_modules"
        if not paths:
            return None, "unresolved", "module_not_indexed"
        scope = self.files[next(iter(paths))]
        if (*module, name) in self.modules and name in scope.bindings:
            return None, "ambiguous", "package_member_conflict"
        target = (*module, name)
        if any(self.attribute_changed(target[:index], target[index]) for index in range(1, len(target))):
            return None, "unresolved", "attribute_write"
        binding, status, reason = choose_binding(scope, name)
        if binding and binding.kind == "function":
            return binding.target, "resolved", "explicit_import"
        return None, status if not binding else "unresolved", reason or "unsupported_export"

    def attribute_changed(self, module, name):
        return (*module, name) in self.changed_exports or (*module, "*") in self.changed_exports

    def imports_target(self, scope, binding, suffix):
        if binding.kind == "module":
            module, required = binding.target
            if len(suffix) != len(required) + 1 or suffix[:-1] != required:
                return ()
            # A package can expose an attribute with the same name as the next module.
            for index in range(1, len(module)):
                prefix = module[:index]
                for path in self.modules.get(prefix, ()):
                    owner = self.files[path]
                    if owner.namespace_dynamic or owner.bindings.keys() & {module[index], "*"}:
                        return ()
            return (*module, suffix[-1])
        if binding.kind == "from":
            level, module, member = binding.target
            base = self.imported_name(scope.path, level, module)
            if not base:
                return ()
            if not suffix:
                return (*base, member)
            if len(suffix) == 1 and (*base, member) in self.modules:
                return (*base, member, suffix[0])
        return ()

    def resolve(self, scope, site):
        _, expression, parts, nested_expression = site
        if not parts or nested_expression or scope.kind not in {
            "module", "function", "method", "plain_class",
        }:
            return None, "unresolved", "unsupported_scope_or_expression"
        root, *suffix = parts
        if scope.namespace_dynamic:
            return None, "unresolved", "dynamic_binding"
        if scope.kind == "method" and scope.enclosing_function:
            return None, "unresolved", "enclosing_function_binding"
        if scope.kind in {"function", "method"} and (
            root in scope.bindings or root in scope.declarations
        ):
            return None, "unresolved", "local_binding"
        before = expression[:2] if scope.kind not in {"function", "method"} else None
        if scope.kind == "plain_class" and (root in scope.declarations or any(
            item.end <= before for name in (root, "*") for item in scope.bindings.get(name, ())
        )):
            return None, "unresolved", "class_binding"
        module = self.files[scope.path]
        binding, status, reason = choose_binding(module, root, before)
        if binding is None:
            return None, status, reason
        if any(self.attribute_changed(name, root) for name in self.module_names[scope.path]):
            return None, "unresolved", "attribute_write"
        if binding.kind == "function" and not suffix:
            if scope.kind == "method":
                return None, "unresolved", "unsupported_method_binding"
            return binding.target, "resolved", "same_module"
        if scope.kind == "method" and binding.kind not in {"module", "from"}:
            return None, "unresolved", "unsupported_method_binding"
        target = self.imports_target(scope, binding, tuple(suffix))
        if not target:
            return None, "unresolved", "unsupported_qualification"
        if binding.kind == "from" and suffix:
            paths = self.modules.get(target[:-2], ())
            if len(paths) > 1 or any(target[-2] in self.files[path].bindings for path in paths):
                return None, "ambiguous", "package_member_conflict"
            if any(self.files[path].namespace_dynamic
                   or self.files[path].bindings.keys() & {"*", "__getattr__"} for path in paths):
                return None, "unresolved", "dynamic_binding"
        return self.exported_function(target[:-1], target[-1])

    def publish(self, db, version):
        self.modules, self.module_names = module_paths(self.files)
        self.changed_exports = set()
        for scope in self.scopes:
            module = self.files[scope.path]
            for level, imported in scope.imported_namespaces:
                base = self.imported_name(scope.path, level, imported)
                if base:
                    self.changed_exports.add((*base, "*"))
            for root, *suffix in scope.attributes:
                bindings = module.bindings.get(root, ())
                for binding in bindings:
                    if binding.kind == "module":
                        imported, required = binding.target
                        root_module = imported[:1] if required else imported
                        self.changed_exports.add((*root_module, *suffix))
                    elif binding.kind == "from":
                        level, imported, member = binding.target
                        base = self.imported_name(scope.path, level, imported)
                        if base and (*base, member) in self.modules:
                            self.changed_exports.add((*base, member, *suffix))

        evidence = defaultdict(list)
        for row in db.execute(
            "SELECT id, path, name, start_line, end_line FROM evidence WHERE version = ? ORDER BY start_line, id",
            (version,),
        ):
            evidence[row[1], row[2]].append((row[3], row[4], row[0]))

        def at_line(path, name, line):
            for first, last, evidence_id in evidence[path, name]:
                if first <= line <= last:
                    return evidence_id
            return None

        db.executemany(
            "INSERT INTO call_scopes VALUES (?, ?, ?, ?, ?, ?)",
            ((version, scope.number, scope.path, scope.name, scope.line,
              at_line(scope.path, scope.name, scope.evidence_line)) for scope in self.scopes),
        )

        def rows():
            for scope in self.scopes:
                for site in scope.calls:
                    span, expression, parts, _ = site
                    evidence_id = (at_line(scope.path, scope.name, span[0])
                                   or at_line(scope.path, None, span[0]))
                    target, status, reason = self.resolve(scope, site)
                    yield (version, scope.number, target, evidence_id, *span, *expression,
                           ".".join(parts) or None, status, reason)

        db.executemany("INSERT INTO call_sites VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows())
        db.execute("INSERT INTO call_builds VALUES (?)", (version,))


def question_neighbors(database, version, qualified_names, limit):
    """Return evidence IDs for a unique qualified symbol in the given snapshot."""
    if not qualified_names:
        return {}
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='call_builds'").fetchone():
            return {}
        if not db.execute("SELECT 1 FROM call_builds WHERE version=?", (version,)).fetchone():
            return {}
        matches = {}
        names = {tuple(name.split(".")) for name in qualified_names}
        for scope, path, name, evidence_id in db.execute(
            "SELECT scope, path, name, evidence_id FROM call_scopes WHERE version=? AND name IS NOT NULL",
            (version,),
        ):
            symbol = tuple(name.split("."))
            module = PurePosixPath(path).with_suffix("").parts
            qualified = (*module, *symbol)
            if module[-1] == "__init__":
                qualified = (*module[:-1], *symbol)
            if any(qualified[-len(candidate):] == candidate for candidate in names):
                matches[scope] = evidence_id
                if len(matches) > 1:
                    return {}
        if not matches:
            return {}
        (scope, evidence_id), = matches.items()
        if evidence_id is None:
            return {}
        candidates = {evidence_id: "anchor"}
        for direction, column, neighbor in (
            ("outgoing", "caller", "dst.evidence_id"),
            ("incoming", "callee", "COALESCE(src.evidence_id, calls.evidence_id)"),
        ):
            if len(candidates) >= limit:
                break
            rows = db.execute(f"""
                SELECT {neighbor} FROM call_sites AS calls
                JOIN call_scopes AS src ON src.version=calls.version AND src.scope=calls.caller
                JOIN call_scopes AS dst ON dst.version=calls.version AND dst.scope=calls.callee
                WHERE calls.version=? AND calls.{column}=?
                ORDER BY src.path, calls.start_line, calls.start_col, calls.end_line,
                         calls.end_col, calls.rowid
                """, (version, scope))
            for (neighbor_id,) in rows:
                if neighbor_id is not None:
                    candidates.setdefault(neighbor_id, direction)
                if len(candidates) >= limit:
                    break
        return candidates


def validate_call_query(path, symbol, definition_line, limit):
    portable = PurePosixPath(path)
    if (not portable.parts or portable.is_absolute() or ".." in portable.parts
            or "\\" in path or ":" in path or portable.as_posix() != path):
        raise ValueError("Use a repository-relative POSIX path such as pkg/service.py")
    if definition_line is not None and (not symbol or definition_line < 1):
        raise ValueError("Use a positive --definition-line with --symbol")
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("Call limit must be between 1 and 500")


@contextmanager
def call_snapshot(database, version, *, deadline=None):
    with read_connection(database, deadline) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if version is None:
            active = db.execute("SELECT version FROM active WHERE singleton = 1").fetchone()
            if active is None:
                raise ValueError("No published snapshot")
            version = active[0]
        if not db.execute("SELECT 1 FROM snapshots WHERE version = ?", (version,)).fetchone():
            raise ValueError("Unknown snapshot version")
        tables = db.execute("""SELECT count(*) FROM sqlite_master WHERE type = 'table'
                              AND name IN ('call_builds', 'call_scopes', 'call_sites')""").fetchone()
        available = tables[0] == 3 and db.execute(
            "SELECT 1 FROM call_builds WHERE version = ?", (version,),
        ).fetchone() is not None
        yield db, version, available


def call_scope(db, version, path, symbol, definition_line):
    scopes = db.execute(
        """SELECT scope FROM call_scopes WHERE version = ? AND path = ? AND name IS ?
           AND (? IS NULL OR definition_line = ?) LIMIT 2""",
        (version, path, symbol, definition_line, definition_line),
    ).fetchall()
    if len(scopes) > 1:
        raise ValueError("Multiple definitions match. Select one using --definition-line.")
    if not scopes and symbol is not None:
        raise ValueError("Symbol not found in snapshot. Check --path, --symbol and --definition-line.")
    return scopes[0][0] if scopes else None


def adjacent_calls(db, version, scope, direction, limit, *, resolved_only=False):
    column = "callee" if direction == "incoming" else "caller"
    resolved = "AND calls.callee IS NOT NULL" if resolved_only else ""
    return db.execute(f"""
        SELECT calls.*, src.path, src.name, src.definition_line,
               src.evidence_id AS caller_evidence,
               dst.path AS target_path, dst.name AS target_name,
               dst.definition_line AS target_line, dst.evidence_id AS target_evidence
        FROM call_sites AS calls
        JOIN call_scopes AS src ON src.version = calls.version AND src.scope = calls.caller
        LEFT JOIN call_scopes AS dst ON dst.version = calls.version AND dst.scope = calls.callee
        WHERE calls.version = ? AND calls.{column} = ? {resolved}
        ORDER BY src.path, calls.start_line, calls.start_col, calls.end_line,
                 calls.end_col, calls.rowid
        LIMIT ?
        """, (version, scope, limit)).fetchall()


def read_calls(database, path, symbol=None, *, direction="outgoing", version=None,
               definition_line=None, limit=100):
    """Read one version of the graph using a single SQLite read transaction."""
    validate_call_query(path, symbol, definition_line, limit)
    if direction not in {"incoming", "outgoing"}:
        raise ValueError("Direction must be incoming or outgoing")
    if direction == "incoming" and not symbol:
        raise ValueError("Incoming calls require --symbol")
    with call_snapshot(database, version) as (db, version, available):
        result = {"version": version, "available": available, "truncated": False, "calls": []}
        if available:
            scope = call_scope(db, version, path, symbol, definition_line)
            if scope is not None:
                rows = adjacent_calls(db, version, scope, direction, limit + 1)
                result["truncated"] = len(rows) > limit
                result["calls"] = [format_call(row) for row in rows[:limit]]
        return result


def trace_calls(database, path, symbol, *, depth=2, version=None, definition_line=None,
                limit=100, include_origin=False, deadline=None):
    """Expand resolved outgoing calls to a bounded depth in one read transaction."""
    validate_call_query(path, symbol, definition_line, limit)
    if not symbol:
        raise ValueError("Trace calls require --symbol")
    if type(depth) is not int or not 0 <= depth <= 8:
        raise ValueError("Trace depth must be between 0 and 8")

    with call_snapshot(database, version, deadline=deadline) as (db, version, available):
        result = {"version": version, "available": available, "truncated": False,
                  "depth_limit": depth, "call_limit": limit, "calls": []}
        if not available:
            return result
        root = call_scope(db, version, path, symbol, definition_line)
        if include_origin:
            origin = db.execute("""
                SELECT s.path, s.name, s.definition_line, s.evidence_id, e.kind
                FROM call_scopes AS s
                LEFT JOIN evidence AS e ON e.version = s.version AND e.id = s.evidence_id
                WHERE s.version = ? AND s.scope = ?
                """, (version, root)).fetchone()
            if origin is None or origin["kind"] not in {"function", "method"}:
                raise ValueError("Start symbol must be a function or method with indexed definition evidence")
            result["origin"] = dict(origin)
        if depth == 0:
            return result
        queue = deque([(root, (root,), None)])
        calls = result["calls"]
        while queue:
            if deadline is not None:
                deadline.remaining()
            caller, lineage, parent_index = queue.popleft()
            rows = adjacent_calls(db, version, caller, "outgoing", limit + 1 - len(calls),
                                  resolved_only=True)
            for row in rows:
                if deadline is not None:
                    deadline.remaining()
                if len(calls) == limit:
                    result["truncated"] = True
                    return result
                target = row["callee"]
                cycle = target in lineage
                item = format_call(row)
                item.update(depth=len(lineage), cycle=cycle, parent_index=parent_index)
                if not cycle and len(lineage) < depth:
                    queue.append((target, lineage + (target,), len(calls)))
                calls.append(item)
        return result


def format_call(row):
    def span(prefix=""):
        return {key: row[prefix + key] for key in ("start_line", "start_col", "end_line", "end_col")}

    caller = {"path": row["path"], "name": row["name"], "definition_line": row["definition_line"],
              "evidence_id": row["caller_evidence"] or row["evidence_id"]}
    callee = None
    if row["callee"] is not None:
        callee = {"path": row["target_path"], "name": row["target_name"],
                  "definition_line": row["target_line"], "evidence_id": row["target_evidence"]}
    return {"version": row["version"], "caller": caller, "callee": callee,
            "site": {"path": row["path"], "evidence_id": row["evidence_id"], **span(),
                     "expression": row["expression"], "expression_range": span("expr_")},
            "status": row["status"], "reason": row["reason"]}
