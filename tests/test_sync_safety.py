"""
Tests for the safeguards that keep photos from being dropped silently:
duplicate person names, per-ID add-assets results, undecidable resolution
checks in sync mode, dry-run sharing plans, and the stored timestamp format.

To run these tests:

    pytest tests/test_sync_safety.py -v
"""
import logging
import re
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

# Add src directory to Python path for imports
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from conditions import ConditionNode, ConditionType, ResolutionFilter
from database import Database, _utc_now_iso
from immich_client import ImmichClient
from rules import PeopleResolver, Rule, RuleEngine, UserResolver


PEOPLE = [
    {"id": "jay-b", "name": "Jay"},
    {"id": "jay-a", "name": "Jay"},
    {"id": "ana", "name": "Ana"},
    {"id": "unnamed", "name": ""},
]


class TestDuplicatePersonNames:
    def test_keeps_every_id_and_warns(self, caplog):
        with caplog.at_level(logging.WARNING, logger="rules"):
            resolver = PeopleResolver(PEOPLE)
        assert resolver.name_to_ids["Jay"] == ["jay-a", "jay-b"]
        assert "'Jay': jay-a, jay-b" in caplog.text

    def test_alternatives_cover_each_duplicate(self):
        resolver = PeopleResolver(PEOPLE)
        assert resolver.resolve_people_alternatives(["Jay", "Ana"]) == [["jay-a", "ana"], ["jay-b", "ana"]]
        assert resolver.resolve_people_alternatives(["Ana"]) == [["ana"]]
        assert resolver.resolve_people_alternatives(["Nobody"]) is None

    def test_first_id_is_deterministic(self):
        assert PeopleResolver(PEOPLE).resolve_people_names(["Jay"]) == ["jay-a"]
        assert PeopleResolver(list(reversed(PEOPLE))).resolve_people_names(["Jay"]) == ["jay-a"]

    def test_condition_leaf_expands_to_or(self):
        node = ConditionNode.from_config(
            {"people": {"include": ["Jay"]}, "asset_types": ["IMAGE"]}, PeopleResolver(PEOPLE)
        )
        assert node.node_type == ConditionType.OR
        assert [child.condition.person_ids for child in node.children] == [["jay-a"], ["jay-b"]]
        assert all(child.condition.asset_types == ["IMAGE"] for child in node.children)

    def test_condition_or_survives_optimize(self):
        node = ConditionNode.from_config(
            {"and": [{"asset_types": ["IMAGE"]}, {"people": {"include": ["Jay"]}}]},
            PeopleResolver(PEOPLE),
        ).optimize()
        client = Mock()
        client.search_assets.side_effect = [{"i1", "i2", "i3"}, {"i1"}, {"i3"}]
        assert node.evaluate(client) == {"i1", "i3"}

    def test_old_filters_format_matches_any_duplicate(self):
        rule = Rule({
            "id": "r", "album_name": "A",
            "taken_range_utc": {"start": "2025-12-25T05:00:00.000Z", "end": "2025-12-26T05:00:00.000Z"},
            "filters": {"people": {"include": ["Jay"]}},
        })
        client = Mock()
        # base date query, then one search per duplicate ID
        client.search_assets.side_effect = [{"x1", "x2", "x3"}, {"x1"}, {"x2", "zz"}]

        assert rule.execute(client, PeopleResolver(PEOPLE)) == {"x1", "x2"}
        people_calls = [c.kwargs.get("include_people_ids") for c in client.search_assets.call_args_list[1:]]
        assert people_calls == [["jay-a"], ["jay-b"]]


class TestAddAssetsResults:
    @staticmethod
    def _client(results):
        client = ImmichClient("https://immich.test/api", "k", max_requests_per_second=0)
        response = Mock()
        response.raise_for_status = Mock()
        response.json.return_value = results
        client.session.put = Mock(return_value=response)
        return client

    def test_only_success_and_duplicate_count_as_in_album(self, caplog):
        client = self._client([
            {"id": "ok", "success": True},
            {"id": "dup", "success": False, "error": "duplicate"},
            {"id": "gone", "success": False, "error": "not_found"},
            {"id": "denied", "success": False, "error": "no_permission"},
        ])
        with caplog.at_level(logging.WARNING, logger="immich_client"):
            added = client.add_assets_to_album("album-1", {"ok", "dup", "gone", "denied", "silent"})

        assert added == {"ok", "dup"}
        assert "not_found" in caplog.text and "gone" in caplog.text
        assert "no_permission" in caplog.text
        assert "no_result" in caplog.text and "silent" in caplog.text

    def test_unexpected_response_records_nothing(self):
        client = self._client({"message": "odd"})
        assert client.add_assets_to_album("album-1", {"a"}) == set()

    def test_empty_input(self):
        client = self._client([])
        assert client.add_assets_to_album("album-1", set()) == set()
        client.session.put.assert_not_called()


class TestResolutionUnknown:
    def test_failed_fetch_is_unknown_not_a_miss(self):
        client = Mock()

        def fetch(asset_id):
            if asset_id == "broken":
                raise RuntimeError("timeout")
            return {"id": asset_id, "exifInfo": {"exifImageWidth": 1080, "exifImageHeight": 2400}}

        client.get_asset_metadata.side_effect = fetch
        rf = ResolutionFilter(client, max_workers=2)

        assert rf.filter_by_resolution({"good", "broken"}, [[1080, 2400]]) == {"good"}
        assert rf.failed_asset_ids == {"broken"}

    def test_rule_reports_unknown_assets(self):
        client = Mock()
        client.search_assets.side_effect = [{"good", "broken"}, {"good", "broken"}]
        client.get_asset_metadata.side_effect = lambda aid: (
            (_ for _ in ()).throw(RuntimeError("boom")) if aid == "broken"
            else {"exifInfo": {"exifImageWidth": 1080, "exifImageHeight": 2400}}
        )
        rule = Rule({
            "id": "shots", "album_name": "Shots",
            "created_range_utc": {"start": "2026-01-04T00:00:00.000Z"},
            "filters": {"asset_types": ["IMAGE"], "resolution": {"include": [[1080, 2400]]}},
        })

        assert rule.execute(client) == {"good"}
        assert rule.unknown_asset_ids == {"broken"}


def _engine(tmp_path, mode, rule):
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({"mode": mode, "rules": [rule]}))
    return RuleEngine(str(config))


SIMPLE_RULE = {
    "id": "r1", "album_name": "Album One",
    "taken_range_utc": {"start": "2025-12-25T05:00:00.000Z", "end": "2025-12-26T05:00:00.000Z"},
}


class TestSyncRule:
    @pytest.fixture
    def db(self, tmp_path):
        database = Database(str(tmp_path / "test.db"))
        yield database
        database.close()

    @staticmethod
    def _client(album_users=None):
        client = Mock()
        client.find_album_by_name.return_value = {
            "id": "album-1", "albumName": "Album One",
            "albumUsers": album_users or [{"user": {"id": "owner-id"}, "role": "owner"}],
        }
        client.get_my_user.return_value = {"id": "owner-id"}
        client.plan_album_sharing.side_effect = ImmichClient.plan_album_sharing
        client.has_sharing_changed.side_effect = lambda album, ids: bool(
            any(ImmichClient.plan_album_sharing(album, ids).values())
        )
        return client

    def test_records_only_confirmed_members(self, tmp_path, db):
        engine = _engine(tmp_path, "add_only", SIMPLE_RULE)
        rule = engine.rules[0]
        client = self._client()
        client.search_assets.return_value = {"ok", "failed"}
        client.add_assets_to_album.return_value = {"ok"}

        stats = engine.sync_rule(rule, client, db)

        assert set(db.get_album_assets_for_rule("r1", "album-1")) == {"ok"}
        assert stats["assets_added"] == 1

    def test_sync_mode_keeps_unknown_members(self, tmp_path, db):
        engine = _engine(tmp_path, "sync", SIMPLE_RULE)
        rule = engine.rules[0]
        db.record_album_membership("r1", "album-1", "Album One", {"kept", "unknown", "stale"}, match_type="exact")
        client = self._client()
        client.search_assets.return_value = {"kept"}
        rule.execute = Mock(return_value={"kept"})
        rule.unknown_asset_ids = {"unknown"}

        engine.sync_rule(rule, client, db)

        client.remove_assets_from_album.assert_called_once_with("album-1", {"stale"})
        assert set(db.get_album_assets_for_rule("r1", "album-1")) == {"kept", "unknown"}

    def test_dry_run_logs_sharing_plan_without_writes(self, tmp_path, db, caplog):
        engine = _engine(tmp_path, "add_only", SIMPLE_RULE)
        rule = engine.rules[0]
        client = self._client([
            {"user": {"id": "owner-id"}, "role": "owner"},
            {"user": {"id": "old"}, "role": "viewer"},
            {"user": {"id": "ed"}, "role": "editor"},
        ])
        client.search_assets.return_value = {"a1"}
        users = UserResolver([
            {"id": "owner-id", "email": "owner@x"}, {"id": "new", "email": "new@x"},
            {"id": "old", "email": "old@x"}, {"id": "ed", "email": "ed@x"},
        ])

        with caplog.at_level(logging.INFO, logger="rules"):
            engine.sync_rule(rule, client, db, dry_run=True,
                             global_share_user_ids=["owner-id", "new", "ed"], user_resolver=users)

        assert re.search(r"\[DRY RUN\] Would update sharing for 'Album One': "
                         r"add viewers \[new@x\], remove viewers \[old@x\]", caplog.text)
        client.update_album_sharing.assert_not_called()
        client.add_assets_to_album.assert_not_called()

    def test_owner_in_share_list_is_not_a_change(self, tmp_path, db):
        engine = _engine(tmp_path, "add_only", SIMPLE_RULE)
        rule = engine.rules[0]
        client = self._client([
            {"user": {"id": "owner-id"}, "role": "owner"},
            {"user": {"id": "v"}, "role": "viewer"},
        ])
        client.search_assets.return_value = {"a1"}
        client.add_assets_to_album.return_value = {"a1"}
        users = UserResolver([{"id": "owner-id", "email": "o@x"}, {"id": "v", "email": "v@x"}])

        engine.sync_rule(rule, client, db, global_share_user_ids=["owner-id", "v"], user_resolver=users)

        client.update_album_sharing.assert_not_called()


class TestStoredTimestamps:
    def test_utc_now_iso_keeps_naive_format(self):
        value = _utc_now_iso()
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?", value)


class TestOptimizerKeepsResolution:
    """Merging AND leaves must not drop a resolution filter."""

    def test_merged_and_leaf_keeps_resolution(self):
        node = ConditionNode.from_config({"and": [
            {"asset_types": ["IMAGE"]},
            {"resolution": {"include": [[1080, 2400]]}},
        ]}).optimize()

        assert node.node_type == ConditionType.LEAF
        assert node.condition.asset_types == ["IMAGE"]
        assert node.condition.resolution == [[1080, 2400]]

    def test_merged_leaf_still_filters_by_resolution(self):
        node = ConditionNode.from_config({"and": [
            {"asset_types": ["IMAGE"]},
            {"resolution": {"include": [[1080, 2400]]}},
        ]}).optimize()
        client = Mock()
        client.search_assets.return_value = {"shot", "photo"}
        client.get_asset_metadata.side_effect = lambda aid: {
            "exifInfo": {"exifImageWidth": 1080, "exifImageHeight": 2400}
            if aid == "shot" else {"exifImageWidth": 4032, "exifImageHeight": 3024}
        }

        assert node.evaluate(client) == {"shot"}

    def test_two_different_resolution_filters_are_not_merged(self):
        node = ConditionNode.from_config({"and": [
            {"resolution": {"include": [[1080, 2400]]}},
            {"resolution": {"include": [[1320, 2868]]}},
        ]}).optimize()

        assert node.node_type == ConditionType.AND
        assert [c.condition.resolution for c in node.children] == [[[1080, 2400]], [[1320, 2868]]]


def _leaf(**kwargs):
    from conditions import FilterCondition
    return ConditionNode(ConditionType.LEAF, condition=FilterCondition(**kwargs))


class TestMergeMatchNothing:
    """Merged AND leaves that cannot match anything must return nothing."""

    def test_unresolved_person_in_and_matches_nothing(self):
        node = ConditionNode(ConditionType.AND, children=[
            _leaf(is_favorite=True), _leaf(person_ids=[]),
        ]).optimize()
        client = Mock()
        client.search_assets.return_value = {"fav1", "fav2"}

        assert node.evaluate(client) == set()
        assert node.evaluate(client, base_assets={"fav1", "x"}) == set()

    def test_disjoint_asset_types_match_nothing(self):
        node = ConditionNode(ConditionType.AND, children=[
            _leaf(asset_types=["IMAGE"]), _leaf(asset_types=["VIDEO"]),
        ]).optimize()
        client = Mock()
        client.search_assets.return_value = {"a"}

        assert node.evaluate(client, base_assets={"a", "b", "c"}) == set()
        client.search_assets.assert_not_called()

    def test_unmerged_unresolved_person_leaf_matches_nothing(self):
        client = Mock()
        client.search_assets.return_value = {"a"}
        assert _leaf(person_ids=[]).evaluate(client, base_assets={"a", "b"}) == set()

    def test_old_filters_format_unresolved_person_matches_nothing(self):
        rule = Rule({
            "id": "r", "album_name": "A",
            "taken_range_utc": {"start": "2025-12-25T05:00:00.000Z", "end": "2025-12-26T05:00:00.000Z"},
            "filters": {"people": {"include": ["Nobody"]}},
        })
        client = Mock()
        client.search_assets.return_value = {"x1", "x2"}

        assert rule.execute(client, PeopleResolver(PEOPLE)) == set()


class TestUnknownAtAndNode:
    """Unknown means 'could still match': an AND sibling that excludes it wins."""

    @staticmethod
    def _resolution_leaf_client(second_leaf_result):
        client = Mock()
        client.search_assets.side_effect = [{"good", "u"}, second_leaf_result]

        def fetch(asset_id):
            if asset_id == "u":
                raise RuntimeError("timeout")
            return {"exifInfo": {"exifImageWidth": 1080, "exifImageHeight": 2400}}

        client.get_asset_metadata.side_effect = fetch
        return client

    def _tree(self):
        # Not optimized, so the two leaves are evaluated separately
        return ConditionNode(ConditionType.AND, children=[
            _leaf(asset_types=["IMAGE"], resolution=[[1080, 2400]]),
            _leaf(camera_make="Apple"),
        ])

    def test_sibling_exclusion_clears_unknown(self):
        client = self._resolution_leaf_client({"good"})
        unknown = set()
        assert self._tree().evaluate(client, unknown_asset_ids=unknown) == {"good"}
        assert unknown == set()

    def test_unknown_kept_when_siblings_allow_it(self):
        client = self._resolution_leaf_client({"good", "u"})
        unknown = set()
        assert self._tree().evaluate(client, unknown_asset_ids=unknown) == {"good"}
        assert unknown == {"u"}
