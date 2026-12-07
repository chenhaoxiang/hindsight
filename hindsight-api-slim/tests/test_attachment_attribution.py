"""Which attachment did *this* fact come from?

One extraction call sees one chunk, and a chunk that carries a screenshot also
carries the prose around it. Attributing the chunk's attachments to every fact it
produced puts the architecture diagram behind the sentence about paging policy —
the reader is then shown a picture as the evidence for something it does not
show, which is worse than showing nothing.

So the extractor is asked. The prompt numbers the attachments 1..n in the order
they appear in the chunk and each fact answers with `from_attachments`; those
numbers are resolved against that same chunk and stored per unit.

The two halves are tested apart, because they fail apart: the resolution is pure
and deterministic and is asserted directly, while whether the model attributes
*correctly* is a question about the model and goes to the judge.
"""

from types import SimpleNamespace

import pytest

from hindsight_api.engine.retain.attachment_content import (
    attachment_placeholder,
    short_attachment_id,
)
from hindsight_api.engine.retain.fact_extraction import (
    Fact,
    _attachment_ids_for,
    _build_extraction_prompt_and_schema,
    _build_request_body,
    _count_chunk_attachments,
    _with_attachment_attribution,
    build_chunk_prompt_parts,
)
from hindsight_api.engine.structured_output import provider_json_schema, strict_json_schema

FIRST = short_attachment_id("a" * 64)
SECOND = short_attachment_id("b" * 64)
CHUNK = f"before {attachment_placeholder('a' * 64)} between {attachment_placeholder('b' * 64)} after"


def _fact(numbers: list[int] | None) -> Fact:
    return Fact(fact="x", fact_type="world", from_attachments=numbers)


def test_numbers_resolve_to_the_chunks_attachments_in_order():
    assert _attachment_ids_for(_fact([1]), CHUNK) == [FIRST]
    assert _attachment_ids_for(_fact([2]), CHUNK) == [SECOND]
    assert _attachment_ids_for(_fact([2, 1]), CHUNK) == [SECOND, FIRST]


def test_a_fact_the_model_attributed_to_nothing_carries_nothing():
    """The common case: a fact stated in the prose, next to an unrelated image."""
    assert _attachment_ids_for(_fact(None), CHUNK) == []
    assert _attachment_ids_for(_fact([]), CHUNK) == []


def test_a_number_outside_the_chunks_range_is_dropped_rather_than_guessed():
    # A model that answers "3" for a two-attachment chunk has told us nothing
    # usable; attaching the nearest one would be inventing provenance.
    assert _attachment_ids_for(_fact([3]), CHUNK) == []
    assert _attachment_ids_for(_fact([0]), CHUNK) == []
    assert _attachment_ids_for(_fact([-1]), CHUNK) == []
    assert _attachment_ids_for(_fact([1, 9]), CHUNK) == [FIRST]


def test_the_same_attachment_named_twice_yields_one_id():
    assert _attachment_ids_for(_fact([1, 1]), CHUNK) == [FIRST]


def test_numbering_counts_occurrences_because_that_is_what_the_model_was_shown():
    """One part per placeholder reaches the model, repeats included.

    Numbering distinct attachments instead would shift every number after a
    repeat, so a fact attributed to the *third* picture would silently resolve to
    the second one.
    """
    chunk = (
        f"{attachment_placeholder('a' * 64)} again {attachment_placeholder('a' * 64)} "
        f"then {attachment_placeholder('b' * 64)}"
    )
    assert _attachment_ids_for(_fact([1]), chunk) == [FIRST]
    assert _attachment_ids_for(_fact([2]), chunk) == [FIRST]
    assert _attachment_ids_for(_fact([3]), chunk) == [SECOND]
    # Both occurrences of the same attachment are still one edge.
    assert _attachment_ids_for(_fact([1, 2]), chunk) == [FIRST]


def test_a_text_only_chunk_resolves_to_nothing():
    assert _attachment_ids_for(_fact([1]), "no attachments here") == []


def _extraction_config(
    *,
    mode: str = "concise",
    causal: bool = True,
    iso_pattern: bool = False,
    optional_dimensions: bool = False,
    entity_labels: list | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        retain_extraction_mode=mode,
        retain_extract_causal_links=causal,
        retain_custom_instructions=None,
        retain_mission=None,
        entity_labels=entity_labels,
        entities_allow_free_form=True,
        llm_output_language=None,
        llm_supports_string_pattern=iso_pattern,
        retain_optional_fact_dimensions=optional_dimensions,
        llm_temperature_retain=0.1,
        retain_max_completion_tokens=4096,
        llm_strict_schema_retain=True,
    )


def _fact_schema_def(schema: dict) -> dict:
    return next(d for d in schema["$defs"].values() if "when" in d.get("properties", {}))


@pytest.mark.parametrize(
    ("mode", "causal", "iso_pattern", "optional_dimensions", "labels"),
    [
        ("concise", True, False, False, None),
        ("concise", True, True, False, None),
        ("concise", True, True, True, None),
        ("verbose", True, False, False, None),
        ("concise", False, False, False, None),
        ("verbatim", False, False, False, None),
        (
            "concise",
            True,
            True,
            False,
            [{"key": "topic", "type": "multi-values", "values": [{"value": "ops"}, {"value": "eng"}]}],
        ),
    ],
)
def test_text_only_chunk_omits_from_attachments_from_schema(mode, causal, iso_pattern, optional_dimensions, labels):
    """Text-only chunks have no ATTACHMENTS section, so strict schemas must not force from_attachments."""
    cfg = _extraction_config(
        mode=mode,
        causal=causal,
        iso_pattern=iso_pattern,
        optional_dimensions=optional_dimensions,
        entity_labels=labels,
    )
    prebuilt = _build_extraction_prompt_and_schema(cfg)
    parts = build_chunk_prompt_parts(cfg, chunk="plain prose without any attachments", extraction_prompt=prebuilt)

    # Hoisting & prompt-cache identity stay intact for text-only chunks.
    assert parts.response_schema is prebuilt.response_schema
    assert "ATTACHMENTS:" not in parts.user_message

    strict_fact = _fact_schema_def(strict_json_schema(parts.response_schema))
    provider_fact = _fact_schema_def(provider_json_schema(parts.response_schema))
    assert "from_attachments" not in strict_fact["properties"]
    assert "from_attachments" not in strict_fact["required"]
    assert "from_attachments" not in provider_fact["properties"]


@pytest.mark.parametrize(
    ("mode", "causal", "iso_pattern", "labels"),
    [
        ("concise", True, False, None),
        ("concise", True, True, None),
        ("verbose", True, False, None),
        ("concise", False, False, None),
        (
            "concise",
            True,
            True,
            [{"key": "topic", "type": "multi-values", "values": [{"value": "ops"}, {"value": "eng"}]}],
        ),
    ],
)
def test_chunk_with_attachments_exposes_from_attachments_in_schema(mode, causal, iso_pattern, labels):
    """Chunks carrying inline attachments expose from_attachments with the exact numbered range."""
    cfg = _extraction_config(mode=mode, causal=causal, iso_pattern=iso_pattern, entity_labels=labels)
    prebuilt = _build_extraction_prompt_and_schema(cfg)
    parts = build_chunk_prompt_parts(cfg, chunk=CHUNK, extraction_prompt=prebuilt)

    assert "ATTACHMENTS:" in parts.user_message
    assert parts.response_schema is not prebuilt.response_schema

    strict_schema = strict_json_schema(parts.response_schema)
    strict_fact = _fact_schema_def(strict_schema)
    assert strict_fact["additionalProperties"] is False
    assert "from_attachments" in strict_fact["properties"]
    assert "from_attachments" in strict_fact["required"]
    assert "(1 to 2," in strict_fact["properties"]["from_attachments"]["description"]

    # Non-strict schema keeps from_attachments optional while still declaring it.
    provider_fact = _fact_schema_def(provider_json_schema(parts.response_schema))
    assert "from_attachments" in provider_fact["properties"]
    assert "from_attachments" not in provider_fact.get("required", [])

    # Cached by (base_schema, attachment_count) so repeated attachment chunks reuse one class.
    parts_again = build_chunk_prompt_parts(cfg, chunk=CHUNK, extraction_prompt=prebuilt)
    assert parts_again.response_schema is parts.response_schema


def test_single_attachment_chunk_uses_singular_range_in_schema():
    cfg = _extraction_config(mode="concise", causal=True, iso_pattern=True)
    one_att_chunk = f"diagram: {attachment_placeholder('a' * 64)}"
    parts = build_chunk_prompt_parts(cfg, chunk=one_att_chunk)
    strict_fact = _fact_schema_def(strict_json_schema(parts.response_schema))
    assert "(1," in strict_fact["properties"]["from_attachments"]["description"]


def test_verbatim_mode_keeps_from_attachments_absent_even_with_attachments():
    cfg = _extraction_config(mode="verbatim", causal=False)
    prebuilt = _build_extraction_prompt_and_schema(cfg)
    parts = build_chunk_prompt_parts(cfg, chunk=CHUNK, extraction_prompt=prebuilt)
    assert parts.response_schema is prebuilt.response_schema
    assert "from_attachments" not in _fact_schema_def(strict_json_schema(parts.response_schema))["properties"]


def test_batch_request_body_matches_chunk_attachment_presence():
    cfg = _extraction_config(mode="concise", causal=True, iso_pattern=True)
    batch_impl = SimpleNamespace(model="test-model", provider="openai", openai_service_tier=None)
    prebuilt = _build_extraction_prompt_and_schema(cfg)

    text_body = _build_request_body(
        batch_impl,
        cfg,
        prebuilt.system_prompt,
        "text chunk",
        _with_attachment_attribution(prebuilt.response_schema, _count_chunk_attachments("plain text")),
    )
    att_body = _build_request_body(
        batch_impl,
        cfg,
        prebuilt.system_prompt,
        "att chunk",
        _with_attachment_attribution(prebuilt.response_schema, _count_chunk_attachments(CHUNK)),
    )

    text_fact = _fact_schema_def(text_body["response_format"]["json_schema"]["schema"])
    att_fact = _fact_schema_def(att_body["response_format"]["json_schema"]["schema"])
    assert "from_attachments" not in text_fact["properties"]
    assert "from_attachments" in att_fact["properties"]


def test_attachment_attribution_schema_is_gemini_sdk_compatible():
    """from_attachments must avoid integer enums that google.genai Schema rejects."""
    google_genai_types = pytest.importorskip("google.genai.types")
    google_genai_transformers = pytest.importorskip("google.genai._transformers")

    cfg = _extraction_config(mode="concise", causal=True, iso_pattern=True)
    parts = build_chunk_prompt_parts(cfg, chunk=CHUNK)
    google_genai_types.GenerateContentConfig(response_schema=parts.response_schema)
    schema = google_genai_transformers.t_schema(None, parts.response_schema)
    assert schema is not None


@pytest.mark.asyncio
async def test_extract_facts_from_chunk_threads_conditional_from_attachments_schema():
    """End-to-end check that _extract_facts_from_chunk sends the right schema and parses attribution."""
    from hindsight_api.engine.response_models import LLMCallResult, TokenUsage
    from hindsight_api.engine.retain.fact_extraction import _extract_facts_from_chunk

    cfg = _extraction_config(mode="concise", causal=True, iso_pattern=True)
    cfg.retain_llm_max_retries = 0
    cfg.llm_max_retries = 0
    cfg.retain_llm_initial_backoff = 0.0
    cfg.llm_initial_backoff = 0.0
    cfg.retain_llm_max_backoff = 0.0
    cfg.llm_max_backoff = 0.0

    seen_schemas: list[dict] = []

    class _RecordingLLM:
        def __init__(self, reply: dict):
            self._reply = reply

        async def call(self, **kwargs):
            seen_schemas.append(strict_json_schema(kwargs["response_format"]))
            return LLMCallResult(content=self._reply, usage=TokenUsage())

    text_facts, _ = await _extract_facts_from_chunk(
        chunk="Alice deployed the billing service on Monday.",
        chunk_index=0,
        total_chunks=1,
        event_date=None,
        context="",
        llm_config=_RecordingLLM(
            {
                "facts": [
                    {
                        "what": "Alice deployed the billing service",
                        "when": "Monday",
                        "where": "N/A",
                        "who": "Alice",
                        "why": "N/A",
                        "fact_type": "world",
                    }
                ]
            }
        ),
        config=cfg,
    )
    assert len(text_facts) == 1
    assert text_facts[0].from_attachments is None
    assert "from_attachments" not in _fact_schema_def(seen_schemas[0])["properties"]

    att_facts, _ = await _extract_facts_from_chunk(
        chunk=CHUNK,
        chunk_index=0,
        total_chunks=1,
        event_date=None,
        context="",
        llm_config=_RecordingLLM(
            {
                "facts": [
                    {
                        "what": "Chart shows Q3 revenue growth",
                        "when": "Q3",
                        "where": "N/A",
                        "who": "N/A",
                        "why": "N/A",
                        "fact_type": "world",
                        "from_attachments": [1, 2],
                    }
                ]
            }
        ),
        config=cfg,
    )
    assert len(att_facts) == 1
    assert att_facts[0].from_attachments == [1, 2]
    assert "from_attachments" in _fact_schema_def(seen_schemas[1])["properties"]
