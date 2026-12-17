"""Deterministic policy version registry: parsing, effective windows, arbitration.

Pure functions only. Retrieval calls these after vector search so that version
conflicts are resolved by effective dates, never by the LLM. Legacy chunks
without ``policy_id`` metadata pass through unchanged for backward
compatibility with pre-existing imports.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Optional

REQUIRED_FRONTMATTER_KEYS = ("policy_id", "version", "effective_from", "status")
VALID_STATUSES = {"active", "expired", "draft"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?", re.DOTALL)


class PolicyMetadataError(ValueError):
    """A policy document declares invalid or incomplete version metadata."""


def parse_date(value: str) -> date:
    if not _DATE_RE.match(value):
        raise PolicyMetadataError(f"Invalid date (expect YYYY-MM-DD): {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise PolicyMetadataError(f"Invalid date: {value!r}") from exc


def parse_policy_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split a leading ``---`` metadata block from the document body.

    Only a flat ``key: value`` subset is supported (no nested YAML). Documents
    without a frontmatter block return ``({}, text)`` and follow the legacy
    ``--version`` path in the ETL.
    """
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    meta: dict[str, Any] = {}
    for line in match.group(1).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise PolicyMetadataError(f"Invalid frontmatter line: {line!r}")
        key, _, value = line.partition(":")
        meta[key.strip()] = value.strip()
    for key in REQUIRED_FRONTMATTER_KEYS:
        if not meta.get(key):
            raise PolicyMetadataError(f"Policy frontmatter missing required key: {key}")
    if meta["status"] not in VALID_STATUSES:
        raise PolicyMetadataError(f"Invalid policy status: {meta['status']!r}")
    parse_date(meta["effective_from"])
    if meta.get("effective_to"):
        parse_date(meta["effective_to"])
    else:
        meta["effective_to"] = None
    return meta, text[match.end():]


def split_sections(body: str) -> list[tuple[str, str]]:
    """Split Markdown body into (section_title, section_text) pairs.

    The nearest preceding heading (level 1-3) names each section; text before
    any heading belongs to section ``全文``. Empty sections are dropped.
    """
    sections: list[tuple[str, str]] = []
    title = "全文"
    buffer: list[str] = []
    for line in body.splitlines():
        heading = re.match(r"^#{1,3}\s+(.*)$", line)
        if heading:
            if "".join(buffer).strip():
                sections.append((title, "\n".join(buffer).strip()))
            title = heading.group(1).strip()
            buffer = []
        else:
            buffer.append(line)
    if "".join(buffer).strip():
        sections.append((title, "\n".join(buffer).strip()))
    return sections


def window_active(meta: dict[str, Any], now: datetime) -> bool:
    """A policy is citable only when active and inside its effective window.

    ``effective_to`` is an inclusive end date. Missing window metadata (legacy
    chunks) is treated as active so old imports keep working.
    """
    if meta.get("status", "active") != "active":
        return False
    today = now.date()
    start = meta.get("effective_from")
    if start and parse_date(str(start)) > today:
        return False
    end = meta.get("effective_to")
    if end and parse_date(str(end)) < today:
        return False
    return True


@dataclass
class ArbitrationResult:
    selected: list[Any]
    notes: list[str]
    refused: bool = False


def arbitrate_versions(rows: list[tuple[Any, float]], now: datetime) -> ArbitrationResult:
    """Resolve version conflicts among retrieved chunks deterministically.

    ``rows`` are ``(chunk, distance_score)`` pairs already filtered by the
    similarity threshold, in ascending distance order. Rules:

    1. Legacy chunks (no ``policy_id``) pass through untouched.
    2. Versioned chunks outside their effective window are never cited.
    3. Within one ``policy_id`` only the newest effective version survives;
       superseded or expired siblings produce an explicit "旧版已失效" note.
    4. If every retrieved versioned chunk is inactive and nothing else
       remains, the caller must refuse instead of answering from stale text.
    """
    legacy: list[tuple[Any, float]] = []
    versioned: dict[str, list[tuple[Any, float]]] = {}
    for chunk, score in rows:
        meta = getattr(chunk, "meta_data", None) or {}
        policy_id = meta.get("policy_id")
        if not policy_id:
            legacy.append((chunk, score))
        else:
            versioned.setdefault(policy_id, []).append((chunk, score))

    selected: list[tuple[Any, float]] = list(legacy)
    notes: list[str] = []
    had_versioned = bool(versioned)
    for policy_id, group in versioned.items():
        active = [(chunk, score) for chunk, score in group if window_active(chunk.meta_data, now)]
        inactive = [(chunk, score) for chunk, score in group if not window_active(chunk.meta_data, now)]
        if not active:
            versions = ", ".join(sorted({str(c.meta_data.get("version", "unknown")) for c, _ in inactive}))
            notes.append(f"政策 {policy_id} 检索到的版本（{versions}）均已失效或未生效，不作为回答依据。")
            continue
        # Newest effective_from wins. Ties break on the base version string,
        # then prefer a release over a pre-release suffix (v2 > v2-beta), so
        # the outcome never depends on retrieval order or suffix length.
        def _rank(pair):
            version = str(pair[0].meta_data.get("version", ""))
            return (str(pair[0].meta_data.get("effective_from", "")),
                    version.split("-", 1)[0], "-" not in version)
        active.sort(key=_rank, reverse=True)
        winner = active[0]
        selected.append(winner)
        superseded = [pair for pair in active[1:]] + inactive
        if superseded:
            old_versions = ", ".join(sorted({str(c.meta_data.get("version", "unknown")) for c, _ in superseded}))
            new_version = winner[0].meta_data.get("version", "unknown")
            notes.append(
                f"政策 {policy_id} 存在冲突或历史版本（{old_versions}），已按生效日期采用现行版本 {new_version}；旧版已失效，不再作为依据。"
            )
    selected.sort(key=lambda pair: pair[1])
    refused = had_versioned and not selected
    return ArbitrationResult(selected=[chunk for chunk, _ in selected], notes=notes, refused=refused)


def format_citation(chunk: Any) -> str:
    """Deterministic citation marker; extended fields only for versioned policies."""
    meta = getattr(chunk, "meta_data", None) or {}
    version = meta.get("version", "unknown")
    parts = [f"source={chunk.source}", f"version={version}"]
    if meta.get("policy_id"):
        parts.insert(1, f"policy_id={meta['policy_id']}")
        if meta.get("section"):
            parts.append(f"section={meta['section']}")
        if meta.get("effective_from"):
            parts.append(f"effective_from={meta['effective_from']}")
    parts.append(f"chunk_id={chunk.id}")
    if meta.get("document_id"):
        parts.append(f"document_id={meta['document_id']}")
    return "[citation " + "; ".join(parts) + "]"