"""Test Alembic migration from 1d8078bc0a95 to 41a6980bb04e."""

import asyncio
import datetime
from collections.abc import Sequence
from uuid import uuid7

import pytest
import pytest_asyncio
import sqlalchemy as sa
from alembic.command import downgrade, upgrade
from destiny_sdk.enhancements import EnhancementType
from destiny_sdk.identifiers import ExternalIdentifierType
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from tests import conftest
from tests.db_utils import alembic_config_from_url, tmp_database
from tests.factories import AbstractContentEnhancementFactory


async def run_migration(db_url: str, target_revision: str) -> None:
    """Run Alembic migration to the specified target revision."""
    alembic_config = alembic_config_from_url(db_url)
    conftest.MIGRATION_TASK = None
    upgrade(alembic_config, target_revision)
    if conftest.MIGRATION_TASK:
        await conftest.MIGRATION_TASK


async def run_downgrade(db_url: str, target_revision: str) -> None:
    """Run Alembic downgrade to the specified target revision."""
    alembic_config = alembic_config_from_url(db_url)
    conftest.MIGRATION_TASK = None
    downgrade(alembic_config, target_revision)
    if conftest.MIGRATION_TASK:
        await conftest.MIGRATION_TASK


async def insert_reference(conn: AsyncConnection) -> str:
    """Insert a public reference, returning its id."""
    reference_id = str(uuid7())
    await conn.execute(
        sa.text(
            "INSERT INTO reference (id, visibility, created_at, updated_at) "
            "VALUES (:id, 'public', :now, :now)"
        ),
        {"id": reference_id, "now": datetime.datetime.now(datetime.UTC)},
    )
    return reference_id


async def insert_robot(conn: AsyncConnection) -> str:
    """Insert a robot, returning its id."""
    robot_id = str(uuid7())
    await conn.execute(
        sa.text(
            "INSERT INTO robot (id, name, description, owner, client_secret, "
            "created_at, updated_at) "
            "VALUES (:id, 'R', 'd', 'o@e.com', 's', :now, :now)"
        ),
        {"id": robot_id, "now": datetime.datetime.now(datetime.UTC)},
    )
    return robot_id


async def insert_pending_enhancements(
    conn: AsyncConnection,
    reference_id: str,
    robot_id: str,
    statuses: Sequence[str],
    enhancement_request_id: str | None = None,
) -> list[str]:
    """Insert a pending enhancement per status, returning their ids in order."""
    now = datetime.datetime.now(datetime.UTC)
    pending_enhancement_ids = [str(uuid7()) for _ in statuses]
    for pending_enhancement_id, status in zip(
        pending_enhancement_ids, statuses, strict=True
    ):
        await conn.execute(
            sa.text(
                "INSERT INTO pending_enhancement (id, reference_id, robot_id, "
                "enhancement_request_id, status, expires_at, created_at, "
                "updated_at) "
                "VALUES (:id, :reference_id, :robot_id, :enhancement_request_id, "
                ":status, :now, :now, :now)"
            ),
            {
                "id": pending_enhancement_id,
                "reference_id": reference_id,
                "robot_id": robot_id,
                "enhancement_request_id": enhancement_request_id,
                "status": status,
                "now": now,
            },
        )
    return pending_enhancement_ids


async def insert_import_batch(conn: AsyncConnection, import_record_id: str) -> str:
    """Insert an import batch without naming its distribution status."""
    import_batch_id = str(uuid7())
    await conn.execute(
        sa.text(
            "INSERT INTO import_batch (id, import_record_id, storage_url, "
            "created_at, updated_at) "
            "VALUES (:id, :import_record_id, :storage_url, :now, :now)"
        ),
        {
            "id": import_batch_id,
            "import_record_id": import_record_id,
            "storage_url": f"https://example.org/{import_batch_id}.jsonl",
            "now": datetime.datetime.now(datetime.UTC),
        },
    )
    return import_batch_id


@pytest_asyncio.fixture
async def db_at_migration(migration_id: str):
    """Create temporary database and applies migrations up to the migration id."""
    async with tmp_database("pytest_migration") as tmp_url:
        await run_migration(tmp_url, migration_id)
        yield tmp_url


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["1d8078bc0a95"])
async def test_migrate_1d80_to_41a69(db_at_migration: str) -> None:
    """Test migrating from 1d8078bc0a95 to 41a6980bb04e, including data migration."""
    db_url = db_at_migration
    engine = create_async_engine(db_url, future=True)

    # Insert a pending_enhancement row with status 'ACCEPTED'
    async with engine.begin() as conn:
        now = datetime.datetime.now(datetime.UTC)
        ref_id = await insert_reference(conn)
        rob_id = await insert_robot(conn)

        # Insert pending_enhancement with status 'ACCEPTED'
        await conn.execute(
            sa.text(
                "INSERT INTO pending_enhancement "
                "(id, reference_id, robot_id, status, enhancement_request_id, source, "
                "created_at, updated_at) "
                "VALUES "
                "(:id, :reference_id, :robot_id, :status, NULL, 'test_source', "
                ":created_at, :updated_at)"
            ),
            {
                "id": (pe_id := uuid7()),
                "reference_id": ref_id,
                "robot_id": rob_id,
                "status": "ACCEPTED",
                "created_at": now,
                "updated_at": now,
            },
        )

    # Apply migrations up to 41a6980bb04e
    await run_migration(db_url, "41a6980bb04e")

    # Verify migration results
    async with engine.begin() as conn:
        # Check status changed to PROCESSING
        result = await conn.execute(
            sa.text(
                "SELECT status, expires_at, retry_of "
                "FROM pending_enhancement WHERE id = :id"
            ),
            {"id": pe_id},
        )
        row = result.first()
        assert row is not None
        assert row.status == "PROCESSING"
        assert row.expires_at == datetime.datetime(
            1970, 1, 1, 0, 0, tzinfo=datetime.UTC
        )
        assert row.retry_of is None

    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["41a6980bb04e"])
async def test_migrate_41a69_to_1a717(db_at_migration: str) -> None:
    """
    Test migrating from 41a6980bb04e to 1a717e152dff.

    Removing enhancement_type enum.
    Removing external_identifier_type enum.
    """
    db_url = db_at_migration
    engine = create_async_engine(db_url, future=True)

    async with engine.begin() as conn:
        now = datetime.datetime.now(datetime.UTC)
        ref_id = await insert_reference(conn)

        # Insert an external identifier
        await conn.execute(
            sa.text(
                "INSERT INTO external_identifier (id, reference_id, identifier_type, "
                "identifier , created_at, updated_at) "
                "VALUES (:id, :reference_id, :identifier_type, "
                ":identifier, :created_at, :updated_at)"
            ),
            {
                "id": (id_id := str(uuid7())),
                "reference_id": ref_id,
                "identifier": "10.1234/sampledoi",
                "identifier_type": ExternalIdentifierType.DOI,
                "created_at": now,
                "updated_at": now,
            },
        )

        # Insert an enhancement
        await conn.execute(
            sa.text(
                "INSERT INTO enhancement"
                "(id, visibility, source, reference_id, enhancement_type, "
                "content, created_at, updated_at)"
                "VALUES (:id, :visibility, :source, :reference_id, :enhancement_type, "
                ":content, :created_at, :updated_at)"
            ),
            {
                "id": (enh_id := str(uuid7())),
                "visibility": "public",
                "source": "test_source",
                "reference_id": ref_id,
                "enhancement_type": EnhancementType.ABSTRACT,
                "content": AbstractContentEnhancementFactory.build().model_dump_json(),
                "created_at": now,
                "updated_at": now,
            },
        )

    # Apply migrations up to 1a717e152dff
    # Applies removal of both enum types
    await run_migration(db_url, "1a717e152dff")

    # Verify enhancement_type enum has been removed
    async with engine.begin() as conn:
        result = await conn.execute(
            sa.text(
                "SELECT typname FROM pg_type "
                "WHERE pg_type.typcategory='E' "
                "AND (typname='enhancement_type' OR typname='external_identifier_type')"
            ),
        )

        assert result.rowcount == 0

    # Verify that the external identifier still has an identifier type of doi
    async with engine.begin() as conn:
        result = await conn.execute(
            sa.text("SELECT identifier_type FROM external_identifier WHERE id = :id"),
            {"id": id_id},
        )
        row = result.first()
        assert row is not None
        assert row.identifier_type == ExternalIdentifierType.DOI

    # Verify that the enhancement still has an enhancement type of abstract
    async with engine.begin() as conn:
        result = await conn.execute(
            sa.text("SELECT enhancement_type " "FROM enhancement WHERE id = :id"),
            {"id": enh_id},
        )
        row = result.first()
        assert row is not None
        assert row.enhancement_type == EnhancementType.ABSTRACT

    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["73a049948581"])
async def test_pending_enhancement_unique_index_fails_fast_on_duplicates(
    db_at_migration: str,
) -> None:
    """The (request, reference) unique-index migration refuses pre-existing dupes."""
    db_url = db_at_migration
    engine = create_async_engine(db_url, future=True)
    now = datetime.datetime.now(datetime.UTC)
    req_id = str(uuid7())

    async with engine.begin() as conn:
        ref_id = await insert_reference(conn)
        rob_id = await insert_robot(conn)
        await conn.execute(
            sa.text(
                "INSERT INTO enhancement_request (id, reference_ids, robot_id, "
                "request_status, created_at, updated_at) "
                "VALUES (:id, '{}'::uuid[], :robot_id, 'received', :now, :now)"
            ),
            {"id": req_id, "robot_id": rob_id, "now": now},
        )
        # Two original (retry_of NULL) pending enhancements for the same
        # (request, reference): exactly what the new index forbids.
        await insert_pending_enhancements(
            conn, ref_id, rob_id, ["pending", "pending"], enhancement_request_id=req_id
        )

    with pytest.raises(RuntimeError, match="multiple original pending enhancements"):
        await run_migration(db_url, "9b2f1c4d7e83")

    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["9b2f1c4d7e83"])
async def test_duplicate_decision_provenance_migration_classifies_known_manual_eef(
    db_at_migration: str,
) -> None:
    """Classify verified EEF manual decisions without guessing other history."""
    engine = create_async_engine(db_at_migration, future=True)
    now = datetime.datetime.now(datetime.UTC)
    eef_record_id, other_record_id = str(uuid7()), str(uuid7())
    eef_batch_id, other_batch_id = str(uuid7()), str(uuid7())
    (
        manual_eef_canonical_id,
        manual_eef_duplicate_id,
        manual_eef_inactive_id,
        automatic_eef_id,
        unsearchable_eef_id,
        other_id,
    ) = (str(uuid7()) for _ in range(6))

    async with engine.begin() as conn:
        canonical_target_id = await insert_reference(conn)
        for record_id, source_name in (
            (eef_record_id, "eef-eppi-review-export-2026"),
            (other_record_id, "openalex"),
        ):
            await conn.execute(
                sa.text(
                    "INSERT INTO import_record "
                    "(id, searched_at, processor_name, processor_version, "
                    "expected_reference_count, source_name, status, created_at, "
                    "updated_at) VALUES "
                    "(:id, :now, 'test', '1', 1, :source, 'completed', :now, :now)"
                ),
                {"id": record_id, "source": source_name, "now": now},
            )
        for batch_id, record_id in (
            (eef_batch_id, eef_record_id),
            (other_batch_id, other_record_id),
        ):
            await conn.execute(
                sa.text(
                    "INSERT INTO import_batch "
                    "(id, import_record_id, storage_url, created_at, updated_at) "
                    "VALUES (:id, :record_id, :url, :now, :now)"
                ),
                {
                    "id": batch_id,
                    "record_id": record_id,
                    "url": f"https://example.com/{batch_id}",
                    "now": now,
                },
            )

        # (decision id, batch, detail, determination, canonical, active)
        decisions = (
            (manual_eef_canonical_id, eef_batch_id, None, "canonical", None, True),
            (
                manual_eef_duplicate_id,
                eef_batch_id,
                None,
                "duplicate",
                canonical_target_id,
                True,
            ),
            (manual_eef_inactive_id, eef_batch_id, None, "canonical", None, False),
            (
                automatic_eef_id,
                eef_batch_id,
                "Automatic decision",
                "canonical",
                None,
                True,
            ),
            (unsearchable_eef_id, eef_batch_id, None, "unsearchable", None, True),
            (other_id, other_batch_id, None, "canonical", None, True),
        )
        for (
            decision_id,
            batch_id,
            detail,
            determination,
            canonical_id,
            active,
        ) in decisions:
            reference_id = str(uuid7())
            await conn.execute(
                sa.text(
                    "INSERT INTO import_result "
                    "(id, import_batch_id, status, reference_id, created_at, "
                    "updated_at) "
                    "VALUES (:id, :batch_id, 'imported', :reference_id, :now, :now)"
                ),
                {
                    "id": str(uuid7()),
                    "batch_id": batch_id,
                    "reference_id": reference_id,
                    "now": now,
                },
            )
            await conn.execute(
                sa.text(
                    "INSERT INTO reference_duplicate_decision "
                    "(id, reference_id, active_decision, candidate_canonical_ids, "
                    "duplicate_determination, canonical_reference_id, detail, "
                    "created_at, updated_at) "
                    "VALUES (:id, :reference_id, :active, '{}', :determination, "
                    ":canonical_id, :detail, :now, :now)"
                ),
                {
                    "id": decision_id,
                    "reference_id": reference_id,
                    "active": active,
                    "determination": determination,
                    "canonical_id": canonical_id,
                    "detail": detail,
                    "now": now,
                },
            )

    await run_migration(db_at_migration, "6df1b2b092ed")

    async with engine.begin() as conn:
        result = await conn.execute(
            sa.text(
                "SELECT id, decision_authority, decision_trigger "
                "FROM reference_duplicate_decision"
            )
        )
        provenance = {
            str(row.id): (row.decision_authority, row.decision_trigger)
            for row in result
        }

    classified = ("person", "manual_api")
    untouched = ("unclassified", "unclassified")
    # Both determinations in the predicate, and activeness is deliberately ignored.
    assert provenance[manual_eef_canonical_id] == classified
    assert provenance[manual_eef_duplicate_id] == classified
    assert provenance[manual_eef_inactive_id] == classified
    # Each excluded for a different clause: detail, determination, source.
    assert provenance[automatic_eef_id] == untouched
    assert provenance[unsearchable_eef_id] == untouched
    assert provenance[other_id] == untouched
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["9b2f1c4d7e83"])
async def test_duplicate_decision_provenance_accepts_pre_migration_inserts(
    db_at_migration: str,
) -> None:
    """A rolling deploy keeps the old revision inserting without the new columns."""
    engine = create_async_engine(db_at_migration, future=True)
    await run_migration(db_at_migration, "6df1b2b092ed")

    now = datetime.datetime.now(datetime.UTC)
    decision_id = str(uuid7())
    async with engine.begin() as conn:
        await conn.execute(
            sa.text(
                "INSERT INTO reference_duplicate_decision "
                "(id, reference_id, active_decision, candidate_canonical_ids, "
                "duplicate_determination, created_at, updated_at) "
                "VALUES (:id, :reference_id, true, '{}', 'canonical', :now, :now)"
            ),
            {"id": decision_id, "reference_id": str(uuid7()), "now": now},
        )
        provenance = (
            await conn.execute(
                sa.text(
                    "SELECT decision_authority, decision_trigger "
                    "FROM reference_duplicate_decision WHERE id = :id"
                ),
                {"id": decision_id},
            )
        ).one()

    assert provenance == ("unclassified", "unclassified")
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["a1c4f7e29b30"])
async def test_enhancement_supersession_columns_migration(db_at_migration: str) -> None:
    """Existing rows skip validation; inserts and updates require a root_id."""
    engine = create_async_engine(db_at_migration, future=True)
    now = datetime.datetime.now(datetime.UTC)
    existing_id = str(uuid7())
    insert_enhancement = sa.text(
        "INSERT INTO enhancement "
        "(id, reference_id, visibility, source, enhancement_type, content, "
        "created_at, updated_at) "
        "VALUES (:id, :reference_id, 'public', 'test', 'abstract', '{}', :now, :now)"
    )
    async with engine.begin() as conn:
        reference_id = await insert_reference(conn)
        await conn.execute(
            insert_enhancement,
            {"id": existing_id, "reference_id": reference_id, "now": now},
        )

    await run_migration(db_at_migration, "69c1a291fb0a")

    async with engine.begin() as conn:
        existing = (
            await conn.execute(
                sa.text("SELECT supersedes, root_id FROM enhancement WHERE id = :id"),
                {"id": existing_id},
            )
        ).one()
        constraints = dict(
            (
                await conn.execute(
                    sa.text(
                        "SELECT conname, convalidated FROM pg_constraint "
                        "WHERE conrelid = 'enhancement'::regclass "
                        "AND conname IN ('fk_enhancement_supersedes', "
                        "'ck_enhancement_supersedes_order', "
                        "'ck_enhancement_supersedes_root_id', "
                        "'ck_enhancement_root_id_not_null')"
                    )
                )
            ).all()
        )
        root_id = str(uuid7())
        await conn.execute(
            sa.text(
                "INSERT INTO enhancement "
                "(id, reference_id, visibility, source, enhancement_type, content, "
                "root_id, created_at, updated_at) "
                "VALUES (:id, :reference_id, 'public', 'test', 'abstract', '{}', "
                ":id, :now, :now)"
            ),
            {"id": root_id, "reference_id": reference_id, "now": now},
        )

    with pytest.raises(sa.exc.IntegrityError, match="ck_enhancement_root_id_not_null"):
        async with engine.begin() as conn:
            await conn.execute(
                insert_enhancement,
                {"id": str(uuid7()), "reference_id": reference_id, "now": now},
            )

    with pytest.raises(sa.exc.IntegrityError, match="ck_enhancement_root_id_not_null"):
        async with engine.begin() as conn:
            await conn.execute(
                sa.text("UPDATE enhancement SET source = 'updated' WHERE id = :id"),
                {"id": existing_id},
            )

    assert existing == (None, None)
    assert constraints == {
        "fk_enhancement_supersedes": False,
        "ck_enhancement_supersedes_order": False,
        "ck_enhancement_supersedes_root_id": False,
        "ck_enhancement_root_id_not_null": False,
    }

    await run_downgrade(db_at_migration, "a1c4f7e29b30")

    async with engine.begin() as conn:
        columns = (
            await conn.execute(
                sa.text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'enhancement' "
                    "AND column_name IN ('supersedes', 'root_id')"
                )
            )
        ).all()

    assert columns == []
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("migration_id", "target_revision", "index_name"),
    [
        ("69c1a291fb0a", "4ce1b7909690", "uq_enhancement_supersedes"),
        ("4ce1b7909690", "068f01d7c1f8", "ix_enhancement_successor_root_id_id"),
    ],
)
async def test_enhancement_supersession_index_migration(
    db_at_migration: str, target_revision: str, index_name: str
) -> None:
    """Each supersession index migration builds a valid index and drops it."""
    engine = create_async_engine(db_at_migration, future=True)
    index_validity = sa.text(
        "SELECT indisvalid FROM pg_index "
        "WHERE indexrelid::regclass::text = :index_name"
    )

    await run_migration(db_at_migration, target_revision)

    async with engine.begin() as conn:
        valid = (
            await conn.execute(index_validity, {"index_name": index_name})
        ).scalar_one()

    assert valid is True

    await run_downgrade(db_at_migration, "-1")

    async with engine.begin() as conn:
        remaining = (
            await conn.execute(index_validity, {"index_name": index_name})
        ).all()

    assert remaining == []
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["068f01d7c1f8"])
async def test_lowercase_community_imported_dois_migration(
    db_at_migration: str,
) -> None:
    """Only DOIs on references from non-bulk imports are lowercased."""
    engine = create_async_engine(db_at_migration, future=True)
    now = datetime.datetime.now(datetime.UTC)
    community_doi, openalex_doi, unimported_doi, community_eric = (
        str(uuid7()) for _ in range(4)
    )

    async with engine.begin() as conn:

        async def insert_imported_reference(batch_id: str) -> str:
            reference_id = await insert_reference(conn)
            await conn.execute(
                sa.text(
                    "INSERT INTO import_result "
                    "(id, import_batch_id, status, reference_id, created_at, "
                    "updated_at) "
                    "VALUES (:id, :batch_id, 'imported', :reference_id, :now, :now)"
                ),
                {
                    "id": str(uuid7()),
                    "batch_id": batch_id,
                    "reference_id": reference_id,
                    "now": now,
                },
            )
            return reference_id

        batch_ids = {}
        for source_name in ("community-export", "openalex"):
            record_id, batch_ids[source_name] = str(uuid7()), str(uuid7())
            await conn.execute(
                sa.text(
                    "INSERT INTO import_record "
                    "(id, searched_at, processor_name, processor_version, "
                    "expected_reference_count, source_name, status, created_at, "
                    "updated_at) VALUES "
                    "(:id, :now, 'test', '1', 1, :source, 'completed', :now, :now)"
                ),
                {"id": record_id, "source": source_name, "now": now},
            )
            await conn.execute(
                sa.text(
                    "INSERT INTO import_batch "
                    "(id, import_record_id, storage_url, created_at, updated_at) "
                    "VALUES (:id, :record_id, :url, :now, :now)"
                ),
                {
                    "id": batch_ids[source_name],
                    "record_id": record_id,
                    "url": f"https://example.com/{batch_ids[source_name]}",
                    "now": now,
                },
            )

        community_reference_id = await insert_imported_reference(
            batch_ids["community-export"]
        )
        # (identifier id, reference, type, identifier)
        identifiers = (
            (community_doi, community_reference_id, "doi", "10.1234/COMMUNITY-DOI"),
            (community_eric, community_reference_id, "eric", "ED123456"),
            (
                openalex_doi,
                await insert_imported_reference(batch_ids["openalex"]),
                "doi",
                "10.1234/OPENALEX-DOI",
            ),
            (
                unimported_doi,
                await insert_reference(conn),
                "doi",
                "10.1234/UNIMPORTED-DOI",
            ),
        )
        for identifier_id, reference_id, identifier_type, identifier in identifiers:
            await conn.execute(
                sa.text(
                    "INSERT INTO external_identifier (id, reference_id, "
                    "identifier_type, identifier, created_at, updated_at) "
                    "VALUES (:id, :reference_id, :identifier_type, :identifier, "
                    ":now, :now)"
                ),
                {
                    "id": identifier_id,
                    "reference_id": reference_id,
                    "identifier_type": identifier_type,
                    "identifier": identifier,
                    "now": now,
                },
            )

    await run_migration(db_at_migration, "73cd641bc9e9")

    async with engine.begin() as conn:
        result = await conn.execute(
            sa.text("SELECT id, identifier FROM external_identifier")
        )
        stored = {str(row.id): row.identifier for row in result}

    assert stored == {
        community_doi: "10.1234/community-doi",
        community_eric: "ED123456",
        openalex_doi: "10.1234/OPENALEX-DOI",
        unimported_doi: "10.1234/UNIMPORTED-DOI",
    }
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["04af6b0321f6"])
async def test_lowercase_pending_enhancement_index_migration(
    db_at_migration: str,
) -> None:
    """The processing index only contains processing rows after the migration."""
    engine = create_async_engine(db_at_migration, future=True)
    index_entries = sa.text(
        "SELECT tuple_count FROM pgstattuple('ix_pending_enhancement_processing')"
    )

    async with engine.begin() as conn:
        await conn.execute(sa.text("CREATE EXTENSION pgstattuple"))
        reference_id = await insert_reference(conn)
        robot_id = await insert_robot(conn)
        await insert_pending_enhancements(conn, reference_id, robot_id, ["processing"])
        entries_before = (await conn.execute(index_entries)).scalar_one()

    assert entries_before == 0

    await run_migration(db_at_migration, "3031d2ef42c9")

    async with engine.begin() as conn:
        entries_after = (await conn.execute(index_entries)).scalar_one()

    assert entries_after == 1

    await run_downgrade(db_at_migration, "04af6b0321f6")

    async with engine.begin() as conn:
        entries_downgraded = (await conn.execute(index_entries)).scalar_one()

    assert entries_downgraded == 0
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["3031d2ef42c9"])
async def test_lowercase_pending_enhancement_statuses_migration(
    db_at_migration: str,
) -> None:
    """Legacy uppercase statuses are lowercased, or failed if non-terminal."""
    engine = create_async_engine(db_at_migration, future=True)

    async with engine.begin() as conn:
        reference_id = await insert_reference(conn)
        robot_id = await insert_robot(conn)
        (
            legacy_pending,
            legacy_processing,
            legacy_completed,
            legacy_failed,
            legacy_indexing_failed,
            current_processing,
            current_pending,
        ) = await insert_pending_enhancements(
            conn,
            reference_id,
            robot_id,
            [
                "PENDING",
                "PROCESSING",
                "COMPLETED",
                "FAILED",
                "INDEXING_FAILED",
                "processing",
                "pending",
            ],
        )

    await run_migration(db_at_migration, "5215ff42a003")

    async with engine.begin() as conn:
        result = await conn.execute(
            sa.text("SELECT id, status FROM pending_enhancement")
        )
        stored = {str(row.id): row.status for row in result}

    assert stored == {
        legacy_pending: "failed",
        legacy_processing: "failed",
        legacy_completed: "completed",
        legacy_failed: "failed",
        legacy_indexing_failed: "indexing_failed",
        current_processing: "processing",
        current_pending: "pending",
    }
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["2a40c90eb734"])
async def test_import_batch_distribution_migration(db_at_migration: str) -> None:
    """Only batches existing at migration are untracked; new ones must name one."""
    engine = create_async_engine(db_at_migration, future=True)
    now = datetime.datetime.now(datetime.UTC)
    import_record_id = str(uuid7())

    async with engine.begin() as conn:
        await conn.execute(
            sa.text(
                "INSERT INTO import_record (id, searched_at, processor_name, "
                "processor_version, expected_reference_count, source_name, status, "
                "created_at, updated_at) "
                "VALUES (:id, :now, 'p', '1', -1, 's', 'started', :now, :now)"
            ),
            {"id": import_record_id, "now": now},
        )
        existing = await insert_import_batch(conn, import_record_id)

    await run_migration(db_at_migration, "4cff7b0c0931")

    async with engine.begin() as conn:
        result = await conn.execute(
            sa.text("SELECT id, distribution_status FROM import_batch")
        )
        stored = {str(row.id): row.distribution_status for row in result}
    with pytest.raises(sa.exc.IntegrityError):
        async with engine.begin() as conn:
            await insert_import_batch(conn, import_record_id)

    assert stored == {existing: "untracked"}
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["4cff7b0c0931"])
async def test_enhancement_planner_statistics_migration(db_at_migration: str) -> None:
    """The planner gets the distinct reference share and supersession statistics."""
    engine = create_async_engine(db_at_migration, future=True)
    now = datetime.datetime.now(datetime.UTC)
    insert_enhancement = sa.text(
        "INSERT INTO enhancement "
        "(id, root_id, reference_id, visibility, source, enhancement_type, content, "
        "created_at, updated_at) "
        "VALUES (:id, :id, :reference_id, 'public', 'test', 'abstract', '{}', "
        ":now, :now)"
    )
    planner_statistics = sa.text(
        "SELECT attname, n_distinct FROM pg_stats WHERE tablename = 'enhancement'"
    )

    async with engine.begin() as conn:
        for _ in range(2):
            reference_id = await insert_reference(conn)
            for _ in range(3):
                await conn.execute(
                    insert_enhancement,
                    {"id": str(uuid7()), "reference_id": reference_id, "now": now},
                )

    await run_migration(db_at_migration, "3e50ba5f95bc")

    async with engine.begin() as conn:
        # The share has to outlast the next ANALYZE, as autoanalyze will run one
        await conn.execute(sa.text("ANALYZE enhancement (reference_id)"))
        statistics = dict((await conn.execute(planner_statistics)).all())

    assert statistics["reference_id"] == pytest.approx(-0.24)
    assert {"supersedes", "root_id"} <= statistics.keys()

    await run_downgrade(db_at_migration, "4cff7b0c0931")

    async with engine.begin() as conn:
        statistics = dict((await conn.execute(planner_statistics)).all())

    assert statistics["reference_id"] == pytest.approx(-2 / 6)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("migration_id", ["4cff7b0c0931"])
async def test_enhancement_planner_statistics_migration_lock_timeout(
    db_at_migration: str,
) -> None:
    """A migration that cannot lock the table fails instead of waiting."""
    engine = create_async_engine(db_at_migration, future=True)
    lock_enhancement = sa.text("LOCK TABLE enhancement IN SHARE UPDATE EXCLUSIVE MODE")

    async with engine.begin() as blocker:
        await blocker.execute(lock_enhancement)
        with pytest.raises(sa.exc.DBAPIError, match="lock timeout"):
            async with asyncio.timeout(10):
                await run_migration(db_at_migration, "3e50ba5f95bc")

    await run_migration(db_at_migration, "3e50ba5f95bc")

    async with engine.begin() as blocker:
        await blocker.execute(lock_enhancement)
        with pytest.raises(sa.exc.DBAPIError, match="lock timeout"):
            async with asyncio.timeout(10):
                await run_downgrade(db_at_migration, "4cff7b0c0931")

    await engine.dispose()
