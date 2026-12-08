"""Observable regression checks using synthetic sources only."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]
from scripts import build_local_kb as builder  # noqa: E402
from scripts import install_agent, ensure_workspace  # noqa: E402
from onec_help.runtime_db import ensure_sqlite_db  # noqa: E402
from tools.local_kb_query import query_pack  # noqa: E402


class LocalWorkflow(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.env = patch.dict(
            os.environ, {"ONEC_CONTEXT_CACHE_DIR": str(self.root / "cache")}
        )
        self.env.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)

    def build(self, rows):
        source = self.root / "jsonl"
        source.mkdir(exist_ok=True)
        (source / "api_members.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows)
        )
        db, archive = self.root / "help.db", self.root / "help.db.zst"
        builder._build_help_jsonl(
            jsonl_dir=source,
            db_path=db,
            out_zst=archive,
            selected_versions=set(),
            max_payload_chars=200,
            keep_db=True,
        )
        return db, archive

    def test_seekable_help_build_query_and_rebuild_without_cache(self):
        import sqlite3

        from onec_help.runtime_db import open_readonly_db

        plain, _ = self.build(
            [{"name": "Структура.Вставить", "summary": "Проверка ключа",
              "versions": ["8.3.27.1859", "8.5.4.2072"]}]
        )
        seekable = self.root / "help.db.zsvfs"
        manifest = self.root / "help.manifest.json"

        def build_from(base, output):
            args = builder._parser().parse_args([
                "help", "--base-pack", str(base), "--db-path", str(self.root / "scratch.db"),
                "--out-vfs", str(output), "--manifest", str(manifest), "--no-keep-db",
            ])
            builder._run_help(args)

        with patch("onec_help.runtime_db.extract_once", side_effect=AssertionError("extraction")):
            build_from(plain, seekable)
            rebuilt = self.root / "next.db.zsvfs"
            build_from(seekable, rebuilt)
            for pack in (seekable, rebuilt):
                result = query_pack(pack, "Проверка ключа", version="8.5.4.2072")
                self.assertEqual(result["route"], "search")
                self.assertEqual(result["results"], query_pack(plain, "Проверка ключа", version="8.5.4.2072")["results"])
                with self.assertRaisesRegex(sqlite3.DatabaseError, "readonly"):
                    with open_readonly_db(pack) as db:
                        db.execute("DELETE FROM docs")
        self.assertFalse((self.root / "cache").exists())
        self.assertFalse((self.root / "scratch.db").exists())
        stats = json.loads(manifest.read_text())
        self.assertEqual(stats["archive_format"], "zstd_seekable_vfs")
        self.assertEqual(stats["stats"]["archive_bytes"], rebuilt.stat().st_size)

    def test_installed_seekable_selection_never_extracts_legacy_archive(self):
        from onec_help.runtime_db import PLATFORM_PACK_SELECTION

        _, legacy = self.build([{"name": "Структура", "version": "8.5.4.2072"}])
        target = Path(install_agent._install_codex("onec-context", self.root / "skills")["primary"])
        artifacts = target / "artifacts"
        artifacts.mkdir()
        (artifacts / "platform.kb.db.zst").write_bytes(legacy.read_bytes())
        (artifacts / PLATFORM_PACK_SELECTION).write_text('"platform.kb.db.zsvfs"')
        result = subprocess.run(
            [sys.executable, str(target / "tools/local_kb_query.py"), "--q", "Структура"],
            capture_output=True, text=True, cwd=self.root,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("No bundled help", result.stderr)
        self.assertFalse((self.root / "cache").exists())

    def test_exact_unicode_all_versions_and_lossless_record(self):
        record = {
            "full_name": "Структура.Вставить",
            "topic_path": "api/structure/insert",
            "versions": ["8.3.1", "8.5.1"],
            "summary": "Описание " * 100,
            "params": [{"name": "Ключ", "description": "Важное " * 200}],
            "availability": "Сервер",
            "restrictions": "Не использовать вне контекста",
            "code": "ПерваяСтрока();\nВтораяСтрока();",
        }
        _, archive = self.build([record])
        result = query_pack(archive, "структура.вставить", version="8.5.1", exact=True)
        self.assertTrue(result["found"])
        item = result["results"][0]
        self.assertEqual(item["params"], record["params"])
        self.assertEqual(item["restrictions"], record["restrictions"])
        self.assertTrue(item["summary_truncated"])
        self.assertEqual(
            query_pack(archive, record["full_name"], detail="full")["results"][0][
                "record"
            ],
            record,
        )
        self.assertFalse(
            query_pack(archive, record["full_name"], version="8.2.1")["found"]
        )
        self.assertTrue(query_pack(archive, "Вставить")["found"])

    def test_help_build_deduplicates_only_exact_content(self):
        base = {"name": "Тест.Функция", "syntax": "Функция()", "code": "  Строка();"}
        db, _ = self.build(
            [
                {**base, "id": 1, "version": "8.2.19.130", "content_hash": "old"},
                {**base, "id": 2, "version": "8.3.27.1859", "content_hash": "other"},
                {**base, "id": 3, "version": "8.5.4.2072", "code": "Строка();"},
            ]
        )
        all_matches = query_pack(db, base["name"], exact=True)["results"]
        self.assertEqual(len(all_matches), 2)
        for version in ("8.2.19.130", "8.3.27.1859", "8.5.4.2072"):
            (result,) = query_pack(
                db, base["name"], exact=True, version=version, detail="full"
            )["results"]
            expected = "Строка();" if version == "8.5.4.2072" else base["code"]
            self.assertEqual(result["record"]["code"], expected)
            self.assertIn(version, result["versions"])

    def test_incremental_help_build_and_release_notes_version_filter(self):
        from onec_help.help_core.release_notes import iter_release_notes

        prior_jsonl = self.root / "jsonl"
        prior_jsonl.mkdir()
        (prior_jsonl / "api_topics.jsonl").write_text(json.dumps({
            "title": "Старая статья", "versions": ["8.3.27.1859", "8.5.4.2072"],
            "body": "Другой раздел справки."
        }), encoding="utf-8")
        _, previous = self.build(
            [
                {
                    "name": "Тест.Функция",
                    "versions": ["8.3.27.1859", "8.5.4.2072"],
                    "syntax": "Функция(<Старый>)",
                },
            ]
        )
        source = self.root / "incoming"
        source.mkdir()
        (source / "api_members.jsonl").write_text(
            json.dumps(
                {
                    "name": "Тест.Функция",
                    "version": "8.5.4.2072",
                    "syntax": "Функция(<Новый>)",
                }
            ),
            encoding="utf-8",
        )
        html = self.root / "notes.html"
        table = """<table><tr><th>Функциональность</th><th>Как стало</th>
        <th>Как было</th><th>Результат изменения</th></tr>
        <tr id="mode"><td>Режим совместимости</td><td>Добавлен режим.</td>
        <td>Прежний режим.</td><td>Результат.</td></tr>
        <tr><td></td><td colspan="3"><a href="overview.html">Описание</a></td></tr></table>"""
        html.write_text(
            "<h1>Версия 8.5.4</h1><h2>Параметры</h2>"
            + table
            + "<h1>Версия 8.5.4.2072</h1><h2>Режим совместимости сборки</h2>"
            + "<p>Исправлено поведение в сборке.</p>"
            + "<h1>Версия 8.3.27</h1><h2>Режим совместимости прежде</h2>"
            + "<p>Так работает старая версия.</p>",
            encoding="utf-8",
        )
        url = "https://example.com/8_5_4_2072/notes.htm"
        changes = list(iter_release_notes(html, url))
        self.assertEqual(
            {row["version"] for row in changes}, {"8.3.27", "8.5.4", "8.5.4.2072"}
        )
        self.assertEqual(changes[0]["url"], url + "#mode")
        self.assertIn("Описание", changes[0]["note"])
        db, archive = self.root / "new.db", self.root / "new.db.zst"
        args = builder._parser().parse_args(
            [
                "help",
                "--base-pack",
                str(previous),
                "--help-jsonl-dir",
                str(source),
                "--platform",
                "8.5.4.2072",
                "--release-notes",
                str(html),
                url,
                "--db-path",
                str(db),
                "--out-zst",
                str(archive),
                "--manifest",
                str(self.root / "new.manifest.json"),
            ]
        )
        builder._run_help(args)
        for version, parameter in (("8.3.27.1859", "Старый"), ("8.5.4.2072", "Новый")):
            (result,) = query_pack(
                archive, "Тест.Функция", version=version, exact=True
            )["results"]
            self.assertIn(parameter, result["syntax"])
        self.assertTrue(query_pack(archive, "Старая статья", domain="api_topics",
                                   version="8.5.4.2072", exact=True)["found"])
        options = {"domain": "release_notes", "version": "8.5.4.2072", "detail": "full"}
        results = query_pack(archive, "как изменился режим совместимости", **options)[
            "results"
        ]
        self.assertEqual(
            {v for row in results for v in row["versions"]}, {"8.5.4", "8.5.4.2072"}
        )
        self.assertTrue(all(row["source_url"] == url for row in results))
        self.assertFalse(query_pack(archive, "режим совместимости")["found"])
        self.assertFalse(
            query_pack(previous, "режим совместимости", **options)["found"]
        )
        self.assertFalse(
            query_pack(
                archive,
                "режим совместимости",
                domain="release_notes",
                version="8.5.1.1343",
            )["found"]
        )

        rebuilt = self.root / "carry.db"
        builder._build_help_jsonl(
            None, rebuilt, self.root / "carry.db.zst", set(), 3000, True, base_db=db
        )
        self.assertEqual(
            len(
                query_pack(rebuilt, "как изменился режим совместимости", **options)[
                    "results"
                ]
            ),
            2,
        )
        html.write_text(
            "<h1>Версия 8.3.27</h1><h2>Переход</h2><p>Другая запись.</p>",
            encoding="utf-8",
        )
        builder._build_help_jsonl(
            None,
            rebuilt,
            self.root / "carry.db.zst",
            set(),
            3000,
            True,
            base_db=db,
            release_notes=(html, url),
        )
        self.assertFalse(
            query_pack(rebuilt, "как изменился режим совместимости", **options)["found"]
        )

    def test_invalid_fts_operators_are_literal_and_missing_db_not_created(self):
        db, _ = self.build([{"name": "И", "versions": ["v"], "summary": "OR NOT AND"}])
        self.assertTrue(query_pack(db, "OR NOT AND")["found"])
        missing = self.root / "missing.db"
        with self.assertRaises(FileNotFoundError):
            query_pack(missing, "x")
        self.assertFalse(missing.exists())

    def test_cache_reuses_then_replaces_only_own_generation(self):
        db, archive = self.build([{"name": "Первый", "versions": ["v"]}])
        first, _ = ensure_sqlite_db(archive)
        stamp = first.stat().st_mtime_ns
        self.assertEqual(ensure_sqlite_db(archive)[0].stat().st_mtime_ns, stamp)
        unrelated = first.parent / "unrelated.db"
        unrelated.write_text("keep")
        self.build([{"name": "Второй", "versions": ["v"]}])
        second, _ = ensure_sqlite_db(archive)
        self.assertNotEqual(first, second)
        self.assertFalse(first.exists())
        self.assertTrue(unrelated.exists())
        self.assertTrue(query_pack(archive, "Второй")["found"])
        # A stale uncompressed sibling never overrides the archive.
        db.write_text("not a database")
        self.assertTrue(query_pack(archive, "Второй")["found"])

    def test_two_sources_with_identical_archive_names_have_distinct_caches(self):
        _, archive = self.build([{"name": "Имя", "versions": ["v"]}])
        other = self.root / "other" / archive.name
        other.parent.mkdir()
        other.write_bytes(archive.read_bytes())
        os.utime(other, ns=(archive.stat().st_atime_ns, archive.stat().st_mtime_ns))
        self.assertNotEqual(ensure_sqlite_db(archive)[0], ensure_sqlite_db(other)[0])

    def test_skill_update_preserves_pack_and_environment_and_runs_outside_repo(self):
        _, archive = self.build(
            [{"name": "Структура", "versions": ["v"], "params": ["Ключ"]}]
        )
        target = Path(
            install_agent._install_codex("onec-context", self.root / "skills")[
                "primary"
            ]
        )
        (target / ".venv").mkdir()
        (target / ".venv" / "keep").write_text("runtime")
        (target / "artifacts").mkdir()
        (target / "artifacts" / "platform.kb.db.zst").write_bytes(archive.read_bytes())
        install_agent._install_codex("onec-context", self.root / "skills")
        self.assertTrue((target / ".venv" / "keep").exists())
        result = subprocess.run(
            [
                sys.executable,
                str(target / "tools/local_kb_query.py"),
                "--q",
                "структура",
                "--exact",
                "--json",
            ],
            cwd=self.root,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(json.loads(result.stdout)["found"])
        self.assertEqual(len(list((self.root / "skills").iterdir())), 1)
        for ref in (target / "references").iterdir():
            self.assertTrue(ref.stat().st_size)

    def test_help_scratch_cleaned_on_failure(self):
        args = argparse.Namespace(
            hbk_base=None, help_jsonl_dir="synthetic", platform=[], languages="ru"
        )
        observed = []

        def fail(a):
            observed.append(Path(a.work_dir))
            (Path(a.work_dir) / "unpacked").mkdir()
            raise ValueError("fixture failure")

        with patch.object(builder, "_resolve_help_jsonl_dir", side_effect=fail):
            with self.assertRaises(ValueError):
                builder._run_help(args)
        self.assertFalse(observed[0].exists())

    def test_failed_install_keeps_previous_archive(self):
        skill = self.root / "skill"
        target = skill / "artifacts" / "platform.kb.db.zst"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"old pack")
        source = self.root / "new.db.zst"
        source.write_bytes(b"new pack")

        def fail(_source, destination):
            destination.write_bytes(b"partial pack")
            raise OSError("fixture copy failure")

        with (
            patch.object(sys, "argv", ["install-agent", "--agent", "codex", "--platform-pack", str(source)]),
            patch.object(install_agent, "_install_codex", return_value={"primary": str(skill)}),
            patch.object(install_agent.shutil, "copy2", side_effect=fail),
            self.assertRaises(OSError),
        ):
            install_agent.main()
        self.assertEqual(target.read_bytes(), b"old pack")
        self.assertEqual(list(target.parent.iterdir()), [target])

    def test_explicit_new_version_does_not_take_unchanged_shortcut(self):
        manifest = {
            "profile": "base",
            "requested_platforms": ["old"],
            "packs": {"platform": "exists"},
        }
        commands = []
        argv = [
            "ensure",
            "--workspace-root",
            str(self.root),
            "--need",
            "platform",
            "--platform",
            "new",
        ]
        with (
            patch.object(sys, "argv", argv),
            patch.object(ensure_workspace, "_manifest_exists", return_value=True),
            patch.object(
                ensure_workspace, "load_workspace_manifest", return_value=manifest
            ),
            patch.object(ensure_workspace, "_run_capture_ok", return_value=True),
            patch.object(
                ensure_workspace, "_manifest_satisfies_needs", return_value=True
            ),
            patch.object(ensure_workspace, "_run", side_effect=commands.append),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            ensure_workspace.main()
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][commands[0].index("--platform") + 1], "new")

    def test_failed_compression_preserves_archive_and_cleans_staging(self):
        archive = self.root / "help.db.zst"
        archive.write_bytes(b"previous complete pack")

        def fail(source, target, level):
            target.write_bytes(b"incomplete")
            raise OSError("fixture compression failure")

        with patch.object(builder, "zstd_compress_path", side_effect=fail):
            with self.assertRaises(OSError):
                builder._pack_zstd(self.root / "input.db", archive)
        self.assertEqual(archive.read_bytes(), b"previous complete pack")
        self.assertFalse(list(self.root.glob(".onec-pack-*")))

    def test_help_build_cleans_database_staging_on_failure(self):
        source = self.root / "source"
        source.mkdir()
        args = argparse.Namespace(
            hbk_base=None,
            help_jsonl_dir=str(source),
            platform=[],
            languages="ru",
            db_path=str(self.root / "output.db"),
            manifest=str(self.root / "manifest.json"),
            keep_db=False,
        )

        def fail(a, jsonl, started):
            Path(a.db_path).write_bytes(b"partial sqlite")
            raise ValueError("fixture indexing failure")

        with (
            patch.object(builder, "_resolve_help_jsonl_dir", return_value=source),
            patch.object(builder, "_finish_help", side_effect=fail),
        ):
            with self.assertRaises(ValueError):
                builder._run_help(args)
        self.assertFalse(list(self.root.glob(".onec-build-*")))
        self.assertFalse((self.root / "output.db").exists())
        self.assertTrue(source.is_dir())

    def test_empty_pack_is_rejected(self):
        con = builder._create_docs_db(self.root / "empty.db")
        try:
            with self.assertRaisesRegex(ValueError, "empty pack"):
                builder._finalize_docs_db(con)
        finally:
            con.close()

    def test_standard_full_text_and_search_beyond_preview(self):
        source = self.root / "standards"
        source.mkdir()
        content = "# Проверка\n" + "Объяснение " * 100 + "\nУникальноеОграничение"
        (source / "rule.md").write_text(content)
        archive = self.root / "standards.db.zst"
        builder._build_standards_markdown(
            source, self.root / "standards.db", archive, "v", 200, False
        )
        result = query_pack(archive, "УникальноеОграничение", detail="full")
        self.assertEqual(result["results"][0]["record"]["text"], content)

    def test_global_function_and_definition_precede_example(self):
        _, archive = self.build(
            [
                {"full_name": "Глобальный контекст.ПрочитатьJSON", "versions": ["v"]},
            ]
        )
        self.assertTrue(query_pack(archive, "прочитатьjson", exact=True)["found"])

    def test_mcp_exposes_structured_facts(self):
        from scripts.mcp_server import _call_tool

        _, archive = self.build(
            [{"name": "Метод", "versions": ["v"], "restrictions": "Ограничение"}]
        )
        result = _call_tool(
            "onec_query_kb",
            {"db": str(archive), "q": "Метод", "exact": True, "detail": "full"},
        )
        text = result["content"][0]["text"]
        self.assertIn("Ограничение", text)
        self.assertTrue(json.loads(text)["found"])

    def test_source_snapshot_detects_same_size_change(self):
        source = self.root / "8.5.1.1343"
        source.mkdir()
        hbk = source / "shcntx_ru.hbk"
        hbk.write_bytes(b"abc")
        first = builder.help_source_snapshot(source, [source.name])
        hbk.write_bytes(b"xyz")
        self.assertNotEqual(first, builder.help_source_snapshot(source, [source.name]))

    def test_question_search_resolves_identifier_and_ignores_question_words(self):
        _, archive = self.build(
            [
                {
                    "full_name": "HTTPСоединение.Получить",
                    "summary": "Получает данные HTTP запроса",
                    "versions": ["8.5"],
                },
                {
                    "full_name": "Глобальный контекст.ПрочитатьJSON",
                    "summary": "Чтение JSON в соответствие",
                    "versions": ["8.5"],
                },
                {
                    "full_name": "ТаблицаЗначений.НайтиСтроки",
                    "summary": "Поиск строк таблицы",
                    "versions": ["8.5"],
                },
            ]
        )
        for question, expected in [
            ("Как прочитать JSON в соответствие?", "Глобальный контекст.ПрочитатьJSON"),
            (
                "Можно ли вызвать HTTPСоединение.Получить на клиенте?",
                "HTTPСоединение.Получить",
            ),
            (
                "Что возвращает ТаблицаЗначений.НайтиСтроки, если совпадений нет?",
                "ТаблицаЗначений.НайтиСтроки",
            ),
            ("Как отправить HTTP запрос на сервер?", "HTTPСоединение.Получить"),
        ]:
            result = query_pack(archive, question, version="8.5")
            self.assertIn(expected, [item["name"] for item in result["results"]])
            self.assertFalse(query_pack(archive, question, version="missing")["found"])
        self.assertFalse(
            query_pack(archive, "Структура.ВымышленныйМетод", exact=True)["found"]
        )
        self.assertFalse(
            query_pack(archive, "Как прочитать JSON?", exact=True)["found"]
        )

    def test_examples_require_explicit_domain(self):
        source = self.root / "jsonl"
        source.mkdir()
        for domain in ("api_members", "api_examples"):
            (source / (domain + ".jsonl")).write_text(json.dumps({
                "full_name": "Структура.Вставить", "summary": "УникальныйПоиск", "versions": ["8.5.1"],
            }, ensure_ascii=False))
        db, archive = self.root / "help.db", self.root / "help.db.zst"
        builder._build_help_jsonl(jsonl_dir=source, db_path=db, out_zst=archive,
                                 selected_versions=set(), max_payload_chars=200, keep_db=True)
        for query, exact in (("Структура.Вставить", True), ("УникальныйПоиск", False)):
            result = query_pack(archive, query, exact=exact)
            self.assertEqual([r["domain"] for r in result["results"]], ["api_members"])
            result = query_pack(archive, query, exact=exact, domain="api_examples")
            self.assertEqual([r["domain"] for r in result["results"]], ["api_examples"])

    def test_restrictions_require_explicit_restriction(self):
        from onec_help.knowledge.help_structured import _extract_restrictions
        self.assertEqual(_extract_restrictions("Тонкий клиент, сервер, внешнее соединение."), "")
        self.assertEqual(_extract_restrictions("Примечание о методе."), "")
        for text in ("Доступен только на сервере.", "Не поддерживается в веб-клиенте.",
                     "Не использовать вне контекста.", "Недоступен на клиенте."):
            self.assertEqual(_extract_restrictions(text), text)

    def test_export_does_not_copy_unreadable_private_manifest(self):
        from scripts.export_skill_bundle import export_bundle
        workspace = self.root / "workspace"
        (workspace / ".onec").mkdir(parents=True)
        packs = self.root / "packs"
        packs.mkdir()
        manifests = self.root / "manifests"
        manifests.mkdir()
        archive = packs / "platform.db.zst"
        archive.write_bytes(b"synthetic")
        (manifests / "platform.manifest.json").write_text("invalid private metadata")
        (workspace / ".onec" / "workspace.manifest.json").write_text(
            json.dumps({"packs": {"platform": str(archive)}}))
        output = self.root / "export"
        with self.assertRaises(json.JSONDecodeError):
            export_bundle(workspace, output, "bundle")
        self.assertFalse((output / "bundle" / "artifacts" / "platform.manifest.json").exists())

    def test_parameter_sections_keep_defaults_and_union_types(self):
        from bs4 import BeautifulSoup
        from onec_help.help_core.html2md import extract_v8sh_sections
        from onec_help.knowledge.help_structured import _parse_param_lines

        soup = BeautifulSoup(
            """<p class="V8SH_chapter">Параметры:</p>
        <div class="V8SH_rubric"><p>&lt;Имена&gt; (необязательный)</p></div>
        Тип: <a>Массив</a>, <a>Строка</a>, <a>ФиксированныйМассив</a>.<br>
        Имена свойств.<br>Значение по умолчанию: <a>Неопределено</a>.
        <div class="V8SH_rubric"><p>&lt;Предел&gt; (необязательный)</p></div>
        Тип: <a>Число</a>.<br>Максимальная глубина.<br>Значение по умолчанию: 500.
        <p class="V8SH_chapter">Описание:</p>Проверка.
        """,
            "html.parser",
        )
        params = _parse_param_lines(extract_v8sh_sections(soup)["params"])
        assert len(params) == 2
        assert params[0]["type"] == "Массив, Строка, ФиксированныйМассив"
        assert "Неопределено" in params[0]["description"]
        assert "500" in params[1]["description"]
        assert all(item["name"].startswith("<") for item in params)

    def test_hbk_overloads_and_full_article_remain_searchable_in_sqlite(self):
        from onec_help.knowledge.help_structured import build_structured_api_snapshot

        version = "8.5.1.1343"
        unpacked = self.root / "unpacked"
        book = unpacked / version / "shcntx_ru"
        method = book / "objects" / "TestType" / "methods" / "Open.html"
        method.parent.mkdir(parents=True)
        method.write_text(
            """<body><h1 class="V8SH_pagetitle">Тип.Получить (TestType.Open)</h1>
            <p class="V8SH_chapter">Вариант синтаксиса: По имени</p>
            <p class="V8SH_chapter">Синтаксис:</p>Получить(&lt;Имя&gt;)
            <p class="V8SH_chapter">Параметры:</p>
            <div class="V8SH_rubric">&lt;Имя&gt; (обязательный)</div>Тип: Строка.
            <p class="V8SH_chapter">Вариант синтаксиса: По пути</p>
            <p class="V8SH_chapter">Синтаксис:</p>Получить(&lt;ОсобыйПуть&gt;)
            <p class="V8SH_chapter">Параметры:</p>
            <div class="V8SH_rubric">&lt;ОсобыйПуть&gt; (обязательный)</div>Тип: Строка.
            <p class="V8SH_chapter">Параметры:</p>
            <div class="V8SH_rubric">&lt;Режим&gt; (необязательный)</div>Тип: Число.
            <p class="V8SH_chapter">Описание варианта метода:</p>Получает по пути.
            <p class="V8SH_chapter">Доступность:</p>Сервер.
            </body>""",
            encoding="utf-8",
        )
        article = book / "Article.html"
        article.write_text(
            "<body><p>Ограничение до заголовка</p><h1>Проверочная статья</h1><div>Начало<br>"
            + "текст " * 3100
            + '<p>Текст<a href="#link"> ссылки </a>сохранён.</p>'
            + "<ul><li>Раздел<ul><li>Подраздел</li></ul></li>"
            + "<li>Ещё пункт</li></ul><ul><ul>"
            + "<li>Завершающая формулировка</li></ul></ul></div></body>",
            encoding="utf-8",
        )
        source = self.root / "jsonl"
        build_structured_api_snapshot(output_dir=source, unpacked_dir=unpacked)
        db = self.root / "help.db"
        builder._build_help_jsonl(
            jsonl_dir=source,
            db_path=db,
            out_zst=self.root / "help.db.zst",
            selected_versions={version},
            max_payload_chars=200,
            keep_db=True,
        )
        api = query_pack(db, "Тип.Получить", domain="api_members", exact=True)
        compact = api["results"][0]
        self.assertEqual(compact["syntax"], "Получить(<Имя>)")
        self.assertEqual(
            compact["overloads"],
            [
                {"syntax": "Получить(<Имя>)", "label": "По имени"},
                {"syntax": "Получить(<ОсобыйПуть>)", "label": "По пути"},
            ],
        )
        search = query_pack(db, "ОсобыйПуть", domain="api_members", detail="full")
        overloads = search["results"][0]["record"]["overloads"]
        self.assertEqual(overloads[0]["params"][0]["name"], "<Имя> (обязательный)")
        self.assertEqual(overloads[1]["params"][0]["name"], "<ОсобыйПуть> (обязательный)")
        self.assertEqual(overloads[1]["params"][1]["name"], "<Режим> (необязательный)")
        self.assertEqual(overloads[1]["description"], "Получает по пути.")
        result = query_pack(db, "Завершающая формулировка", domain="api_topics", detail="full")
        body = result["results"][0]["record"]["body"]
        self.assertGreater(len(body), 12000)
        self.assertTrue(body.startswith("Ограничение до заголовка"))
        self.assertIn("Текст [ссылки](#link) сохранён.", body)
        self.assertIn("\n  - Подраздел", body)
        self.assertTrue(body.endswith("- Завершающая формулировка"))

    def test_code_dom_preserves_spacing_comments_and_entity_literals(self):
        from bs4 import BeautifulSoup
        from onec_help.help_core.html2md import extract_v8sh_sections

        for wrapper in ["<table><tr><td>{code}</td></tr></table>", "<pre>{code}</pre>"]:
            code = '<span>// Комментарий</span><br><span>Запрос</span> = <b>Новый</b>&nbsp;<a>Запрос</a>;<br>Сообщить("&amp;lt;");'
            soup = BeautifulSoup(
                '<p class="V8SH_chapter">Пример:</p>' + wrapper.format(code=code),
                "html.parser",
            )
            example = extract_v8sh_sections(soup)["example"]
            assert (
                '// Комментарий\nЗапрос = Новый Запрос;\nСообщить("&lt;");' in example
            )
            assert "НовыйЗапрос" not in example


if __name__ == "__main__":
    unittest.main()
