"""Utilities for exercising the unit of work in tests."""

from app.persistence.uow import AsyncUnitOfWorkBase


class FakeUnitOfWork(AsyncUnitOfWorkBase):
    """A unit of work with nothing to roll back or commit."""

    async def rollback(self) -> None:
        """Do nothing."""

    async def commit(self) -> None:
        """Do nothing."""
