# 透過 HTTP 確認路由、登入驗證、回應格式和錯誤狀態碼；細部邏輯由 unit 測試負責
import pytest
from core.errors import NotFoundError
from httpx import AsyncClient
from httpx._transports.asgi import ASGITransport
from unittest.mock import AsyncMock, patch

from main import app  # 假設 FastAPI app 是定義在 main.py 裡
from schemas.manual_task import ManualTaskInput, ManualTaskOut


@pytest.fixture
def fake_task_input():
    return ManualTaskInput(
        title="Test Task",
        description="This is a test task.",
        due_date=None,
        status="To Do",
        priority="Low",
        duration=30,  # 兩個不確定欄位都填了，才不會觸發 LLM 推斷
    )

@pytest.fixture
def fake_task_out():
    return ManualTaskOut(
        id="task_id",
        user_id="test_user_123",
        title="Test Task",
        description="This is a test task.",
        due_date=None,
        created="2023-10-01T00:00:00Z",
        updated="2023-10-01T00:00:00Z",
        status="To Do",
        priority="Low"
    )

@pytest.fixture
def fake_task_out_updated():
    return ManualTaskOut(
        id="task_id",
        user_id="test_user_123",
        title="Test Task",
        description="This is a test task (updated).",
        due_date=None,
        created="2023-10-01T00:00:00Z",
        updated="2023-10-10T00:00:00Z",
        status="To Do",
        priority="Low"
    )

"""
測試建立任務
"""
@pytest.mark.asyncio
@patch("routers.manual_task.infer_missing_task_fields", new_callable=AsyncMock)
@patch("crud.manual_task.create_manual_task", new_callable=AsyncMock)
async def test_create_manual_task_success(mock_create_manual_task, mock_infer, fake_task_input, fake_task_out, logged_in_user):
    """POST /manual-tasks/：建立任務成功；priority 和 duration 都填了，就不該去問 LLM 推斷。"""
    mock_create_manual_task.return_value = fake_task_out.model_dump()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post("/manual-tasks/", json=fake_task_input.model_dump())

    assert response.status_code == 201
    assert response.json()["id"] == "task_id"
    assert response.json()["created"] == "2023-10-01T00:00:00Z"
    # priority/duration 兩個都填了，不該去問 LLM
    mock_infer.assert_not_called()

@pytest.mark.asyncio
@patch("crud.manual_task.create_manual_task", new_callable=AsyncMock)
async def test_create_manual_task_ignores_client_supplied_user_id(mock_create_manual_task, fake_task_input, fake_task_out, logged_in_user):
    """建立任務時，就算請求裡帶了別人的 user_id，任務的擁有者仍是登入者本人。"""
    mock_create_manual_task.return_value = fake_task_out.model_dump()
    payload = fake_task_input.model_dump()
    payload["user_id"] = "someone_else"  # 冒充別人

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post("/manual-tasks/", json=payload)

    assert response.status_code == 201
    saved_task = mock_create_manual_task.call_args[0][0]
    assert saved_task.user_id == logged_in_user["sub"]


@pytest.mark.asyncio
async def test_create_manual_task_invalid_input(logged_in_user):
    """請求內容缺必填欄位 → 回 422。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post("/manual-tasks/", json={})
    assert response.status_code == 422  # FastAPI 的預設驗證


"""
測試取得帳號底下任務
"""
@pytest.mark.asyncio
@patch("crud.manual_task.get_manual_tasks_by_user_id", new_callable=AsyncMock)
async def test_get_user_tasks_success(mock_get_tasks, fake_task_out, logged_in_user):
    """GET /manual-tasks/me：回傳目前使用者的所有任務。"""
    mock_get_tasks.return_value = [fake_task_out, fake_task_out]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/manual-tasks/me")
    assert response.status_code == 200
    tasks = response.json()
    assert len(tasks) == 2
    assert tasks[0]["id"] == "task_id"

@pytest.mark.asyncio
@patch("crud.manual_task.get_manual_tasks_by_user_id", new_callable=AsyncMock)
async def test_get_user_tasks_empty(mock_get_tasks, logged_in_user):
    """沒有任何任務是正常狀態（新使用者、或剛清空清單）→ 回 200 加空陣列，不是 404；否則刪掉最後一個任務後，前端重新整理會誤判成錯誤。"""
    mock_get_tasks.return_value = []

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/manual-tasks/me")
    assert response.status_code == 200
    assert response.json() == []


"""
測試查詢單一任務
"""
@pytest.mark.asyncio
@patch("crud.manual_task.get_manual_task_by_id", new_callable=AsyncMock)
async def test_get_manual_task_success(mock_get_task, fake_task_out, logged_in_user):
    """GET /manual-tasks/{id}：查到任務就回傳它。"""
    mock_get_task.return_value = fake_task_out


    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/manual-tasks/task-id")

    assert response.status_code == 200
    task = response.json()
    assert task["id"] == "task_id"

@pytest.mark.asyncio
@patch("crud.manual_task.get_manual_task_by_id", new_callable=AsyncMock)
async def test_get_manual_task_not_found(mock_get_task, logged_in_user):
    """查無此任務 → 404 "Task not found"。"""
    mock_get_task.side_effect = NotFoundError("Task not found")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/manual-tasks/does-not-exist")

    assert response.status_code == 404
    assert response.json()["detail"] == "Task not found"


"""
測試更新任務
"""
@pytest.mark.asyncio
@patch("crud.manual_task.get_manual_task_by_id", new_callable=AsyncMock)
@patch("crud.manual_task.update_manual_task_by_id", new_callable=AsyncMock)
async def test_update_manual_task_success(mock_update_task, mock_get_task, fake_task_out, fake_task_out_updated, logged_in_user):
    """PUT /manual-tasks/{id}：更新成功，回傳更新後的任務（description、updated 都是新值）。"""
    mock_get_task.return_value = fake_task_out.model_dump()
    mock_update_task.return_value = fake_task_out_updated.model_dump()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.put("/manual-tasks/task-id", json=fake_task_out.model_dump(mode="json"))

    assert response.status_code == 200
    task = response.json()
    assert task["description"] == "This is a test task (updated)."
    assert task["updated"] == "2023-10-10T00:00:00Z"

@pytest.mark.asyncio
@patch("crud.manual_task.get_manual_task_by_id", new_callable=AsyncMock)
async def test_update_manual_task_not_found(mock_get_task, fake_task_out, logged_in_user):
    """更新不存在的任務 → 404 "Task not found"。"""
    mock_get_task.side_effect = NotFoundError("Task not found")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.put("/manual-tasks/does-not-exist", json=fake_task_out.model_dump(mode="json"))

    assert response.status_code == 404
    assert response.json()["detail"] == "Task not found"


"""
測試刪除任務
"""
@pytest.mark.asyncio
@patch("crud.manual_task.get_manual_task_by_id", new_callable=AsyncMock)
@patch("crud.manual_task.delete_manual_task_by_id", new_callable=AsyncMock)
async def test_delete_manual_task_success(mock_delete_task, mock_get_task, fake_task_out, logged_in_user):
    """DELETE /manual-tasks/{id}：刪除成功，回傳被刪的任務 ID 和 deleted 為 True。"""
    mock_get_task.return_value = fake_task_out.model_dump()
    mock_delete_task.return_value = True

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.delete("/manual-tasks/task-id")

    assert response.status_code == 200
    assert response.json() == {"task ID": "task-id", "deleted": True}

@pytest.mark.asyncio
@patch("crud.manual_task.get_manual_task_by_id", new_callable=AsyncMock)
async def test_delete_manual_task_not_found(mock_get_task, logged_in_user):
    """刪除不存在的任務 → 404 "Task not found"。"""
    mock_get_task.side_effect = NotFoundError("Task not found")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.delete("/manual-tasks/task-999")

    assert response.status_code == 404
    assert response.json()["detail"] == "Task not found"


"""
測試沒登入
"""
@pytest.mark.asyncio
async def test_get_user_tasks_requires_login():
    """沒帶登入 token → 被擋在門外（401），不能進到函式裡。"""
    # 這個測試刻意不用 logged_in_user，所以請求是沒登入的
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.get("/manual-tasks/me")

    assert response.status_code == 401


"""
階段任務（主任務拆成子任務）：用測試資料庫走真的 crud
"""
import pytest_asyncio
from core.database import db


def _staged_payload(subtasks, **fields):
    payload = {"title": "階段API 主任務", "description": "", "subtasks": subtasks}
    payload.update(fields)
    return payload


def _api_sub(title, **fields):
    return {"title": f"階段API {title}", "priority": "Low", "duration": 30, **fields}


async def _count_stage_docs():
    return await db.manual_tasks.count_documents({"user_id": "test_user_123", "title": {"$regex": "^階段API"}})


@pytest.mark.asyncio
async def test_ac1_create_with_subtasks_returns_parent_and_stages(logged_in_user):
    """AC1：POST /manual-tasks/ 帶 subtasks → 201，回應是主任務並附上依填寫順序編號的子任務。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post("/manual-tasks/", json=_staged_payload([_api_sub("一"), _api_sub("二")]))

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["is_parent"] is True
    assert body["priority"] is None and body["duration"] is None
    assert body["progress"] == {"done": 0, "total": 2}
    assert [(s["title"], s["stage"], s["parent_id"]) for s in body["subtasks"]] == [
        ("階段API 一", 1, body["id"]), ("階段API 二", 2, body["id"]),
    ]


@pytest.mark.asyncio
@patch("routers.manual_task.infer_missing_task_fields", new_callable=AsyncMock)
async def test_ac2_create_without_subtasks_behaves_as_before(mock_infer, logged_in_user):
    """AC2：不帶 subtasks → 和現在一樣建立一般任務（status 仍是必填，缺欄位才問 AI），不是主任務。"""
    mock_infer.return_value = {"priority": "High", "duration": 45, "reason": "理由"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        missing_status = await ac.post("/manual-tasks/", json={"title": "階段API 一般", "description": ""})
        response = await ac.post("/manual-tasks/", json={"title": "階段API 一般", "description": "", "status": "To Do"})

    assert missing_status.status_code == 422
    assert response.status_code == 201, response.text
    body = response.json()
    assert (body["priority"], body["duration"], body["is_parent"], body["parent_id"]) == ("High", 45, False, None)
    mock_infer.assert_awaited_once_with("階段API 一般", "", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("subtasks", [
    [_api_sub(str(i)) for i in range(11)],
    [],
    [{"priority": "Low", "duration": 30}],
    [_api_sub("有標題"), {"title": "   ", "priority": "Low", "duration": 30}],
])
async def test_ac3_invalid_subtasks_are_rejected_with_422_and_nothing_created(logged_in_user, subtasks):
    """AC3：超過 10 個、空的 subtasks、子任務沒有標題 → 422，不建立任何資料。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post("/manual-tasks/", json=_staged_payload(subtasks))

    assert response.status_code == 422
    assert any("subtasks" in error["loc"] for error in response.json()["detail"])
    assert await _count_stage_docs() == 0


@pytest.mark.asyncio
async def test_ac4_one_invalid_subtask_creates_nothing_and_explains_which_stage(logged_in_user):
    """AC4 / AC8：一筆子任務驗證失敗 → 400 且 detail 指出階段，主任務和子任務都不建立。"""
    payload = _staged_payload(
        [_api_sub("一"), _api_sub("二", due_date="2030-02-01T00:00:00Z")], due_date="2030-01-01T00:00:00Z",
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post("/manual-tasks/", json=payload)

    assert response.status_code == 400
    assert "階段 2" in response.json()["detail"]
    assert await _count_stage_docs() == 0


@pytest.mark.asyncio
async def test_ac9_create_with_subtasks_counts_as_one_request_for_rate_limit(logged_in_user):
    """AC9：一次建立主任務加子任務只算一次請求：20/分 內的第 20 次成功、第 21 次才 429。"""
    from core.rate_limit import limiter

    limiter.enabled = True
    limiter.reset()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            headers = {"Authorization": "Bearer ac9-token"}
            payload = _staged_payload([_api_sub("一"), _api_sub("二"), _api_sub("三")])
            statuses = [(await ac.post("/manual-tasks/", json=payload, headers=headers)).status_code for _ in range(21)]
    finally:
        limiter.enabled = False
        limiter.reset()

    assert statuses[:20] == [201] * 20
    assert statuses[20] == 429


@pytest.mark.asyncio
async def test_ac10_ac12_add_subtask_to_plain_task_converts_it(logged_in_user):
    """AC10 / AC12：POST /manual-tasks/{id}/subtasks 對一般任務新增第 1 個子任務 → 201，它變成主任務。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        plain = (await ac.post("/manual-tasks/", json={
            "title": "階段API 一般", "description": "", "status": "To Do", "priority": "High", "duration": 60,
        })).json()
        response = await ac.post(f"/manual-tasks/{plain['id']}/subtasks", json=_api_sub("第一階段", priority="High"))

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["id"] == plain["id"]
    assert body["is_parent"] is True and body["priority"] is None
    assert [s["stage"] for s in body["subtasks"]] == [1]


@pytest.mark.asyncio
async def test_ac11_ac14_add_subtask_errors_return_400(logged_in_user):
    """AC11 / AC14：已有 10 個子任務、或對子任務再新增 → 400 並帶說明。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        parent = (await ac.post("/manual-tasks/", json=_staged_payload([_api_sub(str(i)) for i in range(10)]))).json()
        too_many = await ac.post(f"/manual-tasks/{parent['id']}/subtasks", json=_api_sub("第 11 個"))
        nested = await ac.post(f"/manual-tasks/{parent['subtasks'][0]['id']}/subtasks", json=_api_sub("第三層"))

    assert too_many.status_code == 400 and too_many.json()["detail"]
    assert nested.status_code == 400 and nested.json()["detail"]


@pytest.mark.asyncio
async def test_ac13_add_subtask_to_done_task_returns_400(logged_in_user):
    """AC13：已完成的一般任務不能新增子任務 → 400 並說明原因。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        done = (await ac.post("/manual-tasks/", json={
            "title": "階段API 已完成", "description": "", "status": "Done", "priority": "Low", "duration": 30,
        })).json()
        response = await ac.post(f"/manual-tasks/{done['id']}/subtasks", json=_api_sub("階段"))

    assert response.status_code == 400
    assert "已完成" in response.json()["detail"]


@pytest.mark.asyncio
async def test_ac15_add_subtask_to_other_users_task_returns_404(logged_in_user):
    """AC15：別人的任務 id → 404，和查詢一致。"""
    await db.manual_tasks.insert_one({"_id": "api-alice-task", "user_id": "alice", "title": "Alice", "status": "To Do"})
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post("/manual-tasks/api-alice-task/subtasks", json=_api_sub("偷塞"))
    assert response.status_code == 404
    assert response.json()["detail"] == "Task not found"


@pytest.mark.asyncio
async def test_ac37_add_subtask_requires_login():
    """AC37：沒登入呼叫新增子任務的 API → 401，沿用現有的登入驗證。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        response = await ac.post("/manual-tasks/any-id/subtasks", json=_api_sub("階段"))

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_ac38_put_ignores_parent_id_stage_and_is_parent(logged_in_user):
    """AC38：PUT 帶 parent_id、stage、is_parent → 這三個欄位不會被寫入，子任務不會被掛到別的主任務或改階段。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        parent = (await ac.post("/manual-tasks/", json=_staged_payload([_api_sub("一"), _api_sub("二")]))).json()
        stage1 = parent["subtasks"][0]
        response = await ac.put(f"/manual-tasks/{stage1['id']}", json={
            "title": "階段API 改名", "parent_id": "someone-elses-parent", "stage": 9, "is_parent": True,
            "subtask_ids": ["x"],
        })
        parent_put = await ac.put(f"/manual-tasks/{parent['id']}", json={"title": "階段API 主任務", "subtask_ids": []})
        stage1_after = (await ac.get(f"/manual-tasks/{stage1['id']}")).json()

    assert response.status_code == 200, response.text
    assert parent_put.status_code == 200, parent_put.text
    stored = await db.manual_tasks.find_one({"_id": stage1["id"]})
    assert (stored["title"], stored["parent_id"], stored.get("is_parent"), stored.get("subtask_ids")) == (
        "階段API 改名", parent["id"], None, None,
    )
    assert "stage" not in stored
    assert stage1_after["stage"] == 1
    assert (await db.manual_tasks.find_one({"_id": parent["id"]}))["subtask_ids"] == [s["id"] for s in parent["subtasks"]]


@pytest.mark.asyncio
async def test_ac40_add_subtask_retry_with_same_idempotency_key_returns_first_result(logged_in_user):
    """AC40：新增子任務帶相同 Idempotency-Key 重送 → 回傳第一次的結果，不會重複新增子任務。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        parent = (await ac.post("/manual-tasks/", json=_staged_payload([_api_sub("一")]))).json()
        headers = {"Idempotency-Key": "ac40-key"}
        first = await ac.post(f"/manual-tasks/{parent['id']}/subtasks", json=_api_sub("二"), headers=headers)
        second = await ac.post(f"/manual-tasks/{parent['id']}/subtasks", json=_api_sub("二"), headers=headers)

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert [s["id"] for s in second.json()["subtasks"]] == [s["id"] for s in first.json()["subtasks"]]
    assert await db.manual_tasks.count_documents({"parent_id": parent["id"]}) == 2


# ---------- issue-32：優先序自動調整的清單 ----------

def _adjusting_inference(priority):
    """AI 一律推斷成 priority，讓沒填優先序的階段被自動調整。"""
    async def fake_infer(parent_title, parent_description, subtasks, indexes):
        return [{"priority": priority, "duration": 30, "reason": "AI"} for _ in indexes]
    return fake_infer


async def _snapshot(ac, parent_id):
    """重送前後比對任務資料用：主任務的進度、階段順序與每個階段的優先序，以及這個使用者的任務筆數。"""
    tasks = (await ac.get("/manual-tasks/me")).json()
    parent = (await ac.get(f"/manual-tasks/{parent_id}")).json()
    stages = sorted((t for t in tasks if t.get("parent_id") == parent_id), key=lambda t: t["stage"])
    return parent["progress"], [(s["id"], s["stage"], s["priority"]) for s in stages], len(tasks)


@pytest.mark.asyncio
async def test_issue32_ac3_ac8_create_retry_returns_same_adjustments_and_changes_nothing(logged_in_user, monkeypatch):
    """issue-32 AC3 / AC8：一次建立時有階段被調整，用同一個 key 重送 → 回應的清單和第一次相同，任務資料不變。"""
    monkeypatch.setattr("routers.manual_task.infer_missing_subtask_fields", _adjusting_inference("High"))
    payload = _staged_payload([_api_sub("一", priority="Medium"), _api_sub("二", priority=None)])
    headers = {"Idempotency-Key": "issue32-ac3-key"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        first = await ac.post("/manual-tasks/", json=payload, headers=headers)
        before = await _snapshot(ac, first.json()["id"])
        second = await ac.post("/manual-tasks/", json=payload, headers=headers)
        after = await _snapshot(ac, first.json()["id"])

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    adjustments = first.json()["priority_adjustments"]
    assert [(a["from_priority"], a["to_priority"]) for a in adjustments] == [("High", "Medium")]
    assert second.json()["priority_adjustments"] == adjustments
    assert "priority_adjusted_stages" not in first.json()
    assert after == before


@pytest.mark.asyncio
async def test_issue32_ac6_ac8_add_retry_returns_adjustments_of_that_add_not_parents(logged_in_user, monkeypatch):
    """issue-32 AC6 / AC8：主任務建立時有調整，再新增一個也被調整的階段，用同一個 key 重送新增 → 回應是新增那次的清單，任務資料不變。"""
    monkeypatch.setattr("routers.manual_task.infer_missing_subtask_fields", _adjusting_inference("High"))
    headers = {"Idempotency-Key": "issue32-ac6-key"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        parent = (await ac.post(
            "/manual-tasks/", json=_staged_payload([_api_sub("一", priority="Medium"), _api_sub("二", priority=None)]),
        )).json()
        first = await ac.post(f"/manual-tasks/{parent['id']}/subtasks", json=_api_sub("三", priority=None), headers=headers)
        before = await _snapshot(ac, parent["id"])
        second = await ac.post(f"/manual-tasks/{parent['id']}/subtasks", json=_api_sub("三", priority=None), headers=headers)
        after = await _snapshot(ac, parent["id"])

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    added_id = first.json()["subtasks"][2]["id"]
    adjustments = first.json()["priority_adjustments"]
    assert [a["subtask_id"] for a in adjustments] == [added_id]
    assert adjustments != parent["priority_adjustments"]
    assert second.json()["priority_adjustments"] == adjustments
    assert after == before


@pytest.mark.asyncio
async def test_issue32_ac9_query_apis_do_not_include_adjustments(logged_in_user, monkeypatch):
    """issue-32 AC9：建立有調整的主任務、再新增一個被調整的階段後，GET /me 與 GET /{id} 的主任務、子任務都沒有這份清單。"""
    monkeypatch.setattr("routers.manual_task.infer_missing_subtask_fields", _adjusting_inference("High"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        parent = (await ac.post(
            "/manual-tasks/", json=_staged_payload([_api_sub("一", priority="Medium"), _api_sub("二", priority=None)]),
        )).json()
        added = (await ac.post(f"/manual-tasks/{parent['id']}/subtasks", json=_api_sub("三", priority=None))).json()
        listed = (await ac.get("/manual-tasks/me")).json()
        one_parent = (await ac.get(f"/manual-tasks/{parent['id']}")).json()
        one_subtask = (await ac.get(f"/manual-tasks/{added['subtasks'][2]['id']}")).json()

    assert parent["priority_adjustments"] and added["priority_adjustments"]
    ours = [t for t in listed if t["id"] == parent["id"] or t.get("parent_id") == parent["id"]]
    assert len(ours) == 4
    for task in [*ours, one_parent, one_subtask]:
        assert "priority_adjustments" not in task


# ---------- Gemini 的限流（issue-100 需求 8～12）----------

GEMINI_LIMIT_USER = "test_user_123"


@pytest.fixture
def fake_gemini(monkeypatch):
    """換掉兩個呼叫 Gemini 的函式，記下被呼叫的次數；回傳 {"calls": [...]}。"""
    calls = []

    async def fake_task(title, description, hint=None):
        calls.append("task")
        return {"priority": "Low", "duration": 30, "reason": "測試"}

    async def fake_subtasks(parent_title, parent_description, subtasks, indexes):
        calls.append("subtasks")
        return [{"priority": "Low", "duration": 30, "reason": "測試"} for _ in indexes]

    import routers.manual_task as manual_task_router
    monkeypatch.setattr(manual_task_router, "infer_missing_task_fields", fake_task)
    monkeypatch.setattr(manual_task_router, "infer_missing_subtask_fields", fake_subtasks)
    return {"calls": calls}


def _plain(**fields):
    base = {"title": "限流 任務", "description": ""}
    return {**base, **fields} if "subtasks" in fields else {**base, "status": "To Do", **fields}


def _filled(**fields):
    return _plain(priority="Low", duration=30, **fields)


def _unfilled_stage(title="一"):
    return {"title": f"限流 階段 {title}", "duration": 30}


async def _post_task(ac, payload, headers=None):
    return await ac.post("/manual-tasks/", json=payload, headers=headers or {})


async def _use_up_gemini(ac, times=10):
    for _ in range(times):
        assert (await _post_task(ac, _plain())).status_code == 201


@pytest.mark.asyncio
async def test_ac13_ac14_ac15_eleventh_gemini_request_in_an_hour_is_429_without_gemini_or_task(
    logged_in_user, enabled_rate_limit, fake_gemini,
):
    """AC13、AC14、AC15：一小時內第 11 次沒填優先度的建立請求回 429 RATE_LIMITED，不呼叫 Gemini，資料庫不新增任務。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        statuses = [(await _post_task(ac, _plain())).status_code for _ in range(10)]
        eleventh = await _post_task(ac, _plain())

    assert statuses == [201] * 10
    assert eleventh.status_code == 429
    assert eleventh.json()["error_code"] == "RATE_LIMITED"
    assert len(fake_gemini["calls"]) == 10
    assert await db.manual_tasks.count_documents({"user_id": GEMINI_LIMIT_USER}) == 10


@pytest.mark.asyncio
async def test_ac38_gemini_limit_429_has_retry_after_within_an_hour(logged_in_user, enabled_rate_limit, fake_gemini):
    """AC38：建立任務超過 Gemini 的次數回 429 時，Retry-After 是 1 到 3600 之間的整數。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await _use_up_gemini(ac)
        eleventh = await _post_task(ac, _plain())

    retry_after = eleventh.headers["Retry-After"]
    assert eleventh.status_code == 429
    assert retry_after.isdigit() and 60 < int(retry_after) <= 3600


@pytest.mark.asyncio
async def test_ac16_filled_request_after_limit_is_201(logged_in_user, enabled_rate_limit, fake_gemini):
    """AC16：已用完 10 次後，優先度與所需時間都填了的建立請求回 201，不呼叫 Gemini。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await _use_up_gemini(ac)
        calls_before = len(fake_gemini["calls"])
        res = await _post_task(ac, _filled())

    assert res.status_code == 201
    assert len(fake_gemini["calls"]) == calls_before


@pytest.mark.asyncio
async def test_ac17_filled_requests_are_not_counted(logged_in_user, enabled_rate_limit, fake_gemini):
    """AC17：先送 10 次兩個欄位都填的請求，再送沒填優先度的請求回 201，並呼叫 Gemini 1 次。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        filled = [(await _post_task(ac, _filled())).status_code for _ in range(10)]
        calls_after_filled = len(fake_gemini["calls"])
        unfilled = await _post_task(ac, _plain())

    assert filled == [201] * 10 and calls_after_filled == 0
    assert unfilled.status_code == 201
    assert fake_gemini["calls"] == ["task"]


@pytest.mark.asyncio
async def test_ac18_ac19_ac20_batch_with_unfilled_stages_counts_once(logged_in_user, enabled_rate_limit, fake_gemini):
    """AC18、AC19、AC20：帶 3 個沒填優先度子任務的建立請求整批算一次：10 次都 201，第 11 次 429；子任務都填了的仍 201。"""
    unfilled = _plain(subtasks=[_unfilled_stage("一"), _unfilled_stage("二"), _unfilled_stage("三")])
    all_filled = _plain(subtasks=[{"title": "限流 階段 好", "priority": "Low", "duration": 30}])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        statuses = [(await _post_task(ac, unfilled)).status_code for _ in range(10)]
        eleventh = await _post_task(ac, unfilled)
        filled = await _post_task(ac, all_filled)

    assert statuses == [201] * 10
    assert fake_gemini["calls"] == ["subtasks"] * 10
    assert eleventh.status_code == 429
    assert filled.status_code == 201


@pytest.mark.asyncio
async def test_ac49_adding_a_filled_stage_after_limit_is_201(logged_in_user, enabled_rate_limit, fake_gemini):
    """AC49：已用完 10 次後，新增優先度與所需時間都填了的階段回 201，不呼叫 Gemini。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        task_id = (await _post_task(ac, _filled())).json()["id"]
        await _use_up_gemini(ac)
        calls_before = len(fake_gemini["calls"])
        res = await ac.post(f"/manual-tasks/{task_id}/subtasks", json={"title": "限流 階段", "priority": "Low", "duration": 30})

    assert res.status_code == 201, res.text
    assert len(fake_gemini["calls"]) == calls_before


@pytest.mark.asyncio
async def test_ac21_both_endpoints_share_the_ten_gemini_requests(logged_in_user, enabled_rate_limit, fake_gemini):
    """AC21：POST /manual-tasks/ 與 POST /manual-tasks/{id}/subtasks 合計 10 次會呼叫 Gemini 的請求後，兩個 endpoint 的第 11 次都回 429。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        task_id = (await _post_task(ac, _filled())).json()["id"]
        for i in range(10):
            if i % 2 == 0:
                res = await _post_task(ac, _plain())
            else:
                res = await ac.post(f"/manual-tasks/{task_id}/subtasks", json={"title": f"限流 階段 {i}", "duration": 30})
            assert res.status_code == 201, res.text
        create = await _post_task(ac, _plain())
        add_stage = await ac.post(f"/manual-tasks/{task_id}/subtasks", json={"title": "限流 階段 多", "duration": 30})

    assert create.status_code == 429
    assert add_stage.status_code == 429


@pytest.mark.asyncio
async def test_ac22_idempotent_resend_is_not_counted(logged_in_user, enabled_rate_limit, fake_gemini):
    """AC22：用相同 Idempotency-Key 重送已成功的請求不算進次數：1 次加重送 5 次，再送 9 次不同 key 的，共 10 次 Gemini 額度全部成功。"""
    headers = {"Idempotency-Key": "limit-key-1"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        first = await _post_task(ac, _plain(), headers)
        resent = [await _post_task(ac, _plain(), headers) for _ in range(5)]
        others = [(await _post_task(ac, _plain(), {"Idempotency-Key": f"limit-key-{i}"})).status_code for i in range(2, 11)]
        eleventh = await _post_task(ac, _plain(), {"Idempotency-Key": "limit-key-11"})

    assert first.status_code == 201
    assert [r.json()["id"] for r in resent] == [first.json()["id"]] * 5
    assert others == [201] * 9
    assert eleventh.status_code == 429
    assert len(fake_gemini["calls"]) == 10


@pytest.mark.asyncio
async def test_ac23_request_failing_after_gemini_still_counts(logged_in_user, enabled_rate_limit, fake_gemini):
    """AC23：呼叫 Gemini 之後驗證失敗（400）的請求仍算進次數：1 次 400 加 9 次 201 之後，第 10 次回 429。"""
    conflicting = _plain(subtasks=[
        {"title": "限流 階段 一", "priority": "Low", "duration": 30},
        {"title": "限流 階段 二", "priority": "High"},
    ])

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        failed = await _post_task(ac, conflicting)
        later = [(await _post_task(ac, _plain())).status_code for _ in range(9)]
        tenth = await _post_task(ac, _plain())

    assert failed.status_code == 400
    assert fake_gemini["calls"][0] == "subtasks"
    assert later == [201] * 9
    assert tenth.status_code == 429


@pytest.mark.asyncio
async def test_ac24_create_is_limited_to_20_per_minute_even_when_filled(logged_in_user, enabled_rate_limit, fake_gemini):
    """AC24：同一個使用者一分鐘內第 21 次 POST /manual-tasks/（兩個欄位都填）回 429。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        statuses = [(await _post_task(ac, _filled())).status_code for _ in range(21)]

    assert statuses == [201] * 20 + [429]


@pytest.mark.asyncio
async def test_ac25_gemini_limit_is_off_when_rate_limit_disabled(logged_in_user, fake_gemini):
    """AC25：DISABLE_RATE_LIMIT=true（測試預設）時，送出 11 次沒填優先度的建立請求，每一次都回 201。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        statuses = [(await _post_task(ac, _plain())).status_code for _ in range(11)]

    assert statuses == [201] * 11


@pytest.mark.asyncio
async def test_stage_transactions_ac26_stage_version_never_appears_in_responses(logged_in_user):
    """stage-transactions AC26：修改階段後，GET /manual-tasks/me、GET /manual-tasks/{id}、GET /schedule/tasks 的回應都沒有 stage_version。"""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        parent = (await ac.post("/manual-tasks/", json=_staged_payload([_api_sub("一"), _api_sub("二")]))).json()
        stage_id = parent["subtasks"][0]["id"]
        assert (await ac.put(f"/manual-tasks/{stage_id}", json={"title": "階段API 改過"})).status_code == 200
        assert (await db.manual_tasks.find_one({"_id": parent["id"]}))["stage_version"] == 1

        responses = [
            (await ac.get("/manual-tasks/me")).json(),
            (await ac.get(f"/manual-tasks/{parent['id']}")).json(),
            (await ac.get(f"/manual-tasks/{stage_id}")).json(),
            (await ac.get("/schedule/tasks")).json(),
            (await ac.put(f"/manual-tasks/{parent['id']}", json={"title": "階段API 主任務改過"})).json(),
        ]

    assert "stage_version" not in str(responses)


# ---------- issue-256-stage-order：前面的階段變成未排程時，後面已排程的階段一起改回未排程 ----------

from datetime import datetime, timezone

from core.database import db
from core.errors import ExternalServiceError, ReauthRequiredError
from tests.integration import stage_release_fakes as fakes
from tests.integration.stage_release_fakes import google, google_http_503  # noqa: F401  (fixture)

STAGE_USER_ID = fakes.USER


async def _insert(ac, position=None, key=None, **fields):
    body = {"title": "新階段", "priority": "High", "duration": 30, **fields}
    if position is not None:
        body["position"] = position
    return await ac.post("/manual-tasks/p/subtasks", json=body, headers={"Idempotency-Key": key} if key else {})


async def _put_status(ac, stage_id, status, **fields):
    return await ac.put(f"/manual-tasks/{stage_id}", json={"status": status, **fields})


async def _all_cleared(*stage_ids):
    for stage_id in stage_ids:
        doc = await fakes.stage_doc(stage_id)
        assert doc["calendar_event_id"] is None and doc["scheduled_start"] is None and doc["scheduled_end"] is None


async def _subtask_ids():
    return (await fakes.stage_doc("p"))["subtask_ids"]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac1_inserting_before_scheduled_stages_releases_them(google, logged_in_user):
    """issue-256-stage-order AC1：階段 1、2 已排程，在位置 1 插入 To Do 的新階段 → 201，兩個階段的 Google 事件刪除、編號與時段清掉，released_stages 列出它們（階段 2、3）。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _insert(ac, position=1)

    assert res.status_code == 201, res.text
    assert google.deleted == [["ev-1", "ev-2"]]
    await _all_cleared("s1", "s2")
    assert [(r["task_id"], r["stage"], r["title"]) for r in res.json()["released_stages"]] == [
        ("s1", 2, "階段 s1"), ("s2", 3, "階段 s2"),
    ]
    assert len(await _subtask_ids()) == 3


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac1_inserting_in_the_middle_releases_only_the_stages_after_it(google, logged_in_user):
    """issue-256-stage-order AC1：階段 1、2 已排程，在位置 2 插入 In Progress 的新階段 → 只有原階段 2 改回未排程，階段 1 保留事件編號。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _insert(ac, position=2, status="In Progress")

    assert res.status_code == 201, res.text
    assert google.deleted == [["ev-2"]]
    assert await fakes.event_ids("s1", "s2") == ["ev-1", None]
    assert [r["task_id"] for r in res.json()["released_stages"]] == ["s2"]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac3_uncompleting_a_stage_with_put_releases_the_scheduled_stages_after_it(google, logged_in_user):
    """issue-256-stage-order AC3：階段 1 已完成、沒有事件編號，階段 2、3 已排程，PUT 把階段 1 改成 In Progress → 階段 2、3 的事件刪除、編號與時段清掉，released_stages 列出它們。"""
    await fakes.seed_stages(("done", None), ("todo", "ev-2"), ("todo", "ev-3"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _put_status(ac, "s1", "In Progress")

    assert res.status_code == 200, res.text
    assert res.json()["status"] == "In Progress"
    assert google.deleted == [["ev-2", "ev-3"]]
    await _all_cleared("s2", "s3")
    assert [(r["task_id"], r["stage"]) for r in res.json()["released_stages"]] == [("s2", 2), ("s3", 3)]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac4_only_scheduled_open_stages_are_released(google, logged_in_user):
    """issue-256-stage-order AC4：插入位置後面有已排程未完成、已排程已完成、未排程的階段各一個 → 只有已排程未完成的被清掉編號，其他兩個的狀態、編號、時段不變。"""
    await fakes.seed_stages(("todo", "ev-1"), ("done", "ev-2"), ("todo", None))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _insert(ac, position=1)

    assert res.status_code == 201, res.text
    assert google.deleted == [["ev-1"]]
    assert await fakes.event_ids("s1", "s2", "s3") == [None, "ev-2", None]
    done = await fakes.stage_doc("s2")
    assert done["status"] == "Done" and done["scheduled_start"] is not None and done["scheduled_end"] is not None


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac5_inserting_at_the_end_does_not_touch_google_or_other_stages(google, logged_in_user):
    """issue-256-stage-order AC5：新階段插在最後 → 回 201，不呼叫 Google，其他階段不變，released_stages 是空的。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _insert(ac)

    assert res.status_code == 201, res.text
    assert google.deleted == [] and res.json()["released_stages"] == []
    assert await fakes.event_ids("s1", "s2") == ["ev-1", "ev-2"]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac5_inserting_a_done_stage_does_not_release_anything(google, logged_in_user):
    """issue-256-stage-order AC5：插入狀態是 Done 的新階段 → 不呼叫 Google，後面的階段不變，released_stages 是空的。"""
    await fakes.seed_stages(("todo", "ev-1"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _insert(ac, position=1, status="Done")

    assert res.status_code == 201, res.text
    assert google.deleted == [] and res.json()["released_stages"] == []
    assert await fakes.event_ids("s1") == ["ev-1"]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac5_uncompleting_a_stage_followed_only_by_unscheduled_or_done_stages_releases_nothing(google, logged_in_user):
    """issue-256-stage-order AC5：取消完成的階段後面只有未排程或已完成的階段 → 不呼叫 Google，released_stages 是空的。"""
    await fakes.seed_stages(("done", None), ("todo", None), ("done", "ev-3"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _put_status(ac, "s1", "To Do")

    assert res.status_code == 200, res.text
    assert google.deleted == [] and res.json()["released_stages"] == []
    assert await fakes.event_ids("s2", "s3") == [None, "ev-3"]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac6_invalid_due_date_or_priority_is_rejected_before_google(google, logged_in_user):
    """issue-256-stage-order AC6：截止日或優先序不符合階段限制 → 400，不呼叫 Google，沒有新增階段，取消完成的階段還是已完成，後面的階段保留事件編號。"""
    await fakes.seed_stages(("done", None), ("todo", "ev-2"))
    await db.manual_tasks.update_one({"_id": "s2"}, {"$set": {"priority": "Medium", "due_date": datetime(2030, 1, 10, tzinfo=timezone.utc)}})

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # 新階段的截止日晚於後面階段的截止日
        late_due = await _insert(ac, position=2, due_date="2030-01-20T00:00:00Z")
        # 新階段（低）在階段 1（高）前面：階段 1 的優先序高於前一個階段
        low_priority_first = await _insert(ac, position=1, priority="Low")
        put_bad_due = await _put_status(ac, "s1", "To Do", due_date="2030-02-01T00:00:00Z")

    assert late_due.status_code == low_priority_first.status_code == put_bad_due.status_code == 400
    assert google.deleted == []
    assert len(await _subtask_ids()) == 2
    assert (await fakes.stage_doc("s1"))["status"] == "Done"
    assert await fakes.event_ids("s2") == ["ev-2"]


@pytest.mark.parametrize("error, status_code, error_code", [
    (ReauthRequiredError("Google 授權已失效，請重新連接 Google Calendar"), 409, "REAUTH_REQUIRED"),
    (ExternalServiceError("Google 暫時無法處理請求，請稍後再試"), 502, "UPSTREAM_ERROR"),
], ids=["reauth", "upstream"])
@pytest.mark.asyncio
async def test_issue_256_stage_order_ac7_google_error_leaves_the_database_unchanged_and_retry_with_the_same_key_succeeds(
    google, logged_in_user, error, status_code, error_code,
):
    """issue-256-stage-order AC7：刪除 Google 事件失敗 → 回對應的錯誤，沒有新增階段，後面的階段保留事件編號；Google 恢復後用同一個 Idempotency-Key 再插入，成功而且只新增一個階段。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"))
    google.error = error

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        failed = await _insert(ac, position=1, key="k256")
        assert failed.status_code == status_code and failed.json()["error_code"] == error_code
        assert len(await _subtask_ids()) == 2 and await fakes.event_ids("s1", "s2") == ["ev-1", "ev-2"]

        google.error = None
        retried = await _insert(ac, position=1, key="k256")

    assert retried.status_code == 201, retried.text
    assert len(await _subtask_ids()) == 3
    assert await db.manual_tasks.count_documents({"idempotency_key": "k256"}) == 1
    assert await fakes.event_ids("s1", "s2") == [None, None]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac7_insert_and_put_fail_when_google_keeps_returning_503(google_http_503, logged_in_user):
    """issue-256-stage-order AC7：Google 刪除每次都回 503（含自動重試）→ 插入與 PUT 取消完成都回 Google 的錯誤（502），沒有新增階段，階段還是已完成，後面的階段保留事件編號。"""
    await fakes.seed_stages(("done", None), ("todo", "ev-2"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        inserted = await _insert(ac, position=2)
        put = await _put_status(ac, "s1", "To Do")

    assert inserted.status_code == 502 and put.status_code == 502
    assert len(google_http_503) == 6  # 每次操作送 3 次（1 次加 2 次自動重試）
    assert len(await _subtask_ids()) == 2
    assert (await fakes.stage_doc("s1"))["status"] == "Done"
    assert await fakes.event_ids("s2") == ["ev-2"]


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac8_insert_before_open_stages_is_rejected_while_the_schedule_lock_is_taken(google, logged_in_user):
    """issue-256-stage-order AC8：同一個使用者正在產生建議或確認排程時，在已排程或未排程的未完成階段前面插入 → 409 REQUEST_IN_PROGRESS，不呼叫 Google，階段數不變；插在最後、插入已完成的階段照常成功。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", None))
    await fakes.hold_schedule_lock()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        before_scheduled = await _insert(ac, position=1)
        before_unscheduled = await _insert(ac, position=2)
        at_end = await _insert(ac)
        done_stage = await _insert(ac, position=1, status="Done")

    assert done_stage.status_code == 201
    assert before_scheduled.status_code == before_unscheduled.status_code == 409
    assert before_scheduled.json()["error_code"] == before_unscheduled.json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert before_scheduled.json()["detail"] == "排程正在產生或寫入中，請稍後再試"
    assert at_end.status_code == 201
    assert google.deleted == [] and len(await _subtask_ids()) == 4


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac8_uncompleting_before_open_stages_is_rejected_while_the_schedule_lock_is_taken(google, logged_in_user):
    """issue-256-stage-order AC8：排程鎖被拿走時，PUT 取消完成之後還有未完成階段的階段 → 409 REQUEST_IN_PROGRESS，階段還是已完成；之後只有已完成的階段時照常成功；自己還有事件編號、後面有未完成的階段時一樣 409，事件不刪（issue-242-edit-scheduled AC23）。"""
    await fakes.seed_stages(("done", None), ("todo", None), ("done", "ev-3"), ("done", None))
    await fakes.hold_schedule_lock()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        rejected = await _put_status(ac, "s1", "To Do")
        only_done_after = await _put_status(ac, "s4", "To Do")
        with_event = await _put_status(ac, "s3", "To Do")

    assert rejected.status_code == 409 and rejected.json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert (await fakes.stage_doc("s1"))["status"] == "Done"
    assert only_done_after.status_code == 200
    # issue-242-edit-scheduled AC23：自己還有事件編號、後面也有未完成的階段時一樣要拿鎖
    assert with_event.status_code == 409 and with_event.json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert (await fakes.stage_doc("s3"))["status"] == "Done"
    assert await fakes.event_ids("s3") == ["ev-3"]
    assert google.deleted == []


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac8_second_insert_with_the_same_key_gets_409_and_a_later_resend_returns_the_first_result(google, logged_in_user):
    """issue-256-stage-order AC8：同一個 Idempotency-Key 同時送出兩個在已排程階段前面的插入 → 只多一個階段，第二個回 409 REQUEST_IN_PROGRESS；之後再用同一個 key 送，回第一次的結果。"""
    await fakes.seed_stages(("todo", "ev-1"))
    second = {}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        async def second_arrives_while_first_is_deleting():
            second["res"] = await _insert(ac, position=1, key="k8")

        google.after_delete = second_arrives_while_first_is_deleting
        first = await _insert(ac, position=1, key="k8")
        google.after_delete = None
        resent = await _insert(ac, position=1, key="k8")

    assert first.status_code == 201, first.text
    assert second["res"].status_code == 409 and second["res"].json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert len(await _subtask_ids()) == 2
    assert resent.status_code == 201
    assert [s["id"] for s in resent.json()["subtasks"]] == [s["id"] for s in first.json()["subtasks"]]
    assert resent.json()["released_stages"] == []
    assert len(google.deleted) == 1


@pytest.mark.asyncio
async def test_issue_256_stage_order_ac9_validation_failing_after_google_delete_writes_nothing_and_events_show_as_removed(google, monkeypatch, logged_in_user):
    """issue-256-stage-order AC9：Google 事件刪掉之後，交易裡重新檢查不通過（前一個階段的截止日被改成不合法）→ 回 400 與原本的訊息，沒有新增階段，後面的階段都保留事件編號；GET /schedule/removed-events 會列出它們。"""
    import routers.schedule as schedule_router

    await fakes.seed_stages(("todo", None), ("todo", "ev-2"), ("todo", "ev-3"))

    async def change_previous_stage_due_date():
        await db.manual_tasks.update_one({"_id": "s1"}, {"$set": {"due_date": datetime(2030, 3, 1, tzinfo=timezone.utc)}})

    async def everything_removed(user_id, event_ids):
        return set(event_ids)

    google.after_delete = change_previous_stage_due_date
    monkeypatch.setattr(schedule_router, "find_removed_calendar_events", everything_removed)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _insert(ac, position=2, due_date="2030-01-10T00:00:00Z")
        removed = await ac.get("/schedule/removed-events")

    assert res.status_code == 400 and "截止日" in res.json()["detail"]
    assert len(await _subtask_ids()) == 3
    assert await fakes.event_ids("s2", "s3") == ["ev-2", "ev-3"]
    assert sorted(item["id"] for item in removed.json()) == ["manual:s2", "manual:s3"]


async def _clear_event(stage_id):
    await db.manual_tasks.update_one({"_id": stage_id}, {"$set": {"calendar_event_id": None, "scheduled_start": None, "scheduled_end": None}})


async def _delete_stage(stage_id):
    await db.manual_tasks.delete_one({"_id": stage_id})
    await db.manual_tasks.update_one({"_id": "p"}, {"$pull": {"subtask_ids": stage_id}})


async def _mark_done(stage_id):
    await db.manual_tasks.update_one({"_id": stage_id}, {"$set": {"status": "Done"}})


@pytest.mark.parametrize("change, expected_after_s2, expected_status", [
    (_clear_event, None, "To Do"),
    (_delete_stage, "deleted", None),
    (_mark_done, "ev-2", "Done"),
], ids=["event-cleared", "deleted", "marked-done"])
@pytest.mark.asyncio
async def test_issue_256_stage_order_ac10_a_later_stage_changed_meanwhile_is_skipped_and_the_others_are_released(
    google, logged_in_user, change, expected_after_s2, expected_status,
):
    """issue-256-stage-order AC10：Google 事件刪掉之後、寫入前，後面某個階段的編號被清掉、階段被刪除、或被標成完成 → 回成功，其他階段照常改回未排程；被標成完成的階段維持已完成，事件編號與時段不變。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"))

    async def change_s2():
        await change("s2")

    google.after_delete = change_s2

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _insert(ac, position=1)

    assert res.status_code == 201, res.text
    assert (await fakes.stage_doc("s1"))["calendar_event_id"] is None
    assert [r["task_id"] for r in res.json()["released_stages"]] == ["s1"]
    s2 = await fakes.stage_doc("s2")
    if expected_after_s2 == "deleted":
        assert s2 is None
    else:
        assert s2["calendar_event_id"] == expected_after_s2 and s2["status"] == expected_status
        if expected_status == "Done":
            assert s2["scheduled_start"] is not None


async def _swap_event_id():
    await db.manual_tasks.update_one({"_id": "s2"}, {"$set": {"calendar_event_id": "ev-other"}})


async def _add_scheduled_stage():
    await fakes.insert_stage("s9", "todo", "ev-9")
    await db.manual_tasks.update_one({"_id": "p"}, {"$push": {"subtask_ids": "s9"}})


@pytest.mark.parametrize("change, events_after", [
    (_swap_event_id, ["ev-1", "ev-other"]),
    (_add_scheduled_stage, ["ev-1", "ev-2"]),
], ids=["event-id-swapped", "new-scheduled-stage"])
@pytest.mark.asyncio
async def test_issue_256_stage_order_ac11_stage_schedule_changed_meanwhile_returns_409_and_writes_nothing(
    google, logged_in_user, change, events_after,
):
    """issue-256-stage-order AC11：Google 事件刪掉之後、寫入前，後面某個階段的事件編號換成另一個，或多出新的已排程未完成階段 → 409 REQUEST_IN_PROGRESS（階段的排程剛被其他操作變更），階段數不變，所有階段的事件編號維持原值。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"))
    google.after_delete = change

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _insert(ac, position=1)

    assert res.status_code == 409 and res.json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert res.json()["detail"] == "階段的排程剛被其他操作變更，請重新整理後再試"
    expected_count = 3 if change is _add_scheduled_stage else 2
    assert len(await _subtask_ids()) == expected_count
    assert await fakes.event_ids("s1", "s2") == events_after


# ---------- issue-242-edit-scheduled：修改已排程的任務，Google 日曆與排程跟著更新 ----------

from datetime import timedelta

import httpx

from tests.http_mock import mock_http
from tests.integration import scheduled_edit_fakes as edit
from tests.integration.scheduled_edit_fakes import google_title_http  # noqa: F401  (fixture)

TASK_CHANGED = "任務剛被其他操作變更，請重新整理後再試"
EVENT_CHANGED = "任務的 Google 日曆事件已經變更，請重新整理後再試"


async def _put(task_id, **fields):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        return await ac.put(f"/manual-tasks/{task_id}", json=fields)


def _assert_unscheduled(task):
    assert task["calendar_event_id"] is None and task["scheduled_start"] is None and task["scheduled_end"] is None


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac1_changing_duration_of_a_scheduled_task_unschedules_it(google, logged_in_user):
    """issue-242-edit-scheduled AC1（重現 bug）：已排程、To Do 的任務，PUT 把時長從 60 改成 180 → 200，released 是 true；Google 事件刪除；時長 180，事件編號與排程時段清掉。"""
    await edit.seed_task()

    res = await _put("t1", duration=180)

    assert res.status_code == 200, res.text
    assert google.deleted == [["ev-1"]]
    task = await edit.doc()
    assert task["duration"] == 180
    _assert_unscheduled(task)
    assert res.json()["released"] is True


@pytest.mark.parametrize("fields, stored", [
    ({"due_date": "2031-01-01T00:00:00Z"}, "due_date"),
    ({"priority": "Low"}, "priority"),
    ({"status": "In Progress"}, "status"),
], ids=["due_date", "priority", "status"])
@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac1_each_schedule_field_unschedules_the_task(google, logged_in_user, fields, stored):
    """issue-242-edit-scheduled AC1：只改截止日期、優先序、To Do → In Progress 的其中一個 → 200、released 是 true；事件刪除；該欄位已更新；事件編號是 null。"""
    await edit.seed_task()

    res = await _put("t1", **fields)

    assert res.status_code == 200, res.text
    assert res.json()["released"] is True
    assert google.deleted == [["ev-1"]]
    task = await edit.doc()
    assert task[stored] is not None and (stored != "status" or task[stored] == "In Progress")
    _assert_unscheduled(task)


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac1_in_progress_back_to_todo_unschedules_the_task(google, logged_in_user):
    """issue-242-edit-scheduled AC1：In Progress → To Do 也改回未排程。"""
    await edit.seed_task(status="In Progress")

    res = await _put("t1", status="To Do")

    assert res.status_code == 200 and res.json()["released"] is True
    assert google.deleted == [["ev-1"]]
    _assert_unscheduled(await edit.doc())


@pytest.mark.parametrize("fields", [
    {"description": "新的描述"},
    {"title": "任務", "description": "原本的描述", "duration": 60, "priority": "High", "status": "To Do"},
    {"description": "新的描述", "due_date": None},
], ids=["description-only", "same-values", "null-due-date"])
@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac2_changes_that_do_not_count_keep_the_task_scheduled(google, google_title_http, logged_in_user, fields):
    """issue-242-edit-scheduled AC2、issue-260-clear-due-date AC5：只改描述、所有欄位都送和存著相同的值、原本沒有截止日期而 due_date 送 null → released 是 false；沒有呼叫 Google；事件編號不變。"""
    await edit.seed_task()
    before = await edit.doc()

    res = await _put("t1", **fields)

    assert res.status_code == 200, res.text
    assert res.json()["released"] is False and res.json()["calendar_title_updated"] is None
    assert google.deleted == [] and google_title_http[1] == []
    task = await edit.doc()
    assert task["calendar_event_id"] == "ev-1" and task["scheduled_start"] == before["scheduled_start"]


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac3_changing_a_stage_unschedules_it_and_the_stages_after_it(google, logged_in_user):
    """issue-242-edit-scheduled AC3：階段 1、2、3 都已排程，PUT 改階段 2 的時長 → 階段 2、3 的事件刪除、編號清掉，released_stages 只有階段 3；階段 1 不變。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"), ("todo", "ev-3"))

    res = await _put("s2", duration=90)

    assert res.status_code == 200, res.text
    assert google.deleted == [["ev-3", "ev-2"]]
    assert res.json()["released"] is True
    assert [(r["task_id"], r["stage"]) for r in res.json()["released_stages"]] == [("s3", 3)]
    assert await fakes.event_ids("s1", "s2", "s3") == ["ev-1", None, None]
    assert (await fakes.stage_doc("s2"))["duration"] == 90


@pytest.mark.parametrize("status", ["To Do", "Done"])
@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac4_title_only_updates_the_google_event_title(google, google_title_http, logged_in_user, status):
    """issue-242-edit-scheduled AC4：已排程的任務（未完成，或已完成但還留著事件）只改標題 → 只有一個 PATCH 事件的請求、只帶新的 summary；calendar_title_updated 是 true；狀態與事件編號不變。"""
    await edit.seed_task(status=status)

    res = await _put("t1", title="新標題")

    assert res.status_code == 200, res.text
    assert res.json()["calendar_title_updated"] is True and res.json()["released"] is False
    _, requests = google_title_http
    assert [r.method for r in requests] == ["PATCH"] and requests[0].url.path.endswith("/events/ev-1")
    assert requests[0].content == b'{"summary":"\xe6\x96\xb0\xe6\xa8\x99\xe9\xa1\x8c"}'
    assert google.deleted == []
    task = await edit.doc()
    assert task["title"] == "新標題" and task["status"] == status and task["calendar_event_id"] == "ev-1"


@pytest.mark.parametrize("outcome", [
    httpx.Response(401), httpx.Response(404), httpx.Response(503),
], ids=["401", "404", "503"])
@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac5_title_update_failing_still_saves_the_new_title(google, google_title_http, logged_in_user, outcome):
    """issue-242-edit-scheduled AC5：只改標題，PATCH 事件回 401、404、一直回 503 → 200，calendar_title_updated 是 false；新標題已存；事件編號不變。"""
    google_title_http[0](outcome)
    await edit.seed_task()

    res = await _put("t1", title="新標題")

    assert res.status_code == 200, res.text
    assert res.json()["calendar_title_updated"] is False
    task = await edit.doc()
    assert task["title"] == "新標題" and task["calendar_event_id"] == "ev-1"


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac6_title_and_duration_together_only_unschedule(google, google_title_http, logged_in_user):
    """issue-242-edit-scheduled AC6：未完成的任務同時改標題與時長 → 只呼叫刪除，不 PATCH 事件；released 是 true。"""
    await edit.seed_task()

    res = await _put("t1", title="新標題", duration=120)

    assert res.status_code == 200 and res.json()["released"] is True
    assert google.deleted == [["ev-1"]] and google_title_http[1] == []
    assert (await edit.doc())["title"] == "新標題"


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac7_a_done_task_keeps_its_event_and_only_the_title_is_updated(google, google_title_http, logged_in_user):
    """issue-242-edit-scheduled AC7：已完成、有事件編號的任務同時改時長與標題 → 不刪除；PATCH 事件標題；狀態 Done，事件編號不變。"""
    await edit.seed_task(status="Done")

    res = await _put("t1", title="新標題", duration=120)

    assert res.status_code == 200 and res.json()["calendar_title_updated"] is True
    assert google.deleted == [] and len(google_title_http[1]) == 1
    task = await edit.doc()
    assert task["status"] == "Done" and task["calendar_event_id"] == "ev-1" and task["duration"] == 120


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac8_marking_done_before_the_event_starts_removes_the_event(google, logged_in_user):
    """issue-242-edit-scheduled AC8：scheduled_start 在明天，PUT 把狀態改成 Done → 事件刪除；狀態 Done，event_removed 是 true，事件編號與排程時段是 null。"""
    await edit.seed_task()

    res = await _put("t1", status="Done")

    assert res.status_code == 200, res.text
    assert res.json()["event_removed"] is True and res.json()["released"] is False
    assert google.deleted == [["ev-1"]]
    task = await edit.doc()
    assert task["status"] == "Done" and task["completed_at"] is not None
    _assert_unscheduled(task)


@pytest.mark.parametrize("start", [
    datetime.now(timezone.utc) - timedelta(hours=1), datetime.now(timezone.utc) - timedelta(days=1), None,
], ids=["one-hour-ago", "yesterday", "no-start"])
@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac9_marking_done_after_the_event_started_keeps_the_event(google, logged_in_user, start):
    """issue-242-edit-scheduled AC9：scheduled_start 在一小時前、在昨天、沒有值，PUT 改成 Done → 不呼叫 Google，event_removed 是 false，事件編號與排程時段不變。"""
    await edit.seed_task(start=start)
    before = await edit.doc()

    res = await _put("t1", status="Done")

    assert res.status_code == 200, res.text
    assert res.json()["event_removed"] is False
    assert google.deleted == []
    task = await edit.doc()
    assert task["status"] == "Done" and task["calendar_event_id"] == "ev-1"
    assert task["scheduled_start"] == before["scheduled_start"] and task["scheduled_end"] == before["scheduled_end"]


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac9_marking_done_after_the_event_started_with_a_new_title_updates_only_the_title(google, google_title_http, logged_in_user):
    """issue-242-edit-scheduled AC9：scheduled_start 在昨天，同時改標題與改成 Done → 不刪事件，只 PATCH 事件標題。"""
    await edit.seed_task(start=datetime.now(timezone.utc) - timedelta(days=1))

    res = await _put("t1", status="Done", title="新標題")

    assert res.status_code == 200 and res.json()["calendar_title_updated"] is True
    assert google.deleted == [] and len(google_title_http[1]) == 1


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac10_marking_a_stage_done_does_not_touch_the_stages_after_it(google, logged_in_user):
    """issue-242-edit-scheduled AC10：階段 1、2 都已排程、scheduled_start 在未來，PUT 把階段 1 改成 Done → 只刪階段 1 的事件；階段 2 不變。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"))

    res = await _put("s1", status="Done")

    assert res.status_code == 200, res.text
    assert google.deleted == [["ev-1"]] and res.json()["released_stages"] == []
    assert await fakes.event_ids("s1", "s2") == [None, "ev-2"]
    assert (await fakes.stage_doc("s2"))["scheduled_start"] is not None


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac11_marking_done_wins_over_a_duration_change(google, logged_in_user):
    """issue-242-edit-scheduled AC11：scheduled_start 在明天，同時改時長與改成 Done → 事件刪除；狀態 Done；released 是 false、event_removed 是 true。"""
    await edit.seed_task()

    res = await _put("t1", status="Done", duration=120)

    assert res.status_code == 200, res.text
    assert res.json()["released"] is False and res.json()["event_removed"] is True
    assert google.deleted == [["ev-1"]]
    assert (await edit.doc())["status"] == "Done"


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac12_uncompleting_a_done_task_that_still_has_an_event_unschedules_it(google, logged_in_user):
    """issue-242-edit-scheduled AC12：已完成、有事件編號的一般任務，PUT 把狀態改成 In Progress → 事件刪除；狀態 In Progress，事件編號與排程時段是 null，released 是 true。"""
    await edit.seed_task(status="Done")

    res = await _put("t1", status="In Progress")

    assert res.status_code == 200, res.text
    assert res.json()["released"] is True
    assert google.deleted == [["ev-1"]]
    task = await edit.doc()
    assert task["status"] == "In Progress" and task["completed_at"] is None
    _assert_unscheduled(task)


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac12_uncompleting_a_stage_that_still_has_an_event_also_unschedules_the_stages_after_it(google, logged_in_user):
    """issue-242-edit-scheduled AC12：階段 1 已完成、有事件編號，階段 2 已排程，PUT 把階段 1 改成 To Do → 階段 1、2 的事件刪除、編號清掉；released_stages 是階段 2。"""
    await fakes.seed_stages(("done", "ev-1"), ("todo", "ev-2"))

    res = await _put("s1", status="To Do")

    assert res.status_code == 200, res.text
    assert google.deleted == [["ev-2", "ev-1"]]
    assert await fakes.event_ids("s1", "s2") == [None, None]
    assert [r["task_id"] for r in res.json()["released_stages"]] == ["s2"]


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac14_invalid_stage_due_date_is_rejected_before_google(google, logged_in_user):
    """issue-242-edit-scheduled AC14：已排程的階段 2 改截止日期到晚於階段 3 → 400；沒有呼叫 Google；欄位與事件編號不變。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"), ("todo", "ev-3"))
    await db.manual_tasks.update_one({"_id": "s3"}, {"$set": {"due_date": datetime(2030, 1, 10, tzinfo=timezone.utc)}})

    res = await _put("s2", due_date="2030-02-01T00:00:00Z")

    assert res.status_code == 400
    assert google.deleted == []
    assert (await fakes.stage_doc("s2"))["due_date"] is None
    assert await fakes.event_ids("s1", "s2", "s3") == ["ev-1", "ev-2", "ev-3"]


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac15_google_reauth_required_leaves_the_task_unchanged(google, logged_in_user):
    """issue-242-edit-scheduled AC15：改時長時 Google 刪除回 401（授權失效）→ 409 REAUTH_REQUIRED；時長與事件編號不變。"""
    google.error = ReauthRequiredError("請重新連接")
    await edit.seed_task()

    res = await _put("t1", duration=180)

    assert res.status_code == 409 and res.json()["error_code"] == "REAUTH_REQUIRED"
    task = await edit.doc()
    assert task["duration"] == 60 and task["calendar_event_id"] == "ev-1"


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac16_google_failing_leaves_the_task_unchanged_and_a_retry_succeeds(google_http_503, monkeypatch, logged_in_user):
    """issue-242-edit-scheduled AC16：改時長時 Google 刪除一直回 503 → 502 UPSTREAM_ERROR，任務不變；Google 恢復後再送一次 → 200，改回未排程。"""
    await edit.seed_task()

    first = await _put("t1", duration=180)
    unchanged = await edit.doc()
    mock_http(monkeypatch, httpx.Response(204))
    second = await _put("t1", duration=180)

    assert first.status_code == 502 and first.json()["error_code"] == "UPSTREAM_ERROR"
    assert unchanged["duration"] == 60 and unchanged["calendar_event_id"] == "ev-1"
    assert second.status_code == 200 and second.json()["released"] is True
    _assert_unscheduled(await edit.doc())


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac20_event_id_cleared_meanwhile_still_writes_the_change(google, logged_in_user):
    """issue-242-edit-scheduled AC20：Google 事件刪掉之後、寫入前，這個任務的事件編號被清掉 → 200；時長已更新；事件編號維持 null。"""
    await edit.seed_task()

    async def cleared():
        await db.manual_tasks.update_one({"_id": "t1"}, {"$set": {"calendar_event_id": None, "scheduled_start": None}})

    google.after_delete = cleared

    res = await _put("t1", duration=180)

    assert res.status_code == 200, res.text
    task = await edit.doc()
    assert task["duration"] == 180 and task["calendar_event_id"] is None


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac21_event_id_swapped_meanwhile_returns_409(google, logged_in_user):
    """issue-242-edit-scheduled AC21：Google 事件刪掉之後、寫入前，事件編號換成另一個 → 409 REQUEST_IN_PROGRESS 與「任務的 Google 日曆事件已經變更」的訊息；時長與事件編號維持交易前的值。"""
    await edit.seed_task()

    async def swapped():
        await db.manual_tasks.update_one({"_id": "t1"}, {"$set": {"calendar_event_id": "ev-other"}})

    google.after_delete = swapped

    res = await _put("t1", duration=180)

    assert res.status_code == 409 and res.json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert res.json()["detail"] == EVENT_CHANGED
    task = await edit.doc()
    assert task["duration"] == 60 and task["calendar_event_id"] == "ev-other"


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac22_validation_failing_after_google_delete_writes_nothing(google, logged_in_user):
    """issue-242-edit-scheduled AC22：階段 2 改時長，Google 事件刪掉之後、交易前階段 1 的截止日被改成讓階段 2 不合法 → 400；階段 2 的時長與事件編號、階段 3 的事件編號都維持原值。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"), ("todo", "ev-3"))
    await db.manual_tasks.update_one({"_id": "s2"}, {"$set": {"due_date": datetime(2030, 1, 10, tzinfo=timezone.utc)}})

    async def break_order():
        await db.manual_tasks.update_one({"_id": "s1"}, {"$set": {"due_date": datetime(2030, 2, 1, tzinfo=timezone.utc)}})

    google.after_delete = break_order

    res = await _put("s2", duration=90)

    assert res.status_code == 400
    assert (await fakes.stage_doc("s2"))["duration"] == 30
    assert await fakes.event_ids("s1", "s2", "s3") == ["ev-1", "ev-2", "ev-3"]


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac23_schedule_lock_blocks_stage_changes_that_have_open_stages_after_them(google, logged_in_user):
    """issue-242-edit-scheduled AC23：排程鎖被拿走時，改階段 1（後面有未完成的階段 2）的時長 → 409 REQUEST_IN_PROGRESS，不呼叫 Google，什麼都沒改；改最後一個階段的時長、改一般任務的時長 → 200 並改回未排程。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"))
    await edit.seed_task()
    await fakes.hold_schedule_lock()

    blocked = await _put("s1", duration=90)
    last_stage = await _put("s2", duration=90)
    plain = await _put("t1", duration=90)

    assert blocked.status_code == 409 and blocked.json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert blocked.json()["detail"] == "排程正在產生或寫入中，請稍後再試"
    assert (await fakes.stage_doc("s1"))["duration"] == 30 and await fakes.event_ids("s1") == ["ev-1"]
    assert last_stage.status_code == 200 and plain.status_code == 200
    assert google.deleted == [["ev-2"], ["ev-1"]]


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac23_schedule_lock_blocks_uncompleting_a_stage_that_has_an_event(google, logged_in_user):
    """issue-242-edit-scheduled AC23：排程鎖被拿走時，取消完成有事件編號、後面有未完成階段的階段 1 → 409 REQUEST_IN_PROGRESS，不呼叫 Google，階段 1 仍是已完成、事件編號不變。"""
    await fakes.seed_stages(("done", "ev-1"), ("todo", "ev-2"))
    await fakes.hold_schedule_lock()

    res = await _put("s1", status="To Do")

    assert res.status_code == 409 and res.json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert google.deleted == []
    assert (await fakes.stage_doc("s1"))["status"] == "Done" and await fakes.event_ids("s1") == ["ev-1"]


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_ac24_task_marked_done_meanwhile_returns_409(google, logged_in_user):
    """issue-242-edit-scheduled AC24：改時長時，Google 事件刪掉之後、寫入前，任務被另一個請求改成 Done → 409 REQUEST_IN_PROGRESS 與「任務剛被其他操作變更」的訊息；任務維持 Done，時長維持原值。"""
    await edit.seed_task()

    async def marked_done():
        await db.manual_tasks.update_one({"_id": "t1"}, {"$set": {"status": "Done"}})

    google.after_delete = marked_done

    res = await _put("t1", duration=180)

    assert res.status_code == 409 and res.json()["error_code"] == "REQUEST_IN_PROGRESS"
    assert res.json()["detail"] == TASK_CHANGED
    task = await edit.doc()
    assert task["status"] == "Done" and task["duration"] == 60


@pytest.mark.asyncio
async def test_issue_242_edit_scheduled_r1_changing_an_unscheduled_task_does_not_call_google(google, google_title_http, logged_in_user):
    """issue-242-edit-scheduled R1：沒有事件編號的任務，PUT 改時長與標題 → 200；沒有呼叫 Google；released 是 false。"""
    await edit.seed_task(event_id=None)

    res = await _put("t1", duration=180, title="新標題")

    assert res.status_code == 200, res.text
    assert res.json()["released"] is False and res.json()["calendar_title_updated"] is None
    assert google.deleted == [] and google_title_http[1] == []
    assert (await edit.doc())["duration"] == 180


# ---------- issue-242-sync-bell：使用者的操作也記進鈴鐺 ----------

async def _notice(task_id):
    return (await db.manual_tasks.find_one({"_id": task_id})).get("notice")


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac10_changing_a_scheduled_task_records_a_released_notice(google, logged_in_user):
    """issue-242-sync-bell AC10：PUT 改已排程任務的時長 → 任務的通知是改回未排程，沒有後面的階段。"""
    await edit.seed_task()

    res = await _put("t1", duration=180)

    assert res.status_code == 200, res.text
    notice = await _notice("t1")
    assert notice["kind"] == "released" and notice["with_released_stages"] is False


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac10_changing_a_stage_marks_that_later_stages_were_released(google, logged_in_user):
    """issue-242-sync-bell AC10：階段 2 改時長（階段 3 已排程）→ 階段 2 的通知是改回未排程，with_released_stages 是 true。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"), ("todo", "ev-3"))

    res = await _put("s2", duration=90)

    assert res.status_code == 200, res.text
    notice = await _notice("s2")
    assert notice["kind"] == "released" and notice["with_released_stages"] is True
    assert await _notice("s3") is None and await _notice("s1") is None


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac10_uncompleting_a_task_with_an_event_records_a_released_notice(google, logged_in_user):
    """issue-242-sync-bell AC10：取消完成有事件編號的任務 → 通知是改回未排程，沒有後面的階段。"""
    await edit.seed_task(status="Done")

    res = await _put("t1", status="In Progress")

    assert res.status_code == 200, res.text
    notice = await _notice("t1")
    assert notice["kind"] == "released" and notice["with_released_stages"] is False


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac11_uncompleting_a_stage_without_event_notes_the_later_stages(google, logged_in_user):
    """issue-242-sync-bell AC11：取消完成沒有事件編號的階段 1（階段 2 已排程）→ 階段 1 的通知是後面的階段改回未排程。"""
    await fakes.seed_stages(("done", None), ("todo", "ev-2"))

    res = await _put("s1", status="To Do")

    assert res.status_code == 200, res.text
    notice = await _notice("s1")
    assert notice["kind"] == "stages_released" and notice["with_released_stages"] is False


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac11_inserting_a_stage_before_scheduled_stages_notes_it_on_the_new_stage(google, logged_in_user):
    """issue-242-sync-bell AC11：在已排程的階段 1 前面插入新階段 → 新階段的通知是後面的階段改回未排程；原本的階段沒有通知。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        res = await _insert(ac, position=1)

    assert res.status_code == 201, res.text
    new_stage = await db.manual_tasks.find_one({"title": "新階段"})
    assert new_stage["notice"]["kind"] == "stages_released"
    assert await _notice("s1") is None and await _notice("s2") is None


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac12_marking_done_or_description_or_title_only_record_nothing(google, google_title_http, logged_in_user):
    """issue-242-sync-bell AC12：改成完成並移除事件、只改描述、只改標題（Google 更新成功或回 401）→ 都沒有通知。"""
    await edit.seed_task("done-task")
    await edit.seed_task("desc-task")
    await edit.seed_task("title-ok")
    await edit.seed_task("title-401")

    assert (await _put("done-task", status="Done")).status_code == 200
    assert (await _put("desc-task", description="新描述")).status_code == 200
    assert (await _put("title-ok", title="新標題")).status_code == 200
    google_title_http[0](httpx.Response(401))
    assert (await _put("title-401", title="新標題")).status_code == 200

    for task_id in ("done-task", "desc-task", "title-ok", "title-401"):
        assert await _notice(task_id) is None


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac13_failed_changes_record_nothing(google, logged_in_user):
    """issue-242-sync-bell AC13：刪 Google 事件回授權失效、或階段限制不合法 → 修改沒有寫入，沒有通知。"""
    await edit.seed_task()
    google.error = ReauthRequiredError("授權失效")

    res = await _put("t1", duration=180)

    assert res.status_code == 409
    assert await _notice("t1") is None


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac13_stage_rule_violation_records_nothing(google, logged_in_user):
    """issue-242-sync-bell AC13：階段 2 的截止日期違反階段限制 → 400，沒有通知。"""
    await fakes.seed_stages(("todo", "ev-1"), ("todo", "ev-2"))
    await db.manual_tasks.update_one({"_id": "s1"}, {"$set": {"due_date": datetime(2030, 2, 1, tzinfo=timezone.utc)}})

    res = await _put("s2", due_date="2030-01-10T00:00:00Z")

    assert res.status_code == 400
    assert await _notice("s2") is None and await _notice("s1") is None


@pytest.mark.asyncio
async def test_issue_242_sync_bell_ac22_conflict_in_transaction_records_nothing(google, logged_in_user):
    """issue-242-sync-bell AC22：刪 Google 事件之後、交易之前任務被改成 Done，交易裡重新判斷回 409 → 沒有通知。"""
    await edit.seed_task()

    async def mark_done():
        await db.manual_tasks.update_one({"_id": "t1"}, {"$set": {"status": "Done"}})

    google.after_delete = mark_done

    res = await _put("t1", duration=180)

    assert res.status_code == 409
    assert await _notice("t1") is None


# ---------- issue-260-clear-due-date ----------

_DUE = datetime(2030, 1, 10, tzinfo=timezone.utc)


async def _seed_due_stages(*events):
    """階段各有截止日期（依序 1/10、1/20、1/30），主任務的截止日期是 2/10。"""
    await fakes.seed_stages(*[("todo", e) for e in events], parent_due=datetime(2030, 2, 10, tzinfo=timezone.utc))
    for n in range(1, len(events) + 1):
        await db.manual_tasks.update_one({"_id": f"s{n}"}, {"$set": {"due_date": datetime(2030, 1, 10 * n, tzinfo=timezone.utc)}})


@pytest.mark.asyncio
async def test_issue_260_clear_due_date_ac1_form_payload_with_null_due_date_clears_it(google, logged_in_user):
    """issue-260-clear-due-date AC1（重現 bug）：截止日期是某天的一般任務，PUT 送表單的完整內容與 due_date: null → 200；GET 回的 due_date 是 null，其他欄位是送出的值。"""
    await edit.seed_task(event_id=None, due_date=_DUE)

    res = await _put(
        "t1", title="新標題", description="新描述", due_date=None, status="In Progress",
        priority="Low", duration=45, inference_hint="新提示",
    )

    assert res.status_code == 200, res.text
    assert res.json()["due_date"] is None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        got = (await ac.get("/manual-tasks/t1")).json()
    assert got["due_date"] is None
    assert (got["title"], got["description"], got["status"], got["priority"], got["duration"], got["inference_hint"]) == (
        "新標題", "新描述", "In Progress", "Low", 45, "新提示",
    )


@pytest.mark.parametrize("target", ["p", "s2"], ids=["parent", "stage"])
@pytest.mark.asyncio
async def test_issue_260_clear_due_date_ac1_clearing_a_parent_or_stage_keeps_the_other_due_dates(google, logged_in_user, target):
    """issue-260-clear-due-date AC1：主任務與階段都有截止日期，清空主任務或階段 2 的 → 200；被清空的是 null，其他階段與主任務的不變。"""
    await _seed_due_stages(None, None)
    before = {i: (await fakes.stage_doc(i))["due_date"] for i in ("p", "s1", "s2")}

    res = await _put(target, due_date=None)

    assert res.status_code == 200, res.text
    for i, value in before.items():
        assert (await fakes.stage_doc(i))["due_date"] == (None if i == target else value)


@pytest.mark.asyncio
async def test_issue_260_clear_due_date_ac2_put_with_only_title_keeps_other_fields(google, logged_in_user):
    """issue-260-clear-due-date AC2：PUT 只送 title → 200；標題更新，截止日期、所需時長、優先序、提示文字都不變。"""
    await edit.seed_task(event_id=None, due_date=_DUE)
    await db.manual_tasks.update_one({"_id": "t1"}, {"$set": {"inference_hint": "提示"}})

    res = await _put("t1", title="新標題")

    assert res.status_code == 200, res.text
    task = await edit.doc()
    assert task["title"] == "新標題"
    assert (task["due_date"], task["duration"], task["priority"], task["inference_hint"]) == (
        _DUE, 60, "High", "提示",
    )


@pytest.mark.asyncio
async def test_issue_260_clear_due_date_ac3_clearing_due_date_unschedules_a_scheduled_task(google, logged_in_user):
    """issue-260-clear-due-date AC3：已排程、To Do、有截止日期的一般任務，PUT 送 due_date: null → released 是 true；Google 事件刪除；截止日期、事件編號、排程時段都是 null。"""
    await edit.seed_task(due_date=_DUE)

    res = await _put("t1", due_date=None)

    assert res.status_code == 200, res.text
    assert res.json()["released"] is True
    assert google.deleted == [["ev-1"]]
    task = await edit.doc()
    assert task["due_date"] is None
    _assert_unscheduled(task)


@pytest.mark.asyncio
async def test_issue_260_clear_due_date_ac4_clearing_a_stage_due_date_unschedules_it_and_later_stages(google, logged_in_user):
    """issue-260-clear-due-date AC4：3 個階段都已排程，PUT 階段 2 due_date: null → 階段 2、3 的事件刪除、編號是 null，released_stages 是階段 3；階段 1 不變。"""
    await _seed_due_stages("ev-1", "ev-2", "ev-3")

    res = await _put("s2", due_date=None)

    assert res.status_code == 200, res.text
    assert google.deleted == [["ev-3", "ev-2"]]
    assert [(r["task_id"], r["stage"]) for r in res.json()["released_stages"]] == [("s3", 3)]
    assert await fakes.event_ids("s1", "s2", "s3") == ["ev-1", None, None]
    assert (await fakes.stage_doc("s2"))["due_date"] is None


@pytest.mark.asyncio
async def test_issue_260_clear_due_date_ac7_null_inference_hint_clears_it(google, logged_in_user):
    """issue-260-clear-due-date AC7：有提示文字的一般任務，PUT 送 inference_hint: null → 200；inference_hint 是 null。"""
    await edit.seed_task(event_id=None)
    await db.manual_tasks.update_one({"_id": "t1"}, {"$set": {"inference_hint": "提示"}})

    res = await _put("t1", inference_hint=None)

    assert res.status_code == 200, res.text
    assert (await edit.doc())["inference_hint"] is None


@pytest.mark.parametrize("field", ["title", "description", "status"])
@pytest.mark.asyncio
async def test_issue_260_clear_due_date_ac8_null_title_description_or_status_is_rejected(google, logged_in_user, field):
    """issue-260-clear-due-date AC8：已排程的一般任務，送 title、description 或 status 的 null → 422；任務完全不變，沒有呼叫 Google。"""
    await edit.seed_task(due_date=_DUE)
    before = await edit.doc()

    res = await _put("t1", **{field: None})

    assert res.status_code == 422
    assert await edit.doc() == before
    assert google.deleted == []


@pytest.mark.asyncio
async def test_issue_260_clear_due_date_ac8_empty_description_still_clears_it(google, logged_in_user):
    """issue-260-clear-due-date AC8：描述送空字串 → 200，描述是空字串。"""
    await edit.seed_task(event_id=None)

    res = await _put("t1", description="")

    assert res.status_code == 200, res.text
    assert (await edit.doc())["description"] == ""


@pytest.mark.parametrize("field", ["inference_hint", "priority", "duration"])
@pytest.mark.asyncio
async def test_issue_260_clear_due_date_ac9_parent_ignores_null_for_fields_it_cannot_have(google, logged_in_user, field):
    """issue-260-clear-due-date AC9：主任務 PUT 送 inference_hint、priority 或 duration 的 null，另帶新標題 → 200；標題更新，其他欄位不變。"""
    await _seed_due_stages(None)
    before = await fakes.stage_doc("p")

    res = await _put("p", title="新標題", **{field: None})

    assert res.status_code == 200, res.text
    after = await fakes.stage_doc("p")
    ignored = ("title", "updated", "stage_version")
    assert after["title"] == "新標題"
    assert {k: v for k, v in after.items() if k not in ignored} == {k: v for k, v in before.items() if k not in ignored}


# ---------- issue-260-reinfer-on-edit ----------

@pytest.fixture
def reinfer(monkeypatch):
    """換掉兩個呼叫 Gemini 的函式；測試設定 task / stage 的回傳值，calls 記下收到的參數。"""
    state = {
        "task": {"priority": "Low", "duration": 30, "reason": "測試理由"},
        "stage": {"priority": "Low", "duration": 30, "reason": "測試理由"},
        "calls": [],
    }

    async def fake_task(title, description, hint=None):
        state["calls"].append(("task", title, description, hint))
        return state["task"]

    async def fake_subtasks(parent_title, parent_description, subtasks, indexes):
        state["calls"].append(("subtasks", parent_title, parent_description, [dict(s) for s in subtasks], indexes))
        return [state["stage"] for _ in indexes]

    import routers.manual_task as manual_task_router
    monkeypatch.setattr(manual_task_router, "infer_missing_task_fields", fake_task)
    monkeypatch.setattr(manual_task_router, "infer_missing_subtask_fields", fake_subtasks)
    return state


async def _seed_stage_priorities(*priorities, events=True):
    await fakes.seed_stages(*[("todo", f"ev-{n}" if events else None) for n in range(1, len(priorities) + 1)])
    for n, priority in enumerate(priorities, start=1):
        await db.manual_tasks.update_one({"_id": f"s{n}"}, {"$set": {"priority": priority}})


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac2_duration_left_empty_is_inferred_from_the_new_content(google, logged_in_user, reinfer):
    """issue-260-reinfer-on-edit AC2：時長 60、High 的一般任務，PUT 送新標題、duration: null、priority: High → 200；Gemini 收到新標題與存著的描述、提示文字；時長是推斷的值，優先序 High，inferred_fields 與理由是這次的。"""
    await edit.seed_task(event_id=None)
    await db.manual_tasks.update_one({"_id": "t1"}, {"$set": {"inference_hint": "存著的提示"}})
    reinfer["task"] = {"priority": "Low", "duration": 90, "reason": "新理由"}

    res = await _put("t1", title="新標題", duration=None, priority="High")

    assert res.status_code == 200, res.text
    assert reinfer["calls"] == [("task", "新標題", "原本的描述", "存著的提示")]
    task = await edit.doc()
    assert (task["duration"], task["priority"], task["inferred_fields"], task["inference_reason"]) == (
        90, "High", ["duration"], "新理由",
    )
    assert res.json()["inferred_fields"] == ["duration"]


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac2_both_fields_left_empty_are_inferred(google, logged_in_user, reinfer):
    """issue-260-reinfer-on-edit AC2：一般任務 PUT 送 duration: null、priority: null；Gemini 回 Low、30 → 兩個欄位都是推斷的值，inferred_fields 有兩個欄位。"""
    await edit.seed_task(event_id=None)

    res = await _put("t1", duration=None, priority=None)

    assert res.status_code == 200, res.text
    task = await edit.doc()
    assert (task["priority"], task["duration"], task["inferred_fields"]) == ("Low", 30, ["priority", "duration"])


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac3_gemini_failure_falls_back_to_defaults(google, logged_in_user, monkeypatch):
    """issue-260-reinfer-on-edit AC3：Gemini 用戶端失敗時，PUT 送兩個 null → 200；優先序 Medium、時長 60，理由是「AI 無法判斷，套用預設值」。"""
    import services.task_inference as task_inference

    def fail(**kwargs):
        raise RuntimeError("Gemini 呼叫失敗")

    monkeypatch.setattr(task_inference.client.models, "generate_content", fail)
    await edit.seed_task(event_id=None, duration=120, priority="Low")

    res = await _put("t1", duration=None, priority=None)

    assert res.status_code == 200, res.text
    task = await edit.doc()
    assert (task["priority"], task["duration"], task["inference_reason"]) == ("Medium", 60, "AI 無法判斷，套用預設值")


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac4_stage_priority_is_inferred_with_the_whole_chain_and_adjusted(google, logged_in_user, reinfer):
    """issue-260-reinfer-on-edit AC4：階段 1 Medium、階段 2 Low，PUT 階段 2 送新標題與 priority: null；Gemini 推斷 High → Gemini 收到主任務標題與整條階段（階段 2 是新標題），推斷位置是階段 2；階段 2 存成 Medium；priority_adjustments 列出階段 2、from High、to Medium、比較階段 1。"""
    await _seed_stage_priorities("Medium", "Low", events=False)
    await db.manual_tasks.update_one({"_id": "p"}, {"$set": {"description": "主任務描述"}})
    reinfer["stage"] = {"priority": "High", "duration": 45, "reason": "階段理由"}

    res = await _put("s2", title="新標題", priority=None)

    assert res.status_code == 200, res.text
    kind, parent_title, parent_description, chain, indexes = reinfer["calls"][0]
    assert (kind, parent_title, parent_description, indexes) == ("subtasks", "主任務", "主任務描述", [1])
    assert [s["title"] for s in chain] == ["階段 s1", "新標題"]
    stage = await fakes.stage_doc("s2")
    assert (stage["priority"], stage["duration"], stage["inferred_fields"]) == ("Medium", 30, ["priority"])
    assert res.json()["priority_adjustments"] == [
        {"subtask_id": "s2", "from_priority": "High", "to_priority": "Medium", "compared_subtask_id": "s1"},
    ]


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac5_editing_other_fields_keeps_the_earlier_inference(google, logged_in_user, reinfer, enabled_rate_limit):
    """issue-260-reinfer-on-edit AC5：inferred_fields 是 ["duration"] 的任務只改標題 → 不呼叫 Gemini、不計次數；inferred_fields 與理由不變。"""
    await edit.seed_task(event_id=None)
    await db.manual_tasks.update_one({"_id": "t1"}, {"$set": {"inferred_fields": ["duration"], "inference_reason": "建立時的理由"}})

    res = await _put("t1", title="新標題")

    assert res.status_code == 200, res.text
    assert reinfer["calls"] == []
    task = await edit.doc()
    assert (task["inferred_fields"], task["inference_reason"]) == (["duration"], "建立時的理由")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await _use_up_gemini(ac, 10)
        assert (await _put("t1", duration=None)).status_code == 429


@pytest.mark.parametrize("field", ["priority", "duration"])
@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac6_parent_ignores_null_without_calling_gemini(google, logged_in_user, reinfer, enabled_rate_limit, field):
    """issue-260-reinfer-on-edit AC6：主任務 PUT 送 priority: null 或 duration: null 與新標題 → 200；不呼叫 Gemini、不計次數（之後還能用滿 10 次）。"""
    await _seed_due_stages(None)

    res = await _put("p", title="新標題", **{field: None})

    assert res.status_code == 200, res.text
    assert reinfer["calls"] == []
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for _ in range(10):
            assert (await _post_task(ac, _plain())).status_code == 201


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac7_over_the_limit_is_429_and_changes_nothing(google, logged_in_user, reinfer, enabled_rate_limit):
    """issue-260-reinfer-on-edit AC7：這個小時已用完 10 次，PUT 送 duration: null 與新標題 → 429 RATE_LIMITED；任務文件不變；不呼叫 Gemini 與 Google。"""
    await edit.seed_task()
    before = await edit.doc()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        await _use_up_gemini(ac)
    calls_before = len(reinfer["calls"])

    res = await _put("t1", title="新標題", duration=None)

    assert res.status_code == 429
    assert res.json()["error_code"] == "RATE_LIMITED"
    assert await edit.doc() == before
    assert len(reinfer["calls"]) == calls_before
    assert google.deleted == []


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac8_two_fields_in_one_save_count_once(google, logged_in_user, reinfer, enabled_rate_limit):
    """issue-260-reinfer-on-edit AC8：一次 PUT 送兩個 null 算 1 次：之後再建立 9 次都成功，第 10 次是 429。"""
    await edit.seed_task(event_id=None)
    assert (await _put("t1", duration=None, priority=None)).status_code == 200

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        statuses = [(await _post_task(ac, _plain())).status_code for _ in range(10)]

    assert statuses == [201] * 9 + [429]


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac9_stage_due_date_violation_is_400_before_gemini(google, logged_in_user, reinfer, enabled_rate_limit):
    """issue-260-reinfer-on-edit AC9：主任務截止日 1/10，階段 PUT 送 duration: null 且 due_date 1/20 → 400；不呼叫 Gemini、不計次數；任務不變。"""
    await fakes.seed_stages(("todo", None), parent_due=datetime(2030, 1, 10, tzinfo=timezone.utc))
    before = await fakes.stage_doc("s1")

    res = await _put("s1", duration=None, due_date="2030-01-20T00:00:00Z")

    assert res.status_code == 400
    assert reinfer["calls"] == []
    assert await fakes.stage_doc("s1") == before
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for _ in range(10):
            assert (await _post_task(ac, _plain())).status_code == 201


@pytest.mark.parametrize("inferred, released", [(90, True), (60, False)])
@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac10_scheduled_task_is_released_only_when_the_inferred_value_differs(
    google, logged_in_user, reinfer, inferred, released,
):
    """issue-260-reinfer-on-edit AC10：已排程、To Do、時長 60、High 的一般任務只送 duration: null；推斷 90 → released 是 true、Google 事件刪除、事件編號清掉、時長 90；推斷 60 → released 是 false、不呼叫 Google、事件編號不變。"""
    await edit.seed_task()
    reinfer["task"] = {"priority": "Low", "duration": inferred, "reason": "理由"}

    res = await _put("t1", duration=None)

    assert res.status_code == 200, res.text
    assert res.json()["released"] is released
    task = await edit.doc()
    assert task["duration"] == inferred
    if released:
        assert google.deleted == [["ev-1"]]
        assert task["calendar_event_id"] is None
    else:
        assert google.deleted == []
        assert task["calendar_event_id"] == "ev-1"


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac11_stage_inferred_lower_releases_it_and_later_stages(google, logged_in_user, reinfer):
    """issue-260-reinfer-on-edit AC11：3 個已排程階段優先序中、中、低，PUT 階段 2 送 priority: null；推斷 Low → 階段 2 是 Low、階段 2 與 3 的事件刪除、released_stages 是階段 3、階段 1 不變。"""
    await _seed_stage_priorities("Medium", "Medium", "Low")
    reinfer["stage"] = {"priority": "Low", "duration": 30, "reason": "理由"}

    res = await _put("s2", priority=None)

    assert res.status_code == 200, res.text
    assert (await fakes.stage_doc("s2"))["priority"] == "Low"
    assert google.deleted == [["ev-3", "ev-2"]]
    assert [(r["task_id"], r["stage"]) for r in res.json()["released_stages"]] == [("s3", 3)]
    assert await fakes.event_ids("s1", "s2", "s3") == ["ev-1", None, None]


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_ac11_stage_adjusted_back_to_the_original_stays_scheduled(google, logged_in_user, reinfer):
    """issue-260-reinfer-on-edit AC11：同上但推斷 High、被調回 Medium → 階段 2 仍是 Medium、released 是 false、不呼叫 Google。"""
    await _seed_stage_priorities("Medium", "Medium", "Low")
    reinfer["stage"] = {"priority": "High", "duration": 30, "reason": "理由"}

    res = await _put("s2", priority=None)

    assert res.status_code == 200, res.text
    assert (await fakes.stage_doc("s2"))["priority"] == "Medium"
    assert res.json()["released"] is False
    assert google.deleted == []


@pytest.mark.asyncio
async def test_issue_260_reinfer_on_edit_r4_other_users_task_is_404_without_gemini(google, logged_in_user, reinfer, login_as, enabled_rate_limit):
    """issue-260-reinfer-on-edit R4：修改別人的任務，送 duration: null → 404；不呼叫 Gemini、不計次數；任務不變。"""
    await edit.seed_task(event_id=None)
    before = await edit.doc()
    login_as("someone_else")

    res = await _put("t1", duration=None)

    assert res.status_code == 404
    assert reinfer["calls"] == []
    assert await edit.doc() == before
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for _ in range(10):
            assert (await _post_task(ac, _plain())).status_code == 201
