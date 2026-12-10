"""platforms/base.py 的 PlatformAdapter：新平台少寫東西時，import 時就失敗。"""
import pytest

from platforms.base import PlatformAdapter


def test_subclass_missing_class_attribute_fails_when_defined():
    """新平台少寫必填的類別屬性 → 定義類別時就丟 TypeError 並列出少了哪個，不會等到同步或連結帳號時才出錯。"""
    with pytest.raises(TypeError, match="collection_name"):
        class BrokenPlatform(PlatformAdapter):
            name = "broken"
