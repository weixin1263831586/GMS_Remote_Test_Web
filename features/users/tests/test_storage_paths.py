import pytest

from features.users.storage_paths import owner_preferences_dir, owner_storage_key
from foundation.web.error_model import ApiError


def test_long_owner_keys_keep_distinct_hash_suffixes():
    prefix = "a" * 180
    keys = {owner_storage_key(prefix + suffix) for suffix in ("x", "y", "/x", "/y")}
    assert len(keys) == 4
    assert all(len(key) == 160 for key in keys)


def test_short_owner_keys_are_stable():
    assert owner_storage_key("user-123") == "user-123"
    assert owner_storage_key("a/b") == "a_b_c14cddc033f6"


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_blank_owner_is_rejected_instead_of_sharing_a_folder(tmp_path, blank):
    with pytest.raises(ApiError) as error:
        owner_storage_key(blank)
    assert error.value.status_code == 403
    with pytest.raises(ApiError):
        owner_preferences_dir(tmp_path, blank)
    assert not (tmp_path / "user_prefs").exists()
