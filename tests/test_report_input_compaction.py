"""Offline proof that packed writer inputs preserve facts, sources and budget."""

import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.core.ai_budget import budget_cost, estimate_input_bytes, estimate_request
from app.core.contracts import digest
from app.core.exceptions import AppError
from app.core.template_payload import USER_AUTHORED_SECTIONS
from app.modules.report import AIResponse
from app.modules.report.flow_generation import writer_contract
from app.modules.report.storyboard_sources import writer_candidate_selection
from app.platform.openai_report import OpenAIReportAdapter
from app.platform.report_input_compaction import (
    compact_flow_payload,
    pack_facts,
    pack_schema,
    pack_sources,
    unpack_facts,
    unpack_schema,
    unpack_sources,
)


def fact(value, evidence, *, unit="none", status="available"):
    return {
        "value": value,
        "unit": unit,
        "status": status,
        "verification": "raw_computed",
        "evidence_ids": evidence,
    }


def test_writer_keeps_fact_bound_table_ids_distinct_from_other_candidate_tables():
    definition = {
        "title": "계획",
        "authored_schema": {"properties": {"title": {"type": "object"}}},
        "fields": [{"field_id": "title", "origin": "authored"}],
        "writing_guide": "실제 자료로 작성",
        "document_spec": {
            "blocks": [
                {
                    "id": "plan-table",
                    "row_source": {"origin": "facts", "field_id": "plans"},
                    "columns": [
                        {
                            "binding": {
                                "kind": "authored_overlay",
                                "field_id": "title",
                                "column_id": "text",
                            }
                        }
                    ],
                }
            ],
        },
    }
    facts = {
        "plans": {"order": ["p1"], "rows": {"p1": {}}},
        "candidates": {"order": ["c1", "c2"], "rows": {"c1": {}, "c2": {}}},
    }
    contract = writer_contract(definition, [], facts)
    assert contract["authored_row_sources"] == [
        {"field_id": "title", "column_id": "text", "row_source": "plans"}
    ]
    assert contract["facts"] == facts
    definition[USER_AUTHORED_SECTIONS] = ["title"]
    user_contract = writer_contract(definition, [], facts)
    assert user_contract["authored_row_sources"] == []
    assert "title" not in user_contract["authored_schema"]["properties"]


def test_default_candidate_rows_partition_middle_school_without_substitute_grades():
    def question(grade, subject):
        return {"grade": fact(grade, []), "subject": fact(subject, [])}

    facts = {
        "source_questions": {
            "rows": {
                "elementary": question("초등5", "수학"),
                "high": question("고등1", "수학"),
                "middle-science": question("중등2", "과학"),
                "middle-math": question("중등1", "수학"),
                "middle-history": question("중등3", "역사"),
                "other-subject": question("중1", "공학"),
            }
        }
    }
    selected = writer_candidate_selection(facts)
    assert selected["candidates"] == ["middle-math", "middle-science"]
    assert selected["candidates_english_korean"] == []
    assert selected["candidates_social_history"] == ["middle-history"]
    assert all(
        ids == []
        for ids in writer_candidate_selection(
            {"source_questions": {"rows": {"elementary": question("초등5", "수학")}}}
        ).values()
    )


def test_declared_writer_scope_reduces_context_without_mutating_stored_source_facts():
    facts = {
        "source_questions": {
            "order": ["primary", "middle"],
            "rows": {
                "primary": {"grade": fact("초등5", []), "subject": fact("수학", [])},
                "middle": {"grade": fact("중등1", []), "subject": fact("수학", [])},
            },
        },
        "independent_total": fact(2, [], unit="count"),
    }
    original = deepcopy(facts)
    definition = {
        "title": "제작안",
        "writing_guide": "",
        "fields": [],
        "authored_schema": {"properties": {}},
        "document_spec": {"blocks": []},
        "calculation_plan": {
            "module_key": "d01-02",
            "parameters": {"writer_question_scope": "middle_candidates"},
        },
    }
    context = writer_contract(definition, [], facts)
    assert facts == original
    assert context["facts"]["source_questions"]["order"] == ["middle"]
    assert list(context["facts"]["source_questions"]["rows"]) == ["middle"]
    assert context["facts"]["independent_total"] == original["independent_total"]
    definition["calculation_plan"]["parameters"] = {}
    assert writer_contract(definition, [], facts)["facts"] == original


def _payload_with_estimated_input(target, schema, instruction):
    empty_payload = {"body": ""}
    text_length = target - estimate_input_bytes(empty_payload, schema, instruction)
    assert text_length >= 0
    payload = {"body": "x" * text_length}
    assert estimate_input_bytes(payload, schema, instruction) == target
    return payload


def test_fact_and_schema_dictionaries_roundtrip_sparse_rows_and_reserved_values():
    evidence = [
        "e_" + hashlib.sha256(str(index).encode()).hexdigest() for index in range(4)
    ]
    facts = {
        "other": {"$fact": "literal"},
        "rows": {
            "order": ["two", "one"],
            "rows": {
                "one": {
                    "label": fact("one", evidence[:1]),
                    "missing": fact(None, [], status="not_observed"),
                },
                "two": {"value": fact({"$rowid": True}, evidence[1:3], unit="percent")},
            },
        },
        "zero": fact(0, [evidence[3]]),
    }
    packed, reverse = pack_facts(facts)
    assert unpack_facts(packed, reverse) == facts
    assert not any(item in str(packed) for item in evidence)
    assert reverse == evidence
    repeated = {"type": "string", "description": "충분히 긴 설명 " * 15}
    schema = {
        "properties": {"one": repeated, "two": deepcopy(repeated)},
        "other": {"$schema_ref": 7},
    }
    assert unpack_schema(pack_schema(schema)) == schema


def test_source_tables_preserve_all_sources_and_citation_identifiers():
    facts = {
        "source_questions": {
            "rows": {"q1": {"question": fact("자료 문장", ["e_original"])}}
        }
    }
    sources = [
        {
            "kind": "document",
            "version_id": "version-1",
            "locator": "question:q1",
            "extraction_version": "v2",
            "text": "자료 문장",
        },
        {
            "kind": "document",
            "version_id": "version-1",
            "locator": "question:q2",
            "extraction_version": "v2",
            "text": "자료 문장",
        },
    ]
    evidence = {
        f"s{index}": {
            **{
                name: source[name]
                for name in ("kind", "version_id", "locator", "extraction_version")
            },
            "value_sha256": digest(source["text"]),
        }
        for index, source in enumerate(sources, 1)
    }
    packed = pack_sources(sources, evidence, facts)
    assert unpack_sources(packed, facts) == (sources, evidence)
    assert len(packed["records"]) == 2
    assert list(packed["citations"]) == ["s1", "s2"]


def test_budget_and_provider_use_the_same_packed_flow_payload(monkeypatch):
    config = SimpleNamespace(
        generation_model="offline-model",
        review_model="offline-model",
        ai_context_limit=200000,
        review_ai_context_limit=200000,
        ai_input_price_microusd_per_million=1,
        ai_output_price_microusd_per_million=1,
        review_ai_input_price_microusd_per_million=1,
        review_ai_output_price_microusd_per_million=1,
        openai_api_key="offline-test-only",
    )
    ids = [f"question-{index}" for index in range(100)]
    rows, sources = {}, []
    for index, identity in enumerate(ids):
        question = f"질문 {index}: " + "학습 조건을 차례로 살펴보세요. " * 4
        proofs = [
            "e_" + hashlib.sha256(f"{index}-{cell}".encode()).hexdigest()
            for cell in range(3)
        ]
        rows[identity] = {
            "question_id": fact(identity, proofs[:1]),
            "question": fact(question, proofs[1:2]),
            "score": fact(index, proofs[2:], unit="count"),
        }
        sources.append(
            {
                "kind": "document",
                "version_id": "shared-version",
                "locator": "question:" + identity,
                "extraction_version": "v2",
                "text": question,
            }
        )
    evidence = {
        f"s{index}": {
            **{
                name: source[name]
                for name in ("kind", "version_id", "locator", "extraction_version")
            },
            "value_sha256": digest(source["text"]),
        }
        for index, source in enumerate(sources, 1)
    }
    template = {
        "definition_format": "flow_v2",
        "title": "테스트",
        "authored_schema": {
            "type": "object",
            "properties": {
                "body": {"type": "string"},
                "document_analysis": {
                    "type": "object",
                    "properties": {
                        "order": {"type": "array", "items": {"type": "string"}},
                        "rows": {"type": "object"},
                    },
                },
            },
        },
        "fields": [],
        "writing_guide": "",
        "facts": {"source_questions": {"order": ids, "rows": rows}},
        "evidence": evidence,
    }
    original = deepcopy(template)
    adapter = OpenAIReportAdapter(config)
    model, payload, schema, instruction = adapter.generation_args(sources, template)
    assert payload["sources"]["format"] == "question-source-v1"
    packed_facts, reverse = pack_facts(template["facts"])
    assert payload["template"]["facts"] == packed_facts
    assert unpack_facts(packed_facts, reverse) == template["facts"]
    decoded_sources, decoded_evidence = unpack_sources(
        payload["sources"], template["facts"]
    )
    assert (decoded_sources, decoded_evidence) == (sources, evidence)
    assert schema["properties"]["values"]["type"] == "array"
    assert "s번호만" in instruction
    assert '"body":"string","document_analysis":"object"' in instruction
    assert "json.loads" in instruction
    assert "template.facts의 계산값, 선택된 행, order가 권위 있는 기준" in instruction
    assert "sources 배열 순서는 기간·선택 기준·순위가 아니며" in instruction
    assert (
        schema["properties"]["values"]["items"]["properties"]["value_json"]["type"]
        == "string"
    )
    assert adapter.estimate_generation(config, sources, template)[0] <= 64000
    assert template == original
    assert compact_flow_payload(sources, template)[0] == payload
    response = {
        "values": [
            {"field_id": "body", "value_json": '"작성"', "evidence_keys": ["s1"]}
        ]
    }
    calls = []

    def fake_call(*args, **kwargs):
        calls.append((args, kwargs))
        return AIResponse(response)

    monkeypatch.setattr(adapter, "_call", fake_call)
    assert adapter.generate(sources, template).value == response
    assert calls[0][0] == (model, payload, schema, instruction)


@pytest.mark.parametrize(("source_count", "compacted"), [(1, False), (140, True)])
def test_flow_writer_instruction_preserves_registered_types_and_fact_order(
    source_count, compacted
):
    sources = [
        {
            "kind": "document",
            "version_id": "shared-version",
            "locator": f"record:DOC_{index:03d}",
            "extraction_version": "v2",
            "text": "반복되는 원문 근거 문장입니다. " * 35,
        }
        for index in range(source_count)
    ]
    evidence = {
        f"s{index}": {
            **{
                key: source[key]
                for key in ("kind", "version_id", "locator", "extraction_version")
            },
            "value_sha256": digest(source["text"]),
        }
        for index, source in enumerate(sources, 1)
    }
    template = {
        "definition_format": "flow_v2",
        "title": "주간 보고서",
        "authored_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "document_judgment": {"type": "string"},
                "document_analysis": {
                    "type": "object",
                    "properties": {
                        "order": {"type": "array", "items": {"type": "string"}},
                        "rows": {"type": "object"},
                    },
                },
            },
        },
        "fields": [],
        "writing_guide": "",
        "facts": {
            "documents": {
                "order": ["DOC_002", "DOC_001"],
                "rows": {},
            }
        },
        "evidence": evidence,
    }
    adapter = OpenAIReportAdapter(
        SimpleNamespace(generation_model="offline-model", ai_context_limit=72_000)
    )

    _model, payload, response_schema, instruction = adapter.generation_args(
        sources, template
    )

    assert (isinstance(payload["sources"], dict)) is compacted
    if compacted:
        assert payload["sources"]["format"] == "source-table-v1"
    else:
        assert payload["sources"] == sources
    assert (
        '"summary":"string","document_judgment":"string","document_analysis":"object"'
    ) in instruction
    assert "type이 string인 필드는 JSON 문자열 리터럴(따옴표 포함)" in instruction
    assert "type이 object인 표 필드는 JSON object" in instruction
    assert "json.loads한 최상위 값" in instruction
    assert "template.facts의 계산값, 선택된 행, order가 권위 있는 기준" in instruction
    assert "sources 배열 순서는 기간·선택 기준·순위가 아니며" in instruction
    assert (
        "source 배열을 재집계하거나 facts에 없는 문서·값을 추가하지 않는다"
        in instruction
    )
    assert (
        response_schema["properties"]["values"]["items"]["properties"]["value_json"][
            "type"
        ]
        == "string"
    )
    response_entry = response_schema["properties"]["values"]["items"]["properties"]
    assert response_entry["field_id"]["enum"] == list(
        template["authored_schema"]["properties"]
    )
    assert response_entry["evidence_keys"]["items"]["enum"] == list(evidence)


def test_flow_writer_uses_original_payload_when_it_fits_even_if_packable():
    from app.core.ai_budget import estimate_input_bytes, request_input_limit

    repeated_text = (
        "Repeated source text for an offline payload selection check. " * 350
    )
    sources = [
        {
            "kind": "document",
            "version_id": "shared-version",
            "locator": f"page:{index}",
            "extraction_version": "v2",
            "text": repeated_text,
        }
        for index in (1, 2)
    ]
    evidence = {
        f"s{index}": {
            **{
                key: source[key]
                for key in ("kind", "version_id", "locator", "extraction_version")
            },
            "value_sha256": digest(source["text"]),
        }
        for index, source in enumerate(sources, 1)
    }
    template = {
        "definition_format": "flow_v2",
        "title": "오프라인 보고서",
        "authored_schema": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
        },
        "fields": [],
        "writing_guide": "",
        "facts": {},
        "evidence": evidence,
    }
    config = SimpleNamespace(
        generation_model="offline-model",
        ai_context_limit=72_000,
    )
    adapter = OpenAIReportAdapter(config)

    _model, payload, schema, instruction = adapter.generation_args(sources, template)
    forced_candidate, compacted = compact_flow_payload(sources, template, force=True)

    original = {"sources": sources, "template": template}
    assert payload == original
    assert compacted and forced_candidate != original
    assert (
        len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())
        > 35_000
    )
    assert estimate_input_bytes(payload, schema, instruction) <= request_input_limit(
        config, role="generation"
    )


def test_provider_payload_and_budget_use_the_same_minified_json(monkeypatch):
    import openai

    config = SimpleNamespace(
        generation_model="offline-model",
        review_model="offline-review",
        ai_context_limit=72000,
        review_ai_context_limit=72000,
        ai_input_price_microusd_per_million=1,
        review_ai_input_price_microusd_per_million=1,
        ai_output_price_microusd_per_million=1,
        review_ai_output_price_microusd_per_million=1,
        openai_api_key="offline-test-only",
    )
    payload = {"summary": "한글 보고서", "rows": {"order": ["b", "a"]}}
    schema = {"type": "object", "properties": {"summary": {"type": "string"}}}
    instruction = "테스트 지시문"
    captured = {}

    class FakeResponses:
        def create(self, **request):
            captured.update(request)
            return SimpleNamespace(output_text="{}", usage=None, id="offline-response")

    client = SimpleNamespace(responses=FakeResponses())
    monkeypatch.setattr(openai, "OpenAI", lambda **_kwargs: client)
    adapter = OpenAIReportAdapter(config)

    response = adapter._call("offline-model", payload, schema, instruction)

    expected_payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    expected_schema = json.dumps(schema)
    expected_estimate = (
        len(expected_payload.encode())
        + len(expected_schema.encode())
        + len(instruction.encode())
        + 4096
    )
    estimated_input, output_limit, _pricing = estimate_request(
        config, "offline-model", payload, schema, instruction, role="generation"
    )

    assert response.value == {}
    assert captured["input"] == expected_payload
    assert captured["max_output_tokens"] == 12000
    assert estimated_input == expected_estimate
    assert output_limit == 12000
    assert expected_estimate <= 64000


def test_generation_output_cap_respects_cost_and_is_sent_to_provider(monkeypatch):
    import openai

    config = SimpleNamespace(
        generation_model="offline-generation",
        review_model="offline-review",
        ai_context_limit=400_000,
        review_ai_context_limit=400_000,
        ai_input_price_microusd_per_million=2_500_000,
        review_ai_input_price_microusd_per_million=2_500_000,
        ai_output_price_microusd_per_million=15_000_000,
        review_ai_output_price_microusd_per_million=15_000_000,
        openai_api_key="offline-test-only",
    )
    schema = {"type": "object", "properties": {"result": {"type": "string"}}}
    instruction = "offline test"
    payload = _payload_with_estimated_input(62_532, schema, instruction)
    captured = {}

    class FakeResponses:
        def create(self, **request):
            captured.update(request)
            return SimpleNamespace(output_text="{}", usage=None, id="offline-response")

    client = SimpleNamespace(responses=FakeResponses())
    monkeypatch.setattr(openai, "OpenAI", lambda **_kwargs: client)
    adapter = OpenAIReportAdapter(config)

    estimated_input, output_limit, pricing = estimate_request(
        config,
        config.generation_model,
        payload,
        schema,
        instruction,
        role="generation",
    )
    response = adapter._call(
        config.generation_model, payload, schema, instruction, budget_role="generation"
    )

    assert estimated_input == 62_532
    assert output_limit == 9_578
    assert captured["max_output_tokens"] == output_limit
    assert budget_cost(estimated_input, output_limit, pricing) == 300_000
    assert budget_cost(estimated_input, output_limit + 1, pricing) > 300_000
    assert response.value == {}


def test_generation_rejects_cost_caps_below_the_existing_8000_token_floor():
    config = SimpleNamespace(
        generation_model="offline-generation",
        review_model="offline-review",
        ai_context_limit=400_000,
        review_ai_context_limit=400_000,
        ai_input_price_microusd_per_million=2_500_000,
        review_ai_input_price_microusd_per_million=2_500_000,
        ai_output_price_microusd_per_million=20_000_000,
        review_ai_output_price_microusd_per_million=20_000_000,
        openai_api_key="offline-test-only",
    )
    schema = {"type": "object"}
    instruction = "offline test"
    payload = _payload_with_estimated_input(62_532, schema, instruction)

    with pytest.raises(AppError) as error:
        estimate_request(
            config,
            config.generation_model,
            payload,
            schema,
            instruction,
            role="generation",
        )

    assert error.value.info["code"] == "AI_COST_LIMIT"


def test_generation_output_cap_respects_context_remaining_after_input():
    config = SimpleNamespace(
        generation_model="offline-generation",
        review_model="offline-review",
        ai_context_limit=71_532,
        review_ai_context_limit=71_532,
        ai_input_price_microusd_per_million=1,
        review_ai_input_price_microusd_per_million=1,
        ai_output_price_microusd_per_million=1,
        review_ai_output_price_microusd_per_million=1,
        openai_api_key="offline-test-only",
    )
    schema = {"type": "object"}
    instruction = "offline test"
    payload = _payload_with_estimated_input(62_532, schema, instruction)

    estimated_input, output_limit, _pricing = estimate_request(
        config,
        config.generation_model,
        payload,
        schema,
        instruction,
        role="generation",
    )

    assert estimated_input == 62_532
    assert output_limit == 9_000


def test_review_output_limit_remains_8000():
    config = SimpleNamespace(
        generation_model="offline-generation",
        review_model="offline-review",
        ai_context_limit=400_000,
        review_ai_context_limit=400_000,
        ai_input_price_microusd_per_million=1,
        review_ai_input_price_microusd_per_million=1,
        ai_output_price_microusd_per_million=1,
        review_ai_output_price_microusd_per_million=1,
        openai_api_key="offline-test-only",
    )

    _estimate, output_limit, _pricing = estimate_request(
        config,
        config.review_model,
        {"body": "review"},
        {"type": "object"},
        "review",
        role="review",
    )

    assert output_limit == 8000


def test_empty_evidence_disallows_all_citations_and_internal_fact_ids():
    template = {
        "definition_format": "flow_v2",
        "title": "자료 없는 보고서",
        "authored_schema": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
        },
        "fields": [],
        "writing_guide": "",
        "facts": {"count": fact(3, ["e_internal_fact_id"])},
        "evidence": {},
    }
    adapter = OpenAIReportAdapter(
        SimpleNamespace(generation_model="offline-model", ai_context_limit=72_000)
    )

    _model, _payload, schema, instruction = adapter.generation_args([], template)

    entry = schema["properties"]["values"]["items"]["properties"]
    assert entry["field_id"]["enum"] == ["summary"]
    assert entry["evidence_keys"] == {
        "type": "array",
        "items": {"type": "string"},
        "maxItems": 0,
    }
    assert "허용된 evidence_keys가 없으면 빈 배열 []을 반환" in instruction
    assert "evidence_ids의 e_ 내부 ID는 evidence_keys에 반환하지 않는다" in instruction


def test_domain_validation_still_rejects_an_unregistered_evidence_key(monkeypatch):
    from app.modules.report import flow_generation

    monkeypatch.setattr(flow_generation.flow_body, "validate_body", lambda *_: None)
    definition = {
        "owner": {"kind": "public"},
        "template_key": "offline-test",
        "calculation_plan": {"mode": "none"},
        "title": "보고서",
        "fields": [
            {
                "origin": "authored",
                "field_id": "summary",
                "required_for_completion": False,
            }
        ],
        "authored_schema": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
        },
        "sample_data": {"authored": {}},
        "writing_guide": "",
    }
    source = {
        "kind": "document",
        "version_id": "version-1",
        "locator": "page:1",
        "extraction_version": "v2",
        "text": "근거 문장",
    }

    with pytest.raises(AppError) as error:
        flow_generation.generated_body(
            definition,
            [source],
            {
                "values": [
                    {
                        "field_id": "summary",
                        "value_json": '"작성"',
                        "evidence_keys": ["s99"],
                    }
                ]
            },
            structure_only=True,
        )

    assert error.value.info["code"] == "INVALID_CONTENT"


def test_oversize_input_is_rejected_without_omitting_sources():
    config = SimpleNamespace(
        generation_model="offline-model",
        review_model="offline-model",
        ai_context_limit=200000,
        review_ai_context_limit=200000,
        ai_input_price_microusd_per_million=1,
        ai_output_price_microusd_per_million=1,
        review_ai_input_price_microusd_per_million=1,
        review_ai_output_price_microusd_per_million=1,
        openai_api_key="offline-test-only",
    )
    text = "확인할 원문" * 50000
    source = {
        "kind": "document",
        "version_id": "v",
        "locator": "p1",
        "extraction_version": "v2",
        "text": text,
    }
    template = {
        "definition_format": "flow_v2",
        "title": "보고서",
        "authored_schema": {"type": "object", "properties": {}},
        "fields": [],
        "writing_guide": "",
        "facts": {},
        "evidence": {
            "s1": {
                **{
                    key: source[key]
                    for key in ("kind", "version_id", "locator", "extraction_version")
                },
                "value_sha256": digest(text),
            }
        },
    }
    adapter = OpenAIReportAdapter(config)
    _model, payload, schema, _instruction = adapter.generation_args([source], template)
    assert schema["properties"]["values"]["maxItems"] == 0
    assert schema["properties"]["values"]["items"]["properties"]["field_id"] == {
        "type": "string"
    }
    if isinstance(payload["sources"], list):
        assert payload["sources"] == [source]
    else:
        assert unpack_sources(payload["sources"], template["facts"])[0] == [source]
    with pytest.raises(AppError) as error:
        adapter.estimate_generation(config, [source], template)
    assert error.value.info["code"] == "AI_INPUT_LIMIT"
