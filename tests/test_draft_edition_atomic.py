import os
from hashlib import sha256

import pytest

from novel_generator.dependencies import get_session_factory
from novel_generator.services.draft_editions import edition_event, edition_path, save_draft_edition
from test_autonomous_editorial import make_run


@pytest.mark.parametrize("stage", ["first-draft", "structural-draft"])
@pytest.mark.parametrize("same_snapshot", [False, True])
def test_worker_preserves_snapshot_that_appears_during_write(
    configured_environment, tmp_path, monkeypatch, stage, same_snapshot,
):
    with get_session_factory()() as session:
        run = make_run(session, chapters=2)
        original_prose = [chapter.content for chapter in run.chapters]
        path = edition_path(tmp_path, run.id, stage)
        original_fsync = os.fsync
        captured = []

        def write_competing_snapshot(fd):
            original_fsync(fd)
            if captured:
                return
            temp, = path.parent.glob(f"{stage}-*")
            expected = temp.read_bytes() if same_snapshot else b"An earlier preserved snapshot"
            path.write_bytes(expected)
            captured.append(expected)

        monkeypatch.setattr(os, "fsync", write_competing_snapshot)
        if same_snapshot:
            result = save_draft_edition(session, run, run.chapters, tmp_path, stage)
            assert result["sha256"] == sha256(captured[0]).hexdigest()
            assert edition_event(session, run.id, stage).payload == result
        else:
            with pytest.raises(RuntimeError, match="differs from saved source"):
                save_draft_edition(session, run, run.chapters, tmp_path, stage)
            assert edition_event(session, run.id, stage) is None
        assert path.read_bytes() == captured[0]
        assert list(path.parent.iterdir()) == [path]
        assert [chapter.content for chapter in run.chapters] == original_prose
