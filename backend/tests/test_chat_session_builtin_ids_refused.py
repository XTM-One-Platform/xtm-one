"""A chat send's built-in selection names built-in groups only (#5257).

The REST send (``SendMessageRequest``) and the web stream send
(``WebChatSendRequest``) refuse a former id with the valid ones instead of
folding it: nothing a client sends under a former name is accepted.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.api.v1.chat import SendMessageRequest
from app.api.v1.chat_web_stream import WebChatSendRequest


@pytest.mark.parametrize(
    ("model", "base"),
    [
        (SendMessageRequest, {"content": "hi"}),
        (WebChatSendRequest, {"content": "hi", "conversation_id": "c"}),
    ],
)
def test_a_former_builtin_id_is_refused(model, base):
    with pytest.raises(ValidationError) as caught:
        model(**base, builtin_tool_ids=["observability", "inspect_my_traces"])
    assert "inspect_my_traces" in str(caught.value)
    assert "Valid ids" in str(caught.value)


@pytest.mark.parametrize(
    ("model", "base"),
    [
        (SendMessageRequest, {"content": "hi"}),
        (WebChatSendRequest, {"content": "hi", "conversation_id": "c"}),
    ],
)
def test_groups_pass_deduplicated_and_absent_or_empty_stay_as_sent(model, base):
    assert model(**base, builtin_tool_ids=["files", "web", "files"]).builtin_tool_ids == ["files", "web"]
    assert model(**base, builtin_tool_ids=[]).builtin_tool_ids == []
    assert model(**base).builtin_tool_ids is None
