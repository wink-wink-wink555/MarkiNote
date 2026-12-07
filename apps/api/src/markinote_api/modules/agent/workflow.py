"""Bind a requested edit to its user-selected resources across model turns."""
from __future__ import annotations

import re
import uuid
from bisect import bisect_right
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from markinote_api.modules.agent.schemas import ChatRequest, Intent, Locale, WritePolicy
from markinote_api.modules.conversations.tasks import pending_tasks, task_records
from markinote_api.modules.documents.service import DocumentService
from markinote_api.platform.errors import Problem
from markinote_api.platform.paths import PathValidationError, normalize_relative_path

_CONTINUE = re.compile(r"(?:继续(?:此任务|修改|执行)?|同意|确认|continue|resume|proceed|yes|continuer|reprendre|続けて|再開)[。.!！ ]*", re.I)
# Classify the instruction, not quoted titles, snippets, or example text.
# Single quotes inside a word (e.g. don't) are ordinary apostrophes.
_QUOTE_END = {"`": "`", "「": "」", "『": "』", "“": "”", "‘": "’", '"': '"', "'": "'"}
_WORD = re.compile(r"\w")
_CLAUSE = re.compile(
    r"[，,。.!！？?；;：:\n]+|(?:然后|接着|随后|但是|不过)|"
    r"\b(?:then|after that|but|however)\b|\band\s+(?=(?:do not|don't|never)\b)",
    re.I,
)
_EDIT = re.compile(
    r"修改|改为|改成|替换|新建|创建|删除|重命名|移动|移到|放进|更新|编辑|重写|写入|覆盖|"
    r"添加|追加|补充|增加|插入|修订|润色|优化|"
    r"\b(?:edit|modify|update|replace|rename|move|delete|create|change|append|add|insert|rewrite|revise|overwrite|fix)\b|"
    r"\b(?:write|put)\b.{0,60}\b(?:in|into|to)\b.{0,40}\b(?:document|file|folder|note)\b|"
    r"\b(?:modifier|remplacer|renommer|supprimer|ajouter|réécrire)\b|変更|書き換え|作成|編集|削除",
    re.I,
)
_NEGATION = re.compile(
    r"(?:不要|禁止|别|不得|不许|暂不|先不)(?:再|直接|进行|实际|立即|自行|先|现在|真的|擅自|任何|一切|所有|对(?:当前)?(?:文档|文件))*"
    r"(?:动手|修改|更改|改动|改|写|执行|删|移|重命名|替换|更新|编辑|创建|新建|覆盖|添加|追加)|"
    r"(?:不要|禁止|别|不得|不许)(?:把|将)[^，。；;]{0,30}(?:改为|改成|写入|替换|移动)|"
    r"(?:先不要|不要|别)动(?:任何|当前|这[个篇份])?(?:文档|文件)|"
    r"\b(?:do not|don't|don’t|never|without|must not|please don't)\s+(?:actually\s+|directly\s+|yet\s+)?"
    r"(?:edit|change|modify|write|delete|move|rename|replace|update|overwrite|create|alter|add|touch|apply|execute)\b|"
    r"\b(?:do not|don't|don’t|never)\s+(?:make any changes|make changes|want (?:you|the assistant) to (?:edit|change|modify|write))\b|"
    r"\bne (?:pas |jamais )?(?:modifier|supprimer|écrire|déplacer)|(?:変更|削除|編集|移動)(?:せず|しない)",
    re.I,
)
_LOCAL_EXCLUSION = re.compile(
    r"其余|其它|其他|剩余|别的|之外|以外|除此|正文|标题|格式|排版|目录|标点|"
    r"\b(?:the rest|anything else|everything else|other|remaining|body|title|heading|formatting|layout|punctuation)\b",
    re.I,
)
_INFORMATION_REQUEST = re.compile(
    r"仅(?:告诉|说明|解释|分析|回答)|只(?:告诉|说明|解释|分析|回答)|"
    r"应该(?:修改|改|编辑)(?:哪里|哪|什么)|怎么(?:样)?(?:修改|改|修)|怎样|如何|"
    r"如果|假设|想知道|(?:给|提出|提供|列出|有什么|有哪些).{0,18}(?:修改|优化|编辑|修订)建议|"
    r"\b(?:how|where|which|why|what)\b.{0,100}\b(?:edits?|changes?|modify|updates?|replace|write|create|rename|delete|move|add|fix)\b|"
    r"\b(?:just|only)\s+(?:tell|explain|describe|show|answer|analyze)\b|"
    r"\b(?:suggest|recommend)\b.{0,80}\b(?:edits?|changes?|updates?)\b|"
    r"\b(?:if i|what if|suppose|should i|could i|would i|wanted to)\b|comment (?:modifier|changer)",
    re.I,
)
_READ = re.compile(
    r"阅读|读取|分析|解释|回答|告诉|总结|概括|比较|查找|搜索|建议|"
    r"\b(?:read|summarize|summary|explain|describe|analyze|analyse|compare|answer|tell|suggest|search|find)\b",
    re.I,
)
_QUESTION_ONLY = re.compile(
    r"是什么|为什么|有哪些|有什么|应该在哪里|"
    r"^\s*(?:what|where|which|why|how|who|when)\b",
    re.I,
)
_REVIEW = re.compile(
    r"供我审|先.{0,4}审阅|先.{0,4}审批|等我(?:确认|批准)|审阅后|先.{0,8}(?:看看|预览).*修改|"
    r"before (?:applying|writing|editing)|for (?:my )?review|wait for (?:my )?approval|pour validation|承認してから",
    re.I,
)
_PATH_OPEN = "`「『“\"'"
_PATH_CLOSE = "`」』”\"'"
_PATH_STOP = re.compile(r"""[`」』”"'\n]""")
_PATH_TOKEN = re.compile(r"""[^\s,`「」『』“”"'，。、《》：:;；()（）]+""")
_PATH_SUFFIX = re.compile(r"\.(?:markdown|md|txt)(?=$|\.(?=$|\s|[?!,;])|[^a-zA-Z0-9_.-])", re.I)
_FILE_END = (".md", ".markdown", ".txt")


_FOLDER = re.compile(r"(?:目录|文件夹|\b(?:folder|directory|dossier)\b|フォルダー)", re.I)
_SPACE = re.compile(r"\s*")
_FOLDER_TOKEN = re.compile(r"[\w./-]+")
_FOLDER_OPEN = "`「“\""
_FOLDER_CLOSE = "`」”\""
_FOLDER_STOP = re.compile(r"""[`」”"\n]""")


def continuing(message: str) -> bool:
    return bool(_CONTINUE.fullmatch(message.strip()))


def instruction_text(message: str) -> str:
    # Index delimiter positions once instead of rescanning the same suffix for
    # each possible opening quote. Preserve unmatched text and apostrophes.
    positions: dict[str, list[int]] = {key: [] for key in set(_QUOTE_END.values()) | {"\n", "```"}}
    for index, char in enumerate(message):
        if char in positions:
            positions[char].append(index)
        if char == "`" and message.startswith("```", index):
            positions["```"].append(index)
    parts: list[str] = []
    index = start = 0
    while index < len(message):
        char = message[index]
        end = -1
        if char == "`" and message.startswith("```", index):
            close = _next_position(positions["```"], index + 2)
            if close is not None:
                end = close + 3
        if end < 0 and char in _QUOTE_END:
            close = _next_position(positions[_QUOTE_END[char]], index)
            newline = _next_position(positions["\n"], index) if char in "`\"'" else None
            if close is not None and (newline is None or close < newline):
                previous_word = index > 0 and _WORD.fullmatch(message[index - 1])
                next_word = close + 1 < len(message) and _WORD.fullmatch(message[close + 1])
                if char != "'" or (not previous_word and not next_word):
                    end = close + 1
        if end < 0:
            index += 1
            continue
        parts.extend((message[start:index], " "))
        index = start = end
    parts.append(message[start:])
    return "".join(parts)


def _next_position(positions: list[int], index: int) -> int | None:
    following = bisect_right(positions, index)
    return positions[following] if following < len(positions) else None


def _path_names(message: str) -> Iterator[tuple[str, bool, int]]:
    """Recognize named files with bounded work per character or delimiter."""
    stops = [match.start() for match in _PATH_STOP.finditer(message)]
    index = 0
    while index < len(message):
        if message[index] in _PATH_OPEN:
            close = _next_position(stops, index)
            if close is not None and message[close] in _PATH_CLOSE and close > index + 1:
                tail = message[max(index + 1, close - 9):close].lower()
                if any(tail.endswith(extension) and close - index - 1 > len(extension) for extension in _FILE_END):
                    yield message[index + 1:close], True, index
                    index = close + 1
                    continue
        token = _PATH_TOKEN.match(message, index)
        if token is None:
            index += 1
            continue
        start = index
        for suffix in _PATH_SUFFIX.finditer(message, index, token.end()):
            if suffix.start() > start:
                yield message[start:suffix.end()], False, start
                start = suffix.end()
        index = token.end()


def _folder_names(message: str) -> Iterator[str]:
    stops = [match.start() for match in _FOLDER_STOP.finditer(message)]
    consumed = 0
    for prefix in _FOLDER.finditer(message):
        if prefix.start() < consumed:
            continue
        space = _SPACE.match(message, prefix.end())
        index = space.end() if space else prefix.end()
        if index >= len(message):
            continue
        if message[index] in _FOLDER_OPEN:
            close = _next_position(stops, index)
            if close is not None and message[close] in _FOLDER_CLOSE and close > index + 1:
                yield message[index + 1:close]
                consumed = close + 1
        else:
            token = _FOLDER_TOKEN.match(message, index)
            if token:
                yield token.group()
                consumed = token.end()


def classify_intent(request: ChatRequest) -> tuple[Intent, str]:
    """Separate the requested mode from the effective ordinary-turn intent."""
    if request.intent == "ask":
        return "ask", "explicit_ask"

    text = instruction_text(request.message)
    clauses = [clause.strip() for clause in _CLAUSE.split(text) if clause.strip()]
    negations = [clause for clause in clauses if _NEGATION.search(clause)]
    affirmative = any(
        _EDIT.search(clause) and not _NEGATION.search(clause) and not _INFORMATION_REQUEST.search(clause)
        for clause in clauses
    )
    review_requested = bool(_REVIEW.search(text))
    # A scoped prohibition is compatible with an affirmative edit elsewhere
    # in the same request, such as "change the status; don't change the rest".
    global_no_write = any(not _LOCAL_EXCLUSION.search(clause) for clause in negations)
    if (
        negations and (global_no_write or not affirmative)
        and not (affirmative and review_requested and request.intent == "review")
    ):
        return "ask", "global_no_write"
    if not affirmative and _INFORMATION_REQUEST.search(text):
        return "ask", "question_only"
    if not affirmative and any(_QUESTION_ONLY.search(clause) for clause in clauses):
        return "ask", "question_only"
    if not affirmative and _READ.search(text):
        return ("auto", "auto_read") if request.intent == "auto" else ("ask", "question_only")
    if request.intent == "review":
        return "review", "explicit_review"
    if affirmative and review_requested:
        return "review", "auto_review"
    if request.intent == "edit":
        return "edit", "explicit_edit"
    if affirmative:
        return "edit", "auto_edit"
    return "auto", "ambiguous"


def classify(request: ChatRequest) -> Intent:
    return classify_intent(request)[0]


def resolve_reply_language(request: ChatRequest) -> Locale:
    """Select a prompt locale; explicit choices override language detection."""
    if request.reply_language == "interface":
        return request.language
    if request.reply_language != "auto":
        return request.reply_language
    text = instruction_text(request.message)
    if re.search(r"[ぁ-ゖァ-ヺ]", text):
        return "ja"
    han = len(re.findall(r"[\u3400-\u9fff]", text))
    words = re.findall(r"\b[a-zA-ZÀ-ÿ]+\b", text)
    if han >= 2 and han >= len(words):
        return "ja" if request.language == "ja" else "zh-CN"
    french = re.findall(r"\b(?:bonjour|veuillez|modifier|pourriez|comment|fichier|résumer|merci|dans|avec|les|une)\b", text, re.I)
    if len(french) >= 2 or (french and request.language == "fr"):
        return "fr"
    if words and (len(words) >= 3 or re.search(r"\b(?:continue|summarize|hello|thanks|yes|no|edit|review)\b", text, re.I)):
        return "en"
    return request.language


def new_task(request: ChatRequest, mode: str, documents: DocumentService) -> dict[str, Any]:
    try:
        selected = list(dict.fromkeys(normalize_relative_path(path, allow_empty=False) for path in request.attached_files))
        current = normalize_relative_path(request.context_file) if request.context_file else ""
    except PathValidationError as error:
        raise Problem(400, "invalid_attachment", "Invalid attachment", "Choose a library document.") from error
    known = [*selected, *([current] if current else [])]
    targets: list[str] = []
    ambiguous = False
    explicit = False
    references: set[str] = set()
    unresolved = False
    for path, quoted, start in _path_names(request.message):
        raw = path.strip()
        if not quoted and raw not in known:
            raw = re.sub(r"^(?:(?:请|把|将|并|帮我|读取|修改|编辑|更新|删除|创建|新建|参考|参照|依据|根据|附件|文件)+)", "", raw) or raw
        try:
            name = normalize_relative_path(raw, allow_empty=False)
        except PathValidationError:
            explicit = unresolved = True
            ambiguous = True
            continue
        # A file introduced solely as reference material must never become the edit target.
        prefix = request.message[:start]
        token = "" if quoted else path
        is_reference = bool(re.search(r"(?:参考|参照|依据|根据|参考资料|using|based on|refer to|use)\s*[「‘`\"]?$", prefix, re.I)
                            or re.match(r"^(?:请)?(?:参考|参照|依据|根据)", token))
        if not is_reference:
            explicit = True
        if "/" in name:
            matches = [name]
        else:
            matches = list(dict.fromkeys(p for p in known if PurePosixPath(p).name == name))
            if not matches:
                result = documents.search(name)
                matches = [item["path"] for item in result["items"] if item["name"] == name]
                ambiguous |= bool(result.get("truncated"))
        if is_reference:
            references.update(matches or [name])
        else:
            ambiguous |= len(matches) > 1
            targets.extend(matches or [name])
    for folder_name in _folder_names(request.message):
        raw = folder_name.rstrip("/")
        if not raw or raw.lower() in {"to", "in", "and", "from"}:
            continue
        try:
            folder = normalize_relative_path(raw, allow_empty=False)
        except PathValidationError:
            unresolved = ambiguous = True
        else:
            targets.append(folder)
        explicit = True
    if not targets and not unresolved:
        targets = [p for p in selected if p not in references] or ([current] if current and current not in references else [])
        ambiguous = len(targets) > 1 and bool(re.search(r"这个|这份|附件|\b(this|it|the attachment)\b|この|ce fichier", request.message, re.I))
    return {"id": uuid.uuid4().hex, "revision": 1, "title": request.message[:160],
            "targets": list(dict.fromkeys(targets)), "explicit": explicit, "ambiguous": ambiguous,
            "mode": mode, "reason": None, "approval_ids": [], "context_file": current,
            "attached_files": selected, "editable_files": request.editable_files,
            "writable_directories": request.writable_directories, "versions": {}}


@dataclass
class EditTurn:
    request: ChatRequest
    mode: Intent
    task: dict[str, Any] | None = None
    resumed: bool = False
    pause: str | None = None
    intent_reason: str = "ambiguous"

    @property
    def write_policy(self) -> WritePolicy:
        if self.mode == "ask" or self.intent_reason == "auto_read":
            return "read_only"
        if self.mode == "review":
            return "review_only"
        if self.mode == "auto":
            return "review_only" if self.request.allow_write_tools else "read_only"
        if not self.request.allow_write_tools:
            return "read_only"
        return "review_only" if self.resumed else "authorized"


def prepare_turn(request: ChatRequest, conversation: dict[str, Any], documents: DocumentService) -> EditTurn:
    mode, intent_reason = classify_intent(request)
    if mode == "ask" and not request.task_id:
        return EditTurn(request, mode, intent_reason=intent_reason)
    if not (request.task_id or continuing(request.message)):
        task = new_task(request, mode, documents) if mode in {"edit", "review"} else None
        pause = None
        if task and (task["explicit"] or task["ambiguous"] or request.attached_files or request.intent in {"edit", "review"}):
            if task["ambiguous"] or (not task["targets"] and request.intent != "auto"):
                pause = "select_target"
            elif mode == "edit" and not request.allow_write_tools:
                pause = "write_permission_required"
        return EditTurn(request, mode, task, pause=pause, intent_reason=intent_reason)

    pending = pending_tasks(conversation)
    if request.task_id:
        item = next((t for t in pending if t["id"] == request.task_id), None)
        if not item or request.task_revision != item["revision"]:
            raise Problem(409, "task_changed", "Task changed", "Reload the task before continuing.")
    elif not pending and any(
        (msg.get("_scope") or {}).get("intent") in {"ask", "auto"} for msg in conversation.get("messages", [])
        if msg.get("role") == "user"
    ):
        return EditTurn(request, "ask", intent_reason="question_only")
    elif len(pending) != 1:
        return EditTurn(request, "ask", pause="choose_task" if pending else "no_pending_task",
                        intent_reason="task_selection_required")
    else:
        item = pending[0]
    records = task_records(conversation)
    if item["reason"] == "review_proposal":
        return EditTurn(request, "review", pause="review_proposal", intent_reason="pending_review")
    task = deepcopy(records[item["id"]])
    # Pending tasks can derive a new reason from an approval receipt. Preserve
    # that reason so an explicit re-review prepares a proposal on the current
    # baseline instead of pausing again for the same known conflict.
    task["reason"] = item["reason"]
    task["revision"] += 1
    task["approval_ids"] = []
    if request.task_action == "cancel":
        return EditTurn(request, "ask", task, True, "cancelled", "task_cancel")
    original = next(m["_display_content"] for m in conversation["messages"]
                    if (m.get("_edit_task") or {}).get("id") == task["id"])
    if request.selected_target:
        try:
            chosen = normalize_relative_path(request.selected_target, allow_empty=False)
        except PathValidationError as error:
            raise Problem(422, "invalid_task_target", "Invalid task target", "Choose a valid library path.") from error
        if item["reason"] != "select_target" or (task["targets"] and chosen not in task["targets"]):
            raise Problem(422, "invalid_task_target", "Invalid task target", "Select one of the task resources.")
        task["targets"] = [chosen]
        task["selected_target"] = chosen
        task["ambiguous"] = False
    # A resume carries the original reference context. Write grants are re-evaluated,
    # and the resulting operation is always shown for review.
    available_context = task["context_file"]
    available_files = task["attached_files"]
    # Deleted references can be omitted. A missing original target pauses the task
    # until it is restored or explicitly dismissed.
    previous_files = [path for path in [available_context, *available_files] if path]
    missing = {path for path in previous_files if documents.resource_state(path) is None}
    if missing.intersection(task["targets"]):
        return EditTurn(request, task["mode"], task, True, "target_unavailable", "task_resume")
    effective = request.model_copy(update={
        "message": original, "context_file": "" if available_context in missing else available_context, "context_version": None,
        "attached_files": [p for p in available_files if p not in missing], "editable_files": [], "writable_directories": [],
        "allow_write_tools": request.allow_write_tools or request.task_write_grant,
    })
    pause = None
    if not task["targets"] or task["ambiguous"]:
        pause = "select_target"
    elif task["mode"] != "review" and not effective.allow_write_tools:
        pause = "write_permission_required"
    return EditTurn(effective, task["mode"], task, True, pause, "task_resume")
