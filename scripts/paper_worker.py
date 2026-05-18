#!/usr/bin/env python3
"""Minimal Notion-to-local paper preparation CLI.

This script intentionally keeps private values in environment variables:

- NOTION_TOKEN
- NOTION_PAPER_DATABASE_ID
- PAPER_READING_DATA_ROOT
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
import urllib.parse
from pathlib import Path
from typing import Any


NOTION_VERSION = os.environ.get("NOTION_VERSION", "2022-06-28")
DEFAULT_GITHUB_REPOSITORY = "tomiokario/my-paper-reading-list"
DATABASE_PROPERTY_TYPES: dict[str, str] | None = None

PROJECT_STATUS_MAP = {
    "backlog": "Inbox",
    "pending": "Later",
    "ready": "Want to read",
    "in progress": "Reading",
    "done": "Read",
}

PROJECT_PRIORITY_MAP = {
    "P0": "High",
    "P1": "High",
    "P2": "Medium",
    "P3": "Low",
}

LOCAL_WORK_STATUSES = {"Preparing", "Ready to read", "Reading", "Error"}
DEMOTING_PROJECT_TARGETS = {"Inbox", "Later", "Want to read"}


class PaperWorkerError(RuntimeError):
    pass


class PaperPreparationFailure(PaperWorkerError):
    def __init__(self, message: str, process_tags: list[str]) -> None:
        super().__init__(message)
        self.process_tags = process_tags


class PaperTranslationFailure(PaperWorkerError):
    def __init__(self, message: str, process_tags: list[str] | None = None) -> None:
        super().__init__(message)
        self.process_tags = process_tags or ["translation_failed", "needs_manual_check"]


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ[key] = value


def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise PaperWorkerError(f"Missing required environment variable: {name}")
    return value


def env_or_default(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value or default


def normalize_github_repo(value: str) -> str:
    return (value or "").strip().lower()


def default_github_repository() -> str:
    return env_or_default("GITHUB_REPOSITORY", DEFAULT_GITHUB_REPOSITORY)


def env_int_or_default(name: str, default: int) -> int:
    value = env_or_default(name, str(default))
    try:
        return int(value)
    except ValueError as exc:
        raise PaperWorkerError(f"{name} must be an integer: {value}") from exc


def notion_request(method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    token = require_env("NOTION_TOKEN")
    url = "https://api.notion.com/v1" + path
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Notion-Version", NOTION_VERSION)
    req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise PaperWorkerError(f"Notion API error {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise PaperWorkerError(f"Notion API request failed: {exc}") from exc


def github_request(path: str) -> Any:
    token = os.environ.get("GITHUB_TOKEN")
    url = "https://api.github.com" + path
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "paper-worker/0.1")
    if token:
        req.add_header("Authorization", f"Bearer {token}")

    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise PaperWorkerError(f"GitHub API error {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise PaperWorkerError(f"GitHub API request failed: {exc}") from exc


def query_database(
    filter_payload: dict[str, Any] | None = None,
    page_size: int = 50,
    max_results: int | None = None,
) -> list[dict[str, Any]]:
    database_id = require_env("NOTION_PAPER_DATABASE_ID")
    if max_results is not None and max_results <= 0:
        return []

    capped_page_size = min(max(page_size, 1), 100)
    payload: dict[str, Any] = {
        "page_size": capped_page_size if max_results is None else min(capped_page_size, max_results)
    }
    if filter_payload:
        payload["filter"] = filter_payload

    pages: list[dict[str, Any]] = []
    while True:
        data = notion_request("POST", f"/databases/{database_id}/query", payload)
        pages.extend(data.get("results", []))
        if max_results is not None and len(pages) >= max_results:
            return pages[:max_results]
        if not data.get("has_more"):
            break
        payload["start_cursor"] = data["next_cursor"]
        if max_results is not None:
            payload["page_size"] = min(capped_page_size, max_results - len(pages))
    return pages


def database_property_types() -> dict[str, str]:
    global DATABASE_PROPERTY_TYPES
    if DATABASE_PROPERTY_TYPES is not None:
        return DATABASE_PROPERTY_TYPES
    database_id = require_env("NOTION_PAPER_DATABASE_ID")
    data = notion_request("GET", f"/databases/{database_id}")
    properties = data.get("properties", {})
    DATABASE_PROPERTY_TYPES = {
        name: str(prop.get("type") or "")
        for name, prop in properties.items()
        if isinstance(prop, dict)
    }
    return DATABASE_PROPERTY_TYPES


def database_property_type(name: str, default: str = "select") -> str:
    return database_property_types().get(name) or default


def normalize_github_issue_url(value: str) -> str:
    stripped = (value or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(stripped)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    parts = [part for part in parsed.path.split("/") if part]
    if host == "github.com" and len(parts) >= 4 and parts[2].lower() == "issues":
        return f"https://github.com/{parts[0].lower()}/{parts[1].lower()}/issues/{parts[3]}"
    return stripped


def github_issue_url(repo: str, issue_number: int) -> str:
    return normalize_github_issue_url(f"https://github.com/{repo}/issues/{issue_number}")


def repo_from_github_issue_url(value: str) -> str:
    parsed = urllib.parse.urlparse(normalize_github_issue_url(value))
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.netloc.lower() != "github.com" or len(parts) < 4 or parts[2] != "issues":
        return ""
    return f"{parts[0]}/{parts[1]}"


def notion_issue_indexes() -> tuple[dict[str, list[dict[str, Any]]], dict[int, list[dict[str, Any]]]]:
    pages = query_database(page_size=100)
    by_url: dict[str, list[dict[str, Any]]] = {}
    by_number: dict[int, list[dict[str, Any]]] = {}
    for page in pages:
        issue_url = normalize_github_issue_url(get_text(page, "GitHub Issue URL"))
        if issue_url:
            by_url.setdefault(issue_url, []).append(page)
        value = get_number(page, "GitHub Issue Number")
        if isinstance(value, (int, float)):
            by_number.setdefault(int(value), []).append(page)
    return by_url, by_number


def resolve_notion_issue_page(
    indexes: tuple[dict[str, list[dict[str, Any]]], dict[int, list[dict[str, Any]]]],
    repo: str,
    issue_number: int,
    issue_url: str = "",
    legacy_number_repo: str = "",
) -> tuple[dict[str, Any] | None, str]:
    by_url, by_number = indexes
    candidate_urls = [issue_url, github_issue_url(repo, issue_number)]
    seen_urls: set[str] = set()
    for candidate_url in candidate_urls:
        normalized = normalize_github_issue_url(candidate_url)
        if not normalized or normalized in seen_urls:
            continue
        seen_urls.add(normalized)
        matches = by_url.get(normalized, [])
        if len(matches) == 1:
            return matches[0], "url"
        if len(matches) > 1:
            return None, "duplicate_url"

    candidates = by_number.get(issue_number, [])
    repo_matches = []
    if repo:
        repo_matches = [
            page
            for page in candidates
            if repo_from_github_issue_url(get_text(page, "GitHub Issue URL")) == repo.lower()
        ]
    if len(repo_matches) == 1:
        return repo_matches[0], "repo_url"
    if len(candidates) == 1 and repo and normalize_github_repo(repo) == normalize_github_repo(legacy_number_repo):
        candidate = candidates[0]
        if not normalize_github_issue_url(get_text(candidate, "GitHub Issue URL")):
            return candidate, "number"
    if candidates:
        return None, "ambiguous_number"
    return None, "missing"


def find_page_by_issue(repo: str, issue_number: int, issue_url: str = "") -> dict[str, Any] | None:
    page, _ = resolve_notion_issue_page(notion_issue_indexes(), repo, issue_number, issue_url, default_github_repository())
    return page


def rich_text(value: str) -> dict[str, Any]:
    if not value:
        return {"rich_text": []}
    return {"rich_text": [{"type": "text", "text": {"content": value[:2000]}}]}


def select(name: str) -> dict[str, Any]:
    return {"select": {"name": name}}


def status_choice(name: str) -> dict[str, Any]:
    return {"status": {"name": name}}


def page_property_type(page: dict[str, Any], name: str) -> str:
    prop = page.get("properties", {}).get(name, {})
    if isinstance(prop, dict):
        return str(prop.get("type") or "")
    return ""


def status_value(name: str, page: dict[str, Any] | None = None) -> dict[str, Any]:
    prop_type = page_property_type(page, "Status") if page is not None else database_property_type("Status")
    if prop_type == "status":
        return status_choice(name)
    return select(name)


def status_filter(name: str) -> dict[str, Any]:
    prop_type = database_property_type("Status")
    if prop_type == "status":
        return {"property": "Status", "status": {"equals": name}}
    return {"property": "Status", "select": {"equals": name}}


def url_value(value: str) -> dict[str, Any]:
    return {"url": value or None}


def number_value(value: int | float | None) -> dict[str, Any]:
    return {"number": value}


def multi_select(names: list[str]) -> dict[str, Any]:
    return {"multi_select": [{"name": name} for name in names]}


def date_value(value: dt.datetime) -> dict[str, Any]:
    return {"date": {"start": value.replace(microsecond=0).isoformat()}}


def title_value(value: str) -> dict[str, Any]:
    return {"title": [{"type": "text", "text": {"content": value[:2000]}}]}


def get_title(page: dict[str, Any]) -> str:
    prop = page["properties"].get("Title", {})
    parts = prop.get("title", [])
    return "".join(part.get("plain_text", "") for part in parts).strip()


def get_text(page: dict[str, Any], name: str) -> str:
    prop = page["properties"].get(name, {})
    prop_type = prop.get("type")
    if prop_type == "rich_text":
        return "".join(part.get("plain_text", "") for part in prop.get("rich_text", [])).strip()
    if prop_type == "title":
        return "".join(part.get("plain_text", "") for part in prop.get("title", [])).strip()
    if prop_type == "url":
        return prop.get("url") or ""
    if prop_type == "number":
        value = prop.get("number")
        return "" if value is None else str(value)
    if prop_type == "select":
        value = prop.get("select")
        return "" if value is None else value.get("name", "")
    if prop_type == "status":
        value = prop.get("status")
        return "" if value is None else value.get("name", "")
    return ""


def get_number(page: dict[str, Any], name: str) -> int | float | None:
    prop = page["properties"].get(name, {})
    if prop.get("type") != "number":
        return None
    return prop.get("number")


def get_multi_select(page: dict[str, Any], name: str) -> list[str]:
    prop = page["properties"].get(name, {})
    if prop.get("type") != "multi_select":
        return []
    return [item["name"] for item in prop.get("multi_select", [])]


def format_property_value(page: dict[str, Any], name: str) -> str:
    values = get_multi_select(page, name)
    if values:
        return ", ".join(values)
    return get_text(page, name)


def slugify(value: str) -> str:
    value = value.lower().strip()
    value = re.sub(r"https?://", "", value)
    value = re.sub(r"[^a-z0-9._-]+", "-", value)
    value = re.sub(r"-+", "-", value).strip("-._")
    return value[:96] or "paper"


def paper_key(page: dict[str, Any]) -> str:
    explicit = get_text(page, "Paper Key")
    if explicit:
        return explicit
    doi = get_text(page, "DOI")
    if doi:
        return "doi-" + slugify(doi)
    arxiv = get_text(page, "arXiv ID")
    if arxiv:
        return "arxiv-" + slugify(arxiv)
    source_url = get_text(page, "Source URL")
    title = get_title(page)
    seed = source_url or title or page["id"]
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:10]
    return "paper-" + digest


def page_metadata(page: dict[str, Any]) -> dict[str, Any]:
    fields = [
        "Paper Key",
        "DOI",
        "arXiv ID",
        "Authors",
        "Year",
        "Venue",
        "Source",
        "PDF URL",
        "Source URL",
        "Short Summary JA",
        "Reason",
        "Relevance Note",
        "Priority",
        "Local Folder",
        "Error Message",
    ]
    metadata = {"notion_page_id": page["id"], "title": get_title(page)}
    for field in fields:
        value = get_text(page, field)
        if value:
            metadata[field] = value
    tags = get_multi_select(page, "Tags")
    if tags:
        metadata["Tags"] = tags
    return metadata


def data_root() -> Path:
    return Path(require_env("PAPER_READING_DATA_ROOT")).expanduser().resolve()


def paper_dir_for(page: dict[str, Any]) -> Path:
    return data_root() / "papers" / slugify(paper_key(page))


def normalized_notion_page_id(value: str) -> str:
    return re.sub(r"[^0-9a-f]", "", (value or "").lower())


def looks_like_notion_page_id(value: str) -> bool:
    normalized = normalized_notion_page_id(value)
    return len(normalized) == 32 and bool(re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F-]{36}", (value or "").strip()))


def same_notion_page_id(left: str, right: str) -> bool:
    normalized_left = normalized_notion_page_id(left)
    normalized_right = normalized_notion_page_id(right)
    return len(normalized_left) == 32 and normalized_left == normalized_right


def show_url_variants(value: str) -> list[str]:
    raw = (value or "").strip()
    variants = [raw] if raw else []
    normalized_issue_url = normalize_github_issue_url(raw)
    if normalized_issue_url and normalized_issue_url not in variants:
        variants.append(normalized_issue_url)
    for candidate in list(variants):
        without_trailing_slash = candidate.rstrip("/")
        if without_trailing_slash and without_trailing_slash not in variants:
            variants.append(without_trailing_slash)
        if candidate and not candidate.endswith("/"):
            with_trailing_slash = candidate + "/"
            if with_trailing_slash not in variants:
                variants.append(with_trailing_slash)
    return variants


def show_lookup_filter(paper_id: str) -> dict[str, Any]:
    filters: list[dict[str, Any]] = [
        {"property": "Paper Key", "rich_text": {"equals": paper_id}},
    ]
    for value in show_url_variants(paper_id):
        filters.extend(
            [
                {"property": "Source URL", "url": {"equals": value}},
                {"property": "GitHub Issue URL", "url": {"equals": value}},
            ]
        )
    return {"or": filters}


def show_match_reason(page: dict[str, Any], paper_id: str) -> str:
    if same_notion_page_id(page.get("id", ""), paper_id):
        return "Notion page id"
    if get_text(page, "Paper Key") == paper_id:
        return "Paper Key"
    if get_text(page, "Source URL") in show_url_variants(paper_id):
        return "Source URL"
    if normalize_github_issue_url(get_text(page, "GitHub Issue URL")) == normalize_github_issue_url(paper_id):
        return "GitHub Issue URL"
    return ""


def find_page_for_show(paper_id: str) -> tuple[dict[str, Any] | None, str]:
    if looks_like_notion_page_id(paper_id):
        try:
            page = notion_request("GET", f"/pages/{paper_id}")
        except PaperWorkerError as exc:
            detail = str(exc)
            if not (detail.startswith("Notion API error 400") or detail.startswith("Notion API error 404")):
                raise
            page = None
        if isinstance(page, dict) and page.get("object") == "page":
            return page, "Notion page id"

    pages = query_database(show_lookup_filter(paper_id), page_size=10, max_results=10)
    matches = [(page, show_match_reason(page, paper_id)) for page in pages]
    matches = [(page, reason) for page, reason in matches if reason]
    if not matches:
        return None, ""
    if len(matches) > 1:
        ids = ", ".join(page.get("id", "(missing id)") for page, _ in matches)
        raise PaperWorkerError(f"Multiple Notion pages matched {paper_id!r}: {ids}")
    return matches[0]


def local_folder_for_show(page: dict[str, Any]) -> tuple[Path | None, str]:
    local_folder = get_text(page, "Local Folder")
    if local_folder:
        return Path(local_folder).expanduser(), "Local Folder"
    try:
        return paper_dir_for(page), "expected from PAPER_READING_DATA_ROOT"
    except PaperWorkerError:
        return None, "Local Folder is empty and PAPER_READING_DATA_ROOT is not set"


def local_folder_for_processing(page: dict[str, Any]) -> Path:
    local_folder = get_text(page, "Local Folder")
    if local_folder:
        return Path(local_folder).expanduser()
    return paper_dir_for(page)


def local_artifact_statuses(paper_dir: Path) -> list[tuple[str, str]]:
    checks = [
        ("metadata.json", paper_dir / "metadata.json", "file"),
        ("paper.pdf", paper_dir / "paper.pdf", "file"),
        ("extracted.txt", paper_dir / "extracted.txt", "file"),
        ("summary.ja.md", paper_dir / "summary.ja.md", "file"),
        ("translations/", paper_dir / "translations", "dir"),
    ]
    statuses = []
    for label, path, kind in checks:
        exists = path.is_dir() if kind == "dir" else path.is_file()
        statuses.append((label, "exists" if exists else "missing"))
    return statuses


def update_page(page_id: str, properties: dict[str, Any]) -> None:
    notion_request("PATCH", f"/pages/{page_id}", {"properties": properties})


def create_page(properties: dict[str, Any], content: str = "") -> dict[str, Any]:
    database_id = require_env("NOTION_PAPER_DATABASE_ID")
    payload: dict[str, Any] = {
        "parent": {"database_id": database_id},
        "properties": properties,
    }
    if content:
        payload["children"] = [
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"type": "text", "text": {"content": content[:2000]}}],
                },
            }
        ]
    return notion_request("POST", "/pages", payload)


def download_pdf(pdf_url: str, destination: Path) -> None:
    req = urllib.request.Request(pdf_url)
    req.add_header("User-Agent", "paper-worker/0.1")
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            content_type = res.headers.get("Content-Type", "")
            data = res.read()
    except urllib.error.URLError as exc:
        raise PaperWorkerError(f"PDF download failed: {exc}") from exc

    if not data:
        raise PaperWorkerError("PDF download returned an empty response")
    if "pdf" not in content_type.lower() and not pdf_url.lower().endswith(".pdf"):
        # Some OA endpoints omit content-type, so this is a warning-level check.
        print(f"warning: response content-type is {content_type!r}", file=sys.stderr)
    destination.write_bytes(data)


def extract_text_with_pypdf(pdf_path: Path) -> str:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(pdf_path))
        parts = []
        for index, page in enumerate(reader.pages, start=1):
            try:
                text = page.extract_text() or ""
            except Exception as exc:
                raise PaperWorkerError(f"pypdf failed on page {index}: {exc}") from exc
            if text.strip():
                parts.append(text.strip())
    except PaperWorkerError:
        raise
    except Exception as exc:
        raise PaperWorkerError(f"pypdf failed to read PDF: {exc}") from exc

    text = "\n\n".join(parts).strip()
    if not text:
        raise PaperWorkerError("pypdf extracted no text from PDF")
    return text + "\n"


def extract_text_with_pdftotext(pdf_path: Path) -> str:
    executable = shutil.which("pdftotext")
    if not executable:
        raise PaperWorkerError("pdftotext is not installed or not on PATH")

    completed = subprocess.run(
        [executable, "-layout", str(pdf_path), "-"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise PaperWorkerError(f"pdftotext failed with exit code {completed.returncode}: {detail}")

    text = completed.stdout.strip()
    if not text:
        raise PaperWorkerError("pdftotext extracted no text from PDF")
    return text + "\n"


def extract_pdf_text(pdf_path: Path) -> str:
    errors = []
    if importlib.util.find_spec("pypdf") is not None:
        try:
            return extract_text_with_pypdf(pdf_path)
        except PaperWorkerError as exc:
            errors.append(str(exc))
    else:
        errors.append("pypdf is not installed")

    if shutil.which("pdftotext"):
        try:
            return extract_text_with_pdftotext(pdf_path)
        except PaperWorkerError as exc:
            errors.append(str(exc))
    else:
        errors.append("pdftotext is not installed or not on PATH")

    detail = "; ".join(error for error in errors if error)
    raise PaperPreparationFailure(
        f"PDF text extraction failed for {pdf_path.name}: {detail}",
        ["pdf_text_extract_failed", "needs_manual_check"],
    )


def write_summary_stub(page: dict[str, Any], paper_dir: Path) -> Path:
    summary_path = paper_dir / "summary.ja.md"
    if summary_path.exists():
        return summary_path

    title = get_title(page) or paper_key(page)
    todo = "TODO: extracted.txt \u3092\u3082\u3068\u306b\u65e5\u672c\u8a9e\u6982\u8981\u3092\u751f\u6210\u3059\u308b\u3002"
    summary_path.write_text(
        "\n".join(
            [
                f"# {title}",
                "",
                todo,
                "",
                "## Regeneration Policy",
                "",
                "- Refresh extracted.txt by re-running PDF text extraction from paper.pdf.",
                "- Do not overwrite summary.ja.md when it already exists.",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return summary_path


def prepare_text_artifacts(page: dict[str, Any], paper_dir: Path, pdf_path: Path) -> None:
    extracted_path = paper_dir / "extracted.txt"
    try:
        extracted_path.write_text(extract_pdf_text(pdf_path), encoding="utf-8")
        write_summary_stub(page, paper_dir)
    except PaperPreparationFailure:
        raise
    except Exception as exc:
        raise PaperPreparationFailure(
            f"PDF text artifact generation failed: {exc}",
            ["pdf_text_extract_failed", "needs_manual_check"],
        ) from exc


def write_initial_files(page: dict[str, Any], paper_dir: Path) -> None:
    paper_dir.mkdir(parents=True, exist_ok=True)
    metadata_path = paper_dir / "metadata.json"
    notes_path = paper_dir / "notes.md"

    metadata = page_metadata(page)
    metadata["paper_key"] = paper_key(page)
    metadata["prepared_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if not notes_path.exists():
        title = metadata.get("title") or paper_key(page)
        notes_path.write_text(f"# {title}\n\n## Notes\n\n", encoding="utf-8")


def prepare_page(page: dict[str, Any], dry_run: bool = False, skip_download: bool = False) -> str:
    page_id = page["id"]
    title = get_title(page) or page_id
    target_dir = paper_dir_for(page)
    pdf_url = get_text(page, "PDF URL")

    if dry_run:
        return f"would prepare: {title} -> {target_dir}"

    update_page(
        page_id,
        {
            "Status": status_value("Preparing", page),
            "Local Folder": rich_text(str(target_dir)),
            "Last Processed": date_value(dt.datetime.now(dt.timezone.utc)),
        },
    )

    try:
        write_initial_files(page, target_dir)
        pdf_path = target_dir / "paper.pdf"
        if not pdf_url and not pdf_path.exists():
            update_page(
                page_id,
                {
                    "Status": status_value("Ready to read", page),
                    "Local Folder": rich_text(str(target_dir)),
                    "Process Tags": multi_select(["pdf_missing", "needs_manual_check"]),
                    "Error Message": rich_text(""),
                    "Last Processed": date_value(dt.datetime.now(dt.timezone.utc)),
                },
            )
            return f"prepared without PDF: {title} -> {target_dir}"

        if skip_download and not pdf_path.exists():
            update_page(
                page_id,
                {
                    "Status": status_value("Want to read", page),
                    "Local Folder": rich_text(str(target_dir)),
                    "Process Tags": multi_select(["pdf_download_skipped"]),
                    "Error Message": rich_text(""),
                    "Last Processed": date_value(dt.datetime.now(dt.timezone.utc)),
                },
            )
            return f"prepared without downloaded PDF: {title} -> {target_dir}"

        if not skip_download and not pdf_path.exists():
            download_pdf(pdf_url, pdf_path)

        prepare_text_artifacts(page, target_dir, pdf_path)

        update_page(
            page_id,
            {
                "Status": status_value("Ready to read", page),
                "Local Folder": rich_text(str(target_dir)),
                "Process Tags": multi_select([]),
                "Error Message": rich_text(""),
                "Last Processed": date_value(dt.datetime.now(dt.timezone.utc)),
            },
        )
        return f"prepared: {title} -> {target_dir}"
    except Exception as exc:
        process_tags = getattr(exc, "process_tags", None)
        if not process_tags:
            tag = "pdf_missing" if not pdf_url else "pdf_download_failed"
            process_tags = [tag, "needs_manual_check"]
        update_page(
            page_id,
            {
                "Status": status_value("Error", page),
                "Local Folder": rich_text(str(target_dir)),
                "Process Tags": multi_select(process_tags),
                "Error Message": rich_text(str(exc)),
                "Last Processed": date_value(dt.datetime.now(dt.timezone.utc)),
            },
        )
        raise


def command_prepare(args: argparse.Namespace) -> int:
    pages = query_database(
        status_filter("Want to read"),
        page_size=min(args.limit, 100),
        max_results=args.limit,
    )
    if not pages:
        print("No papers with Status = Want to read.")
        return 0
    failures = 0
    for page in pages[: args.limit]:
        try:
            print(prepare_page(page, dry_run=args.dry_run, skip_download=args.skip_download))
        except Exception as exc:
            print(f"failed: {get_title(page) or page['id']}: {exc}", file=sys.stderr)
            failures += 1
            if not args.keep_going:
                return 1
    return 1 if failures else 0


def retry_reason(page: dict[str, Any]) -> str:
    tags = get_multi_select(page, "Process Tags")
    if tags:
        return ", ".join(tags)
    return "no process tags"


def command_retry(args: argparse.Namespace) -> int:
    pages = query_database(
        status_filter("Error"),
        page_size=min(args.limit, 100),
        max_results=args.limit,
    )
    if not pages:
        print("No papers with Status = Error.")
        return 0

    failures = 0
    for page in pages[: args.limit]:
        title = get_title(page) or page["id"]
        if args.dry_run:
            print(f"would retry: {title} ({retry_reason(page)})")
            continue
        try:
            print(prepare_page(page, dry_run=False, skip_download=args.skip_download))
        except Exception as exc:
            print(f"failed: {title}: {exc}", file=sys.stderr)
            failures += 1
            if not args.keep_going:
                return 1
    return 1 if failures else 0


def chunk_text(text: str, chunk_size: int) -> list[str]:
    if chunk_size <= 0:
        raise PaperWorkerError("chunk size must be greater than zero")
    stripped = text.strip()
    if not stripped:
        raise PaperTranslationFailure("extracted text is empty")

    paragraphs = re.split(r"\n{2,}", stripped)
    chunks: list[str] = []
    current = ""
    for paragraph in paragraphs:
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) > chunk_size:
            if current:
                chunks.append(current)
                current = ""
            for start in range(0, len(paragraph), chunk_size):
                chunks.append(paragraph[start : start + chunk_size])
            continue
        candidate = paragraph if not current else current + "\n\n" + paragraph
        if len(candidate) <= chunk_size:
            current = candidate
        else:
            chunks.append(current)
            current = paragraph
    if current:
        chunks.append(current)
    return chunks


def translate_chunk(text: str, backend: str, translator_command: str, index: int, total: int) -> str:
    if backend == "passthrough":
        return text
    if backend != "command":
        raise PaperTranslationFailure(f"Unsupported translation backend: {backend}")

    command_text = translator_command or os.environ.get("PAPER_TRANSLATION_COMMAND", "")
    if not command_text.strip():
        raise PaperTranslationFailure("translation command is required for --backend command")
    command = shlex.split(command_text)
    if not command:
        raise PaperTranslationFailure("translation command is required for --backend command")

    env = {
        **os.environ,
        "PAPER_TRANSLATION_CHUNK_INDEX": str(index),
        "PAPER_TRANSLATION_CHUNK_TOTAL": str(total),
    }
    try:
        completed = subprocess.run(
            command,
            input=text,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise PaperTranslationFailure(f"translation command timed out on chunk {index}") from exc

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise PaperTranslationFailure(
            f"translation command failed on chunk {index} with exit code {completed.returncode}: {detail}"
        )
    translated = completed.stdout.strip()
    if not translated:
        raise PaperTranslationFailure(f"translation command returned empty output on chunk {index}")
    return translated


def chunk_markdown(index: int, total: int, source: str, translated: str) -> str:
    return "\n".join(
        [
            f"# Chunk {index} / {total}",
            "",
            "## Original",
            "",
            source.strip(),
            "",
            "## Translation",
            "",
            translated.strip(),
            "",
        ]
    )


def parallel_markdown(title: str, source_path: Path, backend: str, chunks: list[tuple[str, str]]) -> str:
    lines = [
        f"# {title}",
        "",
        "## Metadata",
        "",
        f"- Source: `{source_path.name}`",
        f"- Backend: `{backend}`",
        f"- Chunks: {len(chunks)}",
        "",
        "## Parallel Translation",
        "",
    ]
    for index, (source, translated) in enumerate(chunks, start=1):
        lines.extend(
            [
                f"### Chunk {index}",
                "",
                "#### Original",
                "",
                source.strip(),
                "",
                "#### Translation",
                "",
                translated.strip(),
                "",
            ]
        )
    return "\n".join(lines)


def write_translation_outputs(
    translations_dir: Path,
    title: str,
    source_path: Path,
    backend: str,
    chunks: list[tuple[str, str]],
    overwrite: bool,
) -> Path:
    parallel_path = translations_dir / "parallel.md"
    chunks_dir = translations_dir / "chunks"
    if parallel_path.exists() and not overwrite:
        raise PaperTranslationFailure(f"translation output already exists: {parallel_path}")

    translations_dir.mkdir(parents=True, exist_ok=True)
    chunks_dir.mkdir(parents=True, exist_ok=True)
    for stale_chunk in chunks_dir.glob("chunk-*.md"):
        stale_chunk.unlink()

    total = len(chunks)
    for index, (source, translated) in enumerate(chunks, start=1):
        chunk_path = chunks_dir / f"chunk-{index:04d}.md"
        chunk_path.write_text(chunk_markdown(index, total, source, translated), encoding="utf-8")
    parallel_path.write_text(parallel_markdown(title, source_path, backend, chunks), encoding="utf-8")
    return parallel_path


def translate_page(
    page: dict[str, Any],
    dry_run: bool = False,
    backend: str = "command",
    translator_command: str = "",
    chunk_size: int = 6000,
    overwrite: bool = False,
    input_path: Path | None = None,
) -> str:
    page_id = page["id"]
    title = get_title(page) or page_id
    target_dir = local_folder_for_processing(page)
    source_path = input_path.expanduser() if input_path is not None else target_dir / "extracted.txt"
    translations_dir = target_dir / "translations"
    parallel_path = translations_dir / "parallel.md"

    if dry_run:
        return f"would translate: {title} {source_path} -> {parallel_path}"

    try:
        if not source_path.is_file():
            raise PaperTranslationFailure(f"extracted text not found: {source_path}")
        if parallel_path.exists() and not overwrite:
            raise PaperTranslationFailure(f"translation output already exists: {parallel_path}")
        source_text = source_path.read_text(encoding="utf-8")
        source_chunks = chunk_text(source_text, chunk_size)
        translated_chunks = [
            (chunk, translate_chunk(chunk, backend, translator_command, index, len(source_chunks)))
            for index, chunk in enumerate(source_chunks, start=1)
        ]
        output_path = write_translation_outputs(
            translations_dir,
            title,
            source_path,
            backend,
            translated_chunks,
            overwrite=overwrite,
        )
        update_page(
            page_id,
            {
                "Status": status_value("Ready to read", page),
                "Local Folder": rich_text(str(target_dir)),
                "Process Tags": multi_select([]),
                "Error Message": rich_text(""),
                "Last Processed": date_value(dt.datetime.now(dt.timezone.utc)),
            },
        )
        return f"translated: {title} -> {output_path}"
    except Exception as exc:
        process_tags = getattr(exc, "process_tags", ["translation_failed", "needs_manual_check"])
        update_page(
            page_id,
            {
                "Status": status_value("Error", page),
                "Local Folder": rich_text(str(target_dir)),
                "Process Tags": multi_select(process_tags),
                "Error Message": rich_text(str(exc)),
                "Last Processed": date_value(dt.datetime.now(dt.timezone.utc)),
            },
        )
        raise


def command_translate(args: argparse.Namespace) -> int:
    if args.paper_id:
        page, _ = find_page_for_show(args.paper_id)
        pages = [] if page is None else [page]
    else:
        pages = query_database(
            status_filter("Ready to read"),
            page_size=min(args.limit, 100),
            max_results=args.limit,
        )
    if not pages:
        print("No papers to translate.")
        return 0

    failures = 0
    for page in pages[: args.limit]:
        try:
            print(
                translate_page(
                    page,
                    dry_run=args.dry_run,
                    backend=args.backend,
                    translator_command=args.translator_command,
                    chunk_size=args.chunk_size,
                    overwrite=args.overwrite,
                    input_path=Path(args.input) if args.input else None,
                )
            )
        except Exception as exc:
            print(f"failed: {get_title(page) or page['id']}: {exc}", file=sys.stderr)
            failures += 1
            if not args.keep_going:
                return 1
    return 1 if failures else 0


def command_status(args: argparse.Namespace) -> int:
    page_size = 100 if args.limit is None else min(args.limit, 100)
    pages = query_database(page_size=page_size, max_results=args.limit)
    if not pages:
        print("No papers found.")
        return 0
    counts: dict[str, int] = {}
    for page in pages:
        status = get_text(page, "Status") or "(empty)"
        counts[status] = counts.get(status, 0) + 1
    for status in sorted(counts):
        print(f"{status}: {counts[status]}")
    return 0


SHOW_PROPERTIES = [
    "Title",
    "Status",
    "Paper Key",
    "DOI",
    "arXiv ID",
    "Source URL",
    "PDF URL",
    "GitHub Issue URL",
    "Local Folder",
    "Process Tags",
    "Error Message",
]


def command_show(args: argparse.Namespace) -> int:
    page, matched_by = find_page_for_show(args.paper_id)
    if page is None:
        print(f"No paper found for {args.paper_id!r}.", file=sys.stderr)
        return 1

    print("Notion")
    print(f"  Page ID: {page.get('id', '')}")
    print(f"  Matched By: {matched_by}")
    for name in SHOW_PROPERTIES:
        value = get_title(page) if name == "Title" else format_property_value(page, name)
        print(f"  {name}: {value or '(empty)'}")

    paper_dir, folder_source = local_folder_for_show(page)
    print("Local Files")
    if paper_dir is None:
        print(f"  Folder: unavailable ({folder_source})")
        return 0
    print(f"  Folder: {paper_dir} ({folder_source})")
    for label, status in local_artifact_statuses(paper_dir):
        print(f"  {label}: {status}")
    return 0


FIELD_RE = re.compile(r"^- \*\*(?P<key>[^:*]+?)\s*(?::\*\*|\*\*:)\s*(?P<value>.*)$")


def parse_issue_body(body: str) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    lines = body.splitlines()
    english_title = ""
    summary_lines: list[str] = []
    in_summary = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## ") and not english_title and stripped != "## 概要":
            english_title = stripped[3:].strip()
            continue
        if stripped == "## 概要":
            in_summary = True
            continue
        if in_summary:
            if stripped.startswith(">") or stripped == "---" or stripped.startswith("## "):
                in_summary = False
            elif stripped:
                summary_lines.append(stripped)

        match = FIELD_RE.match(stripped)
        if match:
            key = match.group("key").strip()
            value = match.group("value").strip()
            meta[key] = value

    if english_title:
        meta["English Title"] = english_title
    if summary_lines:
        meta["Summary JA"] = "\n".join(summary_lines).strip()
    return meta


def first_url(value: str) -> str:
    match = re.search(r"https?://\S+", value or "", flags=re.I)
    if not match:
        return ""
    url = match.group(0)
    if match.start() > 0 and value[match.start() - 1] == "<" and ">" in url:
        return url.split(">", 1)[0]
    url = url.rstrip(".,")
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1]
    return url


def strip_unbalanced_trailing_delimiters(value: str) -> str:
    value = value.rstrip(".,")
    pairs = {"(": ")", "<": ">", "[": "]"}
    changed = True
    while changed and value:
        changed = False
        for opening, closing in pairs.items():
            if value.endswith(closing) and value.count(closing) > value.count(opening):
                value = value[:-1]
                changed = True
                break
    return value


def normalize_year(value: str) -> int | None:
    match = re.search(r"\d{4}", value or "")
    return int(match.group(0)) if match else None


def extract_doi(*values: str) -> str:
    joined = " ".join(v or "" for v in values)
    match = re.search(r"10\.\d{4,9}/[^\s\"']+", joined, flags=re.I)
    return strip_unbalanced_trailing_delimiters(match.group(0)) if match else ""


def extract_arxiv(*values: str) -> str:
    joined = " ".join(v or "" for v in values)
    modern_id = r"\d{4}\.\d{4,5}"
    legacy_archive = (
        r"astro-ph|cond-mat|gr-qc|hep-ex|hep-lat|hep-ph|hep-th|math-ph|nlin|"
        r"nucl-ex|nucl-th|physics|quant-ph|cs|math|q-bio|q-fin|stat"
    )
    legacy_id = rf"(?:{legacy_archive})(?:\.[A-Za-z-]+)?/\d{{7}}"

    match = re.search(rf"arxiv\.org/(?:abs|pdf)/({modern_id}|{legacy_id})(?:v\d+)?", joined, flags=re.I)
    if match:
        return match.group(1)
    match = re.search(rf"\barxiv\s*:\s*({modern_id})(?:v\d+)?\b", joined, flags=re.I)
    if match:
        return match.group(1)
    match = re.search(rf"(?<![/\w.-])({legacy_id})(?:v\d+)?\b", joined, flags=re.I)
    return match.group(1) if match else ""


def pdf_url_from(source_url: str, oa_url: str) -> str:
    for url in [oa_url, source_url]:
        if not url or url == "N/A":
            continue
        lower = url.lower()
        if lower.endswith(".pdf") or "/pdf" in lower or "arxiv.org/pdf/" in lower:
            return url
    return ""


def paper_key_from_issue(repo: str, issue: dict[str, Any], meta: dict[str, Any]) -> str:
    source_url = first_url(meta.get("Source URL", ""))
    oa_url = first_url(meta.get("OA URL", ""))
    doi = extract_doi(source_url, oa_url)
    arxiv = extract_arxiv(source_url, oa_url)
    if doi:
        return "doi-" + slugify(doi)
    if arxiv:
        return "arxiv-" + slugify(arxiv)
    return f"github-{slugify(repo)}-issue-{issue['number']}"


def issue_to_properties(repo: str, issue: dict[str, Any]) -> dict[str, Any]:
    body = issue.get("body") or ""
    meta = parse_issue_body(body)
    source_url = first_url(meta.get("Source URL", ""))
    oa_url = first_url(meta.get("OA URL", ""))
    labels = [label["name"] for label in issue.get("labels", [])]
    year = normalize_year(meta.get("Year", ""))
    doi = extract_doi(source_url, oa_url)
    arxiv = extract_arxiv(source_url, oa_url)
    status = "Read" if issue.get("state") == "closed" else "Inbox"
    oa_status = meta.get("OA Status", "") or "unknown"
    if oa_status not in {"gold", "green", "bronze", "hybrid", "closed"}:
        oa_status = "unknown"

    properties: dict[str, Any] = {
        "Title": title_value(issue.get("title") or meta.get("English Title") or f"Issue {issue['number']}"),
        "Status": status_value(status),
        "GitHub Issue Number": number_value(issue["number"]),
        "GitHub Issue URL": url_value(issue.get("html_url", "")),
        "Original Issue State": select((issue.get("state") or "").upper()),
        "Paper Key": rich_text(paper_key_from_issue(repo, issue, meta)),
        "Authors": rich_text(meta.get("Authors", "")),
        "Venue": rich_text(meta.get("Venue", "")),
        "Source": rich_text(meta.get("Label", "github-issues")),
        "Source URL": url_value(source_url),
        "PDF URL": url_value(pdf_url_from(source_url, oa_url)),
        "Short Summary JA": rich_text(meta.get("Summary JA", "")),
        "Reason": rich_text(f"Imported from GitHub issue {repo}#{issue['number']}"),
        "Tags": multi_select(labels[:20]),
        "OA Status": select(oa_status),
    }
    if year is not None:
        properties["Year"] = number_value(year)
    if doi:
        properties["DOI"] = rich_text(doi)
    if arxiv:
        properties["arXiv ID"] = rich_text(arxiv)
    return properties


def normalize_collect_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def normalize_collect_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [normalize_collect_string(item) for item in value if normalize_collect_string(item)]
    text = normalize_collect_string(value)
    if "," in text:
        return [item.strip() for item in text.split(",") if item.strip()]
    return [text] if text else []


def validate_select_option_name(value: str, field_name: str) -> None:
    if "," in value:
        raise PaperWorkerError(f"{field_name} must not contain commas: {value}")


def normalize_url_scheme_and_host(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if not parsed.scheme or not parsed.netloc:
        return value
    return urllib.parse.urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            parsed.query,
            parsed.fragment,
        )
    )


def normalize_collect_source_url(value: Any) -> str:
    raw_text = normalize_collect_string(value)
    text = first_url(raw_text)
    return normalize_url_scheme_and_host(text) if text else ""


def normalize_collect_doi(value: Any, *fallback_values: str) -> str:
    return extract_doi(normalize_collect_string(value), *fallback_values)


def normalize_collect_arxiv_id(value: Any, *fallback_values: str) -> str:
    text = normalize_collect_string(value)
    arxiv = extract_arxiv(text, *fallback_values)
    if arxiv:
        return arxiv
    match = re.fullmatch(r"(\d{4}\.\d{4,5})(?:v\d+)?", text, flags=re.I)
    return match.group(1) if match else ""


def load_collect_input(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PaperWorkerError(f"Could not read collect input: {path}") from exc
    except json.JSONDecodeError as exc:
        raise PaperWorkerError(f"Collect input must be JSON: {exc}") from exc

    if isinstance(data, dict):
        items = [data]
    elif isinstance(data, list):
        items = data
    else:
        raise PaperWorkerError("Collect input must be an object or an array of objects")

    records: list[dict[str, Any]] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise PaperWorkerError(f"Collect item #{index} must be an object")
        title = normalize_collect_string(item.get("title"))
        if not title:
            raise PaperWorkerError(f"Collect item #{index} is missing required field: title")
        records.append(item)
    return records


def collect_record(raw: dict[str, Any]) -> dict[str, Any]:
    title = normalize_collect_string(raw.get("title"))
    source_url = normalize_collect_source_url(raw.get("source_url"))
    if not source_url:
        source_url = normalize_collect_source_url(raw.get("url"))
    pdf_url = first_url(normalize_collect_string(raw.get("pdf_url")))
    doi = normalize_collect_doi(raw.get("doi"), source_url, pdf_url)
    arxiv = normalize_collect_arxiv_id(raw.get("arxiv_id"), source_url, pdf_url)

    record: dict[str, Any] = {
        "title": title,
        "source_url": source_url,
        "pdf_url": pdf_url,
        "doi": doi,
        "arxiv_id": arxiv,
        "authors": ", ".join(normalize_collect_list(raw.get("authors"))),
        "year": normalize_year(normalize_collect_string(raw.get("year"))),
        "venue": normalize_collect_string(raw.get("venue")),
        "summary_ja": normalize_collect_string(raw.get("summary_ja")),
        "reason": normalize_collect_string(raw.get("reason")),
        "relevance_note": normalize_collect_string(raw.get("relevance_note")),
        "priority": normalize_collect_string(raw.get("priority")),
        "tags": normalize_collect_list(raw.get("tags"))[:20],
        "source": normalize_collect_string(raw.get("source")),
    }
    record["paper_key"] = collect_paper_key(record)
    return record


def collect_paper_key(record: dict[str, Any]) -> str:
    if record.get("doi"):
        return "doi-" + slugify(record["doi"])
    if record.get("arxiv_id"):
        return "arxiv-" + slugify(record["arxiv_id"])
    if record.get("source_url"):
        source_url_key = normalize_source_url_duplicate_value(record["source_url"])
        url_hash = hashlib.sha1(source_url_key.encode("utf-8")).hexdigest()[:8]
        return f"url-{slugify(source_url_key)}-{url_hash}"
    title = record["title"]
    title_slug = slugify(title)
    if title_slug == "paper" and normalize_collect_string(title).lower() != "paper":
        title_hash = hashlib.sha1(title.encode("utf-8")).hexdigest()[:8]
        return f"title-{title_slug}-{title_hash}"
    return "title-" + title_slug


def collect_record_to_properties(record: dict[str, Any]) -> dict[str, Any]:
    if record.get("priority"):
        validate_select_option_name(record["priority"], "priority")
    for tag in record.get("tags", []):
        validate_select_option_name(tag, "tags")

    properties: dict[str, Any] = {
        "Title": title_value(record["title"]),
        "Status": status_value("Inbox"),
        "Paper Key": rich_text(record["paper_key"]),
    }
    optional_rich_text_fields = {
        "DOI": "doi",
        "arXiv ID": "arxiv_id",
        "Authors": "authors",
        "Venue": "venue",
        "Short Summary JA": "summary_ja",
        "Reason": "reason",
        "Relevance Note": "relevance_note",
        "Source": "source",
    }
    for property_name, record_key in optional_rich_text_fields.items():
        value = record.get(record_key)
        if value:
            properties[property_name] = rich_text(value)
    if record.get("source_url"):
        properties["Source URL"] = url_value(record["source_url"])
    if record.get("pdf_url"):
        properties["PDF URL"] = url_value(record["pdf_url"])
    if record.get("year") is not None:
        properties["Year"] = number_value(record["year"])
    if record.get("priority"):
        properties["Priority"] = select(record["priority"])
    if record.get("tags"):
        properties["Tags"] = multi_select(record["tags"])
    return properties


def normalize_duplicate_value(value: str, *, case_sensitive: bool = False) -> str:
    normalized = re.sub(r"\s+", " ", (value or "").strip())
    return normalized if case_sensitive else normalized.lower()


def normalize_source_url_duplicate_value(value: str) -> str:
    normalized = normalize_duplicate_value(value, case_sensitive=True)
    return normalize_url_scheme_and_host(normalized)


def collect_duplicate_keys(record: dict[str, Any]) -> list[tuple[str, str]]:
    candidates = [
        ("DOI", record.get("doi", "")),
        ("arXiv ID", record.get("arxiv_id", "")),
        ("Source URL", record.get("source_url", "")),
        ("Paper Key", record.get("paper_key", "")),
        ("Title", record.get("title", "")),
    ]
    keys: list[tuple[str, str]] = []
    for label, value in candidates:
        if label == "Source URL":
            normalized = normalize_source_url_duplicate_value(value)
        else:
            normalized = normalize_duplicate_value(value)
        if normalized:
            keys.append((label, f"{label}:{normalized}"))
    return keys


def collect_page_duplicate_keys(page: dict[str, Any]) -> list[tuple[str, str]]:
    source_url = normalize_collect_source_url(get_text(page, "Source URL"))
    pdf_url = get_text(page, "PDF URL")
    record = {
        "doi": normalize_collect_doi(get_text(page, "DOI"), source_url, pdf_url),
        "arxiv_id": normalize_collect_arxiv_id(get_text(page, "arXiv ID"), source_url, pdf_url),
        "source_url": source_url,
        "paper_key": get_text(page, "Paper Key"),
        "title": get_title(page),
    }
    return collect_duplicate_keys(record)


def collect_duplicate_index() -> dict[str, dict[str, Any]]:
    pages = query_database(page_size=100)
    index: dict[str, dict[str, Any]] = {}
    for page in pages:
        for _, key in collect_page_duplicate_keys(page):
            index.setdefault(key, page)
    return index


def collect_duplicate_reason(record: dict[str, Any], index: dict[str, dict[str, Any]]) -> str:
    for label, key in collect_duplicate_keys(record):
        if key in index:
            return label
    return ""


def add_collect_record_to_index(
    index: dict[str, dict[str, Any]],
    record: dict[str, Any],
    page: dict[str, Any] | None = None,
) -> None:
    marker = page or {"id": f"collect:{record['paper_key']}", "properties": {}}
    for _, key in collect_duplicate_keys(record):
        index.setdefault(key, marker)


def command_collect(args: argparse.Namespace) -> int:
    raw_items = load_collect_input(Path(args.input))
    index = collect_duplicate_index()
    created = 0
    skipped = 0

    for raw_item in raw_items:
        record = collect_record(raw_item)
        duplicate_reason = collect_duplicate_reason(record, index)
        if duplicate_reason:
            print(f"skipped duplicate ({duplicate_reason}): {record['title']}")
            skipped += 1
            continue

        properties = collect_record_to_properties(record)
        if args.dry_run:
            print(f"would collect: {record['title']} [{record['paper_key']}]")
        else:
            create_page(properties)
            print(f"collected: {record['title']} [{record['paper_key']}]")
        add_collect_record_to_index(index, record)
        created += 1

    action = "would_create" if args.dry_run else "created"
    print(f"done: {action}={created} skipped={skipped}")
    return 0


def github_issues(repo: str, limit: int) -> list[dict[str, Any]]:
    encoded_repo = urllib.parse.quote(repo, safe="/")
    issues: list[dict[str, Any]] = []
    page = 1
    while len(issues) < limit:
        batch = github_request(f"/repos/{encoded_repo}/issues?state=all&per_page=100&page={page}")
        if not batch:
            break
        for issue in batch:
            if "pull_request" in issue:
                continue
            issues.append(issue)
            if len(issues) >= limit:
                break
        page += 1
    return issues


def command_import_github_issues(args: argparse.Namespace) -> int:
    default_repo = default_github_repository()
    repo = args.repo or default_repo
    legacy_number_repo = default_repo if normalize_github_repo(repo) == normalize_github_repo(default_repo) else ""
    issues = github_issues(repo, args.limit)
    indexes = notion_issue_indexes()
    created = 0
    skipped = 0
    backfilled = 0
    ambiguous = 0
    for issue in issues:
        issue_url = normalize_github_issue_url(issue.get("html_url", "") or github_issue_url(repo, issue["number"]))
        page, match_reason = resolve_notion_issue_page(indexes, repo, issue["number"], issue_url, legacy_number_repo)
        if page:
            if match_reason == "number" and issue_url:
                properties = {"GitHub Issue URL": url_value(issue_url)}
                if args.dry_run:
                    print(f"would backfill issue #{issue['number']}: GitHub Issue URL")
                else:
                    update_page(page["id"], properties)
                    print(f"backfilled issue #{issue['number']}: GitHub Issue URL")
                backfilled += 1
            skipped += 1
            continue
        if match_reason in {"ambiguous_number", "duplicate_url"}:
            print(
                f"skipped ambiguous issue #{issue['number']} from {repo} ({match_reason}); check duplicate or missing GitHub Issue URL fields",
                file=sys.stderr,
            )
            ambiguous += 1
            skipped += 1
            continue
        properties = issue_to_properties(repo, issue)
        if args.dry_run:
            print(f"would import #{issue['number']}: {issue['title']}")
            created += 1
            continue
        create_page(properties)
        print(f"imported #{issue['number']}: {issue['title']}")
        created += 1
    action = "would_import" if args.dry_run else "imported"
    print(f"done: {action}={created} skipped={skipped} backfilled={backfilled} ambiguous={ambiguous}")
    return 0


def issue_number_from_project_item(item: dict[str, Any]) -> int | None:
    content = item.get("content")
    if not isinstance(content, dict):
        return None
    number = content.get("number")
    return number if isinstance(number, int) else None


def project_item_issue_url(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, dict):
        url = normalize_github_issue_url(str(content.get("url") or ""))
        if url:
            return url
        repository = str(content.get("repository") or "")
        number = issue_number_from_project_item(item)
        if repository and number is not None:
            return github_issue_url(repository, number)

    repository_url = str(item.get("repository") or "")
    repo = ""
    if repository_url:
        parsed = urllib.parse.urlparse(repository_url)
        parts = [part for part in parsed.path.split("/") if part]
        if parsed.netloc.lower() == "github.com" and len(parts) >= 2:
            repo = f"{parts[0]}/{parts[1]}"
    number = issue_number_from_project_item(item)
    return github_issue_url(repo, number) if repo and number is not None else ""


def project_item_title(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, dict) and content.get("title"):
        return str(content["title"])
    if item.get("title"):
        return str(item["title"])
    number = issue_number_from_project_item(item)
    return f"issue #{number}" if number is not None else "project item"


def notion_pages_by_issue_url() -> dict[str, dict[str, Any]]:
    by_url, _ = notion_issue_indexes()
    return {issue_url: pages[0] for issue_url, pages in by_url.items() if len(pages) == 1}


def github_project_items(owner: str, project_number: int, limit: int) -> list[dict[str, Any]]:
    command = [
        "gh",
        "project",
        "item-list",
        str(project_number),
        "--owner",
        owner,
        "--limit",
        str(limit),
        "--format",
        "json",
    ]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, check=False, encoding="utf-8")
    except FileNotFoundError as exc:
        raise PaperWorkerError("GitHub CLI is not installed or not on PATH") from exc

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        if "project" in detail.lower():
            detail += "\nRun: gh auth refresh -s project"
        raise PaperWorkerError(f"GitHub Project item-list failed: {detail}")

    data = json.loads(completed.stdout)
    items = data.get("items", data if isinstance(data, list) else [])
    if not isinstance(items, list):
        raise PaperWorkerError("Unexpected GitHub Project item-list response")
    return [item for item in items if isinstance(item, dict)]


def project_item_update_properties(
    item: dict[str, Any],
    page: dict[str, Any],
    force_status: bool,
) -> dict[str, Any]:
    properties: dict[str, Any] = {}

    project_status = str(item.get("status") or "").strip()
    target_status = PROJECT_STATUS_MAP.get(project_status.lower())
    current_status = get_text(page, "Status")
    if target_status and target_status != current_status:
        should_preserve = (
            not force_status
            and current_status in LOCAL_WORK_STATUSES
            and target_status in DEMOTING_PROJECT_TARGETS
        )
        if not should_preserve:
            properties["Status"] = status_value(target_status, page)

    project_priority = str(item.get("priority") or "").strip()
    target_priority = PROJECT_PRIORITY_MAP.get(project_priority)
    current_priority = get_text(page, "Priority")
    if target_priority and target_priority != current_priority:
        properties["Priority"] = select(target_priority)

    return properties


def command_sync_github_project(args: argparse.Namespace) -> int:
    owner = args.owner or env_or_default("GITHUB_PROJECT_OWNER", "tomiokario")
    project_number = args.project_number or env_int_or_default("GITHUB_PROJECT_NUMBER", 2)
    items = github_project_items(owner, project_number, args.limit)
    indexes = notion_issue_indexes()
    legacy_number_repo = default_github_repository()
    updated = 0
    skipped = 0
    missing = 0
    ambiguous = 0

    for item in items:
        issue_number = issue_number_from_project_item(item)
        if issue_number is None:
            skipped += 1
            continue

        issue_url = project_item_issue_url(item)
        repo = repo_from_github_issue_url(issue_url)
        page, match_reason = resolve_notion_issue_page(indexes, repo, issue_number, issue_url, legacy_number_repo)
        if not page:
            if match_reason in {"ambiguous_number", "duplicate_url"}:
                ambiguous += 1
                print(
                    f"ambiguous Notion card for issue #{issue_number} ({issue_url}, {match_reason}): {project_item_title(item)}",
                    file=sys.stderr,
                )
                skipped += 1
                continue
            missing += 1
            print(f"missing Notion card for issue #{issue_number} ({issue_url}): {project_item_title(item)}")
            continue

        properties = project_item_update_properties(item, page, args.force_status)
        if match_reason == "number" and issue_url and not normalize_github_issue_url(get_text(page, "GitHub Issue URL")):
            properties["GitHub Issue URL"] = url_value(issue_url)
        if not properties:
            skipped += 1
            continue

        property_names = ", ".join(sorted(properties))
        if args.dry_run:
            print(f"would update issue #{issue_number}: {property_names}")
        else:
            update_page(page["id"], properties)
            print(f"updated issue #{issue_number}: {property_names}")
        updated += 1

    action = "would_update" if args.dry_run else "updated"
    print(f"done: {action}={updated} skipped={skipped} missing={missing} ambiguous={ambiguous}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Paper reading workflow helper")
    parser.add_argument("--env-file", default=".env", help="Path to a local env file")
    subparsers = parser.add_subparsers(dest="command", required=True)

    status = subparsers.add_parser("status", help="Show Notion status counts")
    status.add_argument("--limit", type=int, default=None, help="Limit rows for debugging; default scans all")
    status.set_defaults(func=command_status)

    show = subparsers.add_parser("show", help="Show one paper's Notion and local file status")
    show.add_argument("paper_id", help="Paper Key, Notion page id, Source URL, or GitHub Issue URL")
    show.set_defaults(func=command_show)

    prepare = subparsers.add_parser("prepare", help="Prepare papers marked Want to read")
    prepare.add_argument("--limit", type=int, default=10)
    prepare.add_argument("--dry-run", action="store_true")
    prepare.add_argument("--skip-download", action="store_true")
    prepare.add_argument("--keep-going", action="store_true")
    prepare.set_defaults(func=command_prepare)

    retry = subparsers.add_parser("retry", help="Retry failed paper processing")
    retry.add_argument("--failed", action="store_true", required=True, help="Retry papers with Status = Error")
    retry.add_argument("--limit", type=int, default=10)
    retry.add_argument("--dry-run", action="store_true")
    retry.add_argument("--skip-download", action="store_true")
    retry.add_argument("--keep-going", action="store_true")
    retry.set_defaults(func=command_retry)

    translate = subparsers.add_parser("translate", help="Generate private parallel translation files")
    translate.add_argument("--paper-id", default=None, help="Paper Key, Notion page id, Source URL, or GitHub Issue URL")
    translate.add_argument("--limit", type=int, default=10)
    translate.add_argument("--dry-run", action="store_true")
    translate.add_argument("--keep-going", action="store_true")
    translate.add_argument("--overwrite", action="store_true", help="Replace existing translations/parallel.md and chunks")
    translate.add_argument("--input", default=None, help="Override extracted text path for fixture-scale checks")
    translate.add_argument("--chunk-size", type=int, default=6000)
    translate.add_argument(
        "--backend",
        choices=["passthrough", "command"],
        default="command",
        help="Translation backend; passthrough is only for fixture checks",
    )
    translate.add_argument(
        "--translator-command",
        default="",
        help="External command that receives one source chunk on stdin and writes translated text to stdout",
    )
    translate.set_defaults(func=command_translate)

    collect = subparsers.add_parser("collect", help="Collect candidate papers into Notion Inbox")
    collect.add_argument("--input", required=True, help="Path to a JSON object or array of objects")
    collect.add_argument("--dry-run", action="store_true", help="Print planned creates and duplicate skips")
    collect.set_defaults(func=command_collect)

    import_issues = subparsers.add_parser("import-github-issues", help="Import GitHub issues into Notion")
    import_issues.add_argument("--repo", default=None)
    import_issues.add_argument("--limit", type=int, default=200)
    import_issues.add_argument("--dry-run", action="store_true")
    import_issues.set_defaults(func=command_import_github_issues)

    sync_project = subparsers.add_parser(
        "sync-github-project",
        help="Sync GitHub Projects status and priority into Notion",
    )
    sync_project.add_argument("--owner", default=None)
    sync_project.add_argument(
        "--project-number",
        type=int,
        default=None,
    )
    sync_project.add_argument("--limit", type=int, default=200)
    sync_project.add_argument("--dry-run", action="store_true")
    sync_project.add_argument(
        "--force-status",
        action="store_true",
        help="Overwrite local work statuses such as Ready to read when a project status maps backwards",
    )
    sync_project.set_defaults(func=command_sync_github_project)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    load_dotenv(Path(args.env_file))
    try:
        return args.func(args)
    except PaperWorkerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
