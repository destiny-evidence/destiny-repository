"""Index manager for an elasticsearch index."""

import asyncio
from collections.abc import Coroutine
from typing import Any
from uuid import UUID

import elasticsearch
from elasticsearch import AsyncElasticsearch
from elasticsearch.dsl import AsyncDocument, AsyncIndex
from opentelemetry import trace
from taskiq import AsyncTaskiqDecoratedTask

from app.core.exceptions import ESError, NotFoundError
from app.core.telemetry.attributes import (
    Attributes,
    set_span_status,
    trace_attribute,
)
from app.core.telemetry.logger import get_logger
from app.core.telemetry.taskiq import queue_task_with_trace

logger = get_logger(__name__)
tracer = trace.get_tracer(__name__)


class IndexManager:
    """
    Manages an elasticsearch index.

    Including migrations with versioning and zero-downtime upgrades.

    Uses an alias to point to the current active index version, allowing seamless
    migrations by creating new indices and switching the alias atomically.
    """

    def __init__(  # noqa: PLR0913
        self,
        document_class: type[AsyncDocument],
        client: AsyncElasticsearch,
        *,
        otel_enabled: bool = False,
        repair_task: AsyncTaskiqDecoratedTask[..., Coroutine[Any, Any, None]]
        | None = None,
        repair_subset_task: AsyncTaskiqDecoratedTask[..., Coroutine[Any, Any, None]]
        | None = None,
        reindex_status_polling_interval: int = 5 * 60,  # default to 5min
        reindex_script: dict[str, Any] | None = None,
    ) -> None:
        """
        Initialize the migration manager.

        Args:
            document_class: The AsyncDocument subclass defining the mapping
            client: AsyncElasticsearch client
            repair_task: Asynchronous task used to repair an index (defaults None)
            repair_subset_task: Asynchronous task used to repair a specific subset
                of documents. Receives a list of document IDs. Defaults to None,
                in which case subset repair is unsupported for this index.
            version_prefix: Prefix for version numbers in index names
            reindex_status_polling_interval: How often to check status of reindexing (defaults 5s)
            reindex_script: `Painless <https://www.elastic.co/docs/explore-analyze/scripting/modules-scripting-painless>`_
                script applied to each doc during reindex (defaults None)

        """  # noqa: E501
        self.document_class = document_class
        self.client = client
        self.repair_task = repair_task
        self.repair_subset_task = repair_subset_task
        self.reindex_status_polling_interval = reindex_status_polling_interval
        self.reindex_script = reindex_script

        self.alias_name = document_class.Index.name
        self.otel_enabled = otel_enabled

        self.version_prefix = "v"

    async def get_current_version(self, index_name: str | None = None) -> int | None:
        """
        Get the current version number of the index pointed to by the alias.

        Returns:
            Current version number or None if alias doesn't exist

        """
        current_index_name = index_name or await self.get_current_index_name()
        if current_index_name is None:
            return None
        try:
            version_str = current_index_name.split(f"_{self.version_prefix}")[-1]
            return int(version_str)
        except ValueError:
            logger.warning(
                "Could not parse version from index name: %s", current_index_name
            )
            return None

    async def get_current_index_name(self) -> str | None:
        """
        Get the name of the current index pointed to by the alias.

        Returns:
            Current index name or None if alias doesn't exist

        """
        try:
            alias_info = await self.client.indices.get_alias(name=self.alias_name)
            indices = list(alias_info.keys())
            return indices[0] if indices else None
        except elasticsearch.NotFoundError:
            return None

    @tracer.start_as_current_span("Rebuild index")
    async def rebuild_index(self) -> None:
        """
        WARNING: DESTRUCTIVE ACTION.

        Rebuild the current index by deleting, recreating, and repopulating.
        """
        trace_attribute(
            attribute=Attributes.DB_COLLECTION_ALIAS_NAME, value=self.alias_name
        )
        # Without a repair task the recreated index would be left empty
        self._get_repair_task()
        current_index_name = await self.get_current_index_name()

        if not current_index_name:
            msg = f"Index with alias {self.alias_name} does not exist"
            set_span_status(status=trace.StatusCode.ERROR, detail=msg)
            raise NotFoundError(msg)

        trace_attribute(
            attribute=Attributes.DB_COLLECTION_NAME, value=current_index_name
        )

        # Apply exactly the same settings as the current index
        index_settings = await self._get_updated_settings(
            index_name=current_index_name,
            settings_changeset={},
        )

        await self.client.indices.delete_alias(
            index=current_index_name, name=self.alias_name
        )

        logger.info("Destroying index", index=current_index_name)
        await self._delete_index_safely(index_name=current_index_name)

        logger.info("Recreating index", index=current_index_name)
        await self._create_index_with_mapping(
            current_index_name,
            settings=index_settings,
        )

        await self.client.indices.put_alias(
            index=current_index_name, name=self.alias_name
        )

        await self.repair_index()

    @tracer.start_as_current_span("Repair index")
    async def repair_index(self, document_ids: list[UUID] | None = None) -> None:
        """
        Repair the current index.

        If ``document_ids`` is provided, only those documents are re-indexed.
        Indices without a configured subset repair task reject this form.
        """
        trace_attribute(
            attribute=Attributes.DB_COLLECTION_ALIAS_NAME, value=self.alias_name
        )

        if document_ids is not None:
            trace_attribute(
                attribute=Attributes.DB_RECORD_COUNT, value=len(document_ids)
            )
            if not self.repair_subset_task:
                msg = f"No subset repair task configured for index {self.alias_name}"
                set_span_status(status=trace.StatusCode.ERROR, detail=msg)
                raise NotFoundError(msg)
            await queue_task_with_trace(
                self.repair_subset_task,
                document_ids,
                long_running=True,
                otel_enabled=self.otel_enabled,
            )
            return

        await queue_task_with_trace(
            self._get_repair_task(), long_running=True, otel_enabled=self.otel_enabled
        )

    def _get_repair_task(
        self,
    ) -> AsyncTaskiqDecoratedTask[..., Coroutine[Any, Any, None]]:
        """Get the task that repopulates the index, raising if there isn't one."""
        if not self.repair_task:
            msg = f"No index repair task found for {self.alias_name}"
            set_span_status(status=trace.StatusCode.ERROR, detail=msg)
            raise NotFoundError(msg)
        return self.repair_task

    def _generate_index_name(self, version: int) -> str:
        """Generate a versioned index name."""
        return f"{self.alias_name}_{self.version_prefix}{version}"

    async def _create_index_with_mapping(
        self, index_name: str, settings: dict[str, Any]
    ) -> None:
        """
        Create a new index with the mapping from the document class.

        Args:
            index_name: Name of the index to create
            settings: Settings for the index.
            Will use elasticsearch defaults if empty dictionary.

        """
        index = AsyncIndex(name=index_name)

        index.settings(**settings)

        index.document(self.document_class)
        await index.create(using=self.client)
        logger.info("Created index: %s", index_name)

    @tracer.start_as_current_span("Initialize index")
    async def initialize_index(self, settings: dict[str, Any] | None = None) -> str:
        """
        Initialize the index with version 1 if it doesn't exist.

        Args:
            settings: Settings for the index.
            An empty dict will use elasticsearch defaults, as will None.

        Returns:
            The name of the active index

        """
        trace_attribute(
            attribute=Attributes.DB_COLLECTION_ALIAS_NAME, value=self.alias_name
        )

        current_index = await self.get_current_index_name()

        if current_index is None:
            index_name = self._generate_index_name(1)

            trace_attribute(attribute=Attributes.DB_COLLECTION_NAME, value=index_name)

            await self._create_index_with_mapping(
                index_name, settings=settings if settings is not None else {}
            )

            await self.client.indices.put_alias(index=index_name, name=self.alias_name)

            logger.info(
                "Initialized index system with %s -> %s",
                index_name,
                self.alias_name,
            )
            return index_name
        logger.info(
            "Index system already initialized: %s -> %s",
            current_index,
            self.alias_name,
        )
        return current_index

    @tracer.start_as_current_span("Migrate index")
    async def migrate(
        self, settings_changeset: dict[str, Any] | None = None
    ) -> str | None:
        """
        Migrate to a new index version.

        Args:
            settings_changeset: Settings changes for the migrated index.
            If None, defaults to existing index's settings.

        Returns:
            New index name if migration occurred, None otherwise

        """
        trace_attribute(
            attribute=Attributes.DB_COLLECTION_ALIAS_NAME, value=self.alias_name
        )

        # Compile the reindex script before touching any index, so a bad script
        # (e.g. a typo passed on the migration command line) fails fast rather than
        # part-way through the reindex.
        await self._validate_reindex_script()

        source_index = await self.get_current_index_name()

        if source_index is None:
            logger.info("No existing index for %s, initializing", self.alias_name)
            return await self.initialize_index(settings=settings_changeset or {})

        index_settings = await self._get_updated_settings(
            index_name=source_index,
            settings_changeset=settings_changeset or {},
        )

        # Currently required for backwards compatibility with our
        # existing index names.
        # TODO(Jack): Remove once all indices are versioned  # noqa: TD003
        current_version = await self.get_current_version(source_index)
        if current_version is None:
            msg = "Current index does not have a version, will use version 1."
            logger.info(msg)
            current_version = 0

        new_version = current_version + 1
        destination_index = self._generate_index_name(new_version)

        trace_attribute(
            attribute=Attributes.DB_COLLECTION_NAME, value=destination_index
        )

        logger.info("Starting migration from %s to %s", source_index, destination_index)

        # Create the destination index
        await self._create_index_with_mapping(
            index_name=destination_index,
            settings=index_settings,
        )

        # Reindex data
        await self._reindex_data(
            source_index=source_index, dest_index=destination_index
        )

        # Switch alias atomically,
        await self._switch_alias(source_index, destination_index)

        # Block writes to old index
        await self.client.indices.add_block(index=source_index, block="write")

        # Trigger a second reindex to top up
        await self._reindex_data(
            source_index=source_index, dest_index=destination_index
        )

        logger.info("Migration completed successfully to %s", destination_index)
        return destination_index

    async def _validate_reindex_script(self) -> None:
        """Compile the reindex script cluster-side without running a migration."""
        if not self.reindex_script:
            return

        script_id = f"{self.alias_name}-reindex-validation"
        try:
            await self.client.put_script(
                id=script_id, script=self.reindex_script, context="reindex"
            )
        except elasticsearch.BadRequestError as exc:
            msg = f"Reindex script failed to compile: {exc}"
            raise ESError(msg) from exc

        await self.client.delete_script(id=script_id)

    @tracer.start_as_current_span("Reindex index")
    async def _reindex_data(self, source_index: str, dest_index: str) -> None:
        """
        Reindex data from source to destination index.

        Args:
            source_index: Source index name
            dest_index: Destination index name

        """
        trace_attribute(
            attribute=Attributes.DB_COLLECTION_ALIAS_NAME, value=self.alias_name
        )

        trace_attribute(attribute=Attributes.DB_COLLECTION_NAME, value=dest_index)

        logger.info("Reindexing from %s to %s", source_index, dest_index)

        # Get document count for progress tracking
        count_response = await self.client.count(index=source_index)
        total_docs = count_response["count"]

        if total_docs == 0:
            logger.info("No documents to reindex")
            return

        logger.info("Reindexing %s documents...", total_docs)

        # Trigger a reindex task
        response = await self.client.reindex(
            conflicts="proceed",
            source={"index": source_index},
            dest={"index": dest_index, "version_type": "external"},
            script=self.reindex_script,
            wait_for_completion=False,
            refresh=True,
        )

        # The task management API is in technical preview at time of writing
        # But has been in technical preview for four major versions.
        # So we're fine. Some nasty logs though.
        task = await self.client.tasks.get(task_id=response["task"])

        while not task["completed"]:
            progress = (
                task["task"]["status"]["created"]
                + task["task"]["status"]["updated"]
                + task["task"]["status"]["version_conflicts"]
            )

            logger.info(
                "Reindexing documents in progress: %s out of %s", progress, total_docs
            )

            await asyncio.sleep(self.reindex_status_polling_interval)
            task = await self.client.tasks.get(task_id=response["task"])

        logger.info(
            "Reindexed %s documents in %s ms",
            task["response"]["total"],
            task["response"]["took"],
        )

    async def _switch_alias(self, old_index: str, new_index: str) -> None:
        """
        Atomically switch the alias from old to new index.

        Args:
            old_index: Current index name
            new_index: New index name

        """
        actions = [
            {"remove": {"index": old_index, "alias": self.alias_name}},
            {"add": {"index": new_index, "alias": self.alias_name}},
        ]

        await self.client.indices.update_aliases(body={"actions": actions})
        logger.info(
            "Switched alias %s from %s to %s", self.alias_name, old_index, new_index
        )

    async def _delete_index_safely(self, index_name: str) -> None:
        """
        Safely delete an index after confirming it's not in use.

        Args:
            index_name: Name of index to delete

        """
        try:
            alias_info = await self.client.indices.get_alias(index=index_name)
            if index_name in alias_info and alias_info[index_name]["aliases"]:
                logger.warning(
                    "Index %s still has aliases, skipping deletion", index_name
                )
                return
        except NotFoundError:
            pass

        await self.client.indices.delete(index=index_name)
        logger.info("Deleted old index: %s", index_name)

    @tracer.start_as_current_span("Rollback index")
    async def rollback(
        self, target_version: int | None = None, target_index: str | None = None
    ) -> str:
        """
        Rollback to a previous version or the previous version if not specified.

        Args:
            target_version: Version to rollback to (defaults to current - 1) OR
            target_index: for backwards compatibility until all indices are renamed.

        Returns:
            The index name that was rolled back to

        Raises:
            NotFoundError: If there is no current index to roll back from
            NotFoundError: If the target index does not exist
            ValueError: If the target version is invalid (e.g. 0 or earlier)

        """
        trace_attribute(
            attribute=Attributes.DB_COLLECTION_ALIAS_NAME, value=self.alias_name
        )

        current_index = await self.get_current_index_name()

        if current_index is None:
            msg = "Cannot rollback: no current index found"
            set_span_status(status=trace.StatusCode.ERROR, detail=msg)
            raise NotFoundError(msg)

        current_version = await self.get_current_version(index_name=current_index)

        if current_version is None or (current_version == 1 and target_index is None):
            msg = "Cannot rollback: no previous version available"
            set_span_status(status=trace.StatusCode.ERROR, detail=msg)
            raise ValueError(msg)

        if target_index is None:
            if target_version is None:
                target_version = current_version - 1

            if target_version < 1:
                msg = "Cannot rollback: cannot target version of zero or earlier."
                set_span_status(status=trace.StatusCode.ERROR, detail=msg)
                raise ValueError(msg)

            target_index = self._generate_index_name(target_version)

        if not await self.client.indices.exists(index=target_index):
            msg = f"Target index {target_index} does not exist"
            set_span_status(status=trace.StatusCode.ERROR, detail=msg)
            raise NotFoundError(msg)

        trace_attribute(attribute=Attributes.DB_COLLECTION_NAME, value=target_index)

        await self._switch_alias(current_index, target_index)

        logger.info("Rolled back from %s to %s", current_index, target_index)
        return target_index

    async def _get_updated_settings(
        self, index_name: str, settings_changeset: dict[str, Any]
    ) -> dict[str, Any]:
        """
        Apply settings from changeset that differ from the existing settings.

        Args:
            current_settings: Current index settings
            settings_changeset: Changeset to apply to current settings

        Returns:
            Index settings with changes applied.

        """
        index_settings = await self._get_reusable_index_settings(index_name)
        self._update_nested_settings(index_settings, settings_changeset)
        return index_settings

    def _update_nested_settings(
        self, current_settings: dict[str, Any], settings_changeset: dict[str, Any]
    ) -> None:
        """Recursively update nested settings dictionaries."""
        for key, value in settings_changeset.items():
            if (
                key in current_settings
                and isinstance(current_settings[key], dict)
                and isinstance(value, dict)
            ):
                self._update_nested_settings(current_settings[key], value)
            else:
                current_settings[key] = value

    async def _get_reusable_index_settings(self, index_name: str) -> dict[str, Any]:
        """
        Get index settings that can be used to create a new index.

        This removes non-reusable settings like creation date which are
        returned in the index settings API.

        Returns:
            A dictionary of index settings that can be reused to create a new index.

        """
        non_reusable_index_settings = [
            "creation_date",
            "uuid",
            "version",
            "provided_name",
            "routing",
            "blocks",
        ]

        source_settings = await self.client.indices.get_settings(index=index_name)

        if not source_settings or index_name not in source_settings:
            msg = f"Could not retrieve settings for index {index_name}"
            set_span_status(status=trace.StatusCode.ERROR, detail=msg)
            raise NotFoundError(msg)

        index_settings = source_settings[index_name]["settings"]["index"]
        return {
            setting: value
            for setting, value in index_settings.items()
            if setting not in non_reusable_index_settings
        }
