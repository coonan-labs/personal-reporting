"""Centralized pipeline runner helper.

Provides `run_refresh` and a pipeline configuration map so source definitions
and refresh execution are centralized.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from logging import getLogger
from typing import Any

import dlt
from dlt.destinations import databricks, motherduck

from pipelines import DBT_SCHEMA, DBT_TARGET, RAW_SCHEMA, SECRET_STORE
from pipelines.common.utils import (
    get_refresh_mode,
    get_write_disposition,
    log_refresh_mode,
    validate_required_secrets,
)
from pipelines.sources.google_health import (
    get_google_health_token,
    google_health_source,
)
from pipelines.sources.hubspot import check_archived_sweep_counts, hubspot_source
from pipelines.sources.notion import notion_source
from pipelines.targets import validate_ingestion_target

logger = getLogger(__name__)


@dataclass(frozen=True)
class PipelineConfig:
    source_factory: Callable
    pipeline_name: str
    display_name: str
    required_secret_keys: list[str] | None = None
    loader_file_format: str | None = "parquet"
    progress: str | None = "log"
    token_getter: Callable | None = None
    supports_direct_token: bool = False
    source_kwargs: dict | None = None
    # Optional hook run after `pipeline.run()` returns, receiving the
    # resource selection (None = all resources). E.g. the HubSpot
    # archived-sweep counts check, which must fire after the sweep has
    # actually executed, not at source-creation time; it raises if the
    # sweep guard dropped every row and skips sweeps the selection
    # excluded.
    post_run_hook: Callable[[list[str] | None], None] | None = None


PIPELINE_CONFIG: dict[str, PipelineConfig] = {
    "notion": PipelineConfig(
        source_factory=notion_source,
        pipeline_name="notion_habits_pipeline",
        display_name="Notion Habits",
        required_secret_keys=["sources.notion.api_key"],
        source_kwargs={"db_name": "Disciplines"},
    ),
    "hubspot": PipelineConfig(
        source_factory=hubspot_source,
        pipeline_name="hubspot_crm_pipeline",
        display_name="HubSpot CRM",
        required_secret_keys=["sources.hubspot.api_key"],
        post_run_hook=check_archived_sweep_counts,
    ),
    "google_health": PipelineConfig(
        source_factory=google_health_source,
        pipeline_name="google_health_v4_pipeline",
        display_name="Google Health v4",
        required_secret_keys=[
            "sources.google_health.client_id",
            "sources.google_health.client_secret",
            "sources.google_health.refresh_token",
        ],
        token_getter=get_google_health_token,
        supports_direct_token=True,
    ),
}


def get_databricks_staging_volume(dataset_name: str) -> str:
    """Return the Databricks staging volume for the pipeline's target schema.

    Derives ``<catalog>.<dataset>.staging`` from the catalog configured in the
    databricks destination credentials and the schema the pipeline loads into,
    so each environment stages into its own volume instead of a hardcoded one.
    """
    catalog = dlt.secrets.get("destination.databricks.credentials.catalog")
    return f"{catalog}.{dataset_name}.staging"


def is_motherduck_target(target: str | None = None) -> bool:
    """Return True when the target is a MotherDuck target (``*-md``)."""
    return (DBT_TARGET if target is None else target).endswith("-md")


def normalize_motherduck_database(value: str | None) -> str:
    """Return a bare MotherDuck database name.

    The environment value must be a bare database name (``personal``). A
    leading ``md://``, ``md:/``, or ``md:`` prefix is stripped defensively:
    both dlt and dbt already prefix it when connecting, so ``md:personal``
    would become the invalid ``md:md:personal``.
    """
    name = (value or "").strip()
    if name.startswith("md://"):
        name = name[5:]
    elif name.startswith("md:/"):
        name = name[4:]
    elif name.startswith("md:"):
        name = name[3:]
    return name or "personal"


def get_destination(target: str | None = None) -> Any:
    """Return the dlt destination for ``target`` (default: ``DBT_TARGET``).

    MotherDuck targets (``*-md``) load into the MotherDuck database named by
    ``destination.motherduck.credentials.database`` (default ``personal``; a
    bare name, see :func:`normalize_motherduck_database`). The token comes
    from ``MOTHERDUCK_TOKEN`` with a ``dlt.secrets`` password fallback and is
    required. All other ingestion targets use the Databricks destination with
    a per-schema staging volume.
    """
    target = DBT_TARGET if target is None else target
    if is_motherduck_target(target):
        # Resolve through dlt.secrets first so .dlt/secrets.toml works, then
        # fall back to the DuckDB-standard MOTHERDUCK_TOKEN env var.
        token = dlt.secrets.get("destination.motherduck.credentials.password") or os.environ.get(
            "MOTHERDUCK_TOKEN"
        )
        if not token:
            raise RuntimeError(
                "MOTHERDUCK_TOKEN is not set; it is required for MotherDuck "
                "targets (DBT_TARGET ends in -md)"
            )
        return motherduck(
            credentials={
                "database": normalize_motherduck_database(
                    dlt.secrets.get("destination.motherduck.credentials.database")
                ),
                "password": token,
            },
        )
    return databricks(
        staging_volume_name=get_databricks_staging_volume(RAW_SCHEMA),
    )


def run_refresh(
    *,
    source_factory: Callable,
    pipeline_name: str,
    display_name: str,
    required_secret_keys: list[str] | None = None,
    is_incremental: bool | None = None,
    pipeline: Any = None,
    initial_date: str | None = None,
    end_date: str | None = None,
    select: list[str] | None = None,
    loader_file_format: str | None = None,
    progress: str | None = None,
    token_getter: Callable | None = None,
    supports_direct_token: bool = False,
    source_kwargs: dict | None = None,
    source_modifier: Callable | None = None,
    post_run_hook: Callable[[list[str] | None], None] | None = None,
):
    validate_ingestion_target(DBT_TARGET, DBT_SCHEMA, RAW_SCHEMA)

    direct_google_health_token = (
        dlt.secrets.get("sources.google_health.access_token") if supports_direct_token else None
    )

    if required_secret_keys and not direct_google_health_token:
        validate_required_secrets(
            secret_store=SECRET_STORE,
            required_secret_keys=required_secret_keys,
            pipeline_name=display_name,
        )

    if is_incremental is None:
        is_incremental = get_refresh_mode(default_incremental=True)

    log_refresh_mode(display_name, is_incremental, RAW_SCHEMA)

    sk = dict(source_kwargs or {})
    if initial_date is not None:
        sk.setdefault("initial_date", initial_date)
    if end_date is not None:
        sk.setdefault("end_date", end_date)

    if token_getter is not None:
        token = token_getter()
        if "api_key" in source_factory.__code__.co_varnames:
            sk.setdefault("api_key", token)
        elif "access_token" in source_factory.__code__.co_varnames:
            sk.setdefault("access_token", token)

    src = source_factory(**sk)
    if select:
        src = src.with_resources(*select)
    if source_modifier is not None:
        # Test hook (e.g. force small page sizes to exercise pagination).
        src = source_modifier(src) or src

    if not pipeline:
        pipeline = dlt.pipeline(
            pipeline_name=pipeline_name,
            dataset_name=RAW_SCHEMA,
            destination=get_destination(DBT_TARGET),
            progress=progress,
        )

    write_disposition = get_write_disposition(is_incremental)

    run_kwargs: dict = {"write_disposition": write_disposition}
    if not is_incremental:
        # A full refresh must reset the incremental cursor, not just replace
        # the table: `replace` alone leaves the stored cursor in place, so
        # the run would re-extract only from the cursor. `drop_data` wipes
        # the data and the resource state, so extraction restarts from
        # `initial_value`.
        run_kwargs["refresh"] = "drop_data"
    if loader_file_format:
        run_kwargs["loader_file_format"] = loader_file_format

    info = pipeline.run(src, **run_kwargs)
    logger.info(info)
    if post_run_hook is not None:
        post_run_hook(select)
    return info


def refresh_pipeline(
    pipeline_key: str,
    *,
    is_incremental: bool | None = None,
    pipeline: object | None = None,
    initial_date: str | None = None,
    end_date: str | None = None,
    select: list[str] | None = None,
    source_modifier: Callable | None = None,
    source_kwargs: dict | None = None,
):
    config = PIPELINE_CONFIG[pipeline_key]
    merged_source_kwargs = dict(config.source_kwargs or {})
    merged_source_kwargs.update(source_kwargs or {})
    return run_refresh(
        source_factory=config.source_factory,
        pipeline_name=config.pipeline_name,
        display_name=config.display_name,
        required_secret_keys=config.required_secret_keys,
        is_incremental=is_incremental,
        pipeline=pipeline,
        initial_date=initial_date,
        end_date=end_date,
        select=select,
        loader_file_format=config.loader_file_format,
        progress=config.progress,
        token_getter=config.token_getter,
        supports_direct_token=config.supports_direct_token,
        source_kwargs=merged_source_kwargs,
        source_modifier=source_modifier,
        post_run_hook=config.post_run_hook,
    )
