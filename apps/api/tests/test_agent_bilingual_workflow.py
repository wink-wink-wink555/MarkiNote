"""Bilingual ordinary-turn, review preparation and approval contracts."""
from __future__ import annotations

from unittest.mock import Mock

import pytest

from markinote_api.modules.agent.schemas import ChatRequest
from markinote_api.modules.agent.tools import MUTATING_TOOLS, get_system_prompt
from markinote_api.modules.agent.workflow import (
    EditTurn,
    _folder_names,
    _path_names,
    classify_intent,
    instruction_text,
    resolve_reply_language,
)

from .test_agent_task_resume import propose, scripted, tasks, workspace  # noqa: F401
from .test_agent_workflow_contract import _chat, _conversation, _results, _state

# Paired natural-language expressions from the follow-up audit plus additional
# ordinary instructions. Each pair is checked with all four selected modes.
PAIRS = [
    ("ask", "请阅读当前文档，告诉我现在的状态是什么。如果我要将状态改为“审核通过”，应该修改哪里？先不要修改任何文件。",
     "Read the current document and tell me its status. If I wanted to change it to approved, where would I edit? Do not modify any files yet."),
    ("ask", "只告诉我应该修改哪里。", "Just tell me which part I should edit."),
    ("edit", "请把状态从待确认改为通过，正文不要改。",
     "Change the status from pending to approved. Do not change the rest of the document."),
    ("edit", "请修改状态，其他内容不要修改。", "Edit the status only; do not edit anything else."),
    ("edit", "请把当前文档的标题改为“如何部署”。", "Change the current document title to “How to Deploy”."),
    ("edit", "请在当前文档中添加一段总结。", "Add a summary paragraph to the current document."),
    ("auto", "请总结当前文档并提出改进建议。", "Summarize the current document and suggest improvements."),
    ("review", "请把状态改为已通过，先供我审阅。",
     "Change the status to approved, but show it for my review before applying it."),
    ("edit", "请将状态改为已审核。", "Replace the status with reviewed."),
    ("edit", "请先看一下如何修改当前文档，然后把状态改为审核通过。",
     "First consider how to edit the document, then change its status to approved."),
    ("edit", "修改状态但是不要修改标题。", "Change the status but don't change the title."),
    ("ask", "请给出修改建议。", "Please suggest changes to the current document."),
    ("ask", "暂不要修改任何文件。", "Never change any file."),
    ("edit", "将内容追加到当前文档末尾。", "Append a paragraph to the current document."),
    ("ask", "请只解释示例“请修改 A.md”的意思。", "Just explain this example: “Please edit A.md”."),
    ("ask", "先不要对当前文档进行任何修改。", "Do not make any changes."),
    ("ask", "当前文档的状态是什么？", "What is the current document status?"),
]


@pytest.mark.parametrize("expected,zh,en", PAIRS)
@pytest.mark.parametrize("language", ["zh-CN", "en"])
@pytest.mark.parametrize("requested", ["auto", "ask", "edit", "review"])
@pytest.mark.parametrize("write", [False, True])
def test_bilingual_intent_and_permission_matrix(expected, zh, en, language, requested, write):
    request = ChatRequest(
        message=zh if language == "zh-CN" else en, intent=requested,
        language=language, allow_write_tools=write,
    )
    mode, reason = classify_intent(request)
    if requested == "ask" or expected == "ask" or (expected == "auto" and requested != "auto"):
        actual = "ask"
    elif requested == "review" or expected == "review":
        actual = "review"
    elif requested == "edit":
        actual = "edit"
    else:
        actual = expected
    assert mode == actual
    policy = EditTurn(request, mode, intent_reason=reason).write_policy
    assert policy == (
        "review_only" if actual == "review"
        else "authorized" if actual == "edit" and write
        else "read_only"
    )


@pytest.mark.parametrize("message,ui,preference,expected", [
    ("请解释这篇文档。", "en", "auto", "zh-CN"),
    ("Please summarize the current document.", "zh-CN", "auto", "en"),
    ("Please change A.md's title to “中文示例”。", "zh-CN", "auto", "en"),
    ("请解释这篇文档。", "en", "interface", "en"),
    ("Please summarize the document.", "en", "zh-CN", "zh-CN"),
    ("この文書を説明してください。", "en", "auto", "ja"),
    ("Bonjour, veuillez résumer ce document.", "en", "auto", "fr"),
])
def test_reply_language_selection(message, ui, preference, expected):
    assert resolve_reply_language(ChatRequest(message=message, language=ui, reply_language=preference)) == expected


@pytest.mark.parametrize("message,expected", [
    ("Explain “Edit the title” and don't change it.", "Explain   and don't change it."),
    ("请解释「修改文档」和『新建文件』。", "请解释 和 。"),
    ("Example: ```md\nEdit the file.\n``` Please explain.", "Example:   Please explain."),
    ('Explain this "unfinished example', 'Explain this "unfinished example'),
    ("Explain 'edit' in the note.", "Explain   in the note."),
])
def test_instruction_quoted_text_is_not_a_command(message, expected):
    assert instruction_text(message) == expected


@pytest.mark.parametrize("message,expected", [
    ("Edit `daily notes.md` and A.txt.", ["daily notes.md", "A.txt"]),
    ("参考 A.md，修改「工作笔记.markdown」", ["A.md", "工作笔记.markdown"]),
    ("Update notes.md? Add section B.MD.", ["notes.md", "B.MD"]),
    ("Explain notes.md.backup.", []),
])
def test_file_name_scanner_preserves_document_boundaries(message, expected):
    assert [name for name, _, _ in _path_names(message)] == expected


@pytest.mark.parametrize("message,expected", [
    ("Move A.md to folder `my archive`", ["my archive"]),
    ("删除目录「归档」", ["归档"]),
    ("Create directory notes/weekly", ["notes/weekly"]),
])
def test_folder_name_scanner_preserves_quoted_and_plain_paths(message, expected):
    assert list(_folder_names(message)) == expected


@pytest.mark.parametrize("language,message", [
    ("zh-CN", "请将 A.md 中的 original 修改为 reviewed。"),
    ("en", "Edit A.md, replacing original with reviewed."),
])
def test_review_without_global_write_has_exact_approval(workspace, language, message):  # noqa: F811
    client, service, folder = workspace
    note = folder / "A.md"
    before = service.documents.read("A.md")
    groups_before = list(service.settings.backups_folder.glob("*/manifest.json"))
    service.provider_stream = propose("A.md")
    result = _chat(client, message=message, language=language, intent="review",
                   context_file="A.md", allow_write_tools=False)
    assert _state(result) == "waiting_approval"
    receipt, = _results(result)
    proposal = receipt["approval"]
    assert proposal["requested_review"] and proposal["target"] == "A.md"
    assert "-original" in proposal["preview"] and "+reviewed" in proposal["preview"]
    assert not receipt.get("backup_info")
    assert service.documents.read("A.md") == before
    assert list(service.settings.backups_folder.glob("*/manifest.json")) == groups_before
    cid = _conversation(result)
    scope = result[-1]["data"]["scope"]
    assert scope["write_policy"] == "review_only" and scope["write_enabled"] is False
    service.provider_stream = Mock(side_effect=AssertionError("decisions are local"))
    denied = _chat(client, message="Deny", conversation_id=cid, approval_id=proposal["id"],
                   approval_decision="deny", api_key=None, allow_write_tools=False)
    assert _results(denied)[0]["approval"]["status"] == "denied"
    assert service.documents.read("A.md") == before
    denied_again = _chat(client, message="Deny again", conversation_id=cid, approval_id=proposal["id"],
                         approval_decision="deny", api_key=None, allow_write_tools=False)
    assert _results(denied_again)[0]["approval"]["status"] == "denied"
    assert denied_again[-1]["data"].get("message_id") is None
    service.provider_stream = propose("A.md")
    result = _chat(client, message=message, language=language, intent="review",
                   context_file="A.md", allow_write_tools=False)
    cid = _conversation(result)
    proposal = _results(result)[0]["approval"]
    service.provider_stream = Mock(side_effect=AssertionError("decisions are local"))
    approved = _chat(client, message="Approve", conversation_id=cid, approval_id=proposal["id"],
                     approval_decision="approve", api_key=None, allow_write_tools=False)
    assert _results(approved)[0]["approval"]["status"] == "approved"
    assert note.read_text(encoding="utf-8") == "reviewed"
    assert approved[-1]["data"]["scope"]["write_policy"] == "approval_decision"
    assert approved[-1]["data"]["scope"]["one_time_authorization"] is True
    assert approved[-1]["data"]["message_kind"] == "approval_decision"


@pytest.mark.parametrize("language,edit,continuation", [
    ("zh-CN", "请修改 B.md 的状态。", "继续"),
    ("en", "Edit the status in B.md.", "Continue"),
])
def test_ask_continuation_remains_read_only_and_task_button_resumes(workspace, language, edit, continuation):  # noqa: F811
    client, service, folder = workspace
    service.provider_stream = Mock(side_effect=AssertionError("explicit disabled edit is local"))
    paused = _chat(client, message=edit, language=language, intent="edit",
                   context_file="A.md", allow_write_tools=False)
    cid = _conversation(paused)
    task, = tasks(client, cid)

    def answer(_messages, tool_specs, *_args):
        assert {t["function"]["name"] for t in tool_specs}.isdisjoint(MUTATING_TOOLS)
        yield {"type": "content", "content": "Read-only answer."}
        yield {"type": "done"}

    service.provider_stream = answer
    asked = _chat(client, message=continuation, language=language, conversation_id=cid,
                  intent="ask", context_file="C.md", allow_write_tools=True)
    assert _state(asked) == "completed" and not _results(asked)
    assert tasks(client, cid) == [task]
    assert asked[-1]["data"]["scope"]["write_policy"] == "read_only"
    assert asked[-1]["data"]["scope"]["requested_intent"] == "ask"
    service.provider_stream = propose("B.md")
    resumed = _chat(client, message="Resume task", language=language, conversation_id=cid,
                    intent="ask", allow_write_tools=False, task_id=task["id"],
                    task_revision=task["revision"], task_action="resume", task_write_grant=True)
    assert _state(resumed) == "waiting_approval"
    assert _results(resumed)[0]["approval"]["target"] == "B.md"
    scope = resumed[-1]["data"]["scope"]
    assert scope["intent_reason"] == "task_resume" and scope["write_policy"] == "review_only"
    assert scope["one_time_authorization"] and not scope["write_enabled"]
    assert all((folder / name).read_text(encoding="utf-8") == "original" for name in ("A.md", "B.md", "C.md"))


def test_unknown_auto_editable_context_requires_review(workspace):  # noqa: F811
    client, service, folder = workspace
    service.provider_stream = propose("A.md")
    result = _chat(client, message="A better version, please.", context_file="A.md", allow_write_tools=True)
    assert _state(result) == "waiting_approval"
    assert _results(result)[0]["approval"]["requested_review"]
    assert result[-1]["data"]["scope"]["write_policy"] == "review_only"
    assert (folder / "A.md").read_text(encoding="utf-8") == "original"


@pytest.mark.parametrize("language,message", [
    ("zh-CN", "请修改 B.md 的 original 为 reviewed。"),
    ("en", "Edit B.md, replacing original with reviewed."),
])
def test_stale_review_keeps_human_edit_and_reprepares_without_global_write(workspace, language, message):  # noqa: F811
    client, service, folder = workspace
    service.provider_stream = propose("B.md")
    first = _chat(client, message=message, intent="review", language=language, context_file="B.md",
                  allow_write_tools=False)
    assert _state(first) == "waiting_approval"
    cid = _conversation(first)
    proposal_id = _results(first)[0]["approval"]["id"]
    baseline = service.documents.read("B.md")["version"]
    service.documents.save("B.md", "original\nhuman note", expected_version=baseline)
    service.provider_stream = Mock(side_effect=AssertionError("decision must stay local"))
    stale = _chat(client, message="Approve", conversation_id=cid, approval_id=proposal_id,
                  approval_decision="approve", api_key=None, allow_write_tools=False)
    assert _results(stale)[0]["code"] == "document_version_conflict"
    assert (folder / "B.md").read_text(encoding="utf-8") == "original\nhuman note"
    task, = tasks(client, cid)
    assert task["reason"] == "review_again"

    service.provider_stream = scripted(("edit_file", {"path": "B.md", "old_text": "original", "new_text": "reviewed"}))
    resumed = _chat(client, message="Resume task", conversation_id=cid, task_id=task["id"],
                    task_action="resume", task_revision=task["revision"], allow_write_tools=False)
    assert _state(resumed) == "waiting_approval"
    new_id = _results(resumed)[0]["approval"]["id"]
    assert new_id != proposal_id and (folder / "B.md").read_text(encoding="utf-8") == "original\nhuman note"
    service.provider_stream = Mock(side_effect=AssertionError("decision must stay local"))
    resolved = _chat(client, message="Approve", conversation_id=cid, approval_id=new_id,
                     approval_decision="approve", api_key=None, allow_write_tools=False)
    assert _results(resolved)[0]["approval"]["status"] == "approved"
    assert (folder / "B.md").read_text(encoding="utf-8") == "reviewed\nhuman note"


def test_authoritative_scope_and_revision_match_history(workspace):  # noqa: F811
    client, service, _ = workspace

    def answer(messages, tool_specs, *_args):
        assert messages[0]["content"] == get_system_prompt("zh-CN")
        assert {t["function"]["name"] for t in tool_specs}.isdisjoint(MUTATING_TOOLS)
        yield {"type": "content", "content": "说明。"}
        yield {"type": "done"}

    service.provider_stream = answer
    events = _chat(client, message="只解释内容，先不要修改。", language="en",
                   reply_language="auto", intent="auto", allow_write_tools=True, context_file="A.md")
    first = events[0]["data"]
    final = events[-1]["data"]
    assert first["message_id"] == final["message_id"]
    assert first["message_kind"] == "message"
    assert final["revision"] > first["revision"]
    cid = _conversation(events)
    detail = client.get(f"/api/v1/conversations/{cid}").json()["conversation"]
    user_message = next(m for m in detail["messages"] if m["role"] == "user")
    assert user_message["message_id"] == final["message_id"]
    assert detail["revision"] == final["revision"]
    assert user_message["scope"]["requested_intent"] == "auto"
    assert user_message["scope"]["intent"] == "ask"
    assert user_message["scope"]["write_policy"] == "read_only"
    assert user_message["scope"]["language"] == "en"
    assert user_message["scope"]["reply_language"] == "zh-CN"
