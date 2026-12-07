import pytest
from pydantic import ValidationError

from app.models import SubmitDocument, digest, mock_summary, mock_tags


def test_hash_uses_exact_content_not_title_or_normalized_summary():
    a = SubmitDocument(user_id="alice", title=" A ", content="a  b")
    b = SubmitDocument(user_id="alice", title="B", content="a b")
    assert a.title == "A"
    assert mock_summary(a.content) == mock_summary(b.content)
    assert digest(a.content) != digest(b.content)
    assert mock_tags("Cohort cohort Trends") == ["cohort", "trends"]


@pytest.mark.parametrize("change", [{"content": " \t"}, {"title": " "}, {"client_doc_ref": "x/y"},
                                    {"user_id": "../alice"}, {"status": "completed"}])
def test_invalid_submission(change):
    with pytest.raises(ValidationError):
        SubmitDocument.model_validate({"user_id": "alice", "title": "Report", "content": "ok", **change})
