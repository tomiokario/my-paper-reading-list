import argparse
import io
import json
import os
import shutil
import subprocess
import uuid
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import scripts.paper_worker as paper_worker
from scripts.paper_worker import normalize_github_issue_url, resolve_notion_issue_page


def notion_page(issue_number, issue_url="", status="", status_type="select", title="", process_tags=None):
    status_property = {"type": "status", "status": {"name": status} if status else None}
    if status_type == "select":
        status_property = {"type": "select", "select": {"name": status} if status else None}
    return {
        "id": f"page-{issue_number}-{issue_url or 'missing'}",
        "properties": {
            "Title": {
                "type": "title",
                "title": [{"plain_text": title}] if title else [],
            },
            "GitHub Issue Number": {"type": "number", "number": issue_number},
            "GitHub Issue URL": {"type": "url", "url": issue_url or None},
            "Status": status_property,
            "Process Tags": {
                "type": "multi_select",
                "multi_select": [{"name": tag} for tag in (process_tags or [])],
            },
        },
    }


@contextmanager
def temporary_workspace_dir():
    root = Path(__file__).resolve().parents[1] / "tmp" / "unit-tests"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"case-{uuid.uuid4().hex}"
    path.mkdir()
    try:
        yield str(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


def collect_page(title, **fields):
    properties = {
        "Title": {"type": "title", "title": [{"plain_text": title}]},
        "Status": {"type": "select", "select": {"name": "Inbox"}},
    }
    for name, value in fields.items():
        if name == "Source URL":
            properties[name] = {"type": "url", "url": value}
        else:
            properties[name] = {"type": "rich_text", "rich_text": [{"plain_text": value}]}
    return {"id": f"page-{paper_worker.slugify(title)}", "properties": properties}


class GitHubIssueResolutionTests(unittest.TestCase):
    def test_normalizes_github_issue_urls(self):
        url = "https://www.github.com/Owner/Repo/issues/7?x=1#note"
        self.assertEqual(normalize_github_issue_url(url), "https://github.com/owner/repo/issues/7")

    def test_resolves_by_url_before_issue_number(self):
        target = notion_page(7, "https://github.com/owner/repo/issues/7")
        other_repo = notion_page(7, "https://github.com/other/repo/issues/7")
        indexes = (
            {
                "https://github.com/owner/repo/issues/7": [target],
                "https://github.com/other/repo/issues/7": [other_repo],
            },
            {7: [target, other_repo]},
        )

        page, reason = resolve_notion_issue_page(indexes, "owner/repo", 7)

        self.assertIs(page, target)
        self.assertEqual(reason, "url")

    def test_single_missing_url_candidate_resolves_by_number_for_legacy_repo(self):
        target = notion_page(7)
        indexes = ({}, {7: [target]})

        page, reason = resolve_notion_issue_page(indexes, "owner/repo", 7, legacy_number_repo="owner/repo")

        self.assertIs(page, target)
        self.assertEqual(reason, "number")

    def test_single_missing_url_candidate_is_ambiguous_for_non_legacy_repo(self):
        target = notion_page(7)
        indexes = ({}, {7: [target]})

        page, reason = resolve_notion_issue_page(indexes, "other/repo", 7, legacy_number_repo="owner/repo")

        self.assertIsNone(page)
        self.assertEqual(reason, "ambiguous_number")

    def test_single_different_repo_url_candidate_is_ambiguous(self):
        target = notion_page(7, "https://github.com/other/repo/issues/7")
        indexes = ({"https://github.com/other/repo/issues/7": [target]}, {7: [target]})

        page, reason = resolve_notion_issue_page(indexes, "owner/repo", 7)

        self.assertIsNone(page)
        self.assertEqual(reason, "ambiguous_number")

    def test_empty_repo_does_not_match_missing_url_candidate(self):
        target = notion_page(7)
        indexes = ({}, {7: [target]})

        page, reason = resolve_notion_issue_page(indexes, "", 7)

        self.assertIsNone(page)
        self.assertEqual(reason, "ambiguous_number")

    def test_multiple_number_candidates_are_ambiguous_without_matching_url(self):
        indexes = ({}, {7: [notion_page(7), notion_page(7)]})

        page, reason = resolve_notion_issue_page(indexes, "owner/repo", 7)

        self.assertIsNone(page)
        self.assertEqual(reason, "ambiguous_number")

    def test_duplicate_issue_urls_are_ambiguous(self):
        url = "https://github.com/owner/repo/issues/7"
        indexes = ({url: [notion_page(7, url), notion_page(7, url)]}, {7: []})

        page, reason = resolve_notion_issue_page(indexes, "owner/repo", 7)

        self.assertIsNone(page)
        self.assertEqual(reason, "duplicate_url")


class DotenvTests(unittest.TestCase):
    def test_empty_dotenv_assignment_clears_existing_environment_value(self):
        env_path = Mock()
        env_path.exists.return_value = True
        env_path.read_text.return_value = "GITHUB_REPOSITORY=\n"

        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "stale/repo"}):
            paper_worker.load_dotenv(env_path)

            self.assertEqual(os.environ["GITHUB_REPOSITORY"], "")


class NotionQueryTests(unittest.TestCase):
    def test_query_database_clamps_page_size_to_notion_limit(self):
        calls = []

        def fake_notion_request(method, path, payload):
            calls.append(payload.copy())
            return {"results": [], "has_more": False}

        with (
            patch.object(paper_worker, "require_env", return_value="database-id"),
            patch.object(paper_worker, "notion_request", side_effect=fake_notion_request),
        ):
            paper_worker.query_database(page_size=500)

        self.assertEqual(calls[0]["page_size"], 100)

    def test_query_database_uses_smaller_max_results_for_first_page(self):
        calls = []

        def fake_notion_request(method, path, payload):
            calls.append(payload.copy())
            return {"results": [], "has_more": False}

        with (
            patch.object(paper_worker, "require_env", return_value="database-id"),
            patch.object(paper_worker, "notion_request", side_effect=fake_notion_request),
        ):
            paper_worker.query_database(page_size=500, max_results=10)

        self.assertEqual(calls[0]["page_size"], 10)


class IssueImportParsingTests(unittest.TestCase):
    def test_first_url_strips_markdown_autolink_delimiters(self):
        value = "PDF: <https://arxiv.org/pdf/2601.00630>."

        self.assertEqual(paper_worker.first_url(value), "https://arxiv.org/pdf/2601.00630")

    def test_first_url_preserves_valid_autolink_trailing_characters(self):
        value = "See <https://example.com/wiki/Foo_(bar)>."

        self.assertEqual(paper_worker.first_url(value), "https://example.com/wiki/Foo_(bar)")

    def test_first_url_preserves_valid_markdown_link_trailing_parenthesis(self):
        value = "See [paper](https://example.com/wiki/Foo_(bar))."

        self.assertEqual(paper_worker.first_url(value), "https://example.com/wiki/Foo_(bar)")

    def test_parse_issue_body_accepts_colon_after_bold_key(self):
        meta = paper_worker.parse_issue_body("- **Source URL**: https://example.com/paper\n")

        self.assertEqual(meta["Source URL"], "https://example.com/paper")

    def test_parse_issue_body_accepts_colon_inside_bold_key(self):
        meta = paper_worker.parse_issue_body("- **Source URL:** https://example.com/paper\n")

        self.assertEqual(meta["Source URL"], "https://example.com/paper")

    def test_parse_issue_body_requires_colon_separator_for_bold_fields(self):
        meta = paper_worker.parse_issue_body("- **Source URL** https://example.com/paper\n")

        self.assertNotIn("Source URL", meta)

    def test_extract_doi_preserves_parenthesized_identifier(self):
        value = (
            "https://doi.org/10.1002/(SICI)1097-4571(199505)46:4"
            "%3C327::AID-ASI6%3E3.0.CO;2-0)."
        )

        self.assertEqual(
            paper_worker.extract_doi(value),
            "10.1002/(SICI)1097-4571(199505)46:4%3C327::AID-ASI6%3E3.0.CO;2-0",
        )

    def test_extract_arxiv_accepts_legacy_identifiers(self):
        self.assertEqual(paper_worker.extract_arxiv("https://arxiv.org/abs/cs/0112017"), "cs/0112017")
        self.assertEqual(paper_worker.extract_arxiv("see hep-th/9901001v2"), "hep-th/9901001")

    def test_extract_arxiv_accepts_modern_arxiv_urls(self):
        self.assertEqual(paper_worker.extract_arxiv("https://arxiv.org/abs/2601.00630v2"), "2601.00630")

    def test_extract_arxiv_accepts_explicit_modern_identifier(self):
        self.assertEqual(paper_worker.extract_arxiv("arXiv:2601.00630v2"), "2601.00630")

    def test_extract_arxiv_does_not_treat_non_arxiv_url_paths_as_legacy_ids(self):
        self.assertEqual(paper_worker.extract_arxiv("https://example.com/cs/0112017"), "")

    def test_extract_arxiv_does_not_treat_non_arxiv_url_paths_as_modern_ids(self):
        self.assertEqual(paper_worker.extract_arxiv("https://example.com/2024.12345"), "")

    def test_issue_import_uses_clean_autolink_urls_and_legacy_arxiv_id(self):
        issue = {
            "number": 7,
            "title": "Legacy arXiv paper",
            "state": "open",
            "html_url": "https://github.com/owner/repo/issues/7",
            "labels": [],
            "body": "\n".join(
                [
                    "- **Source URL**: <https://arxiv.org/abs/cs/0112017>",
                    "- **OA URL**: <https://arxiv.org/pdf/cs/0112017>",
                ]
            ),
        }

        with patch.object(paper_worker, "database_property_type", return_value="select"):
            properties = paper_worker.issue_to_properties("owner/repo", issue)

        self.assertEqual(properties["Source URL"], {"url": "https://arxiv.org/abs/cs/0112017"})
        self.assertEqual(properties["PDF URL"], {"url": "https://arxiv.org/pdf/cs/0112017"})
        self.assertEqual(
            properties["arXiv ID"],
            {"rich_text": [{"type": "text", "text": {"content": "cs/0112017"}}]},
        )
        self.assertEqual(
            properties["Paper Key"],
            {"rich_text": [{"type": "text", "text": {"content": "arxiv-cs-0112017"}}]},
        )

    def test_issue_import_uses_parenthesized_doi_for_key(self):
        issue = {
            "number": 8,
            "title": "Parenthesized DOI",
            "state": "open",
            "html_url": "https://github.com/owner/repo/issues/8",
            "labels": [],
            "body": (
                "- **Source URL**: "
                "https://doi.org/10.1002/(SICI)1097-4571(199505)46:4"
                "%3C327::AID-ASI6%3E3.0.CO;2-0)."
            ),
        }

        with patch.object(paper_worker, "database_property_type", return_value="select"):
            properties = paper_worker.issue_to_properties("owner/repo", issue)

        doi = "10.1002/(SICI)1097-4571(199505)46:4%3C327::AID-ASI6%3E3.0.CO;2-0"
        self.assertEqual(properties["DOI"], {"rich_text": [{"type": "text", "text": {"content": doi}}]})
        self.assertEqual(
            properties["Paper Key"],
            {"rich_text": [{"type": "text", "text": {"content": "doi-10.1002-sici-1097-4571-199505-46-4-3c327-aid-asi6-3e3.0.co-2-0"}}]},
        )

    def test_issue_import_does_not_use_non_arxiv_numeric_url_as_arxiv_id(self):
        issue = {
            "number": 9,
            "title": "Non arXiv numeric path",
            "state": "open",
            "html_url": "https://github.com/owner/repo/issues/9",
            "labels": [],
            "body": "- **Source URL**: https://example.com/2024.12345",
        }

        with patch.object(paper_worker, "database_property_type", return_value="select"):
            properties = paper_worker.issue_to_properties("owner/repo", issue)

        self.assertNotIn("arXiv ID", properties)
        self.assertEqual(
            properties["Paper Key"],
            {"rich_text": [{"type": "text", "text": {"content": "github-owner-repo-issue-9"}}]},
        )


class CollectCommandTests(unittest.TestCase):
    def collect_args(self, payload, dry_run=True):
        records = payload if isinstance(payload, list) else [payload]
        return (
            argparse.Namespace(input="collect.json", dry_run=dry_run),
            patch.object(paper_worker, "load_collect_input", return_value=records),
        )

    def test_collect_parser_registers_command(self):
        args = paper_worker.build_parser().parse_args(["collect", "--input", "papers.json", "--dry-run"])

        self.assertIs(args.func, paper_worker.command_collect)
        self.assertEqual(args.input, "papers.json")
        self.assertTrue(args.dry_run)

    def test_collect_dry_run_prints_planned_card_without_creating(self):
        args, input_patch = self.collect_args(
            {
                "title": "A Useful Paper",
                "source_url": "https://doi.org/10.1234/example",
                "tags": ["reading-list", "survey"],
            }
        )

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("would collect: A Useful Paper [doi-10.1234-example]", stdout.getvalue())
        self.assertIn("done: would_create=1 skipped=0", stdout.getvalue())

    def test_collect_creates_inbox_card_properties(self):
        args, input_patch = self.collect_args(
            {
                "title": "Collected Paper",
                "url": "https://example.com/collected-paper",
                "pdf_url": "https://arxiv.org/pdf/2601.00630v2",
                "arxiv_id": "2601.00630v2",
                "authors": "A. Researcher",
                "year": "2026",
                "venue": "ExampleConf",
                "summary_ja": "Short summary",
                "reason": "Looks relevant",
                "relevance_note": "Matches the project",
                "priority": "High",
                "tags": ["llm"],
                "source": "manual",
            },
            dry_run=False,
        )

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_called_once()
        properties = create_page.call_args.args[0]
        self.assertEqual(properties["Title"], {"title": [{"type": "text", "text": {"content": "Collected Paper"}}]})
        self.assertEqual(properties["Status"], {"select": {"name": "Inbox"}})
        self.assertEqual(properties["Paper Key"], {"rich_text": [{"type": "text", "text": {"content": "arxiv-2601.00630"}}]})
        self.assertEqual(properties["Source URL"], {"url": "https://example.com/collected-paper"})
        self.assertEqual(properties["PDF URL"], {"url": "https://arxiv.org/pdf/2601.00630v2"})
        self.assertEqual(properties["arXiv ID"], {"rich_text": [{"type": "text", "text": {"content": "2601.00630"}}]})
        self.assertEqual(properties["Year"], {"number": 2026})
        self.assertEqual(properties["Priority"], {"select": {"name": "High"}})
        self.assertEqual(properties["Tags"], {"multi_select": [{"name": "llm"}]})

    def test_collect_splits_comma_separated_tags(self):
        args, input_patch = self.collect_args(
            {
                "title": "Tagged Paper",
                "tags": "survey, llm",
            },
            dry_run=False,
        )

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        properties = create_page.call_args.args[0]
        self.assertEqual(properties["Tags"], {"multi_select": [{"name": "survey"}, {"name": "llm"}]})

    def test_collect_rejects_comma_in_priority_before_create(self):
        args, input_patch = self.collect_args(
            {
                "title": "Invalid Priority",
                "priority": "High,urgent",
            },
            dry_run=False,
        )

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
        ):
            with self.assertRaisesRegex(paper_worker.PaperWorkerError, "priority must not contain commas"):
                paper_worker.command_collect(args)

        create_page.assert_not_called()

    def test_collect_skips_existing_doi_duplicate(self):
        args, input_patch = self.collect_args({"title": "Duplicate Paper", "doi": "10.5555/example"})

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[collect_page("Existing", DOI="10.5555/example")]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("skipped duplicate (DOI): Duplicate Paper", stdout.getvalue())
        self.assertIn("done: would_create=0 skipped=1", stdout.getvalue())

    def test_collect_skips_existing_doi_url_duplicate(self):
        args, input_patch = self.collect_args({"title": "Duplicate Paper", "doi": "10.5555/example"})

        with (
            input_patch,
            patch.object(
                paper_worker,
                "query_database",
                return_value=[collect_page("Existing", DOI="https://doi.org/10.5555/example")],
            ),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("skipped duplicate (DOI): Duplicate Paper", stdout.getvalue())

    def test_collect_ignores_placeholder_doi_for_duplicate_key(self):
        args, input_patch = self.collect_args(
            [
                {"title": "First Placeholder DOI", "doi": "N/A"},
                {"title": "Second Placeholder DOI", "doi": "unknown"},
            ]
        )

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("would collect: First Placeholder DOI [title-first-placeholder-doi]", stdout.getvalue())
        self.assertIn("would collect: Second Placeholder DOI [title-second-placeholder-doi]", stdout.getvalue())
        self.assertIn("done: would_create=2 skipped=0", stdout.getvalue())

    def test_collect_ignores_existing_placeholder_doi(self):
        args, input_patch = self.collect_args({"title": "New Placeholder DOI", "doi": "N/A"})

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[collect_page("Existing", DOI="N/A")]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("would collect: New Placeholder DOI [title-new-placeholder-doi]", stdout.getvalue())
        self.assertIn("done: would_create=1 skipped=0", stdout.getvalue())

    def test_collect_ignores_placeholder_arxiv_for_duplicate_key(self):
        args, input_patch = self.collect_args(
            [
                {"title": "First Placeholder arXiv", "arxiv_id": "N/A"},
                {"title": "Second Placeholder arXiv", "arxiv_id": "unknown"},
            ]
        )

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("would collect: First Placeholder arXiv [title-first-placeholder-arxiv]", stdout.getvalue())
        self.assertIn("would collect: Second Placeholder arXiv [title-second-placeholder-arxiv]", stdout.getvalue())
        self.assertIn("done: would_create=2 skipped=0", stdout.getvalue())

    def test_collect_ignores_existing_placeholder_arxiv(self):
        args, input_patch = self.collect_args({"title": "New Placeholder arXiv", "arxiv_id": "N/A"})

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[collect_page("Existing", **{"arXiv ID": "N/A"})]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("would collect: New Placeholder arXiv [title-new-placeholder-arxiv]", stdout.getvalue())
        self.assertIn("done: would_create=1 skipped=0", stdout.getvalue())

    def test_collect_ignores_placeholder_source_url_for_duplicate_key(self):
        args, input_patch = self.collect_args(
            [
                {"title": "First Placeholder URL", "source_url": "N/A"},
                {"title": "Second Placeholder URL", "source_url": "unknown"},
            ]
        )

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("would collect: First Placeholder URL [title-first-placeholder-url]", stdout.getvalue())
        self.assertIn("would collect: Second Placeholder URL [title-second-placeholder-url]", stdout.getvalue())
        self.assertIn("done: would_create=2 skipped=0", stdout.getvalue())

    def test_collect_falls_back_to_url_when_source_url_is_placeholder(self):
        args, input_patch = self.collect_args(
            {
                "title": "Fallback URL",
                "source_url": "N/A",
                "url": "https://example.test/fallback-paper",
            }
        )

        with (
            input_patch,
            patch.object(
                paper_worker,
                "query_database",
                return_value=[collect_page("Existing", **{"Source URL": "https://example.test/fallback-paper"})],
            ),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("skipped duplicate (Source URL): Fallback URL", stdout.getvalue())

    def test_collect_skips_existing_arxiv_version_duplicate(self):
        args, input_patch = self.collect_args({"title": "Duplicate Paper", "arxiv_id": "2601.00630"})

        with (
            input_patch,
            patch.object(
                paper_worker,
                "query_database",
                return_value=[collect_page("Existing", **{"arXiv ID": "2601.00630v2"})],
            ),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("skipped duplicate (arXiv ID): Duplicate Paper", stdout.getvalue())

    def test_collect_preserves_source_url_path_case_for_duplicate_key(self):
        args, input_patch = self.collect_args(
            [
                {"title": "Upper Path", "source_url": "https://example.test/Paper"},
                {"title": "Lower Path", "source_url": "https://example.test/paper"},
            ]
        )

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("would collect: Upper Path [url-example.test-paper-", stdout.getvalue())
        self.assertIn("would collect: Lower Path [url-example.test-paper-", stdout.getvalue())
        self.assertIn("done: would_create=2 skipped=0", stdout.getvalue())

    def test_collect_normalizes_source_url_scheme_and_host_case_for_duplicate_key(self):
        args, input_patch = self.collect_args({"title": "Duplicate Host Case", "source_url": "https://example.test/paper"})

        with (
            input_patch,
            patch.object(
                paper_worker,
                "query_database",
                return_value=[collect_page("Existing", **{"Source URL": "HTTPS://EXAMPLE.TEST/paper"})],
            ),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("skipped duplicate (Source URL): Duplicate Host Case", stdout.getvalue())

    def test_collect_uses_existing_pdf_url_for_arxiv_duplicate(self):
        args, input_patch = self.collect_args({"title": "Duplicate PDF URL", "arxiv_id": "2601.00630"})

        with (
            input_patch,
            patch.object(
                paper_worker,
                "query_database",
                return_value=[collect_page("Existing", **{"PDF URL": "https://arxiv.org/pdf/2601.00630v2"})],
            ),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("skipped duplicate (arXiv ID): Duplicate PDF URL", stdout.getvalue())

    def test_collect_uses_existing_pdf_url_for_doi_duplicate(self):
        args, input_patch = self.collect_args({"title": "Duplicate DOI PDF URL", "doi": "10.5555/example"})

        with (
            input_patch,
            patch.object(
                paper_worker,
                "query_database",
                return_value=[collect_page("Existing", **{"PDF URL": "https://doi.org/10.5555/example"})],
            ),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("skipped duplicate (DOI): Duplicate DOI PDF URL", stdout.getvalue())

    def test_collect_uses_hash_for_non_ascii_title_only_paper_key(self):
        args, input_patch = self.collect_args(
            [
                {"title": "日本語だけの候補"},
                {"title": "別の日本語候補"},
            ]
        )

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("would collect: 日本語だけの候補 [title-paper-", stdout.getvalue())
        self.assertIn("would collect: 別の日本語候補 [title-paper-", stdout.getvalue())
        self.assertIn("done: would_create=2 skipped=0", stdout.getvalue())

    def test_collect_skips_existing_title_duplicate(self):
        args, input_patch = self.collect_args({"title": "Known Paper"})

        with (
            input_patch,
            patch.object(
                paper_worker,
                "query_database",
                return_value=[collect_page("Known   Paper", **{"Paper Key": "legacy-key"})],
            ),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("skipped duplicate (Title): Known Paper", stdout.getvalue())

    def test_collect_skips_duplicate_within_same_input_by_paper_key(self):
        args, input_patch = self.collect_args([{"title": "Same Title"}, {"title": "Same  Title"}])

        with (
            input_patch,
            patch.object(paper_worker, "query_database", return_value=[]),
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "create_page") as create_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_collect(args)

        self.assertEqual(exit_code, 0)
        create_page.assert_not_called()
        self.assertIn("would collect: Same Title [title-same-title]", stdout.getvalue())
        self.assertIn("skipped duplicate (Paper Key): Same  Title", stdout.getvalue())


class ProjectItemUpdateTests(unittest.TestCase):
    def test_project_status_mapping_accepts_github_casing(self):
        page = notion_page(7, status="Inbox")
        item = {"status": "In Progress"}

        properties = paper_worker.project_item_update_properties(item, page, force_status=False)

        self.assertEqual(properties["Status"], {"select": {"name": "Reading"}})

    def test_project_status_update_uses_native_status_property(self):
        page = notion_page(7, status="Inbox", status_type="status")
        item = {"status": "In Progress"}

        properties = paper_worker.project_item_update_properties(item, page, force_status=False)

        self.assertEqual(properties["Status"], {"status": {"name": "Reading"}})


class PrepareCommandTests(unittest.TestCase):
    def test_prepare_uses_native_status_filter_when_schema_requires_it(self):
        args = argparse.Namespace(limit=2, dry_run=True, skip_download=False, keep_going=False)

        with (
            patch.object(paper_worker, "database_property_type", return_value="status"),
            patch.object(paper_worker, "query_database", return_value=[]) as query_database,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_prepare(args)

        self.assertEqual(exit_code, 0)
        self.assertEqual(
            query_database.call_args.args[0],
            {"property": "Status", "status": {"equals": "Want to read"}},
        )

    def test_keep_going_still_returns_failure_after_any_failed_item(self):
        pages = [notion_page(1), notion_page(2)]
        args = argparse.Namespace(limit=2, dry_run=False, skip_download=False, keep_going=True)

        with (
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "query_database", return_value=pages),
            patch.object(paper_worker, "prepare_page", side_effect=[RuntimeError("boom"), "prepared"]) as prepare_page,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_prepare(args)

        self.assertEqual(exit_code, 1)
        self.assertEqual(prepare_page.call_count, 2)


class RetryCommandTests(unittest.TestCase):
    def test_retry_failed_uses_native_status_filter_when_schema_requires_it(self):
        args = argparse.Namespace(
            failed=True,
            limit=2,
            dry_run=True,
            skip_download=False,
            keep_going=False,
        )

        with (
            patch.object(paper_worker, "database_property_type", return_value="status"),
            patch.object(paper_worker, "query_database", return_value=[]) as query_database,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_retry(args)

        self.assertEqual(exit_code, 0)
        self.assertEqual(
            query_database.call_args.args[0],
            {"property": "Status", "status": {"equals": "Error"}},
        )

    def test_retry_failed_dry_run_prints_retry_reason_without_preparing(self):
        page = notion_page(
            1,
            status="Error",
            title="Retryable Paper",
            process_tags=["pdf_download_failed", "needs_manual_check"],
        )
        args = argparse.Namespace(
            failed=True,
            limit=10,
            dry_run=True,
            skip_download=False,
            keep_going=False,
        )

        with (
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "query_database", return_value=[page]),
            patch.object(paper_worker, "prepare_page") as prepare_page,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_retry(args)

        self.assertEqual(exit_code, 0)
        self.assertIn(
            "would retry: Retryable Paper (pdf_download_failed, needs_manual_check)",
            stdout.getvalue(),
        )
        prepare_page.assert_not_called()

    def test_retry_failed_executes_prepare_page_with_skip_download(self):
        page = notion_page(1, status="Error")
        args = argparse.Namespace(
            failed=True,
            limit=10,
            dry_run=False,
            skip_download=True,
            keep_going=False,
        )

        with (
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "query_database", return_value=[page]),
            patch.object(paper_worker, "prepare_page", return_value="prepared") as prepare_page,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_retry(args)

        self.assertEqual(exit_code, 0)
        prepare_page.assert_called_once_with(page, dry_run=False, skip_download=True)

    def test_retry_failed_stops_after_first_failure_without_keep_going(self):
        pages = [notion_page(1, status="Error"), notion_page(2, status="Error")]
        args = argparse.Namespace(
            failed=True,
            limit=10,
            dry_run=False,
            skip_download=False,
            keep_going=False,
        )

        with (
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "query_database", return_value=pages),
            patch.object(paper_worker, "prepare_page", side_effect=RuntimeError("boom")) as prepare_page,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_retry(args)

        self.assertEqual(exit_code, 1)
        self.assertEqual(prepare_page.call_count, 1)

    def test_retry_failed_keep_going_returns_failure_after_any_failed_item(self):
        pages = [notion_page(1, status="Error"), notion_page(2, status="Error")]
        args = argparse.Namespace(
            failed=True,
            limit=10,
            dry_run=False,
            skip_download=False,
            keep_going=True,
        )

        with (
            patch.object(paper_worker, "database_property_type", return_value="select"),
            patch.object(paper_worker, "query_database", return_value=pages),
            patch.object(paper_worker, "prepare_page", side_effect=[RuntimeError("boom"), "prepared"]) as prepare_page,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_retry(args)

        self.assertEqual(exit_code, 1)
        self.assertEqual(prepare_page.call_count, 2)

    def test_retry_parser_requires_failed_flag(self):
        parser = paper_worker.build_parser()

        with (
            self.assertRaises(SystemExit),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            parser.parse_args(["retry"])

        args = parser.parse_args(["retry", "--failed", "--dry-run"])
        self.assertTrue(args.failed)
        self.assertIs(args.func, paper_worker.command_retry)


class TranslateCommandTests(unittest.TestCase):
    def test_translate_parser_accepts_safe_backends(self):
        parser = paper_worker.build_parser()

        args = parser.parse_args(
            [
                "translate",
                "--paper-id",
                "paper-key",
                "--backend",
                "command",
                "--translator-command",
                "translator --ja",
                "--dry-run",
                "--overwrite",
            ]
        )

        self.assertEqual(args.paper_id, "paper-key")
        self.assertEqual(args.backend, "command")
        self.assertEqual(args.translator_command, "translator --ja")
        self.assertTrue(args.dry_run)
        self.assertTrue(args.overwrite)
        self.assertIs(args.func, paper_worker.command_translate)

    def test_translate_parser_defaults_to_command_backend(self):
        parser = paper_worker.build_parser()

        args = parser.parse_args(["translate", "--paper-id", "paper-key"])

        self.assertEqual(args.backend, "command")

    def test_translate_dry_run_does_not_read_or_write_private_files(self):
        page = notion_page(1, status="Ready to read", title="Paper")

        with temporary_workspace_dir() as tmp:
            target_dir = Path(tmp)
            args = argparse.Namespace(
                paper_id="paper-key",
                limit=10,
                dry_run=True,
                keep_going=False,
                overwrite=False,
                input=None,
                chunk_size=6000,
                backend="passthrough",
                translator_command="",
            )

            with (
                patch.object(paper_worker, "find_page_for_show", return_value=(page, "Paper Key")),
                patch.object(paper_worker, "local_folder_for_processing", return_value=target_dir),
                patch.object(Path, "read_text", side_effect=AssertionError("dry-run must not read private text")),
                patch.object(paper_worker, "update_page") as update_page,
                patch("sys.stdout", new_callable=io.StringIO) as stdout,
            ):
                exit_code = paper_worker.command_translate(args)

            self.assertEqual(exit_code, 0)
            self.assertIn("would translate: Paper", stdout.getvalue())
            update_page.assert_not_called()

    def test_translate_passthrough_writes_parallel_and_chunk_files(self):
        page = notion_page(1, status="Ready to read", title="Readable Paper")

        with temporary_workspace_dir() as tmp:
            target_dir = Path(tmp)
            (target_dir / "extracted.txt").write_text("First paragraph.\n\nSecond paragraph.\n", encoding="utf-8")

            with (
                patch.object(paper_worker, "local_folder_for_processing", return_value=target_dir),
                patch.object(paper_worker, "update_page") as update_page,
            ):
                result = paper_worker.translate_page(page, backend="passthrough", chunk_size=20)

            self.assertIn("translated: Readable Paper", result)
            parallel = target_dir / "translations" / "parallel.md"
            chunk_one = target_dir / "translations" / "chunks" / "chunk-0001.md"
            self.assertTrue(parallel.is_file())
            self.assertTrue(chunk_one.is_file())
            self.assertIn("First paragraph.", parallel.read_text(encoding="utf-8"))
            self.assertIn("## Translation", chunk_one.read_text(encoding="utf-8"))
            final_properties = update_page.call_args.args[1]
            self.assertEqual(final_properties["Status"], {"select": {"name": "Ready to read"}})
            self.assertEqual(final_properties["Process Tags"], {"multi_select": []})
            self.assertEqual(final_properties["Error Message"], {"rich_text": []})

    def test_translate_refuses_existing_output_without_overwrite(self):
        page = notion_page(1, status="Ready to read", title="Readable Paper")

        with temporary_workspace_dir() as tmp:
            target_dir = Path(tmp)
            (target_dir / "extracted.txt").write_text("Source text.\n", encoding="utf-8")
            translations_dir = target_dir / "translations"
            translations_dir.mkdir()
            (translations_dir / "parallel.md").write_text("manual translation\n", encoding="utf-8")

            with (
                patch.object(paper_worker, "local_folder_for_processing", return_value=target_dir),
                patch.object(paper_worker, "update_page") as update_page,
                self.assertRaises(paper_worker.PaperTranslationFailure),
            ):
                paper_worker.translate_page(page, backend="passthrough", overwrite=False)

            final_properties = update_page.call_args.args[1]
            self.assertEqual(final_properties["Status"], {"select": {"name": "Error"}})
            self.assertEqual(
                final_properties["Process Tags"],
                {"multi_select": [{"name": "translation_failed"}, {"name": "needs_manual_check"}]},
            )

    def test_translate_overwrite_removes_stale_chunk_files(self):
        page = notion_page(1, status="Ready to read", title="Readable Paper")

        with temporary_workspace_dir() as tmp:
            target_dir = Path(tmp)
            (target_dir / "extracted.txt").write_text("Only current chunk.\n", encoding="utf-8")
            chunks_dir = target_dir / "translations" / "chunks"
            chunks_dir.mkdir(parents=True)
            (target_dir / "translations" / "parallel.md").write_text("old\n", encoding="utf-8")
            (chunks_dir / "chunk-0001.md").write_text("old one\n", encoding="utf-8")
            (chunks_dir / "chunk-0002.md").write_text("stale two\n", encoding="utf-8")

            with (
                patch.object(paper_worker, "local_folder_for_processing", return_value=target_dir),
                patch.object(paper_worker, "update_page"),
            ):
                paper_worker.translate_page(page, backend="passthrough", overwrite=True)

            self.assertTrue((chunks_dir / "chunk-0001.md").is_file())
            self.assertFalse((chunks_dir / "chunk-0002.md").exists())
            self.assertIn("Only current chunk.", (chunks_dir / "chunk-0001.md").read_text(encoding="utf-8"))

    def test_translate_command_backend_receives_chunk_on_stdin(self):
        completed = subprocess.CompletedProcess(["translator"], 0, stdout="翻訳\n", stderr="")

        with patch.object(paper_worker.subprocess, "run", return_value=completed) as run:
            translated = paper_worker.translate_chunk("source", "command", "translator --ja", 1, 2)

        self.assertEqual(translated, "翻訳")
        self.assertEqual(run.call_args.args[0], ["translator", "--ja"])
        self.assertEqual(run.call_args.kwargs["input"], "source")
        self.assertEqual(run.call_args.kwargs["env"]["PAPER_TRANSLATION_CHUNK_INDEX"], "1")
        self.assertEqual(run.call_args.kwargs["env"]["PAPER_TRANSLATION_CHUNK_TOTAL"], "2")

    def test_translate_command_backend_requires_translator_command(self):
        with patch.dict(os.environ, {"PAPER_TRANSLATION_COMMAND": ""}, clear=False):
            with self.assertRaises(paper_worker.PaperTranslationFailure) as caught:
                paper_worker.translate_chunk("source", "command", "", 1, 1)

        self.assertIn("translation command is required", str(caught.exception))

    def test_translate_failure_records_error_properties(self):
        page = notion_page(1, status="Ready to read", title="Readable Paper")

        with temporary_workspace_dir() as tmp:
            target_dir = Path(tmp)

            with (
                patch.object(paper_worker, "local_folder_for_processing", return_value=target_dir),
                patch.object(paper_worker, "update_page") as update_page,
                self.assertRaises(paper_worker.PaperTranslationFailure),
            ):
                paper_worker.translate_page(page, backend="passthrough")

            final_properties = update_page.call_args.args[1]
            self.assertEqual(final_properties["Status"], {"select": {"name": "Error"}})
            self.assertEqual(
                final_properties["Process Tags"],
                {"multi_select": [{"name": "translation_failed"}, {"name": "needs_manual_check"}]},
            )
            self.assertIn("extracted text not found", final_properties["Error Message"]["rich_text"][0]["text"]["content"])


class PreparePageTests(unittest.TestCase):
    def test_prepare_text_artifacts_writes_extracted_text_and_summary_stub(self):
        page = notion_page(1, status="Want to read")

        with temporary_workspace_dir() as tmp:
            paper_dir = Path(tmp)
            pdf_path = paper_dir / "paper.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\n")

            with patch.object(paper_worker, "extract_pdf_text", return_value="extracted body\n"):
                paper_worker.prepare_text_artifacts(page, paper_dir, pdf_path)

            self.assertEqual((paper_dir / "extracted.txt").read_text(encoding="utf-8"), "extracted body\n")
            summary = (paper_dir / "summary.ja.md").read_text(encoding="utf-8")
            self.assertIn(f"# {paper_worker.paper_key(page)}", summary)
            self.assertIn("TODO: extracted.txt", summary)
            self.assertIn("Do not overwrite summary.ja.md", summary)

    def test_summary_stub_does_not_overwrite_existing_summary(self):
        page = notion_page(1, status="Want to read")

        with temporary_workspace_dir() as tmp:
            paper_dir = Path(tmp)
            summary_path = paper_dir / "summary.ja.md"
            summary_path.write_text("manual summary\n", encoding="utf-8")

            paper_worker.write_summary_stub(page, paper_dir)

            self.assertEqual(summary_path.read_text(encoding="utf-8"), "manual summary\n")

    def test_prepare_with_existing_pdf_runs_text_artifact_generation(self):
        page = {
            **notion_page(1, status="Want to read"),
            "properties": {
                **notion_page(1, status="Want to read")["properties"],
                "PDF URL": {"type": "url", "url": "https://example.com/paper.pdf"},
            },
        }

        with temporary_workspace_dir() as tmp:
            target_dir = Path(tmp)
            pdf_path = target_dir / "paper.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\n")

            with (
                patch.object(paper_worker, "paper_dir_for", return_value=target_dir),
                patch.object(paper_worker, "write_initial_files") as write_initial_files,
                patch.object(paper_worker, "download_pdf") as download_pdf,
                patch.object(paper_worker, "prepare_text_artifacts") as prepare_text_artifacts,
                patch.object(paper_worker, "update_page") as update_page,
            ):
                result = paper_worker.prepare_page(page, dry_run=False, skip_download=True)

            self.assertIn("prepared:", result)
            write_initial_files.assert_called_once_with(page, target_dir)
            download_pdf.assert_not_called()
            prepare_text_artifacts.assert_called_once_with(page, target_dir, pdf_path)
            final_properties = update_page.call_args_list[-1].args[1]
            self.assertEqual(final_properties["Status"], {"select": {"name": "Ready to read"}})
            self.assertEqual(final_properties["Process Tags"], {"multi_select": []})

    def test_prepare_with_existing_pdf_without_pdf_url_runs_text_artifact_generation(self):
        page = notion_page(1, status="Want to read")

        with temporary_workspace_dir() as tmp:
            target_dir = Path(tmp)
            pdf_path = target_dir / "paper.pdf"
            pdf_path.write_bytes(b"%PDF-1.4\n")

            with (
                patch.object(paper_worker, "paper_dir_for", return_value=target_dir),
                patch.object(paper_worker, "write_initial_files") as write_initial_files,
                patch.object(paper_worker, "download_pdf") as download_pdf,
                patch.object(paper_worker, "prepare_text_artifacts") as prepare_text_artifacts,
                patch.object(paper_worker, "update_page") as update_page,
            ):
                result = paper_worker.prepare_page(page, dry_run=False, skip_download=True)

            self.assertIn("prepared:", result)
            write_initial_files.assert_called_once_with(page, target_dir)
            download_pdf.assert_not_called()
            prepare_text_artifacts.assert_called_once_with(page, target_dir, pdf_path)
            final_properties = update_page.call_args_list[-1].args[1]
            self.assertEqual(final_properties["Status"], {"select": {"name": "Ready to read"}})
            self.assertEqual(final_properties["Process Tags"], {"multi_select": []})

    def test_prepare_records_text_extraction_failure_on_notion_page(self):
        page = {
            **notion_page(1, status="Want to read"),
            "properties": {
                **notion_page(1, status="Want to read")["properties"],
                "PDF URL": {"type": "url", "url": "https://example.com/paper.pdf"},
            },
        }

        with temporary_workspace_dir() as tmp:
            target_dir = Path(tmp)
            (target_dir / "paper.pdf").write_bytes(b"%PDF-1.4\n")
            failure = paper_worker.PaperPreparationFailure(
                "PDF text extraction failed for paper.pdf: no text",
                ["pdf_text_extract_failed", "needs_manual_check"],
            )

            with (
                patch.object(paper_worker, "paper_dir_for", return_value=target_dir),
                patch.object(paper_worker, "write_initial_files"),
                patch.object(paper_worker, "prepare_text_artifacts", side_effect=failure),
                patch.object(paper_worker, "update_page") as update_page,
            ):
                with self.assertRaises(paper_worker.PaperPreparationFailure):
                    paper_worker.prepare_page(page, dry_run=False, skip_download=True)

            final_properties = update_page.call_args_list[-1].args[1]
            self.assertEqual(final_properties["Status"], {"select": {"name": "Error"}})
            self.assertEqual(
                final_properties["Process Tags"],
                {"multi_select": [{"name": "pdf_text_extract_failed"}, {"name": "needs_manual_check"}]},
            )
            self.assertEqual(
                final_properties["Error Message"],
                {"rich_text": [{"type": "text", "text": {"content": str(failure)}}]},
            )

    def test_prepare_without_pdf_url_keeps_metadata_ready_for_manual_pdf(self):
        page = notion_page(1, status="Want to read")

        with (
            patch.object(paper_worker, "paper_dir_for", return_value=Path("paper-dir")),
            patch.object(paper_worker, "write_initial_files") as write_initial_files,
            patch.object(paper_worker, "download_pdf") as download_pdf,
            patch.object(paper_worker, "update_page") as update_page,
        ):
            result = paper_worker.prepare_page(page, dry_run=False, skip_download=True)

        self.assertIn("prepared without PDF", result)
        write_initial_files.assert_called_once_with(page, Path("paper-dir"))
        download_pdf.assert_not_called()
        self.assertEqual(update_page.call_count, 2)
        final_properties = update_page.call_args_list[-1].args[1]
        self.assertEqual(final_properties["Status"], {"select": {"name": "Ready to read"}})
        self.assertEqual(
            final_properties["Process Tags"],
            {"multi_select": [{"name": "pdf_missing"}, {"name": "needs_manual_check"}]},
        )
        self.assertEqual(final_properties["Error Message"], {"rich_text": []})

    def test_prepare_skip_download_keeps_item_retryable_when_pdf_is_missing(self):
        page = {
            **notion_page(1, status="Want to read"),
            "properties": {
                **notion_page(1, status="Want to read")["properties"],
                "PDF URL": {"type": "url", "url": "https://example.com/paper.pdf"},
            },
        }
        target_dir = Path("paper-dir")

        with (
            patch.object(paper_worker, "paper_dir_for", return_value=target_dir),
            patch.object(paper_worker, "write_initial_files") as write_initial_files,
            patch.object(paper_worker, "download_pdf") as download_pdf,
            patch.object(paper_worker, "update_page") as update_page,
        ):
            result = paper_worker.prepare_page(page, dry_run=False, skip_download=True)

        self.assertIn("prepared without downloaded PDF", result)
        write_initial_files.assert_called_once_with(page, target_dir)
        download_pdf.assert_not_called()
        final_properties = update_page.call_args_list[-1].args[1]
        self.assertEqual(final_properties["Status"], {"select": {"name": "Want to read"}})
        self.assertEqual(
            final_properties["Process Tags"],
            {"multi_select": [{"name": "pdf_download_skipped"}]},
        )
        self.assertEqual(final_properties["Error Message"], {"rich_text": []})


class StatusCommandTests(unittest.TestCase):
    def test_status_counts_all_pages_by_default(self):
        args = argparse.Namespace(limit=None)

        with (
            patch.object(paper_worker, "query_database", return_value=[notion_page(1, status="Inbox")]) as query_database,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_status(args)

        self.assertEqual(exit_code, 0)
        self.assertEqual(query_database.call_args.kwargs, {"page_size": 100, "max_results": None})

    def test_status_limit_is_only_applied_when_explicit(self):
        args = argparse.Namespace(limit=10)

        with (
            patch.object(paper_worker, "query_database", return_value=[notion_page(1, status="Inbox")]) as query_database,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_status(args)

        self.assertEqual(exit_code, 0)
        self.assertEqual(query_database.call_args.kwargs, {"page_size": 10, "max_results": 10})


def show_page(local_folder="paper-dir"):
    return {
        "object": "page",
        "id": "12345678-1234-1234-1234-123456789abc",
        "properties": {
            "Title": {"type": "title", "title": [{"plain_text": "Readable Paper"}]},
            "Status": {"type": "select", "select": {"name": "Ready to read"}},
            "Paper Key": {"type": "rich_text", "rich_text": [{"plain_text": "paper-key"}]},
            "DOI": {"type": "rich_text", "rich_text": [{"plain_text": "10.1234/example"}]},
            "arXiv ID": {"type": "rich_text", "rich_text": [{"plain_text": "2601.00630"}]},
            "Source URL": {"type": "url", "url": "https://example.com/paper"},
            "PDF URL": {"type": "url", "url": "https://example.com/paper.pdf"},
            "GitHub Issue URL": {"type": "url", "url": "https://github.com/owner/repo/issues/7"},
            "Local Folder": {"type": "rich_text", "rich_text": [{"plain_text": local_folder}] if local_folder else []},
            "Process Tags": {"type": "multi_select", "multi_select": [{"name": "pdf_missing"}]},
            "Error Message": {"type": "rich_text", "rich_text": [{"plain_text": "download failed"}]},
        },
    }


class ShowCommandTests(unittest.TestCase):
    def test_parser_accepts_show_subcommand(self):
        args = paper_worker.build_parser().parse_args(["show", "paper-key"])

        self.assertEqual(args.paper_id, "paper-key")
        self.assertIs(args.func, paper_worker.command_show)

    def test_find_page_for_show_matches_paper_key(self):
        page = show_page()

        with patch.object(paper_worker, "query_database", return_value=[page]) as query_database:
            result, reason = paper_worker.find_page_for_show("paper-key")

        self.assertIs(result, page)
        self.assertEqual(reason, "Paper Key")
        self.assertEqual(query_database.call_args.kwargs, {"page_size": 10, "max_results": 10})
        self.assertEqual(
            query_database.call_args.args[0]["or"][0],
            {"property": "Paper Key", "rich_text": {"equals": "paper-key"}},
        )

    def test_find_page_for_show_matches_normalized_source_url_variant(self):
        page = show_page()

        with patch.object(paper_worker, "query_database", return_value=[page]):
            result, reason = paper_worker.find_page_for_show("https://example.com/paper/")

        self.assertIs(result, page)
        self.assertEqual(reason, "Source URL")

    def test_find_page_for_show_matches_stored_source_url_trailing_slash_variant(self):
        page = show_page()
        page["properties"]["Source URL"]["url"] = "https://example.com/paper/"

        with patch.object(paper_worker, "query_database", return_value=[page]):
            result, reason = paper_worker.find_page_for_show("https://example.com/paper")

        self.assertIs(result, page)
        self.assertEqual(reason, "Source URL")

    def test_find_page_for_show_matches_notion_page_id_without_database_scan(self):
        page = show_page()

        with (
            patch.object(paper_worker, "notion_request", return_value=page) as notion_request,
            patch.object(paper_worker, "query_database") as query_database,
        ):
            result, reason = paper_worker.find_page_for_show("12345678123412341234123456789abc")

        self.assertIs(result, page)
        self.assertEqual(reason, "Notion page id")
        notion_request.assert_called_once_with("GET", "/pages/12345678123412341234123456789abc")
        query_database.assert_not_called()

    def test_local_artifact_statuses_reports_expected_files_without_reading_contents(self):
        def fake_is_file(path):
            return path.name in {"metadata.json", "paper.pdf"}

        def fake_is_dir(path):
            return path.name == "translations"

        with (
            patch.object(Path, "is_file", fake_is_file),
            patch.object(Path, "is_dir", fake_is_dir),
            patch.object(Path, "read_text", side_effect=AssertionError("show must not read private files")),
        ):
            statuses = paper_worker.local_artifact_statuses(Path("paper-dir"))

        self.assertEqual(
            statuses,
            [
                ("metadata.json", "exists"),
                ("paper.pdf", "exists"),
                ("extracted.txt", "missing"),
                ("summary.ja.md", "missing"),
                ("translations/", "exists"),
            ],
        )

    def test_command_show_prints_properties_and_file_existence_only(self):
        page = show_page(local_folder="paper-dir")

        with (
            patch.object(paper_worker, "find_page_for_show", return_value=(page, "Paper Key")),
            patch.object(
                paper_worker,
                "local_artifact_statuses",
                return_value=[
                    ("metadata.json", "exists"),
                    ("paper.pdf", "missing"),
                    ("extracted.txt", "exists"),
                    ("summary.ja.md", "missing"),
                    ("translations/", "missing"),
                ],
            ),
            patch.object(Path, "read_text", side_effect=AssertionError("show must not read private files")),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            exit_code = paper_worker.command_show(argparse.Namespace(paper_id="paper-key"))

        output = stdout.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertIn("Title: Readable Paper", output)
        self.assertIn("Process Tags: pdf_missing", output)
        self.assertIn("metadata.json: exists", output)
        self.assertIn("extracted.txt: exists", output)
        self.assertNotIn("private file body", output)


class EnvDefaultTests(unittest.TestCase):
    def test_import_github_issues_backfills_single_number_match_url(self):
        args = argparse.Namespace(repo="owner/repo", limit=1, dry_run=False)
        page = notion_page(7)
        issue = {
            "number": 7,
            "title": "Known paper",
            "state": "open",
            "html_url": "https://github.com/owner/repo/issues/7",
            "labels": [],
            "body": "",
        }

        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo"}),
            patch.object(paper_worker, "github_issues", return_value=[issue]),
            patch.object(paper_worker, "notion_issue_indexes", return_value=({}, {7: [page]})),
            patch.object(paper_worker, "update_page") as update_page,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_import_github_issues(args)

        self.assertEqual(exit_code, 0)
        update_page.assert_called_once_with(
            page["id"],
            {"GitHub Issue URL": {"url": "https://github.com/owner/repo/issues/7"}},
        )

    def test_import_github_issues_does_not_backfill_single_number_match_for_non_default_repo(self):
        args = argparse.Namespace(repo="other/repo", limit=1, dry_run=False)
        page = notion_page(7)
        issue = {
            "number": 7,
            "title": "Other paper",
            "state": "open",
            "html_url": "https://github.com/other/repo/issues/7",
            "labels": [],
            "body": "",
        }

        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo"}),
            patch.object(paper_worker, "github_issues", return_value=[issue]),
            patch.object(paper_worker, "notion_issue_indexes", return_value=({}, {7: [page]})),
            patch.object(paper_worker, "update_page") as update_page,
            patch("sys.stdout", new_callable=io.StringIO),
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_import_github_issues(args)

        self.assertEqual(exit_code, 0)
        update_page.assert_not_called()

    def test_sync_project_backfills_single_number_match_url(self):
        args = argparse.Namespace(owner="owner", project_number=2, limit=10, dry_run=False, force_status=False)
        page = notion_page(7)
        item = {
            "content": {
                "number": 7,
                "url": "https://github.com/owner/repo/issues/7",
                "title": "Known paper",
            },
        }

        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "owner/repo"}),
            patch.object(paper_worker, "github_project_items", return_value=[item]),
            patch.object(paper_worker, "notion_issue_indexes", return_value=({}, {7: [page]})),
            patch.object(paper_worker, "update_page") as update_page,
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_sync_github_project(args)

        self.assertEqual(exit_code, 0)
        update_page.assert_called_once_with(
            page["id"],
            {"GitHub Issue URL": {"url": "https://github.com/owner/repo/issues/7"}},
        )

    def test_import_github_issues_treats_empty_repository_env_as_default(self):
        args = argparse.Namespace(repo=None, limit=1, dry_run=True)

        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": ""}),
            patch.object(paper_worker, "github_issues", return_value=[]) as github_issues,
            patch.object(paper_worker, "notion_issue_indexes", return_value=({}, {})),
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_import_github_issues(args)

        self.assertEqual(exit_code, 0)
        self.assertEqual(github_issues.call_args.args[0], "tomiokario/my-paper-reading-list")

    def test_sync_project_treats_empty_project_number_env_as_default(self):
        args = argparse.Namespace(owner=None, project_number=None, limit=10, dry_run=True, force_status=False)

        with (
            patch.dict(os.environ, {"GITHUB_PROJECT_OWNER": "", "GITHUB_PROJECT_NUMBER": ""}),
            patch.object(paper_worker, "github_project_items", return_value=[]) as github_project_items,
            patch.object(paper_worker, "notion_issue_indexes", return_value=({}, {})),
            patch("sys.stdout", new_callable=io.StringIO),
        ):
            exit_code = paper_worker.command_sync_github_project(args)

        self.assertEqual(exit_code, 0)
        self.assertEqual(github_project_items.call_args.args, ("tomiokario", 2, 10))


if __name__ == "__main__":
    unittest.main()
