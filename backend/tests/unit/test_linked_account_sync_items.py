"""platforms/linked_account_sync.py 的平台項目讀寫；同步流程（交易、新舊判斷）由 test_linked_account_sync.py 負責。"""
import pytest
from datetime import datetime, timezone

from platforms.github import GITHUB
from platforms.jira import JIRA
from platforms.linked_account_sync import delete_item, read_items, upsert_items


class FakeCursor:
    def __init__(self, docs):
        self._docs = docs

    async def to_list(self, length=None):
        return [dict(d) for d in self._docs]


class FakeCollection:
    """簡化的 in-memory collection，模擬 bulk_write(UpdateOne upsert)、find().to_list() 和 delete_many、delete_one；session 參數收下不使用。"""

    def __init__(self, initial=None):
        self._docs = list(initial or [])

    async def update_one(self, filter, update, upsert=False):
        doc = update["$set"]
        for i, existing in enumerate(self._docs):
            if all(existing.get(k) == v for k, v in filter.items()):
                self._docs[i] = {**existing, **doc}
                return
        if upsert:
            self._docs.append(dict(doc))

    async def bulk_write(self, requests, session=None):
        for request in requests:
            await self.update_one(request._filter, request._doc, upsert=request._upsert)

    def find(self, filter, session=None):
        matched = [d for d in self._docs if all(d.get(k) == v for k, v in filter.items())]
        return FakeCursor(matched)

    async def delete_many(self, filter, session=None):
        """簡化版：只支援這裡實際會用到的兩種條件——一般 key=value，和 {"$nin": [...]}。"""
        def matches(doc):
            for k, v in filter.items():
                if isinstance(v, dict) and "$nin" in v:
                    if doc.get(k) in v["$nin"]:
                        return False
                elif doc.get(k) != v:
                    return False
            return True

        self._docs = [d for d in self._docs if not matches(d)]

    async def delete_one(self, filter, session=None):
        for i, doc in enumerate(self._docs):
            if all(doc.get(k) == v for k, v in filter.items()):
                del self._docs[i]
                return


NOW = datetime(2026, 11, 14, 4, 0, tzinfo=timezone.utc)


def _gh(item_id: int, title: str = "a", **overrides) -> dict:
    """GitHub 轉換後的項目（未完成）。"""
    return {"id": item_id, "number": item_id, "platform_title": title, "platform_status": "open",
            "platform_completed_at": None, "platform_url": f"https://github.com/o/r/issues/{item_id}", **overrides}


def _jira(item_id: str, *, done: bool, completed_at=None) -> dict:
    """Jira 轉換後的項目；done 決定 status_category。"""
    return {"id": item_id, "key": f"P-{item_id}", "platform_title": "t", "platform_status": "完成" if done else "待辦",
            "status_category": "done" if done else "new", "platform_completed_at": completed_at,
            "platform_priority": None, "platform_due_date": None}


@pytest.mark.asyncio
async def test_upsert_items_writes_user_id_and_synced_at():
    """抓到的項目存進資料庫，帶上使用者 id 與這次同步時間。"""
    collection = FakeCollection()

    written = await upsert_items(collection, "u1", "id", [_gh(1, "a"), _gh(2, "b")], NOW, GITHUB)

    assert [i["platform_title"] for i in written] == ["a", "b"]
    assert len(collection._docs) == 2
    assert collection._docs[0]["user_id"] == "u1"
    assert collection._docs[0]["synced_at"] == NOW


@pytest.mark.asyncio
async def test_upsert_items_keeps_scheduled_times():
    """同步只寫平台回傳的欄位，已存的 scheduled_start、scheduled_end 不會被蓋掉（AC12）。"""
    start = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)
    collection = FakeCollection([{**_gh(1, "old"), "user_id": "u1", "scheduled_start": start, "scheduled_end": start}])

    await upsert_items(collection, "u1", "id", [_gh(1, "new")], NOW, GITHUB)

    assert collection._docs[0]["platform_title"] == "new"
    assert collection._docs[0]["scheduled_start"] == start and collection._docs[0]["scheduled_end"] == start


@pytest.mark.asyncio
async def test_upsert_items_removes_duplicate_ids():
    """抓回來的資料裡同一個 id 出現兩次（例如翻頁時資料變動）→ 只保留一筆，用最後一次的內容。"""
    collection = FakeCollection()

    written = await upsert_items(collection, "u1", "id", [_gh(1, "舊"), _gh(2, "b"), _gh(1, "新")], NOW, GITHUB)

    assert [(i["id"], i["platform_title"]) for i in written] == [(1, "新"), (2, "b")]
    assert len(collection._docs) == 2


USER_FIELDS = {
    "priority": "High", "duration": 30, "due_date": datetime(2026, 12, 1, tzinfo=timezone.utc), "sort_order": 3,
    "calendar_event_id": "evt-1", "done": True, "completed_at": datetime(2026, 11, 2, tzinfo=timezone.utc),
    "scheduled_start": datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc),
    "scheduled_end": datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc),
}


@pytest.mark.asyncio
async def test_upsert_items_updates_existing_item_and_keeps_user_fields():
    """AC17、需求 14：DB 已有同 id 的項目時更新它，不重複新增；使用者設定的 9 個欄位值不變。"""
    collection = FakeCollection(initial=[{**_gh(1, "old"), "user_id": "u1", **USER_FIELDS}])

    await upsert_items(collection, "u1", "id", [_gh(1, "new")], NOW, GITHUB)

    assert len(collection._docs) == 1
    assert collection._docs[0]["platform_title"] == "new"
    for key, value in USER_FIELDS.items():
        assert collection._docs[0][key] == value, key


@pytest.mark.asyncio
async def test_upsert_items_skips_new_item_that_is_already_done_on_platform():
    """AC15：資料庫裡沒有、平台上已完成的項目不寫進資料庫，也不在回傳值裡；未完成的照常寫入。"""
    collection = FakeCollection()
    closed = _gh(1, "已關閉", platform_status="closed", platform_completed_at=NOW)

    written = await upsert_items(collection, "u1", "id", [closed, _gh(2, "未完成")], NOW, GITHUB)

    assert [d["id"] for d in collection._docs] == [2]
    assert [i["id"] for i in written] == [2]


@pytest.mark.asyncio
async def test_upsert_items_keeps_existing_item_that_became_done_on_platform():
    """AC16：已在資料庫的未完成項目，平台改成完成後同步，項目仍在資料庫。"""
    collection = FakeCollection(initial=[{**_gh(1), "user_id": "u1"}])
    closed = _gh(1, platform_status="closed", platform_completed_at=NOW)

    await upsert_items(collection, "u1", "id", [closed], NOW, GITHUB)

    assert len(collection._docs) == 1
    assert collection._docs[0]["platform_status"] == "closed"


LATER = datetime(2026, 11, 20, 4, 0, tzinfo=timezone.utc)
RESOLVED = datetime(2026, 11, 10, 1, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_upsert_items_done_without_platform_time_records_first_seen_time():
    """AC41：資料庫已有未完成的 Jira 項目，平台改成完成但沒有 resolution → platform_completed_at 是那次同步的時間。"""
    collection = FakeCollection(initial=[{**_jira("1", done=False), "user_id": "u1"}])

    written = await upsert_items(collection, "u1", "id", [_jira("1", done=True)], NOW, JIRA)

    assert collection._docs[0]["platform_completed_at"] == NOW
    assert written[0]["platform_completed_at"] == NOW


@pytest.mark.asyncio
async def test_upsert_items_done_without_platform_time_keeps_time_recorded_earlier():
    """AC42：AC41 之後再同步一次（平台仍是完成、仍沒有 resolution）→ platform_completed_at 不變。"""
    collection = FakeCollection(initial=[{**_jira("1", done=False), "user_id": "u1"}])
    await upsert_items(collection, "u1", "id", [_jira("1", done=True)], NOW, JIRA)

    await upsert_items(collection, "u1", "id", [_jira("1", done=True)], LATER, JIRA)

    assert collection._docs[0]["platform_completed_at"] == NOW


@pytest.mark.asyncio
async def test_upsert_items_platform_time_replaces_recorded_time():
    """AC43：AC41 之後平台補上 resolution 再同步 → platform_completed_at 改成平台的完成時間。"""
    collection = FakeCollection(initial=[{**_jira("1", done=False), "user_id": "u1"}])
    await upsert_items(collection, "u1", "id", [_jira("1", done=True)], NOW, JIRA)

    await upsert_items(collection, "u1", "id", [_jira("1", done=True, completed_at=RESOLVED)], LATER, JIRA)

    assert collection._docs[0]["platform_completed_at"] == RESOLVED


@pytest.mark.asyncio
async def test_upsert_items_done_loses_platform_time_keeps_old_value():
    """AC44：已有平台完成時間的項目，resolution 被清掉、狀態仍是完成 → platform_completed_at 不變。"""
    collection = FakeCollection(initial=[{**_jira("1", done=True, completed_at=RESOLVED), "user_id": "u1"}])

    await upsert_items(collection, "u1", "id", [_jira("1", done=True)], LATER, JIRA)

    assert collection._docs[0]["platform_completed_at"] == RESOLVED


@pytest.mark.asyncio
@pytest.mark.parametrize("done", [True, False], ids=["平台完成", "平台未完成"])
@pytest.mark.parametrize("platform_time", [RESOLVED, None], ids=["平台有完成時間", "平台沒有完成時間"])
@pytest.mark.parametrize("stored_time", [datetime(2026, 11, 1, tzinfo=timezone.utc), None], ids=["文件有完成時間", "文件沒有完成時間"])
async def test_upsert_items_completed_time_exists_exactly_when_platform_is_done(done, platform_time, stored_time):
    """AC45：不變條件——同步後每一筆，平台回報完成的 platform_completed_at 有值，未完成的是 None（未完成時平台給的時間也不存）。"""
    collection = FakeCollection(initial=[{**_jira("1", done=True, completed_at=stored_time), "user_id": "u1"}])

    await upsert_items(collection, "u1", "id", [_jira("1", done=done, completed_at=platform_time)], NOW, JIRA)

    stored = collection._docs[0]["platform_completed_at"]
    assert (stored is not None) == done


@pytest.mark.asyncio
async def test_upsert_items_reopened_item_has_no_completed_time():
    """AC46：已完成的 GitHub issue 被重新打開後同步 → platform_completed_at 是 None。"""
    collection = FakeCollection(initial=[{**_gh(1, platform_status="closed", platform_completed_at=RESOLVED), "user_id": "u1"}])

    await upsert_items(collection, "u1", "id", [_gh(1)], NOW, GITHUB)

    assert collection._docs[0]["platform_completed_at"] is None


@pytest.mark.asyncio
async def test_delete_item_removes_only_that_item():
    """要刪的項目從 DB 刪除，其他項目不動，否則畫面會出現平台上早就不存在的項目。"""
    collection = FakeCollection(initial=[
        {"id": 1, "title": "still open", "user_id": "u1"},
        {"id": 2, "title": "deleted on github", "user_id": "u1"},
    ])

    await delete_item(collection, "u1", "id", 2, None)

    assert [d["id"] for d in collection._docs] == [1]


@pytest.mark.asyncio
async def test_delete_item_does_not_affect_other_users():
    """只能動當前使用者的資料，不能誤刪其他使用者同 id 的項目。"""
    collection = FakeCollection(initial=[
        {"id": 1, "title": "user u1's item", "user_id": "u1"},
        {"id": 1, "title": "user u2's item", "user_id": "u2"},
    ])

    await delete_item(collection, "u1", "id", 1, None)

    assert [(d["user_id"], d["id"]) for d in collection._docs] == [("u2", 1)]


@pytest.mark.asyncio
async def test_delete_item_keeps_item_whose_event_id_changed():
    """issue-203-sync-deletion AC17：項目的事件編號和判斷時讀到的不同（使用者剛好改過）→ 這次不刪。"""
    collection = FakeCollection(initial=[{"id": 1, "user_id": "u1", "calendar_event_id": "ev-new"}])

    await delete_item(collection, "u1", "id", 1, "ev-old")

    assert [d["id"] for d in collection._docs] == [1]


@pytest.mark.asyncio
async def test_read_items_returns_only_this_users_items_without_mongo_id():
    """讀資料庫的項目只拿當前使用者的，回傳的資料不含資料庫內部 id。"""
    collection = FakeCollection(initial=[
        {"_id": "m1", "id": 1, "title": "mine", "user_id": "u1"},
        {"_id": "m2", "id": 2, "title": "other", "user_id": "u2"},
    ])

    items = await read_items(collection, "u1")

    assert [i["title"] for i in items] == ["mine"]
    assert "_id" not in items[0]
