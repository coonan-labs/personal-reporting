"""
Hubspot CRM data source factory for dlt pipelines.

API Resources:

- `Schemas <https://developers.hubspot.com/docs/reference/api/crm/objects/schemas>`_
- CRM Objects:
    - `Companies <https://developers.hubspot.com/docs/api-reference/crm-companies-v3/guide>`_
    - `Contacts <https://developers.hubspot.com/docs/api-reference/crm-contacts-v3/guide>`_
    - `Deals <https://developers.hubspot.com/docs/api-reference/crm-deals-v3/guide>`_
    - `Tickets <https://developers.hubspot.com/docs/api-reference/crm-tickets-v3/guide>`_
- CRM Engagements:
    - `Calls <https://developers.hubspot.com/docs/api-reference/crm-calls-v3/guide>`_
    - `Meetings <https://developers.hubspot.com/docs/api-reference/crm-meetings-v3/guide>`_
    - `Tasks <https://developers.hubspot.com/docs/api-reference/crm-tasks-v3/guide>`_
    - `Notes <https://developers.hubspot.com/docs/api-reference/crm-notes-v3/guide>`_
    - `Communications <https://developers.hubspot.com/docs/api-reference/crm-communications-v3/guide>`_  # noqa: E501
- `Associations <https://developers.hubspot.com/docs/api-reference/crm-associations-v4/guide>`_
"""

# Base
from collections.abc import Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# dlt
import dlt
import requests

# PyPI
import yaml
from dlt.sources import DltResource
from dlt.sources.helpers.rest_client.paginators import JSONResponseCursorPaginator
from dlt.sources.rest_api import rest_api_resources


def iso_to_unix(iso_date: str) -> int:
    """Convert ISO date string to Unix timestamp in milliseconds."""
    if len(iso_date) == 10:
        dt = datetime.strptime(iso_date, "%Y-%m-%d").replace(tzinfo=UTC)
    else:
        dt = datetime.fromisoformat(iso_date)
    return int(dt.timestamp() * 1000)


def mark_archived(row: dict) -> dict:
    """Mark an archived HubSpot object as a deletion tombstone.

    The archived list endpoint returns the object as it was at archive time.
    The tombstone carries `_deleted`/`_deleted_at` and re-times `updatedAt`
    to the archive moment, so dbt's "latest wins" dedup picks it over the
    last live version. A later restore/re-update produces a live row with a
    newer `updatedAt`, which naturally un-deletes it.
    """
    archived_at = row.get("archivedAt") or row.get("updatedAt")
    return {
        **row,
        "_deleted": True,
        "_deleted_at": archived_at,
        "updatedAt": archived_at,
    }


# Root key propagation is disabled for this source. The only merge resources
# are the HubSpot schemas resources, whose nested tables are max 1 level deep
# (max_table_nesting=1), so the child rows' `_dlt_parent_id` already points
# at the root row's `_dlt_id`, and merge deletes link nested rows through
# the parent key. Leaving propagation enabled breaks DuckDB/MotherDuck loads:
# dlt adds `_dlt_root_id` as a NOT NULL column to the nested tables, which
# DuckDB cannot add to tables that already contain data (duckdb#3248). That
# bit us on 2026-11-30, when the Nov 26 full refresh created the tables
# without the column and the next incremental run failed at the load step.
# See dlt docs, "Merge loading" ("Disable root key propagation"). A test
# (test_hubspot_merge_resources_are_single_level) fails if a merge resource
# with deeper nesting is ever added; revisit this setting then.
@dlt.source(root_key=False)
def hubspot_source(
    session: requests.Session | None = None,
    initial_date: str = "1970-01-01",
    end_date: str | None = None,
    capture_deletes: bool = True,
) -> Generator[DltResource, None, None]:
    """Create a DLT source for HubSpot CRM data.

    This function configures and returns a DLT source for extracting contacts,
    companies, engagements, and schema data from the HubSpot CRM API.

    Args:
        session (requests.Session, optional): Optional requests session for
            HTTP calls. Defaults to None.
        initial_date (str, optional): Start date for data extraction in
            YYYY-MM-DD format. Defaults to `BASE_DATE`.
        end_date (str, optional): Optional end date for data extraction in
            YYYY-MM-DD format. Defaults to None.
        capture_deletes (bool, optional): Emit an archived-sweep resource
            per object that writes deletion tombstones (`_deleted`,
            `_deleted_at`) into the same raw table. The Search API never
            returns archived objects, so without this a deleted record stays
            visible forever. Defaults to True; disable in narrow live/e2e
            windows so tests don't page all archives. Note: a selective run
            via `with_resources("hubspot__contacts")` does NOT auto-include
            the `hubspot__contacts_archived` sibling, so deletes are not
            captured unless the archived resource is selected explicitly.

    Yields:
        Generator[DltResource, None, None]: DLT resources configured for HubSpot
            data extraction.
    """
    api_key = dlt.secrets["sources.hubspot.api_key"]

    with Path(__file__).with_name("hs_config.yml").open("rb") as fp:
        hs_config = yaml.safe_load(fp)
    crm_objects = hs_config["objects"]

    api_config: dict[str, Any] = {
        "client": {
            "base_url": "https://api.hubapi.com/",
            "auth": {"type": "bearer", "token": api_key},
            "headers": {"Content-Type": "application/json"},
        },
        "resource_defaults": {"write_disposition": "append"},
        "resources": [],
    }
    if session:
        api_config["client"]["session"] = session

    for hs_object in crm_objects:
        object_name = hs_object["name"]
        schema_resource: dict[str, Any] = {
            "name": f"hubspot__schemas_{object_name}",
            "max_table_nesting": 1,
            "columns": {
                "required_properties": {"data_type": "json"},
                "searchable_properties": {"data_type": "json"},
                "secondary_display_properties": {"data_type": "json"},
            },
            "table_name": "hubspot__schemas",
            "endpoint": {
                "path": f"crm-object-schemas/v3/schemas/{object_name}",
                "method": "GET",
                "paginator": {"type": "single_page"},
                "data_selector": "$",
            },
            "write_disposition": "merge",
            "primary_key": "id",
        }
        api_config["resources"].append(schema_resource)

    for hs_object in crm_objects:
        resource_name = f"hubspot__{hs_object['name']}"
        object_resource: dict[str, Any] = {
            "name": resource_name,
            "endpoint": {
                "path": f"crm/v3/objects/{hs_object['name']}/search",
                "method": "POST",
                "data_selector": "results",
                "json": {
                    "limit": 100,
                    "properties": hs_object["properties"],
                    "filterGroups": [
                        {
                            "filters": [
                                {
                                    "propertyName": hs_object["filter"],
                                    "operator": "GTE",
                                    "value": "{incremental.start_value}",
                                }
                            ]
                        }
                    ],
                },
                "paginator": JSONResponseCursorPaginator(
                    cursor_path="paging.next.after", cursor_body_path="after"
                ),
                "incremental": {
                    "cursor_path": "updatedAt",
                    "initial_value": initial_date,
                    "end_value": end_date,
                    "convert": iso_to_unix,
                },
            },
        }

        if end_date:
            object_resource["endpoint"]["json"]["filterGroups"][0]["filters"].append(
                {
                    "propertyName": hs_object["filter"],
                    "operator": "LTE",
                    "value": "{incremental.end_value}",
                }
            )

        api_config["resources"].append(object_resource)

        if capture_deletes:
            # The Search API never returns archived objects, so a second
            # sweep lists them and emits deletion tombstones into the same
            # raw table. Use the Search endpoint (POST .../search) with
            # `"archived": true` in the body — the GET list endpoint
            # (GET /crm/v3/objects/{type}?archived=true) returns 400 for
            # engagement objects (meetings, etc.). The filter is a broad
            # GTE on the object's filter property from `initial_date`, so
            # the sweep pages all archives on every run; for a personal
            # CRM that is cheap. No `max_table_nesting` here on purpose:
            # the resource must flatten `properties` exactly like the live
            # resource.
            api_config["resources"].append(
                {
                    "name": f"{resource_name}_archived",
                    "table_name": resource_name,
                    "columns": {
                        "_deleted": {"data_type": "bool"},
                        "_deleted_at": {"data_type": "timestamp"},
                    },
                    "processing_steps": [{"map": mark_archived}],
                    "endpoint": {
                        "path": f"crm/v3/objects/{hs_object['name']}/search",
                        "method": "POST",
                        "data_selector": "results",
                        "json": {
                            "limit": 100,
                            "properties": hs_object["properties"],
                            "archived": True,
                            "filterGroups": [
                                {
                                    "filters": [
                                        {
                                            "propertyName": hs_object["filter"],
                                            "operator": "GTE",
                                            "value": initial_date,
                                        }
                                    ]
                                }
                            ],
                        },
                        "paginator": JSONResponseCursorPaginator(
                            cursor_path="paging.next.after", cursor_body_path="after"
                        ),
                    },
                }
            )

        for hs_association in hs_object.get("associations", []):
            resource_path = f"crm/v4/objects/{hs_object['name']}/{{resources.{resource_name}.id}}/associations/{hs_association}"
            api_config["resources"].append(
                {
                    "name": f"{resource_name}_to_{hs_association}",
                    "max_table_nesting": 1,
                    "columns": {"association_types": {"data_type": "json"}},
                    "endpoint": {
                        "path": resource_path,
                        "method": "GET",
                        "data_selector": "results",
                    },
                    "include_from_parent": ["id", "updatedAt"],
                }
            )

    yield from rest_api_resources(api_config)
