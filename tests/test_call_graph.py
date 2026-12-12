from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import textwrap
import unittest
from unittest.mock import patch

from backend.call_graph import CallGraph, question_neighbors, read_calls, trace_calls
import backend.snapshot as snapshot_module
from backend.snapshot import Limits, SCHEMA, build_snapshot, digest, git, read_evidence


class CallGraphTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "repo"
        self.root.mkdir()
        self.database = self.root.parent / "index.sqlite"
        git(self.root, "init", "--quiet")

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(source).lstrip("\n"), encoding="utf-8")

    def calls(self, path, symbol=None, **options):
        return read_calls(self.database, path, symbol, **options)

    def cli(self, *args):
        result = subprocess.run([sys.executable, "-m", "backend", *map(str, args)],
                                check=True, capture_output=True)
        return json.loads(result.stdout)

    def test_imports_aliases_coordinates_and_cli(self):
        self.write("src/pkg/__init__.py", "")
        self.write("src/pkg/helpers.py", "async def work():\n    pass\n")
        self.write("src/pkg/main.py", '''
            from .helpers import work as direct
            from . import helpers as relative
            import pkg.helpers as qualified
            import pkg.helpers
            def local(): pass
            async def main():
                "é"; direct(); relative.work(); qualified.work(); pkg.helpers.work(); local()
        ''')
        version = self.cli("index", self.root, self.database)["version"]
        outgoing = self.cli("calls", self.database, "--path", "src/pkg/main.py", "--symbol", "main")
        incoming = self.cli("calls", self.database, "--path", "src/pkg/helpers.py", "--symbol", "work",
                            "--direction", "incoming", "--version", version)
        calls = outgoing["calls"]
        self.assertEqual(len(calls), 5)
        self.assertEqual(incoming["calls"], calls[:4])
        self.assertTrue(all(row["status"] == "resolved" for row in calls))
        self.assertEqual(calls[-1]["callee"]["name"], "local")
        self.assertEqual(calls[0]["site"]["start_col"], len('    "é"; '.encode()))
        self.assertEqual(len({row["site"]["start_col"] for row in calls}), 5)
        self.assertTrue(self.calls("src/pkg/main.py", "main", limit=1)["truncated"])
        for row in calls:
            for field in ("caller", "callee", "site"):
                identity = row[field]
                evidence = read_evidence(self.database, identity["evidence_id"])
                self.assertEqual((evidence["version"], evidence["path"]), (version, identity["path"]))

    def test_class_methods_resolve_only_explicit_module_imports(self):
        self.write("helper.py", "def imported(): pass\n")
        self.write("main.py", """
            from helper import imported as from_import
            import helper
            def local_target(): pass
            class Worker:
                def run(self):
                    from_import()
                    helper.imported()
                    local_target()
                    self.imported()
                    def nested(): from_import()
                    nested()
                def shadow(from_import): from_import()
        """)
        build_snapshot(self.root, self.database)
        run_calls = self.calls("main.py", "Worker.run")["calls"]
        self.assertEqual([row["status"] for row in run_calls], [
            "resolved", "resolved", "unresolved", "unresolved", "unresolved",
        ])
        self.assertEqual([row["reason"] for row in run_calls[2:]], [
            "unsupported_method_binding", "local_binding", "local_binding",
        ])
        self.assertEqual(self.calls("main.py", "Worker.shadow")["calls"][0]["reason"],
                         "local_binding")
        self.assertEqual(self.calls("main.py", "Worker.run.nested")["calls"][0]["reason"],
                         "unsupported_scope_or_expression")

    def test_class_methods_resolve_module_imports_bound_after_class_definition(self):
        self.write("helper.py", "def imported(): pass\n")
        self.write("main.py", """
            class Worker:
                def run(self):
                    imported()
                    helper.imported()

            from helper import imported
            import helper
        """)
        build_snapshot(self.root, self.database)
        calls = self.calls("main.py", "Worker.run")["calls"]
        self.assertEqual([row["status"] for row in calls], ["resolved", "resolved"])
        self.assertEqual([row["callee"]["path"] for row in calls], ["helper.py", "helper.py"])

    def test_nested_class_method_does_not_ignore_enclosing_function_bindings(self):
        self.write("first.py", "def imported(): pass\n")
        self.write("second.py", "def imported(): pass\n")
        self.write("main.py", """
            from first import imported

            def factory():
                from second import imported
                class Worker:
                    def run(self):
                        imported()
                return Worker
        """)
        build_snapshot(self.root, self.database)
        call = self.calls("main.py", "factory.Worker.run")["calls"][0]
        self.assertEqual((call["status"], call["reason"]),
                         ("unresolved", "enclosing_function_binding"))

    def test_unrelated_same_name_function_does_not_hide_top_level_method_call(self):
        self.write("helper.py", "def imported(): pass\n")
        self.write("main.py", """
            from helper import imported
            def Worker(): pass
            class Worker:
                def run(self):
                    imported()
        """)
        build_snapshot(self.root, self.database)
        call = self.calls("main.py", "Worker.run")["calls"][0]
        self.assertEqual((call["status"], call["callee"]["path"]),
                         ("resolved", "helper.py"))

    def test_bounded_trace_handles_cycles_shared_targets_and_evidence(self):
        self.write("graph.py", '''
            def shared(): pass
            def left(): shared()
            def right(): shared()
            def root(): left(); right(); root()
        ''')
        version = build_snapshot(self.root, self.database)["version"]
        result = trace_calls(self.database, "graph.py", "root", depth=3)
        self.assertTrue(result["available"])
        self.assertFalse(result["truncated"])
        self.assertEqual([item["depth"] for item in result["calls"]], [1, 1, 1, 2, 2])
        self.assertEqual([item["callee"]["name"] for item in result["calls"]],
                         ["left", "right", "root", "shared", "shared"])
        self.assertTrue(result["calls"][2]["cycle"])
        self.assertFalse(result["calls"][3]["cycle"])
        self.assertEqual([item["parent_index"] for item in result["calls"]], [None, None, None, 0, 1])
        for item in result["calls"]:
            for field in ("caller", "callee", "site"):
                identity = item[field]
                evidence = read_evidence(self.database, identity["evidence_id"])
                self.assertEqual((evidence["version"], evidence["path"]),
                                 (version, identity["path"]))
        for item in result["calls"][3:]:
            parent = result["calls"][item["parent_index"]]
            self.assertEqual(item["caller"]["name"], parent["callee"]["name"])

        limited = self.cli("trace", self.database, "--path", "graph.py", "--symbol", "root",
                           "--depth", "3", "--limit", "3")
        self.assertTrue(limited["truncated"])
        self.assertEqual(len(limited["calls"]), 3)
        self.assertEqual(trace_calls(self.database, "graph.py", "root", depth=0)["calls"], [])

    def test_trace_pins_version_and_skips_unresolved_calls(self):
        self.write("entry.py", "from helper import step\ndef run(fn): fn(); step()\n")
        self.write("helper.py", "from leaf import target\ndef step(): target()\n")
        self.write("leaf.py", "def target(): pass\n")
        version = build_snapshot(self.root, self.database)["version"]
        expected = self.cli("trace", self.database, "--path", "entry.py", "--symbol", "run")
        self.assertEqual(expected["version"], version)
        self.assertEqual([row["callee"]["path"] for row in expected["calls"]],
                         ["helper.py", "leaf.py"])
        self.assertEqual([row["parent_index"] for row in expected["calls"]], [None, 0])
        self.assertFalse(trace_calls(self.database, "entry.py", "run", limit=2)["truncated"])
        self.assertEqual(self.calls("entry.py", "run")["calls"][0]["status"], "unresolved")
        self.write("entry.py", "def run(): pass\ndef run(): pass\n")
        build_snapshot(self.root, self.database)
        with self.assertRaisesRegex(ValueError, "Multiple definitions"):
            trace_calls(self.database, "entry.py", "run")
        self.assertEqual(trace_calls(self.database, "entry.py", "run", definition_line=2)["calls"], [])
        self.assertEqual(trace_calls(self.database, "entry.py", "run", version=version), expected)

    def test_trace_detects_two_node_cycle_and_respects_depth_boundary(self):
        self.write("cycle.py", "def first(): second()\ndef second(): first()\n")
        build_snapshot(self.root, self.database)
        result = trace_calls(self.database, "cycle.py", "first", depth=8)
        self.assertEqual([item["callee"]["name"] for item in result["calls"]],
                         ["second", "first"])
        self.assertEqual([item["cycle"] for item in result["calls"]], [False, True])
        self.assertEqual([item["depth"] for item in result["calls"]], [1, 2])
        boundary = trace_calls(self.database, "cycle.py", "first", depth=1, limit=1)
        self.assertEqual(len(boundary["calls"]), 1)
        self.assertFalse(boundary["truncated"])

    def test_qualified_question_neighbors_are_ordered_unique_and_versioned(self):
        self.write("core.py", "def first(): pass\ndef second(): pass\n"
                   "def work():\n    second(); second(); first(); work()\n")
        self.write("entry.py", "from core import work\ndef run(): work()\n")
        version = build_snapshot(self.root, self.database)["version"]
        rows = {(row["path"], row["name"]): row["id"] for row in read_evidence(self.database, version=version)
                if row["name"] is not None}
        expected = [(rows["core.py", "work"], "anchor"), (rows["core.py", "second"], "outgoing"),
                    (rows["core.py", "first"], "outgoing"), (rows["entry.py", "run"], "incoming")]
        self.assertEqual(list(question_neighbors(self.database, version, {"core.work"}, 4).items()), expected)
        self.assertEqual(list(question_neighbors(self.database, version, {"core.work"}, 2).items()), expected[:2])
        self.assertEqual(question_neighbors(self.database, version, {"core.work", "entry.run"}, 4), {})
        self.write("core.py", "def work(): pass\ndef work(): pass\n")
        newer = build_snapshot(self.root, self.database)["version"]
        self.assertEqual(question_neighbors(self.database, newer, {"core.work"}, 4), {})
        self.assertEqual(list(question_neighbors(self.database, version, {"core.work"}, 4).items()), expected)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM call_builds WHERE version=?", (version,))
        self.assertEqual(question_neighbors(self.database, version, {"core.work"}, 4), {})

    def test_conservative_binding_and_evaluation_scopes(self):
        self.write("a.py", '''
            later()
            def later(): pass
            later()
            def local_shadow():
                later()
                later = None
            def parameter(later): later()
            def global_decl():
                global replacement
                replacement()
            def outer():
                replacement = later
                def inner():
                    nonlocal replacement
                    replacement()
                return lambda: later()
            @later()
            def decorated(value=later()): pass
            class Plain:
                later()
                later = None
                later()
                def method(self): later()
            class Derived(later()): pass
            def duplicate(): pass
            def duplicate(): pass
            duplicate()
            if True:
                conditional = later
            conditional()
            decorated()
            [later() for i in ()]
            decorated()[0]()
            while False:
                later()
                later = decorated
        ''')
        build_snapshot(self.root, self.database)
        module = self.calls("a.py")["calls"]
        self.assertEqual([row["status"] for row in module], [
            "unresolved", "resolved", "resolved", "resolved", "resolved", "ambiguous",
            "unresolved", "unresolved", "unresolved", "unresolved", "unresolved", "unresolved",
        ])
        self.assertIsNone(module[-2]["site"]["expression"])
        self.assertEqual([row["status"] for row in self.calls("a.py", "Plain")["calls"]],
                         ["resolved", "unresolved"])
        for symbol in ("local_shadow", "parameter", "global_decl", "outer", "outer.inner", "Plain.method"):
            with self.subTest(symbol=symbol):
                self.assertEqual(self.calls("a.py", symbol)["calls"][0]["status"], "unresolved")
        with self.assertRaisesRegex(ValueError, "Multiple definitions"):
            self.calls("a.py", "duplicate")
        duplicate_line = next(row["start_line"] for row in read_evidence(self.database)
                              if row["name"] == "duplicate")
        self.assertEqual(self.calls("a.py", "duplicate", definition_line=duplicate_line)["calls"], [])

    def test_module_conflicts_star_import_and_attribute_writes(self):
        self.write("pkg/__init__.py", "def helper(): pass\n")
        self.write("pkg/helper.py", "def work(): pass\n")
        self.write("external.py", "def work(): pass\n")
        self.write("src/external.py", "def work(): pass\n")
        self.write("unique.py", "def work(): pass\n")
        self.write("main.py", '''
            from external import work as duplicate
            from pkg import helper
            import unique
            def caller(): duplicate(); helper.work(); unique.work()
            unique.work = print
        ''')
        self.write("wildcard.py", "from unique import work\nfrom external import *\nwork()\n")
        build_snapshot(self.root, self.database)
        calls = self.calls("main.py", "caller")["calls"]
        self.assertEqual([row["status"] for row in calls], ["ambiguous", "ambiguous", "unresolved"])
        self.assertEqual([row["reason"] for row in calls],
                         ["multiple_modules", "package_member_conflict", "attribute_write"])
        self.assertTrue(all(row["callee"] is None for row in calls))
        self.assertEqual(self.calls("wildcard.py")["calls"][0]["reason"], "dynamic_binding")

    def test_reflection_and_comprehension_targets(self):
        self.write("target.py", "def work(): pass\n")
        self.write("pkg/__init__.py", "")
        self.write("pkg/child.py", "def work(): pass\n")
        self.write("patch_child.py", "import pkg\npkg.child = alternative\n")
        self.write("consumer.py", "from pkg import child\nchild.work()\n")
        self.write("reflect.py", "import target\nsetattr(target, field, alternative)\n")
        self.write("dict_target.py", "def work(): pass\n")
        self.write("dict_write.py", """
            import dict_target
            dict_target.__dict__["work"] = print
            from dict_target import work
            def caller(): work()
        """)
        self.write("main.py", "from target import work\n[None for obj[work()] in ()]\nwork()\n")
        self.write("dynamic.py", "def work(): pass\nwork()\nglobals()['work'] = print\n")
        build_snapshot(self.root, self.database)
        calls = self.calls("main.py")["calls"]
        self.assertEqual([row["status"] for row in calls], ["unresolved", "unresolved"])
        self.assertEqual(calls[1]["reason"], "attribute_write")
        self.assertEqual(self.calls("dynamic.py")["calls"][0]["reason"], "dynamic_binding")
        self.assertEqual(self.calls("consumer.py")["calls"][0]["reason"], "attribute_write")
        self.assertEqual(self.calls("dict_write.py", "caller")["calls"][0]["reason"], "attribute_write")

    def test_namespace_mapping_can_rebind_exported_functions(self):
        self.write("direct.py", "def work(): pass\nglobals().update(work=print)\n")
        self.write("aliased.py", "def work(): pass\nnamespace = vars()\nnamespace['work'] = print\n")
        self.write("receiver.py", "def work(): pass\n")
        self.write("mutator.py", "import receiver\nvars(receiver).update(work=print)\n")
        self.write("dict_receiver.py", "def work(): pass\n")
        self.write("dict_mutator.py", "import dict_receiver\ndict_receiver.__dict__.update(work=print)\n")
        self.write("alias_receiver.py", "def work(): pass\n")
        self.write("alias_mutator.py", "from alias_receiver import __dict__ as namespace\nnamespace['work'] = print\n")
        self.write("direct_alias_receiver.py", "def work(): pass\n")
        self.write("direct_alias_mutator.py", "import direct_alias_receiver\nnamespace = direct_alias_receiver.__dict__\nnamespace['work'] = print\n")
        self.write("readonly.py", "def work(): pass\n")
        self.write("reader.py", "import readonly\nvalue = readonly.__dict__.get('work')\n")
        self.write("clean.py", "def work(): pass\n")
        self.write("consumer.py", """
            from direct import work as direct_work
            from aliased import work as aliased_work
            from receiver import work as receiver_work
            from dict_receiver import work as dict_work
            from alias_receiver import work as alias_work
            from direct_alias_receiver import work as direct_alias_work
            from readonly import work as readonly_work
            from clean import work as clean_work
            def caller():
                direct_work()
                aliased_work()
                receiver_work()
                dict_work()
                alias_work()
                direct_alias_work()
                readonly_work()
                clean_work()
        """)
        build_snapshot(self.root, self.database)
        calls = self.calls("consumer.py", "caller")["calls"]
        self.assertEqual([row["status"] for row in calls],
                         ["unresolved"] * 6 + ["resolved"] * 2)
        self.assertTrue(all(row["callee"] is None for row in calls[:6]))

    def test_long_call_span_syntax_fallback_and_history(self):
        self.write("target.py", "def work(options): pass\n")
        self.write("syntax_error.py", "def broken(\n")
        self.write("main.py", "from target import work\ndef caller():\n    pass\n" + "\n" * 77
                   + "    work(\n" + "        None,\n" * 82 + "    )\n")
        first = build_snapshot(self.root, self.database)["version"]
        before = self.calls("main.py", "caller")
        site = before["calls"][0]["site"]
        evidence = read_evidence(self.database, site["evidence_id"])
        self.assertLessEqual(evidence["start_line"], site["start_line"])
        self.assertLessEqual(site["start_line"], evidence["end_line"])
        self.assertGreater(site["end_line"], evidence["end_line"])
        self.assertEqual(self.calls("syntax_error.py")["calls"], [])
        self.assertTrue(any(row["kind"] == "parse_fallback" for row in read_evidence(self.database)))
        (self.root / "target.py").rename(self.root / "moved.py")
        build_snapshot(self.root, self.database)
        self.assertEqual(self.calls("main.py", "caller")["calls"][0]["status"], "unresolved")
        self.assertEqual(self.calls("main.py", "caller", version=first), before)
        self.assertEqual(self.calls("target.py", "work", direction="incoming", version=first), before)

    def test_legacy_fixed_layout_and_empty_snapshot(self):
        def old_publish(db, version):
            db.execute("INSERT INTO snapshots VALUES (?, ?, ?, ?, ?)", (version, str(self.root), None, 1, 1))
            db.execute("INSERT INTO manifest VALUES (?, ?, ?)", (version, "one.py", "checksum"))
            db.execute("INSERT INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (version + "-evidence", version, "one.py", "one", "function", 1, 1, "def one(): pass"))
            db.execute("INSERT OR REPLACE INTO active VALUES (1, ?)", (version,))

        old = digest(["synthetic old version"])
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript(SCHEMA)
            old_publish(db, old)
        self.assertFalse(self.calls("one.py")["available"])
        self.assertFalse(trace_calls(self.database, "one.py", "one")["available"])
        empty = build_snapshot(self.root, self.database)["version"]
        self.assertEqual(self.calls("one.py"), {"version": empty, "available": True,
                                               "truncated": False, "calls": []})
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("PRAGMA foreign_keys = ON")
            old_publish(db, "old-again")
        self.assertFalse(self.calls("one.py")["available"])
        self.assertFalse(self.calls("one.py", version=old)["available"])
        self.assertFalse(trace_calls(self.database, "one.py", "one", version=old)["available"])
        self.assertEqual(read_evidence(self.database)[0]["version"], "old-again")
        self.assertEqual(build_snapshot(self.root, self.database)["version"], empty)
        self.assertNotEqual(build_snapshot(self.root, self.database, Limits(max_files=5))["version"], empty)

    def test_cached_module_index_rebuilds_after_package_and_duplicate_changes(self):
        self.write("pkg/helper.py", "def target(): pass\n")
        self.write("pkg/main.py", "from .helper import target\ntarget()\n")
        build_snapshot(self.root, self.database)
        self.assertEqual(self.calls("pkg/main.py")["calls"][0]["status"], "unresolved")

        self.write("pkg/__init__.py", "")
        with patch.object(snapshot_module, "parse_symbols", wraps=snapshot_module.parse_symbols) as parse:
            build_snapshot(self.root, self.database)
        self.assertEqual(parse.call_count, 1)
        self.assertEqual(self.calls("pkg/main.py")["calls"][0]["status"], "resolved")

        self.write("src/pkg/__init__.py", "")
        self.write("src/pkg/helper.py", "def target(): pass\n")
        with patch.object(snapshot_module, "parse_symbols", wraps=snapshot_module.parse_symbols) as parse:
            build_snapshot(self.root, self.database)
        self.assertEqual(parse.call_count, 2)
        call = self.calls("pkg/main.py")["calls"][0]
        self.assertEqual((call["status"], call["reason"]), ("ambiguous", "multiple_modules"))

        (self.root / "src/pkg/helper.py").unlink()
        (self.root / "src/pkg/__init__.py").unlink()
        (self.root / "pkg/__init__.py").unlink()
        with patch.object(snapshot_module, "parse_symbols", wraps=snapshot_module.parse_symbols) as parse:
            build_snapshot(self.root, self.database)
        self.assertEqual(parse.call_count, 0)
        self.assertEqual(self.calls("pkg/main.py")["calls"][0]["status"], "unresolved")
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute(
                "SELECT path FROM file_index_cache_v1 ORDER BY path"
            ).fetchall(), [("pkg/helper.py",), ("pkg/main.py",)])

    def test_atomic_publication_and_site_limit(self):
        self.write("a.py", "def work(): pass\nwork()\n")
        build_snapshot(self.root, self.database)
        old = self.calls("a.py")
        with closing(sqlite3.connect(self.database)) as db:
            old_file_cache = db.execute(
                "SELECT source_sha256, payload_sha256, payload FROM file_index_cache_v1 WHERE path = ?",
                ("a.py",),
            ).fetchone()
        self.write("a.py", "def work(): pass\nwork(); work()\n")
        publish = CallGraph.publish

        def fail_after_writes(graph, db, version):
            publish(graph, db, version)
            self.assertEqual(db.execute("SELECT count(*) FROM call_sites WHERE version=?",
                                        (version,)).fetchone()[0], 2)
            self.assertEqual(self.calls("a.py"), old)
            with self.assertRaisesRegex(ValueError, "Unknown snapshot"):
                self.calls("a.py", version=version)
            raise RuntimeError("injected failure")

        with patch.object(CallGraph, "publish", fail_after_writes):
            with self.assertRaisesRegex(RuntimeError, "injected failure"):
                build_snapshot(self.root, self.database)
        def fail_during_insert(graph, db, version):
            db.execute("""CREATE TEMP TRIGGER fail_second_call BEFORE INSERT ON call_sites
                          WHEN EXISTS (SELECT 1 FROM call_sites WHERE version=NEW.version)
                          BEGIN SELECT RAISE(ABORT, 'injected partial write'); END""")
            publish(graph, db, version)

        with patch.object(CallGraph, "publish", fail_during_insert):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected partial write"):
                build_snapshot(self.root, self.database)
        with patch("backend.call_graph.MAX_CALLS", 1):
            with self.assertRaisesRegex(ValueError, "call site limit"):
                build_snapshot(self.root, self.database)
        self.assertEqual(self.calls("a.py"), old)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute(
                "SELECT source_sha256, payload_sha256, payload FROM file_index_cache_v1 WHERE path = ?",
                ("a.py",),
            ).fetchone(), old_file_cache)
            for table in ("snapshots", "call_builds", "call_scopes", "call_sites", "evidence"):
                self.assertEqual(db.execute(f"SELECT DISTINCT version FROM {table}").fetchall(),
                                 [(old["version"],)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        build_snapshot(self.root, self.database)
        self.assertEqual(len(self.calls("a.py")["calls"]), 2)
