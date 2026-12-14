# base imports
import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import dlt

# PyPI imports
import pytest
import yaml
from pytest import MonkeyPatch

# local imports
from pipelines.sources import hubspot as hubspot_module
from pipelines.sources.hubspot import (
    check_archived_sweep_counts,
    get_sweep_counts,
    hubspot_source,
    is_archived,
    mark_archived,
    reset_sweep_counts,
)
from tests.unit.dlt.conftest import (
    pipeline_state,
    resolve_mock_path,
    sample_data,
    sample_resource,
    sample_response,
)

pytestmark = pytest.mark.local

# HubSpot API base URL, shared by the mock fixture and the tests below.
BASE_URL = "https://api.hubapi.com"

# All CRM objects in the HubSpot pipeline
CRM_OBJECTS = [
    "contacts",
    "companies",
    "meetings",
    "calls",
    "communications",
    "tasks",
    "notes",
    "deals",
    "tickets",
]

# Objects that have association endpoints configured
OBJECTS_WITH_ASSOCIATIONS = {
    "meetings",
    "calls",
    "communications",
    "tasks",
    "notes",
    "deals",
    "tickets",
}


@pytest.fixture
def mock_hs_apis(monkeypatch: MonkeyPatch, mock_responses) -> Callable:
    # mock the dlt.secrets.value to prevent credential errors
    monkeypatch.setenv("SOURCES__HUBSPOT__API_KEY", "dummy_api_key")
    initial_starts: dict[str, str] = {}

    def search_callback(request, object: str):
        payload = json.loads(request.body)
        after = payload.get("after")
        filters = payload["filterGroups"][0]["filters"]
        start_filter = next(f for f in filters if f["operator"] == "GTE")
        initial_start = initial_starts.setdefault(object, start_filter["value"])
        if after is None:
            if start_filter["value"] != initial_start:
                file_name = f"hubspot__{object}-run2.json"
            else:
                file_name = f"hubspot__{object}-run1_page1.json"
        else:
            page1 = sample_data(f"hubspot__{object}-run1_page1.json")
            assert str(after) == str(page1["paging"]["next"]["after"])
            file_name = f"hubspot__{object}-run1_page2.json"

        file_path = resolve_mock_path(file_name)
        if not os.path.exists(file_path):
            return (200, {}, json.dumps({"total": 0, "results": []}))
        return sample_response(file_name)

    def setup(endpoints=None, archived_overrides=None):
        """Nested function to only register mock endpoints for tests.

        Args:
            endpoints (list, optional): Specific endpoints to register. Defaults to None (all).
            archived_overrides (dict, optional): Object name -> fixture file
                served by the archived-sweep GET mock instead of the
                default `hubspot__{object}-archived.json`.
        """
        if endpoints is None:
            endpoints = []
        if archived_overrides is None:
            archived_overrides = {}

        def archived_callback(request, object: str):
            # The archived sweep fetches the GET list endpoint with
            # `archived=true`; return the archived fixture for the object
            # (or the per-object override, used by the mixed-response test).
            # Honor the paginator's `after` cursor: a paged fixture serves
            # its second page from the page-1 name with `-page2` before
            # `.json` (e.g. `hubspot__contacts-archived-paged-page2.json`).
            # Single-page fixtures carry no paging cursor, so the paginator
            # never sends `after` for them and this branch never fires.
            file_name = archived_overrides.get(object, f"hubspot__{object}-archived.json")
            after = parse_qs(urlparse(request.url).query).get("after", [None])[0]
            if after is not None:
                # Pin the paginator's cursor: the second request must
                # carry the page-1 fixture's paging cursor, proving
                # cursor_param="after" and cursor_path="paging.next.after"
                # are wired correctly (rev-3). Mirrors the search_callback
                # assertion above.
                page1 = sample_data(file_name)
                assert str(after) == str(page1["paging"]["next"]["after"])
                page2_name = file_name.replace(".json", "-page2.json")
                if os.path.exists(resolve_mock_path(page2_name)):
                    return sample_response(page2_name)
                return (200, {}, json.dumps({"total": 0, "results": []}))
            return sample_response(file_name)

        # Mock association endpoints for full pipeline only — individual resource
        # tests use with_resources() which does not fetch association child resources
        if not endpoints:
            mock_responses.add(
                mock_responses.GET,
                re.compile(BASE_URL + r"/crm/v4/objects/\w+/\d+/associations/\w+"),
                json={"results": []},
                status=200,
            )

        # Mock CRM search endpoints (live resources only). The archived
        # sweep no longer posts to /search: it fetches the GET list
        # endpoint with `archived=true` (issue #195 — Search silently
        # ignores an `archived` body field and returns live objects).
        for obj in CRM_OBJECTS:
            if not endpoints or obj in endpoints:
                mock_responses.add_callback(
                    mock_responses.POST,
                    BASE_URL + f"/crm/v3/objects/{obj}/search",
                    callback=lambda r, o=obj: search_callback(r, o),
                    content_type="application/json",
                )

        # Mock archived-sweep GET list endpoints — only for objects whose
        # config flag enables the sweep. Engagement objects get no
        # archived resource, so their mock would never fire and the
        # `responses` teardown assertion ("not all requests have been
        # executed") would fail. Read the flag from hs_config.yml so the
        # mock follows the same source of truth as the source itself.
        with Path(hubspot_module.__file__).with_name("hs_config.yml").open("rb") as fp:
            supported_archived = {
                obj["name"]
                for obj in yaml.safe_load(fp)["objects"]
                if obj.get("archived_list_supported", False) is True
            }
        for obj in CRM_OBJECTS:
            if obj in supported_archived and (not endpoints or f"{obj}_archived" in endpoints):
                mock_responses.add_callback(
                    mock_responses.GET,
                    re.compile(BASE_URL + f"/crm/v3/objects/{obj}"),
                    callback=lambda r, o=obj: archived_callback(r, o),
                    content_type="application/json",
                )

        if not endpoints or "schemas_contacts" in endpoints:
            mock_responses.add(
                mock_responses.GET,
                re.compile(BASE_URL + r"/crm-object-schemas/v3/schemas/\w+"),
                json=sample_data("hubspot__schemas_contacts.json"),
                status=200,
            )

    return setup


@pytest.mark.parametrize(
    ("resource", "expected_tables", "configs"),
    (
        ("contacts", 1, {}),
        ("companies", 1, {}),
        ("meetings", 1, {}),
        ("calls", 1, {}),
        (
            "schemas_contacts",
            1,
            {
                "max_table_nesting": 1,
                "columns": {
                    "searchable_properties": {"data_type": "json"},
                    "secondary_display_properties": {"data_type": "json"},
                },
            },
        ),
    ),
)
class TestHubspotPhases:
    def test_extract(
        self,
        mock_hs_apis,
        duckdb_pipeline: dlt.Pipeline,
        resource: str,
        expected_tables: int,
        configs: dict,
    ):
        # GIVEN
        # Mocked APIs
        mock_hs_apis(endpoints=[resource])

        # WHEN
        source = hubspot_source().with_resources(f"hubspot__{resource}")
        info = duckdb_pipeline.extract(source)

        # THEN
        assert len(info.loads_ids) == 1

    def test_normalize(
        self,
        duckdb_pipeline: dlt.Pipeline,
        resource: str,
        expected_tables: int,
        configs: dict,
    ):
        # GIVEN
        # Includes nested table rows for schemas
        expected_rows = 20 if "schemas" in resource else 3
        file_name = f"hubspot__{resource}-run1_page1.json"
        file_name2 = f"hubspot__{resource}.json"
        source = sample_resource(
            file_name,
            fallback=file_name2,
            data_selector=None if "schemas" in resource else "results",
            resource_configs=configs,
        )
        duckdb_pipeline.extract(source, table_name=resource)

        # WHEN
        info = duckdb_pipeline.normalize()

        # THEN
        # _dlt_state table, source table, and any child tables
        assert len([r for r in info.row_counts if r.startswith(resource)]) == expected_tables
        # first page record count
        assert info.row_counts[resource] == expected_rows

    def test_load(
        self,
        duckdb_pipeline: dlt.Pipeline,
        resource: str,
        expected_tables: int,
        configs: dict,
    ):
        # GIVEN
        # Files to load for sample test
        file_name = f"hubspot__{resource}-run1_page1.json"
        file_name2 = f"hubspot__{resource}.json"
        source = sample_resource(
            file_name,
            fallback=file_name2,
            resource_configs=configs,
        )
        duckdb_pipeline.extract(
            source,
            table_name=resource,
        )
        duckdb_pipeline.normalize()

        # WHEN
        info = duckdb_pipeline.load()

        # THEN
        assert info.has_failed_jobs is False
        assert all(p.state == "loaded" for p in info.load_packages)


@pytest.mark.parametrize(
    ("resource", "increment"),
    (
        ("contacts", True),
        ("companies", True),
        ("deals", True),
        ("tickets", True),
        ("contacts", False),
        ("companies", False),
        ("deals", False),
        ("tickets", False),
        ("meetings", False),
        ("schemas_contacts", False),
    ),
)
def test_hubspot_refresh(
    mock_hs_apis,
    duckdb_pipeline: dlt.Pipeline,
    resource: str,
    increment: bool,
):
    # GIVEN (1)
    # Mock APIs
    mock_hs_apis(endpoints=[resource])
    expected_rows = 1 if "schemas" in resource else 5
    # Dataset from pipeline (dev mode)
    dataset = duckdb_pipeline.dataset_name
    table = resource.split("_")[0]
    # Defaults to append for most resources
    write_disposition = None if increment else "replace"

    # WHEN (1)
    source = hubspot_source().with_resources(f"hubspot__{resource}")
    info = duckdb_pipeline.run(source)

    # THEN (1)
    # Run pipeline the first time
    assert info.first_run is True
    assert info.has_failed_jobs is False
    if "schemas" not in resource:
        expected_cursor = max(
            item["updatedAt"]
            for page in ("run1_page1", "run1_page2")
            for item in sample_data(f"hubspot__{resource}-{page}.json")["results"]
        )
        assert (
            pipeline_state(duckdb_pipeline)["sources"]["hubspot_source"]["resources"][
                f"hubspot__{resource}"
            ]["incremental"]["updatedAt"]["last_value"]
            == expected_cursor
        )
    # Validate loaded data from initial run
    with duckdb_pipeline.sql_client() as client:
        table_rows = client.execute_sql(f"SELECT 1 FROM {dataset}.hubspot__{table}")
    assert len(table_rows) == expected_rows

    # GIVEN (2)
    expected_rows += 1 if increment else 0

    # WHEN (2)
    info2 = duckdb_pipeline.run(source, write_disposition=write_disposition)

    # THEN (2)
    # Run pipeline again
    assert info2.first_run is False
    assert info2.has_failed_jobs is False
    # Validate loaded data from incremental run
    with duckdb_pipeline.sql_client() as client:
        table_rows2 = client.execute_sql(f"SELECT 1 FROM {dataset}.hubspot__{table}")
    assert len(table_rows2) == expected_rows


def test_hubspot_schemas_no_root_key(monkeypatch, mock_responses, duckdb_pipeline):
    """Root key propagation stays disabled for the HubSpot schemas resources.

    Regression test for the 2026-11-30 failure: the Nov 26 full refresh created
    hubspot__schemas__properties/associations without `_dlt_root_id`, and the
    next incremental run failed at the load step because dlt tried to add it
    as a NOT NULL column, which DuckDB cannot do. The source disables root key
    propagation (max_table_nesting=1, so the child rows' `_dlt_parent_id`
    already points at the root row's `_dlt_id`); these tables must never gain
    the column, and merge deletes must still work through the parent key.

    Limitation: this guards the invariant for fresh pipelines. It does not
    reproduce the exact Nov 30 state — tables without the column while the
    stored schema still declared it — because that state arises from dlt's
    normalizer timing and cannot be produced through the public pipeline API.
    """
    # GIVEN
    # The schemas endpoint is mocked with a call-counting callback so the
    # payload is deterministic: the full fixture for the first two runs, a
    # reduced payload for the third. Registering a second response for the
    # same URL would depend on the mock registry's match order, which is
    # not guaranteed.
    monkeypatch.setenv("SOURCES__HUBSPOT__API_KEY", "dummy_api_key")
    dataset = duckdb_pipeline.dataset_name
    fixture = sample_data("hubspot__schemas_contacts.json")
    expected_props = len(fixture["properties"])
    expected_assocs = len(fixture["associations"])
    reduced = dict(fixture)
    reduced["properties"] = fixture["properties"][:100]
    reduced["associations"] = fixture["associations"][:50]
    call_count = 0

    def schemas_callback(request):
        nonlocal call_count
        call_count += 1
        payload = reduced if call_count > 2 else fixture
        return (200, {}, json.dumps(payload))

    mock_responses.add_callback(
        mock_responses.GET,
        re.compile(BASE_URL + r"/crm-object-schemas/v3/schemas/\w+"),
        callback=schemas_callback,
        content_type="application/json",
    )

    def table_state(table: str) -> tuple[list[str], int]:
        with duckdb_pipeline.sql_client() as client:
            cols = [
                r[0]
                for r in client.execute_sql(
                    "SELECT column_name FROM information_schema.columns "
                    f"WHERE table_schema = '{dataset}' "
                    f"AND table_name = '{table}' ORDER BY ordinal_position"
                )
            ]
            rows = client.execute_sql(f"SELECT count(*) FROM {dataset}.{table}")[0][0]
        return cols, rows

    def child_table_counts() -> tuple[int, int]:
        """Assert the child tables have no root key column; return row counts."""
        prop_cols, prop_rows = table_state("hubspot__schemas__properties")
        assoc_cols, assoc_rows = table_state("hubspot__schemas__associations")
        assert "_dlt_root_id" not in prop_cols
        assert "_dlt_root_id" not in assoc_cols
        assert "_dlt_parent_id" in prop_cols
        assert "_dlt_parent_id" in assoc_cols
        return prop_rows, assoc_rows

    def assert_parent_linkage() -> None:
        """Child rows link to the root row through `_dlt_parent_id`."""
        with duckdb_pipeline.sql_client() as client:
            root_id = client.execute_sql(
                f"SELECT _dlt_id FROM {dataset}.hubspot__schemas WHERE id = {fixture['id']}"
            )[0][0]
            prop_parents = [
                r[0]
                for r in client.execute_sql(
                    f"SELECT DISTINCT _dlt_parent_id FROM {dataset}.hubspot__schemas__properties"
                )
            ]
            assoc_parents = [
                r[0]
                for r in client.execute_sql(
                    f"SELECT DISTINCT _dlt_parent_id FROM {dataset}.hubspot__schemas__associations"
                )
            ]
        assert prop_parents == [root_id]
        assert assoc_parents == [root_id]

    # WHEN (1): first run creates the tables
    source = hubspot_source().with_resources("hubspot__schemas_contacts")
    info = duckdb_pipeline.run(source)

    # THEN (1): the nested tables are created without a root key column
    assert info.first_run is True
    assert info.has_failed_jobs is False
    prop_rows, assoc_rows = child_table_counts()
    assert prop_rows == expected_props
    assert assoc_rows == expected_assocs

    # WHEN (2): second run merges the same data (the Nov 30 scenario)
    source2 = hubspot_source().with_resources("hubspot__schemas_contacts")
    info2 = duckdb_pipeline.run(source2)

    # THEN (2): the merge succeeds and replaces rows instead of duplicating
    assert info2.first_run is False
    assert info2.has_failed_jobs is False
    prop_rows2, assoc_rows2 = child_table_counts()
    assert prop_rows2 == expected_props
    assert assoc_rows2 == expected_assocs
    assert_parent_linkage()

    # WHEN (3): third run merges a reduced child payload
    source3 = hubspot_source().with_resources("hubspot__schemas_contacts")
    info3 = duckdb_pipeline.run(source3)

    # THEN (3): stale child rows are deleted, not orphaned
    assert info3.first_run is False
    assert info3.has_failed_jobs is False
    prop_rows3, assoc_rows3 = child_table_counts()
    assert prop_rows3 == len(reduced["properties"])
    assert assoc_rows3 == len(reduced["associations"])
    assert_parent_linkage()


def test_hubspot_merge_resources_are_single_level(monkeypatch):
    """Every merge resource in the HubSpot source nests at most 1 level.

    With root key propagation disabled, merge deletes link nested rows through
    `_dlt_parent_id`, which only reaches one level. A future merge resource
    with deeper nesting would silently orphan child rows, so this fails
    loudly if one is added — revisit the `root_key=False` setting then.
    """
    monkeypatch.setenv("SOURCES__HUBSPOT__API_KEY", "dummy_api_key")
    source = hubspot_source()
    merge_resources = {
        name: resource
        for name, resource in source.resources.items()
        if resource.write_disposition == "merge"
    }
    assert merge_resources, "expected at least one merge resource"
    for name, resource in merge_resources.items():
        assert resource.max_table_nesting is not None, f"{name} must set max_table_nesting"
        assert resource.max_table_nesting <= 1, f"{name} must set max_table_nesting <= 1"


def test_hubspot_pipeline(mock_hs_apis, duckdb_pipeline):
    """
    Test that the HubSpot pipeline runs and loads data correctly.
    """
    # GIVEN
    mock_hs_apis()

    # WHEN
    # Run the pipeline
    source = hubspot_source()
    info = duckdb_pipeline.run(source)

    # THEN
    # Assert that the pipeline ran successfully
    assert info.first_run is True
    assert info.has_failed_jobs is False
    assert len(info.loads_ids) == 1

    # Check the loaded data
    dataset = duckdb_pipeline.dataset_name
    with duckdb_pipeline.sql_client() as client:
        # Check schemas table
        schema_table = client.execute_sql(f"SELECT 1 FROM {dataset}.hubspot__schemas")
        assert len(schema_table) == 1

        # Check contacts table (5 live rows + 1 archived tombstone)
        contacts_table = client.execute_sql(
            f"SELECT 1 FROM {dataset}.hubspot__contacts",
        )
        assert len(contacts_table) == 6

        # Check companies table (5 live rows + 1 archived tombstone)
        companies_table = client.execute_sql(
            f"SELECT 1 FROM {dataset}.hubspot__companies",
        )
        assert len(companies_table) == 6

        # Check meetings table: 5 live rows, no archived tombstone — the
        # GET list endpoint rejects `archived=true` for engagement
        # objects (400), so meetings gets no archived sweep (PR #196
        # follow-up; e2e run 48456972644). Under the old code this was 6.
        meetings_table = client.execute_sql(
            f"SELECT 1 FROM {dataset}.hubspot__meetings",
        )
        assert len(meetings_table) == 5

        # Deals and tickets are standard CRM objects with the sweep
        # enabled (Dec 2026): 5 live rows + 1 archived tombstone each,
        # carrying the mark_archived metadata.
        for obj, archived_id in (
            ("deals", "52224432742"),
            ("tickets", "37964176517"),
        ):
            table = client.execute_sql(
                f"SELECT id, _deleted, _deleted_at, _from_archive_feed "
                f"FROM {dataset}.hubspot__{obj}",
            )
            assert len(table) == 6
            tombstones = [row for row in table if row[1]]
            assert len(tombstones) == 1
            assert str(tombstones[0][0]) == archived_id
            # _deleted_at is declared with a timestamp hint, so it
            # lands as a datetime, not the raw ISO string.
            assert tombstones[0][2] == datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
            assert tombstones[0][3] is True


def test_hubspot_archived_tombstone(mock_hs_apis, duckdb_pipeline):
    """
    Test that the archived-sweep resource loads a deletion tombstone for an
    archived contact, and that the live resource's incremental cursor is
    unchanged by the sweep.
    """
    # GIVEN
    # Register the live contacts search endpoint and the archived endpoint.
    mock_hs_apis(endpoints=["contacts", "contacts_archived"])
    dataset = duckdb_pipeline.dataset_name

    # WHEN
    # Run the live contacts resource and its archived-sweep sibling.
    source = hubspot_source().with_resources("hubspot__contacts", "hubspot__contacts_archived")
    info = duckdb_pipeline.run(source)

    # THEN
    assert info.first_run is True
    assert info.has_failed_jobs is False

    # The tombstone row (id 82767429517, also present as a live row) is
    # flagged deleted with the archived timestamp.
    with duckdb_pipeline.sql_client() as client:
        tombstones = client.execute_sql(
            f"SELECT _deleted, _deleted_at, _from_archive_feed "
            f"FROM {dataset}.hubspot__contacts "
            "WHERE id = 82767429517 AND _deleted = true"
        )
    assert len(tombstones) == 1
    assert tombstones[0][0] is True
    # dlt stores the ISO8601 "Z" timestamp as a timezone-aware UTC datetime.
    assert tombstones[0][1] == datetime(2026, 8, 1, 10, 0, 0, tzinfo=UTC)
    # The tombstone carries the archive-feed marker (rev-4) so the dbt
    # dedup prefers it deterministically on timestamp ties.
    assert tombstones[0][2] is True

    # The live incremental cursor is the max live updatedAt, unchanged by
    # the archived sweep (whose rows carry updatedAt = archivedAt).
    expected_cursor = max(
        item["updatedAt"]
        for page in ("run1_page1", "run1_page2")
        for item in sample_data(f"hubspot__contacts-{page}.json")["results"]
    )
    assert (
        pipeline_state(duckdb_pipeline)["sources"]["hubspot_source"]["resources"][
            "hubspot__contacts"
        ]["incremental"]["updatedAt"]["last_value"]
        == expected_cursor
    )


@pytest.mark.parametrize("obj", ["contacts", "deals", "tickets"])
def test_hubspot_full_refresh_keeps_live_rows_and_tombstones(mock_hs_apis, duckdb_pipeline, obj):
    """A full refresh must not let the sweep truncate the live rows.

    The monthly reconciliation runs HubSpot with refresh="drop_data"
    and write_disposition="replace" on every resource, including the
    *_archived sibling that shares table_name with its live resource
    (rev-3/rev-7). That is only safe if dlt truncates once per table
    per load package, not once per resource — otherwise whichever
    resource loads second would wipe the first one's rows, the same
    silent-empty failure as issue #195. Pin the behaviour for every
    swept object: after a full refresh, the live rows and the archived
    tombstone must both be in the table.
    """
    # GIVEN
    mock_hs_apis(endpoints=[obj, f"{obj}_archived"])
    dataset = duckdb_pipeline.dataset_name

    # WHEN
    # Run live + archived exactly as the monthly full refresh does.
    source = hubspot_source().with_resources(f"hubspot__{obj}", f"hubspot__{obj}_archived")
    info = duckdb_pipeline.run(source, write_disposition="replace", refresh="drop_data")

    # THEN
    assert info.has_failed_jobs is False
    with duckdb_pipeline.sql_client() as client:
        live = client.execute_sql(
            f"SELECT count(*) FROM {dataset}.hubspot__{obj} WHERE coalesce(_deleted, false) = false"
        )
        tombstones = client.execute_sql(
            f"SELECT count(*) FROM {dataset}.hubspot__{obj} WHERE _deleted = true"
        )
    # 5 live rows from the run1 fixtures survive the replace.
    assert live[0][0] == 5
    # And the archived tombstone landed in the same table.
    assert tombstones[0][0] == 1


def test_is_archived_only_marks_archived_rows():
    """The archived-sweep guard passes only rows HubSpot marks archived.

    Regression test for issue #195: the old sweep tombstoned every row
    the Search endpoint returned, and Search silently ignores an
    `archived` body field, so every live engagement became a deletion
    tombstone. A live row carries neither `archived: true` nor
    `archivedAt`, so the guard must reject it; an archived row carries
    both, and `mark_archived` must tombstone it at the archive time.
    """
    live_row = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archived": False,
    }
    live_row_no_flag = {"id": "82767429517", "updatedAt": "2025-12-28T11:15:47.055Z"}
    archived_row = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archived": True,
        "archivedAt": "2026-08-01T10:00:00.000Z",
    }
    archived_no_timestamp = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archived": True,
    }
    archived_at_only = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archivedAt": "2026-08-01T10:00:00.000Z",
    }
    # The guard is deliberately strict about the archived marker (rev-3):
    # only a boolean True or the string "true" counts. A truthy
    # non-boolean — the string "false", the number 1 — does NOT count, so
    # if HubSpot ever changes the field's type the sweep misses a
    # deletion instead of tombstoning live objects.
    archived_truthy_number = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archived": 1,
    }
    archived_string_true = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archived": "true",
    }
    archived_string_false = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archived": "false",
    }
    # archivedAt is validated the same way (rev-4): a sentinel or
    # unparseable value does not count, so a shape change misses the
    # deletion instead of tombstoning a live row.
    archived_at_sentinel = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archivedAt": "0001-01-01T00:00:00Z",
    }
    archived_at_garbage = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archivedAt": "not-a-timestamp",
    }
    archived_at_number = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archivedAt": 1754006400000,
    }
    # An explicit archived flag decides alone (rev-5): a restored
    # object can retain its old archivedAt, and letting the timestamp
    # override archived: false would tombstone a live row with the
    # archive-feed marker. The timestamp is only a fallback when the
    # flag is absent (archived_at_only above).
    restored_row = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archived": False,
        "archivedAt": "2026-08-01T10:00:00.000Z",
    }
    restored_string_false = {
        "id": "82767429517",
        "updatedAt": "2025-12-28T11:15:47.055Z",
        "archived": "false",
        "archivedAt": "2026-08-01T10:00:00.000Z",
    }

    assert is_archived(live_row) is False
    assert is_archived(live_row_no_flag) is False
    assert is_archived(archived_row) is True
    assert is_archived(archived_no_timestamp) is True
    assert is_archived(archived_at_only) is True
    assert is_archived(archived_truthy_number) is False
    assert is_archived(archived_string_true) is True
    assert is_archived(archived_string_false) is False
    assert is_archived(archived_at_sentinel) is False
    assert is_archived(archived_at_garbage) is False
    assert is_archived(archived_at_number) is False
    assert is_archived(restored_row) is False
    assert is_archived(restored_string_false) is False

    tombstone = mark_archived(archived_row)
    assert tombstone["_deleted"] is True
    assert tombstone["_deleted_at"] == "2026-08-01T10:00:00.000Z"
    assert tombstone["updatedAt"] == "2026-08-01T10:00:00.000Z"
    # The archive-feed marker (rev-4) is what lets the dbt dedup prefer
    # this tombstone deterministically on a timestamp tie.
    assert tombstone["_from_archive_feed"] is True

    # A row that claims archived without an archive timestamp falls back
    # to updatedAt. It still carries the marker, so it wins ties; the
    # safety against tombstoning a live row is the is_archived guard
    # above (the row claimed archived: true), not the tie-break.
    fallback = mark_archived(archived_no_timestamp)
    assert fallback["_deleted"] is True
    assert fallback["_deleted_at"] == "2025-12-28T11:15:47.055Z"
    assert fallback["_from_archive_feed"] is True

    # A malformed or sentinel archivedAt must not become _deleted_at
    # even when the flag passes the guard (rev-5): mark_archived
    # validates it and falls back to updatedAt, so the downstream
    # timestamp cast never sees garbage.
    for bad_archived_at in ("not-a-timestamp", "0001-01-01T00:00:00Z"):
        bad = mark_archived(
            {
                "id": "82767429517",
                "updatedAt": "2025-12-28T11:15:47.055Z",
                "archived": True,
                "archivedAt": bad_archived_at,
            }
        )
        assert bad["_deleted_at"] == "2025-12-28T11:15:47.055Z"
        assert bad["updatedAt"] == "2025-12-28T11:15:47.055Z"


def test_archived_sweep_ignores_live_rows(mock_hs_apis, duckdb_pipeline):
    """The archived sweep emits a tombstone only for the archived row.

    Regression test for issue #195, end to end through the mocked API:
    the sweep's GET list response mixes one archived contact with the
    same contact's live row plus a second live-only contact (the shape
    the Search-based sweep returned in production — every live object).
    Only the archived row may become a tombstone; the live rows must
    produce no rows at all. Under the old Search-based sweep both live
    rows were tombstoned.
    """
    # GIVEN
    # Serve the mixed archived fixture (1 archived + 2 live rows) from
    # the archived-sweep GET endpoint.
    mock_hs_apis(
        endpoints=["contacts_archived"],
        archived_overrides={"contacts": "hubspot__contacts-archived-mixed.json"},
    )
    dataset = duckdb_pipeline.dataset_name

    # WHEN
    # Run only the archived-sweep resource.
    source = hubspot_source().with_resources("hubspot__contacts_archived")
    info = duckdb_pipeline.run(source)

    # THEN
    assert info.first_run is True
    assert info.has_failed_jobs is False

    with duckdb_pipeline.sql_client() as client:
        rows = client.execute_sql(
            f"SELECT id, _deleted, _deleted_at FROM {dataset}.hubspot__contacts"
        )
    # Exactly one row: the tombstone for the archived contact. The live
    # row for the same id and the live-only contact are filtered out.
    assert len(rows) == 1
    assert str(rows[0][0]) == "82767429517"
    assert rows[0][1] is True
    assert rows[0][2] == datetime(2026, 8, 1, 10, 0, 0, tzinfo=UTC)


def test_archived_sweep_paginates(mock_hs_apis, duckdb_pipeline):
    """The archived sweep follows the list endpoint's paging cursor.

    Regression coverage for the exact gap behind issue #195: the sweep's
    endpoint/paginator pair (`cursor_path="paging.next.after"`,
    `cursor_param="after"`) was never exercised at unit level — the
    archived fixtures are single-page and the mock ignored `after`, so a
    two-page fixture would have looped forever in the old mock. The
    paged fixture serves one archived contact per page; both tombstones
    must land.
    """
    # GIVEN
    # Serve the two-page archived fixture from the archived-sweep GET
    # endpoint; the mock honors `after` and serves the second page.
    mock_hs_apis(
        endpoints=["contacts_archived"],
        archived_overrides={"contacts": "hubspot__contacts-archived-paged.json"},
    )
    dataset = duckdb_pipeline.dataset_name

    # WHEN
    # Run only the archived-sweep resource.
    source = hubspot_source().with_resources("hubspot__contacts_archived")
    info = duckdb_pipeline.run(source)

    # THEN
    assert info.first_run is True
    assert info.has_failed_jobs is False

    with duckdb_pipeline.sql_client() as client:
        rows = client.execute_sql(
            f"SELECT id, _deleted, _deleted_at FROM {dataset}.hubspot__contacts ORDER BY id"
        )
    # One tombstone per page: the page-1 contact and the page-2 contact.
    assert len(rows) == 2
    assert str(rows[0][0]) == "82767429517"
    assert rows[0][1] is True
    assert rows[0][2] == datetime(2026, 8, 1, 10, 0, 0, tzinfo=UTC)
    assert str(rows[1][0]) == "82785560192"
    assert rows[1][1] is True
    assert rows[1][2] == datetime(2026, 8, 2, 10, 0, 0, tzinfo=UTC)


def test_archived_sweep_counts_seen_kept_dropped(mock_hs_apis, duckdb_pipeline):
    """The archived sweep tallies seen/kept/dropped rows per object.

    Regression coverage for rev-3: if HubSpot changes the archived
    response shape so `is_archived` drops every row, the sweep emits
    zero tombstones and the pipeline still succeeds — a silent no-op.
    The per-object counts (checked after the run via the runner's
    post-run hook) make that fail loudly: seen > 0 with kept == 0
    raises (rev-4).
    The mixed fixture has 1 archived + 2 live rows, so the counts must
    be seen=3, kept=1, dropped=2.
    """
    # GIVEN
    reset_sweep_counts()
    mock_hs_apis(
        endpoints=["contacts_archived"],
        archived_overrides={"contacts": "hubspot__contacts-archived-mixed.json"},
    )

    # WHEN
    source = hubspot_source().with_resources("hubspot__contacts_archived")
    info = duckdb_pipeline.run(source)

    # THEN
    assert info.has_failed_jobs is False
    assert get_sweep_counts()["contacts"] == {
        "seen": 3,
        "kept": 1,
        "dropped": 2,
    }


def test_archived_sweep_counts_empty_when_no_archived_rows(mock_hs_apis, duckdb_pipeline):
    """A sweep that sees no rows logs seen=0 (no archived objects).

    The fail-loud check fires only when seen > 0 and kept == 0, so a
    run with genuinely no archived objects of a type must not raise —
    the counts are all zero and the check logs a warning instead
    (rev-5: a silently-empty feed looks the same). The empty
    archived fixture serves zero results.
    """
    # GIVEN
    reset_sweep_counts()
    mock_hs_apis(
        endpoints=["contacts_archived"],
        archived_overrides={"contacts": "hubspot__contacts-archived-none.json"},
    )

    # WHEN
    source = hubspot_source().with_resources("hubspot__contacts_archived")
    info = duckdb_pipeline.run(source)

    # THEN
    assert info.has_failed_jobs is False
    assert get_sweep_counts()["contacts"] == {
        "seen": 0,
        "kept": 0,
        "dropped": 0,
    }


def test_check_archived_sweep_counts_raises_when_guard_drops_everything(caplog):
    """The post-run check fails loudly when the guard dropped all rows.

    Rev-4: rev-3 only warned, so a HubSpot archived-response shape
    change would silently turn delete capture off with CI green. The
    check now raises when an object saw rows but kept none. A quiet
    window (seen == 0, nothing archived) and a healthy sweep
    (kept > 0) must not raise; seen == 0 logs a warning instead
    (rev-5), since a silently-empty archived feed looks the same.
    """
    reset_sweep_counts()
    hubspot_module._SWEEP_COUNTS["contacts"] = {"seen": 3, "kept": 0, "dropped": 3}
    with pytest.raises(RuntimeError, match="contacts"):
        check_archived_sweep_counts()

    hubspot_module._SWEEP_COUNTS["contacts"] = {"seen": 0, "kept": 0, "dropped": 0}
    with caplog.at_level("WARNING", logger="pipelines.sources.hubspot"):
        check_archived_sweep_counts()
    assert "sweep saw no archived rows" in caplog.text

    # A --select run that excluded the archived resource must not warn
    # or raise for a sweep that never ran (rev-6): counts are seeded
    # for every supported object at source construction, so the check
    # only covers objects whose archived resource was selected.
    caplog.clear()
    hubspot_module._SWEEP_COUNTS["contacts"] = {"seen": 3, "kept": 0, "dropped": 3}
    with caplog.at_level("WARNING", logger="pipelines.sources.hubspot"):
        check_archived_sweep_counts(selected=["hubspot__contacts"])
    assert caplog.text == ""
    # Selecting the archived resource itself still checks it.
    with pytest.raises(RuntimeError, match="contacts"):
        check_archived_sweep_counts(selected=["hubspot__contacts_archived"])

    hubspot_module._SWEEP_COUNTS["contacts"] = {"seen": 3, "kept": 1, "dropped": 2}
    check_archived_sweep_counts()

    reset_sweep_counts()


# Per-object archived-list support, as established Dec 2026: the GET list
# endpoint accepts `archived=true` for standard CRM objects (contacts and
# companies proven by e2e run 48456972644) and 400s for engagement
# objects (meetings proven by the same run; calls, communications, tasks
# and notes per HubSpot staff confirmation that the endpoint "doesn't
# support listing archived engagement objects of any type"). Deals and
# tickets were gated off (fail closed) after that run aborted at
# meetings before reaching them, and enabled in Dec 2026 with the e2e
# HubSpot refresh in the enabling PR as the proof; a single 400 aborts
# the whole HubSpot load.
ARCHIVED_LIST_SUPPORT = {
    "contacts": True,
    "companies": True,
    "meetings": False,
    "calls": False,
    "communications": False,
    "tasks": False,
    "notes": False,
    "deals": True,
    "tickets": True,
}


def test_archived_sweep_only_for_supported_objects(monkeypatch):
    """The archived sweep exists only for objects that support it.

    Regression test for the PR #196 CI failure (e2e run 48456972644):
    the GET list endpoint with `archived=true` 400s for meetings while
    contacts and companies succeed, so the sweep must be config-driven
    per object type instead of assuming one method works for all. Under
    the old code every object got an `_archived` resource — including
    meetings, which is the 400 that aborted the whole HubSpot load. The
    flag lives in hs_config.yml (`archived_list_supported`); this test
    reads the source resources, not the config, so it fails if the gate
    is removed even when the config is right.
    """
    monkeypatch.setenv("SOURCES__HUBSPOT__API_KEY", "dummy_api_key")
    source = hubspot_source()
    resources = set(source.resources)
    for obj, supported in ARCHIVED_LIST_SUPPORT.items():
        if supported:
            assert f"hubspot__{obj}_archived" in resources, f"{obj} must have an archived sweep"
        else:
            assert f"hubspot__{obj}_archived" not in resources, (
                f"{obj} must not have an archived sweep"
            )


def test_hs_config_declares_archived_list_support():
    """Every object in hs_config.yml declares `archived_list_supported`.

    The flag defaults to no sweep (fail closed), so an object added
    without the flag would silently lose delete capture. This fails
    loudly in unit tests instead: declare support explicitly per object,
    with the evidence in the config comment.
    """
    config_path = Path(hubspot_module.__file__).with_name("hs_config.yml")
    with config_path.open("rb") as fp:
        hs_config = yaml.safe_load(fp)
    for hs_object in hs_config["objects"]:
        assert isinstance(hs_object.get("archived_list_supported"), bool), (
            f"{hs_object['name']} must declare archived_list_supported explicitly"
        )
    assert {o["name"] for o in hs_config["objects"]} == set(ARCHIVED_LIST_SUPPORT), (
        "config objects and ARCHIVED_LIST_SUPPORT drifted apart — "
        "update the matrix and its evidence together"
    )
