"""Policy version registry: frontmatter, effective windows, arbitration, retrieval.

Covers P0-2 acceptance: correct policy cited with version/section; superseded
versions never cited; conflicts resolved by effective date; all-inactive or
missing evidence refuses deterministically; citation text matches retrieval.
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.policy_registry import (
    PolicyMetadataError,
    arbitrate_versions,
    format_citation,
    parse_policy_frontmatter,
    split_sections,
    window_active,
)

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)

FRONTMATTER_DOC = """---
policy_id: XC-RNR
version: v2
effective_from: 2026-11-01
effective_to:
status: active
shop: 星潮数码
---

# 七天无理由退货政策

## 时间窗

自签收次日零时起 7 个自然日内可申请。

## 运费

无理由退货运费由顾客承担。
"""


def _chunk(chunk_id, source, version, *, policy_id=None, effective_from=None,
           effective_to=None, status="active", section=None, content="条款文本"):
    meta = {"version": version, "document_id": source.removesuffix(".md")}
    if policy_id:
        meta["policy_id"] = policy_id
    if effective_from:
        meta["effective_from"] = effective_from
    if effective_to:
        meta["effective_to"] = effective_to
    if section:
        meta["section"] = section
    meta["status"] = status
    return SimpleNamespace(id=chunk_id, source=source, content=content, meta_data=meta, is_active=True)


# ---------- frontmatter / sections ----------

def test_frontmatter_parses_required_keys_and_empty_end_date():
    meta, body = parse_policy_frontmatter(FRONTMATTER_DOC)
    assert meta["policy_id"] == "XC-RNR"
    assert meta["version"] == "v2"
    assert meta["effective_from"] == "2026-11-01"
    assert meta["effective_to"] is None
    assert meta["status"] == "active"
    assert body.startswith("# 七天无理由退货政策")
    assert "---" not in body.split("\n")[0]


def test_frontmatter_without_block_is_legacy():
    meta, body = parse_policy_frontmatter("# 普通文档\n\n正文")
    assert meta == {}
    assert body == "# 普通文档\n\n正文"


@pytest.mark.parametrize("bad", [
    "---\nversion: v1\neffective_from: 2026-01-01\nstatus: active\n---\n正文",  # missing policy_id
    "---\npolicy_id: X\nversion: v1\neffective_from: 2026-01-01\nstatus: retired\n---\n正文",  # bad status
    "---\npolicy_id: X\nversion: v1\neffective_from: 2026/01/01\nstatus: active\n---\n正文",  # bad date
])
def test_invalid_frontmatter_raises(bad):
    with pytest.raises(PolicyMetadataError):
        parse_policy_frontmatter(bad)


def test_split_sections_tracks_headings_and_preface():
    sections = split_sections("前言文字\n\n## 时间窗\n\n七天。\n\n## 运费\n\n顾客承担。")
    assert sections == [("全文", "前言文字"), ("时间窗", "七天。"), ("运费", "顾客承担。")]


def test_split_sections_drops_empty_sections():
    assert split_sections("## 空节\n\n## 有内容\n\n正文") == [("有内容", "正文")]


# ---------- effective windows ----------

def test_window_active_boundaries():
    meta = {"status": "active", "effective_from": "2026-11-01", "effective_to": None}
    assert window_active(meta, NOW)
    assert not window_active({**meta, "effective_from": "2027-01-01"}, NOW)  # not yet effective
    ended = {**meta, "effective_to": "2026-10-31"}
    assert not window_active(ended, NOW)
    # effective_to is inclusive
    assert window_active({**meta, "effective_to": "2026-12-17"}, NOW)
    assert not window_active({**meta, "status": "expired"}, NOW)
    assert window_active({}, NOW)  # legacy chunk without metadata


# ---------- arbitration ----------

def test_superseded_version_is_never_selected_and_note_explains():
    old = _chunk(1, "xc-opened-used-v1.md", "v1", policy_id="XC-OPENED",
                 effective_from="2026-01-01", effective_to="2026-10-31", status="expired",
                 content="拆封仍可退（旧口径）")
    new = _chunk(2, "xc-opened-used-v2.md", "v2", policy_id="XC-OPENED",
                 effective_from="2026-11-01", content="拆封手机不支持无理由退货")
    result = arbitrate_versions([(old, 0.10), (new, 0.20)], NOW)
    assert result.selected == [new]
    assert not result.refused
    assert any("旧版已失效" in note and "v1" in note and "v2" in note for note in result.notes)


def test_conflicting_active_windows_resolve_by_effective_date():
    older = _chunk(1, "a.md", "v1", policy_id="XC-X", effective_from="2026-01-01", content="旧条款")
    newer = _chunk(2, "b.md", "v2", policy_id="XC-X", effective_from="2026-11-01", content="新条款")
    # Retrieval order must not decide the winner.
    result = arbitrate_versions([(newer, 0.30), (older, 0.10)], NOW)
    assert result.selected == [newer]
    assert any("冲突" in note for note in result.notes)


def test_all_inactive_versions_refuse():
    old = _chunk(1, "xc-rnr-v1.md", "v1", policy_id="XC-RNR",
                 effective_from="2026-01-01", effective_to="2026-10-31", status="expired")
    result = arbitrate_versions([(old, 0.1)], NOW)
    assert result.refused
    assert result.selected == []
    assert result.notes


def test_legacy_and_distinct_policies_pass_through_in_score_order():
    legacy = _chunk(1, "shipping_policy.md", "v1", content="旧导入文档")
    fee = _chunk(2, "xc-fee.md", "v1", policy_id="XC-FEE", effective_from="2026-01-01")
    war = _chunk(3, "xc-war.md", "v1", policy_id="XC-WAR", effective_from="2026-01-01")
    result = arbitrate_versions([(war, 0.3), (legacy, 0.1), (fee, 0.2)], NOW)
    assert result.selected == [legacy, fee, war]
    assert not result.refused
    assert result.notes == []


def test_citation_format_versioned_and_legacy():
    versioned = _chunk(7, "xc-rnr-v2.md", "v2", policy_id="XC-RNR",
                       effective_from="2026-11-01", section="时间窗")
    citation = format_citation(versioned)
    assert citation == ("[citation source=xc-rnr-v2.md; policy_id=XC-RNR; version=v2; "
                        "section=时间窗; effective_from=2026-11-01; chunk_id=7; document_id=xc-rnr-v2]")
    legacy = _chunk(8, "shipping_policy.md", "v1")
    assert format_citation(legacy) == "[citation source=shipping_policy.md; version=v1; chunk_id=8; document_id=shipping_policy]"


# ---------- retrieve / generate integration ----------

class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, rows):
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def exec(self, _stmt):
        return _FakeResult(self._rows)


def _patch_retrieval(monkeypatch, rows):
    from app.graph import nodes
    monkeypatch.setattr(nodes.embedding_model, "aembed_query", AsyncMock(return_value=[0.0] * 8))
    monkeypatch.setattr(nodes, "async_session_maker", lambda: _FakeSession(rows))
    return nodes


@pytest.mark.asyncio
async def test_retrieve_cites_new_version_and_drops_expired(monkeypatch):
    old = _chunk(1, "xc-opened-used-v1.md", "v1", policy_id="XC-OPENED",
                 effective_from="2026-01-01", effective_to="2026-10-31", status="expired",
                 content="拆封仍可退（旧口径）")
    new = _chunk(2, "xc-opened-used-v2.md", "v2", policy_id="XC-OPENED",
                 effective_from="2026-11-01", section="不适用七天无理由的拆封/使用情形",
                 content="已拆封手机不支持七天无理由退货")
    nodes = _patch_retrieval(monkeypatch, [(old, 0.10), (new, 0.20)])
    state = await nodes.retrieve({"question": "手机拆封了还能七天无理由退吗？"})
    assert len(state["context"]) == 1
    entry = state["context"][0]
    # Citation snippet must match the retrieved chunk exactly.
    assert entry == new.content + "\n" + format_citation(new)
    assert "v1" not in entry
    assert "旧版已失效" in "\n".join(state["policy_version_notes"])


@pytest.mark.asyncio
async def test_retrieve_all_expired_refuses_deterministically(monkeypatch):
    old = _chunk(1, "xc-rnr-v1.md", "v1", policy_id="XC-RNR",
                 effective_from="2026-01-01", effective_to="2026-10-31", status="expired")
    nodes = _patch_retrieval(monkeypatch, [(old, 0.1)])
    state = await nodes.retrieve({"question": "按旧政策拆封能退吗？"})
    assert state["context"] == []
    assert state["answer"] == nodes.NO_ACTIVE_POLICY_VERSION_ANSWER


@pytest.mark.asyncio
async def test_retrieve_no_evidence_keeps_refusal_path(monkeypatch):
    nodes = _patch_retrieval(monkeypatch, [])
    state = await nodes.retrieve({"question": "你们店铺明年上市计划是什么？"})
    assert state["context"] == []
    assert "answer" not in state
    result = await nodes.generate({**state, "question": "你们店铺明年上市计划是什么？"})
    assert result["answer"] == nodes.NO_VERIFIED_EVIDENCE_ANSWER


@pytest.mark.asyncio
async def test_retrieve_filters_by_similarity_threshold(monkeypatch):
    far = _chunk(1, "xc-fee.md", "v1", policy_id="XC-FEE", effective_from="2026-01-01")
    nodes = _patch_retrieval(monkeypatch, [(far, 0.9)])
    state = await nodes.retrieve({"question": "无关问题"})
    assert state["context"] == []


@pytest.mark.asyncio
async def test_generate_appends_version_notes_deterministically(monkeypatch):
    from app.graph import nodes

    class FakeLLM:
        async def ainvoke(self, _messages):
            return SimpleNamespace(content="按现行政策，拆封手机不支持无理由退货。")

    monkeypatch.setattr(nodes, "llm", FakeLLM())
    chunk = _chunk(2, "xc-opened-used-v2.md", "v2", policy_id="XC-OPENED", effective_from="2026-11-01")
    note = "政策 XC-OPENED 存在冲突或历史版本（v1），已按生效日期采用现行版本 v2；旧版已失效，不再作为依据。"
    result = await nodes.generate({
        "question": "拆封能退吗",
        "context": [chunk.content + "\n" + format_citation(chunk)],
        "policy_version_notes": [note],
    })
    assert note in result["answer"]
    assert format_citation(chunk) in result["answer"]  # deterministic Sources appendix


# ---------- ETL unit preparation ----------

def test_etl_prepare_units_sections_and_metadata():
    from scripts.etl_policy import prepare_chunk_units
    docs = [SimpleNamespace(page_content=FRONTMATTER_DOC, metadata={})]
    units, meta = prepare_chunk_units("xc-rnr-v2.md", docs)
    assert meta["policy_id"] == "XC-RNR"
    assert meta["version"] == "v2"
    sections = {unit["section"] for unit in units}
    assert "时间窗" in sections and "运费" in sections
    assert all(unit["text"].strip() for unit in units)


def test_etl_prepare_units_legacy_document_has_no_policy_meta():
    from scripts.etl_policy import prepare_chunk_units
    docs = [SimpleNamespace(page_content="# 普通政策\n\n正文内容。", metadata={})]
    units, meta = prepare_chunk_units("legacy.md", docs)
    assert meta == {}
    assert units and all(unit["section"] is None for unit in units)


def test_etl_invalid_frontmatter_raises_before_any_db_work():
    from scripts.etl_policy import prepare_chunk_units
    docs = [SimpleNamespace(page_content="---\nversion: v1\n---\n正文", metadata={})]
    with pytest.raises(PolicyMetadataError):
        prepare_chunk_units("bad.md", docs)


# ---------- regressions found by the P0-6 evaluation ----------

def test_release_beats_prerelease_on_same_effective_date():
    release = _chunk(2, "xc-opened-used-v2.md", "v2", policy_id="XC-OPENED", effective_from="2026-11-01")
    prerelease = _chunk(11, "xc-opened-used-v2beta.md", "v2-beta", policy_id="XC-OPENED", effective_from="2026-11-01")
    # Retrieval order must not matter; plain string sort would pick v2-beta.
    for rows in ([(prerelease, 0.1), (release, 0.2)], [(release, 0.2), (prerelease, 0.1)]):
        result = arbitrate_versions(rows, NOW)
        assert result.selected == [release]


def test_product_detail_projection_tolerates_null_payload():
    from app.graph.nodes import product_detail_projection
    assert product_detail_projection(None) is None
    assert product_detail_projection({}) is None


def test_customer_message_public_sources_for_versioned_citation():
    from app.graph.storefront import customer_message
    chunk = _chunk(2, "xc-opened-used-v2.md", "v2", policy_id="XC-OPENED",
                   effective_from="2026-11-01", section="除外情形")
    citation = format_citation(chunk)
    answer = "拆封手机不支持无理由退货。\n\nSources:\n" + citation
    result = customer_message({"answer": answer, "context": [chunk.content + "\n" + citation]})
    assert result["public_sources"] == ["xc-opened-used-v2.md（v2）"]