"""Exact source anchors avoid the greedy suffix cascade without conflating copies."""

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from hindsight_api.engine.memories.base import MemoriesExtension
from hindsight_api.engine.memories.postgres import PostgresMemories
from hindsight_api.engine.retain.fact_extraction import chunk_text
from hindsight_api.engine.retain.stable_chunks import (
    MAX_STABLE_CHUNKS,
    MAX_STABLE_SOURCE_CHARS,
    ChunkSnapshot,
    fits_stable_chunk_budget,
    plan_stable_chunks,
)


def _line(index: int) -> str:
    return json.dumps(
        {"role": "user", "content": f"Fixture {index}: " + "source evidence unchanged. " * (4 + index % 5)}
    )


def _snapshot(body: str, size: int) -> list[ChunkSnapshot]:
    return [
        ChunkSnapshot(f"bank_doc_{index}", index, hashlib.sha256(text.encode()).hexdigest(), text)
        for index, text in enumerate(chunk_text(body, size, structured_chunk_size=size))
    ]


@pytest.mark.parametrize("size", [3000, 12000])
@pytest.mark.parametrize("change", ["unchanged", "append", "edit", "insert", "delete", "insert_append"])
def test_exact_anchors_keep_the_unchanged_suffix(size: int, change: str) -> None:
    before = [_line(i) for i in range(2400)]
    after = list(before)
    if change == "edit":
        after[900] = after[900].replace("unchanged", "corrected", 1)
    elif change in {"insert", "insert_append"}:
        after.insert(900, _line(9000))
    elif change == "delete":
        del after[900]
    if change in {"append", "insert_append"}:
        after.extend(_line(i) for i in range(2400, 2450))
    old_body, new_body = "\n".join(before), "\n".join(after)
    old = _snapshot(old_body, size)
    plan = plan_stable_chunks(old_body, new_body, old, max_chars=size, structured_chunk_size=size)
    assert plan is not None
    assert "\n".join(chunk.text for chunk in plan.chunks) == new_body
    assert len(plan.reused_ids) >= len(old) - 2
    assert len(plan.obsolete_ids) <= 2
    assert len(plan.reused_ids) == sum(chunk.reuse_from is not None for chunk in plan.chunks)
    assert all(chunk_text(chunk.text, size, structured_chunk_size=size) == [chunk.text] for chunk in plan.chunks)
    if change in {"insert", "insert_append"}:
        assert plan.moved_count > 0
    if change == "unchanged":
        assert plan.extraction_indices == [] and plan.obsolete_ids == [] and plan.moved_count == 0


def test_repeated_old_chunks_are_never_matched_as_a_hash_set() -> None:
    texts = [_line(1), _line(2), _line(2), _line(3)]
    body = "\n".join(texts)
    old = [
        ChunkSnapshot(f"bank_doc_{i}", i, hashlib.sha256(text.encode()).hexdigest(), text)
        for i, text in enumerate(texts)
    ]
    new_body = "\n".join([texts[0], _line(9), *texts[1:]])
    plan = plan_stable_chunks(body, new_body, old, max_chars=400, structured_chunk_size=400)
    assert plan is not None
    assert plan.reused_ids == {old[0].chunk_id, old[3].chunk_id}
    assert old[1].chunk_id in plan.obsolete_ids and old[2].chunk_id in plan.obsolete_ids
    assert "\n".join(chunk.text for chunk in plan.chunks) == new_body


def test_new_duplicate_before_the_cursor_is_not_a_unique_occurrence() -> None:
    lines = [json.dumps({"role": "user", "content": letter + "x" * 20}) for letter in "ABC"]
    body = "\n".join(lines)
    old = _snapshot(body, 55)
    assert len(old) == 3
    after = "\n".join([lines[1], lines[0], lines[1], lines[2]])
    plan = plan_stable_chunks(body, after, old, max_chars=55, structured_chunk_size=55)
    assert plan is not None
    assert old[1].chunk_id not in plan.reused_ids
    assert old[1].chunk_id in plan.obsolete_ids
    assert plan.reused_ids == {old[0].chunk_id, old[2].chunk_id}
    assert "\n".join(chunk.text for chunk in plan.chunks) == after


def test_completed_same_body_with_a_short_tail_is_not_partial_recovery() -> None:
    body = "\n".join([_line(1), json.dumps({"role": "user", "content": "short"})])
    old = _snapshot(body, 200)
    assert len(old[-1].chunk_text) < 128
    plan = plan_stable_chunks(body, body, old, max_chars=200, structured_chunk_size=200)
    assert plan is not None and plan.extraction_indices == [] and plan.obsolete_ids == []


@pytest.mark.parametrize("kind", ["plain", "array", "missing_body", "corrupt_hash", "oversize", "gapped_indices"])
def test_unsupported_or_unverified_inputs_keep_the_old_path(kind: str) -> None:
    body = "\n".join(_line(i) for i in range(20))
    old = _snapshot(body, 400)
    before, after = body, body
    if kind == "plain":
        before = after = "plain prose " * 100
    elif kind == "array":
        before = after = json.dumps([{"content": "a"}, {"content": "b"}])
    elif kind == "missing_body":
        before = None
    elif kind == "corrupt_hash":
        old[0] = replace(old[0], content_hash="unverified")
    elif kind == "oversize":
        after = body + "x" * MAX_STABLE_SOURCE_CHARS
    else:
        old[1] = replace(old[1], chunk_index=100)
    assert plan_stable_chunks(before, after, old, max_chars=400, structured_chunk_size=400) is None


@pytest.mark.parametrize("count, fits", [(MAX_STABLE_CHUNKS, True), (MAX_STABLE_CHUNKS + 1, False)])
def test_outer_splitter_budget_declines_before_more_than_512_chunks(count: int, fits: bool) -> None:
    body = "\n".join(json.dumps({"role": "user", "content": f"Fixture {i:04d}"}) for i in range(count))
    assert len(body) < MAX_STABLE_SOURCE_CHARS and len(chunk_text(body, 55, structured_chunk_size=55)) == count
    assert fits_stable_chunk_budget(body, 55, 55) is fits


def test_capability_is_explicit_and_postgres_only() -> None:
    # Base implementation is intentionally safe for all external store variants.
    assert MemoriesExtension.supports_stable_chunk_reuse(object(), SimpleNamespace(backend_type="postgresql")) is False
    store = PostgresMemories.__new__(PostgresMemories)
    assert store.supports_stable_chunk_reuse(SimpleNamespace(backend_type="postgresql")) is True
    assert store.supports_stable_chunk_reuse(SimpleNamespace(backend_type="oracle")) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tail",
    [
        json.dumps({"role": "user", "content": "Follow-up turn referencing earlier topic."}),
        json.dumps({"role": "system", "event": "metadata_without_content_key"}),
    ],
)
async def test_scan_append_yields_cleanly_even_when_stable_chunks_enabled(
    monkeypatch: pytest.MonkeyPatch, tail: str
) -> None:
    """Scan-chunked conversation appends never run stable_plan and frozen together, even on mixed JSONL tails."""
    from hindsight_api.engine.memories import set_memories
    from hindsight_api.engine.memories.base import DocumentChunkState, ExistingChunk
    from hindsight_api.engine.retain import chunk_storage, orchestrator
    from hindsight_api.engine.retain.types import RetainContent

    stored_body = "\n".join(
        json.dumps({"role": "user" if i % 2 == 0 else "assistant", "content": f"Turn {i}: " + "detail " * 80})
        for i in range(8)
    )
    assert len(stored_body) > orchestrator.APPEND_CHUNK_CHARS
    stored_hash = chunk_storage.compute_chunk_hash(stored_body)
    existing = [ExistingChunk(chunk_id="bank_doc_0", chunk_index=0, content_hash=stored_hash)]

    calls: dict[str, int] = {"load_stable_chunks": 0, "frozen_append": 0}
    captured_earlier: list[str] = []

    class _FakeStore:
        def store_owned_for(self, _bank_id: str) -> bool:
            return False

        def supports_stable_chunk_reuse(self, _pool: object) -> bool:
            return True

        async def load_document_chunks(self, **_kwargs: object) -> DocumentChunkState:
            return DocumentChunkState(
                content_hash=hashlib.sha256(stored_body.encode()).hexdigest(),
                tags=[],
                original_text=stored_body,
                chunks=existing,
            )

        async def load_stable_chunks(self, **_kwargs: object) -> list[ChunkSnapshot]:
            calls["load_stable_chunks"] += 1
            raise AssertionError("stable chunk planning must not run on a scan-conversation append")

        async def list_document_chunks(self, **_kwargs: object) -> dict[str, object]:
            return {"items": [{"chunk_index": 0, "chunk_text": stored_body}]}

    real_frozen = orchestrator._frozen_append_chunks

    async def _spy_frozen(*args: object, **kwargs: object) -> object:
        calls["frozen_append"] += 1
        return await real_frozen(*args, **kwargs)  # type: ignore[arg-type]

    class _StopAfterPlan(Exception):
        pass

    def _spy_build_delta(
        contents: list[RetainContent],
        new_chunks_with_contents: dict[int, str],
        chunks_to_process: list[int],
        event_dates: object = None,
        earlier_text: str = "",
    ) -> tuple[list[RetainContent], dict[int, int]]:
        assert list(new_chunks_with_contents.keys()) == [0, 1]
        assert new_chunks_with_contents[0] == stored_body
        assert new_chunks_with_contents[1] == tail
        assert chunks_to_process == [1]
        captured_earlier.append(earlier_text)
        raise _StopAfterPlan()

    monkeypatch.setattr(orchestrator, "_frozen_append_chunks", _spy_frozen)
    monkeypatch.setattr(orchestrator, "_build_delta_contents", _spy_build_delta)

    combined = f"{stored_body}\n{tail}"
    config = SimpleNamespace(
        retain_stable_chunks=True,
        retain_chunking="scan",
        retain_extraction_mode="concise",
        retain_batch_enabled=False,
        store_document_text=True,
        retain_chunk_size=3000,
        retain_structured_chunk_size=3000,
    )
    set_memories(_FakeStore())  # type: ignore[arg-type]
    try:
        with pytest.raises(_StopAfterPlan):
            await orchestrator._try_delta_retain(
                pool=object(),
                embeddings_model=object(),
                llm_config=object(),
                entity_resolver=None,
                format_date_fn=lambda d: "",
                bank_id="bank",
                contents=[RetainContent(content=combined)],
                contents_dicts=[{"content": combined, "document_id": "doc"}],
                config=config,  # type: ignore[arg-type]
                document_id="doc",
                document_tags=[],
                fact_type_override=None,
                start_time=0.0,
                operation_id=None,
                schema=None,
                log_buffer=[],
                outbox_callback=None,
                single_input=True,
                append_split=orchestrator._AppendSplit(stored_body=stored_body, tail=tail),
            )
    finally:
        set_memories(None)

    assert calls["load_stable_chunks"] == 0
    assert calls["frozen_append"] == 1
    assert captured_earlier == [stored_body]
