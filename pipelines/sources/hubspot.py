"""
Hubspot CRM data source factory for dlt pipelines.

Live objects come from the Search endpoint; deletions are captured by
an archived sweep (GET list with `archived=true`) that emits tombstones
into the same raw tables, but only for object types whose list
endpoint supports it — see `archived_list_supported` in hs_config.yml
for the gating rationale (issue #195).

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
import logging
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

logger = logging.getLogger(__name__)


def iso_to_unix(iso_date: str) -> int:
    """Convert ISO date string to Unix timestamp in milliseconds."""
    if len(iso_date) == 10:
        dt = datetime.strptime(iso_date, "%Y-%m-%d").replace(tzinfo=UTC)
    else:
        dt = datetime.fromisoformat(iso_date)
    return int(dt.timestamp() * 1000)


def _is_archived_flag(value: Any) -> bool:
    """True only for a genuine archived marker: boolean True or "true".

    Deliberately strict. The guard must never tombstone a live row, so
    a truthy non-boolean (the string "false", the number 1) does NOT
    count — if HubSpot ever changes the field's type, the sweep misses
    a deletion instead of tombstoning live objects. A missing deletion
    is safe; a bogus tombstone emptied fct_engagement (issue #195).
    """
    if value is True:
        return True
    return isinstance(value, str) and value.strip().lower() == "true"


def _is_archived_at(value: Any) -> bool:
    """True only for a plausible archive timestamp (rev-4).

    Same strictness as `_is_archived_flag`: a non-empty `archivedAt`
    alone does not count. The value must parse as an ISO-8601
    timestamp with a plausible year, so a sentinel such as
    "0001-01-01T00:00:00Z" (or a format change) is rejected and the
    sweep misses the deletion instead of tombstoning a live row.
    A genuine archived row also carries `archived: true`, so this
    fallback only matters when the flag is absent.
    """
    if not isinstance(value, str):
        return False
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return False
    return parsed.year >= 2000


def is_archived(row: dict) -> bool:
    """True only when HubSpot reports the object as archived.

    The archived sweep must never tombstone a live object. The Search
    endpoint silently ignores an `"archived": true` body field (its schema
    has no such field), so a sweep built on Search returns live objects;
    in December 2026 that tombstoned every live engagement (issue #195)
    and emptied `fct_engagement`. The sweep now fetches from the GET list
    endpoint with `archived=true`, and this filter is the defence-in-depth
    guard: only rows HubSpot itself marks archived pass through to
    `mark_archived`. An explicit `archived` flag decides alone (rev-5):
    a restored object can retain its old `archivedAt`, and letting the
    timestamp override `archived: false` would tombstone a live row
    with the archive-feed marker. The timestamp is only a fallback for
    rows carrying no flag at all.
    """
    flag = row.get("archived")
    if flag is not None:
        return _is_archived_flag(flag)
    return _is_archived_at(row.get("archivedAt"))


def mark_archived(row: dict) -> dict:
    """Mark an archived HubSpot object as a deletion tombstone.

    Only called for rows that passed `is_archived`, so the row carries
    evidence of archival. The tombstone carries `_deleted`/`_deleted_at`
    and re-times `updatedAt` to the archive moment, so dbt's "latest
    wins" dedup picks it over the last live version. A later
    restore/re-update produces a live row with a newer `updatedAt`,
    which naturally un-deletes it. `archivedAt` is expected; the
    `updatedAt` fallback covers a row that claims `archived: true`
    without an archive timestamp, and an `archivedAt` that fails
    validation (rev-5: a malformed value must not become
    `_deleted_at`, where the downstream timestamp cast would choke).
    The `_from_archive_feed` marker
    (rev-4) records that this tombstone came from the archived feed:
    the dbt dedup prefers marked rows on an exact timestamp tie, so a
    genuine deletion wins deterministically instead of depending on
    HubSpot's timestamp semantics, while the legacy bogus tombstones
    from issue #195 (unmarked) still lose ties to the live row.
    Note: the `updatedAt` re-timing only affects the dedup for
    engagements (the only model deduping on top-level `updated_at`),
    and engagements no longer get a sweep — for contacts/companies
    the staging models dedup on the property timestamp
    (`properties__lastmodifieddate` / `properties__hs_lastmodifieddate`),
    so the re-timing is vestigial there. It is kept so the
    tombstone's top-level `updatedAt` stays consistent with its
    `_deleted_at`. Deals/tickets tombstones land in raw only (no
    staging model yet); a future staging model for them must apply
    the same latest-wins dedup with the `_from_archive_feed`
    tie-break, or live+tombstone duplicates will leak through.
    """
    archived_at = (
        row["archivedAt"] if _is_archived_at(row.get("archivedAt")) else row.get("updatedAt")
    )
    return {
        **row,
        "_deleted": True,
        "_deleted_at": archived_at,
        "_from_archive_feed": True,
        "updatedAt": archived_at,
    }


# Per-object archived-sweep counts (rev-3): how many rows the sweep saw,
# kept (tombstoned) and dropped (failed `is_archived`) per object type.
# The GET list endpoint returns only archived objects, so a run that sees
# rows but keeps none means the guard is dropping everything — e.g. HubSpot
# changed the response shape and `archived`/`archivedAt` are no longer
# present. That silent no-op must fail loudly instead of letting CI stay
# green, so `check_archived_sweep_counts` (called after the pipeline run
# via the runner's post-run hook) raises when seen > 0 and kept == 0
# (rev-4; rev-3 only warned) and warns when seen == 0 (rev-5: a
# silently-empty archived feed looks the same as nothing archived).
# Counts reset when the source is created, so one run's numbers are clean.
# Constraint: this is module-global state mutated from the sweep steps'
# closures. It assumes one `hubspot_source()` per run, created before
# the run starts — true in the runner and in tests (which reset
# explicitly). Creating two sources before a run would clobber the
# first one's counts; attaching counts to the source instance would
# need the statically-registered post-run hook to reach it, which the
# runner's config cannot do today.
_SWEEP_COUNTS: dict[str, dict[str, int]] = {}


def reset_sweep_counts() -> None:
    """Clear the archived-sweep counts (tests; also called per run)."""
    _SWEEP_COUNTS.clear()


def get_sweep_counts() -> dict[str, dict[str, int]]:
    """Return a copy of the archived-sweep counts per object (tests)."""
    return {obj: dict(counts) for obj, counts in _SWEEP_COUNTS.items()}


def _make_sweep_filter(object_name: str):
    """Return the counting `is_archived` filter for one object's sweep.

    A closure (not functools.partial): dlt inspects the step callable's
    signature and treats a two-parameter callable as a (item, meta)
    function, which would collide with a partially-bound keyword.
    The closure takes exactly one argument (the row).
    """

    def _filter(row: dict) -> bool:
        counts = _SWEEP_COUNTS.setdefault(object_name, {"seen": 0, "kept": 0, "dropped": 0})
        counts["seen"] += 1
        if not is_archived(row):
            counts["dropped"] += 1
            return False
        return True

    return _filter


def _make_sweep_map(object_name: str):
    """Return the counting `mark_archived` map for one object's sweep."""

    def _map(row: dict) -> dict:
        counts = _SWEEP_COUNTS.setdefault(object_name, {"seen": 0, "kept": 0, "dropped": 0})
        counts["kept"] += 1
        return mark_archived(row)

    return _map


def check_archived_sweep_counts(selected: list[str] | None = None) -> None:
    """Log the archived-sweep counts; raise if the guard dropped all rows.

    `selected` is the runner's resource selection (None = all
    resources). Counts are seeded for every supported object at source
    construction, so without this a `--select` run that excluded the
    `_archived` resources would warn (or raise) for sweeps that never
    ran (rev-6); only objects whose archived resource was selected
    are checked. TODO: the match is by exact resource name; revisit
    if selection ever supports globs or table aliases.

    Called after the HubSpot pipeline run (runner post-run hook). A run
    that saw rows but kept none means the guard dropped every row:
    HubSpot's archived response no longer carries the
    `archived`/`archivedAt` markers the guard looks for, so delete
    capture is off. That must fail the run loudly (rev-4) rather than
    only warn — the loaded data is still usable, but the run goes red
    so the shape change is noticed instead of silently losing
    deletions until the monthly full refresh. A run that saw no rows
    does not raise — it can be legitimate (no archived objects of that
    type) — but it logs a warning (rev-5): the sweep re-pages all
    archives every run, so seen == 0 for a swept type is also what a
    silently-empty archived feed looks like, and that should be
    visible rather than indistinguishable from a healthy quiet run.
    """
    dropped_all: list[str] = []
    for object_name, counts in sorted(_SWEEP_COUNTS.items()):
        if selected is not None and f"hubspot__{object_name}_archived" not in selected:
            continue
        seen = counts["seen"]
        kept = counts["kept"]
        dropped = counts["dropped"]
        message = f"archived sweep {object_name}: seen={seen} kept={kept} dropped={dropped}"
        if seen > 0 and kept == 0:
            logger.warning(
                "%s — sweep saw rows but kept none; "
                "the archived response may no longer carry "
                "archived/archivedAt, so delete capture is off",
                message,
            )
            dropped_all.append(object_name)
        elif seen == 0:
            logger.warning(
                "%s — sweep saw no archived rows; legitimate only if "
                "the account has no archived %s, otherwise the "
                "archived feed may be returning empty",
                message,
                object_name,
            )
        else:
            logger.info(message)
    if dropped_all:
        raise RuntimeError(
            "archived sweep kept no rows for "
            + ", ".join(dropped_all)
            + " despite the archived feed returning rows; HubSpot's "
            "archived response shape may have changed, so delete "
            "capture is off (see sweep counts in the log above)"
        )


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
            that writes deletion tombstones (`_deleted`, `_deleted_at`,
            `_from_archive_feed`) into the same raw table — but only for
            objects whose `archived_list_supported` flag is true in
            `hs_config.yml` (the standard CRM objects: contacts,
            companies, deals, tickets; the flag's rationale lives in
            that file's header). Defaults to True, including in the e2e
            test, which exercises the live archived GET for those
            objects; only the
            integration test disables it, to avoid paging all archives
            in its narrow window. Note: a selective run via
            `with_resources("hubspot__contacts")` does NOT auto-include
            the `hubspot__contacts_archived` sibling, so deletes are not
            captured unless the archived resource is selected explicitly.

    Yields:
        Generator[DltResource, None, None]: DLT resources configured for HubSpot
            data extraction.
    """
    api_key = dlt.secrets["sources.hubspot.api_key"]

    # Fresh sweep counts for this run (see _SWEEP_COUNTS above).
    reset_sweep_counts()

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
        object_name = hs_object["name"]
        resource_name = f"hubspot__{object_name}"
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

        if capture_deletes and hs_object.get("archived_list_supported", False):
            # Archived sweep for this object type. Why only some types
            # get one, why engagements are excluded, and why deletions
            # are otherwise captured only by the monthly full refresh:
            # see the `archived_list_supported` header in hs_config.yml
            # (the authoritative rationale; not repeated here).
            # Operational notes: fetch from the GET list endpoint with
            # `archived=true`, never Search with an `archived` body field
            # (Search silently ignores it and returns live objects —
            # issue #195); the `is_archived` filter is the second line
            # of defence. The sweep is a full page of all archives on
            # every run (the list endpoint has no date filter), cheap
            # for a personal CRM; it re-appends every tombstone each
            # run, so raw tombstone growth is bounded by the monthly
            # full refresh (drop_data). No `max_table_nesting` here on
            # purpose: the resource must flatten `properties` exactly
            # like the live resource. HubSpot's paging cursor is the
            # `after` query parameter; the paginator default is
            # `cursor`, so it must be set explicitly.
            # Seed the counts entry now so a sweep that sees zero rows
            # still reports seen=0 (rather than no entry at all) — the
            # log distinguishes "sweep ran, nothing archived" from
            # "sweep never ran".
            _SWEEP_COUNTS[object_name] = {"seen": 0, "kept": 0, "dropped": 0}
            api_config["resources"].append(
                {
                    "name": f"{resource_name}_archived",
                    "table_name": resource_name,
                    # No write_disposition/primary_key on purpose: the
                    # resource inherits append, and dbt dedups tombstones
                    # by id and timestamp downstream — the sweep only
                    # ever adds rows, never updates them in place.
                    "columns": {
                        "_deleted": {"data_type": "bool"},
                        "_deleted_at": {"data_type": "timestamp"},
                        "_from_archive_feed": {"data_type": "bool"},
                    },
                    # Counting filter/map (rev-3): the wrappers tally seen /
                    # kept / dropped per object so a silent no-op (guard
                    # dropping every row because HubSpot changed the
                    # archived response shape) fails the run loudly via
                    # the post-run hook (rev-4).
                    "processing_steps": [
                        {"filter": _make_sweep_filter(object_name)},
                        {"map": _make_sweep_map(object_name)},
                    ],
                    "endpoint": {
                        "path": f"crm/v3/objects/{hs_object['name']}",
                        "method": "GET",
                        "data_selector": "results",
                        "params": {
                            "limit": 100,
                            "archived": "true",
                            "properties": ",".join(hs_object["properties"]),
                        },
                        "paginator": JSONResponseCursorPaginator(
                            cursor_path="paging.next.after", cursor_param="after"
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
