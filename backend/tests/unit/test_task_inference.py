import json
import pytest
from unittest.mock import MagicMock

import services.task_inference as task_inference
from schemas.manual_task import SubtaskInput


def _mock_response(payload: dict):
    return MagicMock(text=json.dumps(payload))


@pytest.mark.asyncio
async def test_infer_missing_task_fields_success(monkeypatch):
    """LLM 回傳合法結果 → 採用它給的優先度、時長和理由。"""
    monkeypatch.setattr(
        task_inference.client.models,
        "generate_content",
        lambda **kwargs: _mock_response({
            "priority": "High",
            "duration_minutes": 90,
            "reason": "報告類任務通常需要較長時間準備",
        }),
    )

    result = await task_inference.infer_missing_task_fields("期末報告", "整理資料並簡報")

    assert result["priority"] == "High"
    assert result["duration"] == 90
    assert result["reason"] == "報告類任務通常需要較長時間準備"


@pytest.mark.asyncio
async def test_infer_missing_task_fields_includes_hint_in_prompt(monkeypatch):
    """使用者給的提醒（hint）要放進送給 LLM 的 prompt。"""
    captured = {}

    def fake_generate_content(**kwargs):
        captured["prompt"] = kwargs["contents"]
        return _mock_response({"priority": "High", "duration_minutes": 90, "reason": "..."})

    monkeypatch.setattr(task_inference.client.models, "generate_content", fake_generate_content)

    await task_inference.infer_missing_task_fields(
        "期末報告", "整理資料並簡報", hint="這比想像中難，可能要抓長一點"
    )

    assert "這比想像中難，可能要抓長一點" in captured["prompt"]


@pytest.mark.asyncio
async def test_infer_missing_task_fields_uses_placeholder_when_no_hint(monkeypatch):
    """沒有提醒時，prompt 要寫「使用者給的提醒：（無）」，不能留空或出現 None。"""
    captured = {}

    def fake_generate_content(**kwargs):
        captured["prompt"] = kwargs["contents"]
        return _mock_response({"priority": "High", "duration_minutes": 90, "reason": "..."})

    monkeypatch.setattr(task_inference.client.models, "generate_content", fake_generate_content)

    await task_inference.infer_missing_task_fields("期末報告", "整理資料並簡報", hint=None)

    assert "使用者給的提醒：（無）" in captured["prompt"]


@pytest.mark.asyncio
async def test_infer_missing_task_fields_falls_back_on_invalid_priority(monkeypatch):
    """LLM 回了不在 High/Medium/Low 內的優先度 → 整組退回預設值，不採用亂掉的結果。"""
    monkeypatch.setattr(
        task_inference.client.models,
        "generate_content",
        lambda **kwargs: _mock_response({"priority": "Urgent!!", "duration_minutes": 90, "reason": "..."}),
    )

    result = await task_inference.infer_missing_task_fields("任務", "描述")

    assert result["priority"] == task_inference.DEFAULT_PRIORITY
    assert result["duration"] == task_inference.DEFAULT_DURATION_MINUTES
    assert result["reason"] == task_inference.DEFAULT_REASON


@pytest.mark.asyncio
async def test_infer_missing_task_fields_falls_back_on_out_of_range_duration(monkeypatch):
    """LLM 回的時長超出合理範圍（9999 分鐘）→ 退回預設值。"""
    monkeypatch.setattr(
        task_inference.client.models,
        "generate_content",
        lambda **kwargs: _mock_response({"priority": "Low", "duration_minutes": 9999, "reason": "..."}),
    )

    result = await task_inference.infer_missing_task_fields("任務", "描述")

    assert result["priority"] == task_inference.DEFAULT_PRIORITY
    assert result["duration"] == task_inference.DEFAULT_DURATION_MINUTES


@pytest.mark.asyncio
async def test_infer_missing_task_fields_falls_back_on_non_numeric_duration(monkeypatch):
    """LLM 回的時長不是數字（「大概兩小時吧」）→ 退回預設值。"""
    monkeypatch.setattr(
        task_inference.client.models,
        "generate_content",
        lambda **kwargs: _mock_response({"priority": "Low", "duration_minutes": "大概兩小時吧", "reason": "..."}),
    )

    result = await task_inference.infer_missing_task_fields("任務", "描述")

    assert result["priority"] == task_inference.DEFAULT_PRIORITY
    assert result["duration"] == task_inference.DEFAULT_DURATION_MINUTES


@pytest.mark.asyncio
async def test_infer_missing_task_fields_falls_back_on_malformed_json(monkeypatch):
    """LLM 回的不是合法 JSON → 退回預設值，不能讓建立任務失敗。"""
    monkeypatch.setattr(
        task_inference.client.models,
        "generate_content",
        lambda **kwargs: MagicMock(text="這不是 JSON"),
    )

    result = await task_inference.infer_missing_task_fields("任務", "描述")

    assert result["priority"] == task_inference.DEFAULT_PRIORITY
    assert result["duration"] == task_inference.DEFAULT_DURATION_MINUTES


@pytest.mark.asyncio
async def test_infer_missing_task_fields_falls_back_on_api_exception(monkeypatch):
    """LLM 服務出錯（例如服務掛了）→ 退回預設值；推斷是輔助功能，不能因為它壞掉就擋住使用者建立任務。"""
    def raise_error(**kwargs):
        raise Exception("Gemini API down")

    monkeypatch.setattr(task_inference.client.models, "generate_content", raise_error)

    result = await task_inference.infer_missing_task_fields("任務", "描述")

    assert result["priority"] == task_inference.DEFAULT_PRIORITY
    assert result["duration"] == task_inference.DEFAULT_DURATION_MINUTES
    assert result["reason"] == task_inference.DEFAULT_REASON


@pytest.mark.asyncio
async def test_infer_missing_task_fields_keeps_valid_fields_when_reason_is_not_text(monkeypatch):
    """reason 不是字串（例如回了物件）→ 理由清空，但合法的優先度和時長照樣採用，不整組退回預設值。"""
    monkeypatch.setattr(
        task_inference.client.models,
        "generate_content",
        lambda **kwargs: _mock_response({"priority": "High", "duration_minutes": 90, "reason": {"text": "..."}}),
    )

    result = await task_inference.infer_missing_task_fields("期末報告", "整理資料並簡報")

    assert result == {"priority": "High", "duration": 90, "reason": ""}


# ---------- 階段任務：一次推斷多個子任務 ----------

_SUBTASKS = [
    {"title": "蒐集資料", "description": "", "inference_hint": None},
    {"title": "寫初稿", "description": "至少五頁", "inference_hint": "老師很嚴格"},
]


# issue-115-stage-priority-prompt 的測試資料 S：整條階段，第 2 個要推斷
_CHAIN = [
    {"title": "蒐集資料", "description": "資料描述一", "inference_hint": "提醒一", "priority": "High", "duration": 30},
    {"title": "寫初稿", "description": "資料描述二", "inference_hint": "提醒二", "priority": None, "duration": None},
    {"title": "校稿", "description": "資料描述三", "inference_hint": "提醒三", "priority": "Low", "duration": 20},
]


async def _prompt_and_count(monkeypatch, chain, indexes):
    """跑一次推斷，回傳送給 Gemini 的 prompt 與回傳的筆數；AI 對每個要推斷的階段回一筆。"""
    prompts = []

    def fake_generate(**kwargs):
        prompts.append(kwargs["contents"])
        return MagicMock(text=json.dumps(
            [{"priority": "Medium", "duration_minutes": 60, "reason": "r"}] * len(indexes)
        ))

    monkeypatch.setattr(task_inference.client.models, "generate_content", fake_generate)
    result = await task_inference.infer_missing_subtask_fields("期末報告", "資料結構課", chain, indexes)
    assert len(prompts) == 1
    return prompts[0], len(result)


def _stage_lines(prompt):
    return [line for line in prompt.splitlines() if line[:2] in ("1.", "2.", "3.")]


@pytest.mark.asyncio
async def test_issue115_ac1_prompt_states_later_stage_priority_cannot_exceed_earlier(monkeypatch):
    """issue-115-stage-priority-prompt AC1：prompt 寫明後面的階段優先序不能高於前面的階段，並寫出 High > Medium > Low。"""
    prompt, _ = await _prompt_and_count(monkeypatch, _CHAIN, [1])

    assert "後面的階段優先序不能高於前面的階段" in prompt
    assert "High > Medium > Low" in prompt


@pytest.mark.asyncio
async def test_issue115_ac2_prompt_lists_whole_chain_and_marks_only_stages_to_infer(monkeypatch):
    """issue-115-stage-priority-prompt AC2：依序列出整條階段；不需要推斷的只有標題和優先序，要推斷的有描述、提醒並標出；回傳 1 筆。"""
    prompt, count = await _prompt_and_count(monkeypatch, _CHAIN, [1])

    first, second, third = _stage_lines(prompt)
    assert "蒐集資料" in first and "High" in first and "【要推斷】" not in first
    assert "資料描述一" not in prompt and "提醒一" not in prompt
    assert "資料描述三" not in prompt and "提醒三" not in prompt
    assert "校稿" in third and "Low" in third and "【要推斷】" not in third
    assert "寫初稿" in second and "【要推斷】" in second
    assert "資料描述二" in second and "提醒二" in second and "（待推斷）" in second
    assert count == 1


@pytest.mark.asyncio
async def test_issue115_ac2_stage_with_user_priority_but_missing_duration_lists_priority_and_is_marked(monkeypatch):
    """issue-115-stage-priority-prompt AC2：階段 3 只缺時長 → 列出使用者填的 Low，並標出要推斷；回傳 2 筆。"""
    chain = [*_CHAIN[:2], {**_CHAIN[2], "duration": None}]

    prompt, count = await _prompt_and_count(monkeypatch, chain, [1, 2])

    third = _stage_lines(prompt)[2]
    assert "Low" in third and "【要推斷】" in third and "資料描述三" in third
    assert count == 2


@pytest.mark.asyncio
async def test_issue115_ac2_enum_priority_from_model_dump_is_written_as_plain_value(monkeypatch):
    """issue-115-stage-priority-prompt AC2：階段用 SubtaskInput.model_dump() 產生（優先序是 enum）→ 對照行和只缺時長的要推斷行都寫 High／Low，不含 PriorityEnum。"""
    chain = [
        SubtaskInput(title="蒐集資料", priority="High", duration=30).model_dump(),
        SubtaskInput(title="寫初稿", priority="Low").model_dump(),
    ]

    prompt, _ = await _prompt_and_count(monkeypatch, chain, [1])

    first, second = _stage_lines(prompt)
    assert "優先序：High" in first and "優先序：Low" in second
    assert "PriorityEnum" not in prompt


@pytest.mark.asyncio
async def test_issue115_ac2_all_stages_to_infer_are_all_marked(monkeypatch):
    """issue-115-stage-priority-prompt AC2：3 個階段都沒填 → 3 個都標出要推斷；回傳 3 筆。"""
    chain = [{**s, "priority": None, "duration": None} for s in _CHAIN]

    prompt, count = await _prompt_and_count(monkeypatch, chain, [0, 1, 2])

    assert all("【要推斷】" in line for line in _stage_lines(prompt))
    assert count == 3


@pytest.mark.asyncio
async def test_issue115_ac2_single_stage_chain_lists_only_that_stage(monkeypatch):
    """issue-115-stage-priority-prompt AC2：只有 1 個階段、都沒填 → prompt 只列這個階段並標出要推斷；回傳 1 筆。"""
    chain = [{**_CHAIN[1]}]

    prompt, count = await _prompt_and_count(monkeypatch, chain, [0])

    lines = _stage_lines(prompt)
    assert len(lines) == 1 and "【要推斷】" in lines[0]
    assert count == 1


@pytest.mark.asyncio
async def test_ac5_subtasks_are_inferred_in_one_call_with_parent_title_and_description(monkeypatch):
    """staged-tasks AC5：多個子任務只呼叫一次 Gemini，prompt 帶主任務的標題和描述，以及每個子任務的內容。"""
    calls = []

    def fake_generate(**kwargs):
        calls.append(kwargs)
        return MagicMock(text=json.dumps([
            {"priority": "High", "duration_minutes": 60, "reason": "先做"},
            {"priority": "Medium", "duration_minutes": 120, "reason": "比較久"},
        ]))

    monkeypatch.setattr(task_inference.client.models, "generate_content", fake_generate)

    result = await task_inference.infer_missing_subtask_fields("期末報告", "資料結構課", _SUBTASKS, [0, 1])

    assert len(calls) == 1
    prompt = calls[0]["contents"]
    for text in ("期末報告", "資料結構課", "蒐集資料", "寫初稿", "至少五頁", "老師很嚴格"):
        assert text in prompt
    assert result == [
        {"priority": "High", "duration": 60, "reason": "先做"},
        {"priority": "Medium", "duration": 120, "reason": "比較久"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    RuntimeError("API 掛了"),
    "不是 JSON",
    json.dumps([{"priority": "High", "duration_minutes": 60, "reason": "只回了一筆"}]),
    "three_for_one",
    json.dumps([
        {"priority": "High", "duration_minutes": 60, "reason": "ok"},
        {"priority": "Urgent", "duration_minutes": 60, "reason": "不合法的 priority"},
    ]),
])
async def test_ac5_any_failure_falls_back_to_defaults_for_all_subtasks(monkeypatch, response):
    """
    staged-tasks AC5：呼叫失敗、格式錯誤、筆數不對或有值不合法 → 需要推斷的子任務全部套用預設值（中、60 分鐘），不丟例外。
    "three_for_one"：3 個階段只有 1 個要推斷，AI 照整條階段的數量回傳 3 筆 → 筆數和要推斷的階段比，不符。
    """
    subtasks, indexes = _SUBTASKS, [0, 1]
    if response == "three_for_one":
        subtasks, indexes = _CHAIN, [1]
        response = json.dumps([{"priority": "Medium", "duration_minutes": 60, "reason": "x"}] * 3)
    def fake_generate(**kwargs):
        if isinstance(response, Exception):
            raise response
        return MagicMock(text=response)

    monkeypatch.setattr(task_inference.client.models, "generate_content", fake_generate)

    result = await task_inference.infer_missing_subtask_fields("期末報告", "", subtasks, indexes)

    assert [(r["priority"], r["duration"]) for r in result] == [("Medium", 60)] * len(indexes)


@pytest.mark.asyncio
async def test_no_subtask_needs_inference_does_not_call_gemini(monkeypatch):
    """staged-tasks AC5：沒有子任務需要推斷 → 不呼叫 Gemini。"""
    def fail_if_called(**kwargs):
        raise AssertionError("不該呼叫 Gemini")

    monkeypatch.setattr(task_inference.client.models, "generate_content", fail_if_called)

    assert await task_inference.infer_missing_subtask_fields("期末報告", "", _CHAIN, []) == []
