import json

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.services.narrative_adjudication import (
    NarrativeReviewError, adjudicate_completed_chapter, adjudicate_narrative_events,
)
from novel_generator.services.narrative_checkpoints import EVENT_TYPE, load_narrative_checkpoint_state
from test_autonomous_editorial import make_run

REAL = "Tessa watched the original deed burn to ash."
LIE = "She pointed to the empty folder and lied that the deed was intact."
PROSE = f"{REAL}\n\n{LIE}"
BURN = {"kind": "object", "object_id": "original-deed", "state": "destroyed", "excerpt": REAL}
FALSE_RETURN = {**BURN, "state": "present", "excerpt": LIE}
FORGED = {**BURN, "excerpt": "The original deed was returned and signed."}


class FakeLocal:
    base_url = "http://127.0.0.1:11434"

    def __init__(self, decisions, *, same_identity=False, shift=False):
        self.decisions = decisions
        self.same_identity = same_identity
        self.shift = shift
        self.calls = []

    def has_local_model_weights(self, model):
        return True

    def model_identity(self, model):
        digit = "a" if self.same_identity or model == "extractor" else "b"
        if self.shift and self.calls:
            digit = "c"
        return {"verified": True, "digest": digit * 64}

    def chat(self, model, messages):
        context = json.loads(messages[-1]["content"])
        assert context["actual_prose"] == PROSE
        self.calls.append((model, context))
        if model == "extractor":
            return json.dumps({"events": [BURN, FORGED, FALSE_RETURN]})
        assert [item["excerpt"] for item in context["proposals"]] == [REAL, LIE]
        return json.dumps({"decisions": self.decisions})


DECISIONS = [{"index": 1, "decision": "entailed"}, {"index": 2, "decision": "unsupported"}]


def check(client):
    return adjudicate_narrative_events(client, PROSE, extractor_model="extractor", reviewer_model="reviewer")


def test_only_independently_verified_literal_events_persist(configured_environment):
    with get_session_factory()() as session:
        run = make_run(session)
        run.chapters[0].content = PROSE
        session.commit()
        result = adjudicate_completed_chapter(
            session, run, 1, FakeLocal(DECISIONS), extractor_model="extractor", reviewer_model="reviewer",
        )
        assert result.proposed_count == 3 and result.grounded_count == 2
        assert [x.state for x in result.accepted] == ["destroyed"]
        snapshot = load_narrative_checkpoint_state(run)
        assert [x.event.state for x in snapshot.objects] == ["destroyed"]
        assert not snapshot.conflicts
        saved = [e.payload for e in run.events if e.event_type in {EVENT_TYPE, "narrative_checkpoint_adjudicated"}]
        assert len(saved) == 2
        assert all(REAL not in json.dumps(item) and LIE not in json.dumps(item) for item in saved)


@pytest.mark.parametrize("decisions", [
    [DECISIONS[0]], [DECISIONS[0], DECISIONS[0]],
    [DECISIONS[0], {"index": 3, "decision": "entailed"}],
])
def test_bad_reviewer_coverage_does_not_authorize_checkpoint(decisions):
    with pytest.raises(NarrativeReviewError, match="exactly once"):
        check(FakeLocal(decisions))


def test_ambiguous_verdict_cannot_enter_canon():
    result = check(FakeLocal([{"index": 1, "decision": "unclear"}, DECISIONS[1]]))
    assert not result.accepted


def test_remote_or_same_weights_fail_before_sending_prose():
    remote = FakeLocal(DECISIONS)
    remote.base_url = "https://example.invalid"
    with pytest.raises(NarrativeReviewError, match="local Ollama"):
        check(remote)
    same = FakeLocal(DECISIONS, same_identity=True)
    with pytest.raises(NarrativeReviewError, match="alias"):
        check(same)
    assert same.calls == remote.calls == []


def test_model_tag_shift_invalidates_completed_review():
    with pytest.raises(NarrativeReviewError, match="changed during adjudication"):
        check(FakeLocal(DECISIONS, shift=True))

def test_remote_model_alias_rejected_before_sending_prose():
    client = FakeLocal(DECISIONS)
    client.has_local_model_weights = lambda name: name != "reviewer"
    with pytest.raises(NarrativeReviewError, match="remote Ollama alias"):
        check(client)
    assert not client.calls


def test_local_weight_detection_rejects_remote_metadata_and_missing_format(monkeypatch):
    from novel_generator.services.narrative_adjudication import local_adjudication_client

    client = local_adjudication_client()
    local = {"details": {"format": "gguf"}, "model_info": {"general.architecture": "qwen"}}
    def show(body):
        monkeypatch.setattr(client, "_request", lambda method, path, **kwargs: body)
        return client.has_local_model_weights("local:latest")
    assert show(local)
    assert not show({**local, "remote_host": "https://example.invalid"})
    assert not show({**local, "remote_model": "cloud:latest"})
    assert not show({"model_info": local["model_info"]})
