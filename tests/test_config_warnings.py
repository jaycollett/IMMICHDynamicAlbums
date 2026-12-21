"""
Tests for startup warnings that used to fire on valid configs, and for the
clear error when the database is not writable.

To run these tests:

    pytest tests/test_config_warnings.py -v
"""
import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

# Add src directory to Python path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from database import Database, DatabaseNotWritableError
from rules import PeopleResolver, Rule
from validation import ConfigValidator


def _warnings_for(rule):
    validator = ConfigValidator({"mode": "add_only", "rules": [rule]})
    assert validator.validate() is True
    return validator.warnings


OMA_OPA = {
    "id": "oma-opa",
    "album_name": "Oma & Opa",
    "conditions": {"and": [
        {"asset_types": ["IMAGE", "VIDEO"]},
        {"or": [{"people": {"include": ["Oma"]}}, {"people": {"include": ["Opa"]}}]},
    ]},
}

SCREENSHOTS = {
    "id": "screenshots",
    "album_name": "Screenshots for Review",
    "created_range_utc": {"start": "2026-01-04T00:00:00.000Z", "end": "2030-12-31T23:59:59.999Z"},
    "filters": {
        "resolution": {"include": [[1320, 2868], [1080, 2400]]},
        "asset_types": ["IMAGE"],
    },
}


class TestNoFiltersWarning:
    def test_conditions_rule_is_not_flagged(self):
        assert not any("No filters specified" in w for w in _warnings_for(OMA_OPA))

    def test_rule_with_nothing_still_warns(self):
        warnings = _warnings_for({"id": "empty", "album_name": "Empty"})
        assert any("No filters specified" in w for w in warnings)

    def test_filters_only_rule_is_not_flagged(self):
        rule = {"id": "favs", "album_name": "Favs", "filters": {"is_favorite": True}}
        assert not any("No filters specified" in w for w in _warnings_for(rule))


class TestDateRangeWithFilters:
    def test_no_warning_for_date_range_plus_filters(self):
        assert _warnings_for(SCREENSHOTS) == []

    def test_both_date_range_and_filters_apply(self):
        """Neither part is ignored: the date bounds every search and filters narrow it."""
        client = Mock()
        # base date-range search, then the filters leaf search
        client.search_assets.side_effect = [{"in-range-1", "in-range-2"}, {"in-range-1", "out-of-range"}]
        client.get_asset_metadata.return_value = {"exifInfo": {"exifImageWidth": 1080, "exifImageHeight": 2400}}

        rule = Rule(SCREENSHOTS)
        assert rule.execute(client, PeopleResolver([])) == {"in-range-1"}

        base_call, leaf_call = client.search_assets.call_args_list
        assert base_call.kwargs["created_after"] == "2026-01-04T00:00:00.000Z"
        assert base_call.kwargs["created_before"] == "2030-12-31T23:59:59.999Z"
        assert leaf_call.kwargs["created_after"] == "2026-01-04T00:00:00.000Z"
        assert leaf_call.kwargs["asset_types"] == ["IMAGE"]


class TestDatabaseWritable:
    def test_writable_database_opens_and_leaves_no_probe_table(self, tmp_path):
        db = Database(str(tmp_path / "ok.db"))
        tables = {row[0] for row in db.conn.execute("SELECT name FROM sqlite_master")}
        db.close()
        assert "_write_probe" not in tables

    @pytest.mark.skipif(hasattr(os, "getuid") and os.getuid() == 0, reason="root ignores file permissions")
    def test_read_only_database_raises_clear_error(self, tmp_path):
        path = tmp_path / "ro.db"
        Database(str(path)).close()
        for leftover in tmp_path.iterdir():
            if leftover != path:
                leftover.unlink()
        path.chmod(0o444)
        try:
            with pytest.raises(DatabaseNotWritableError, match=r"sudo chown -R 1000:1000"):
                Database(str(path))
        finally:
            path.chmod(0o644)

    def test_other_operational_errors_are_not_rewrapped(self, tmp_path, monkeypatch):
        def boom(self):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(Database, "_run_migrations", boom)
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            Database(str(tmp_path / "x.db"))
