"""
Tests for the Azure Service Bus broker implementation.

This module contains tests that verify the functionality of the AzureServiceBusBroker,
including initialization, message sending, and delayed message delivery.
"""

import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid7

import pytest
import structlog
from azure.servicebus.aio import (
    AutoLockRenewer,
    ServiceBusClient,
)
from azure.servicebus.amqp import AmqpAnnotatedMessage
from azure.servicebus.exceptions import (
    AutoLockRenewFailed,
    MessageSizeExceededError,
    ServiceBusConnectionError,
)
from taskiq import BrokerMessage
from taskiq.utils import maybe_awaitable

from app.core import azure_service_bus_broker as broker_module
from app.core.azure_service_bus_broker import (
    _COMPRESSION_THRESHOLD_BYTES,
    AzureServiceBusBroker,
)
from app.core.exceptions import MessageBrokerError, MessageTooLargeError


async def get_first_task(broker: AzureServiceBusBroker):
    """
    Get first message from the queue.

    :param broker: async message broker.
    :return: first message from listen method
    """
    async for message in broker.listen():
        return message
    return None


async def kick_tasks(broker: AzureServiceBusBroker, *tasks: tuple[str, str]) -> None:
    """Kick each (task id, priority label) pair, with the task id as its body."""
    for task_id, priority in tasks:
        await broker.kick(
            BrokerMessage(
                task_id=task_id,
                task_name=task_id,
                message=task_id.encode(),
                labels={"priority": priority},
            )
        )


@pytest.mark.asyncio
async def test_startup_with_connection_string():
    """
    Test broker startup with connection string.

    This test verifies that the broker initializes correctly when
    provided with a connection string.
    """
    broker = AzureServiceBusBroker(
        connection_string="Endpoint=sb://test.servicebus.windows.net/"
    )

    with patch.object(
        ServiceBusClient, "from_connection_string", return_value=MagicMock()
    ) as mock_from_conn_str:
        mock_client = mock_from_conn_str.return_value

        await broker.startup()

        mock_from_conn_str.assert_called_once_with(
            "Endpoint=sb://test.servicebus.windows.net/"
        )
        assert broker.service_bus_client is mock_client


@pytest.mark.asyncio
async def test_startup_with_namespace():
    """
    Test broker startup with namespace.

    This test verifies that the broker initializes correctly when
    provided with a namespace and uses default credentials.
    """
    broker = AzureServiceBusBroker(namespace="test-namespace.servicebus.windows.net")

    with (
        patch(
            "app.core.azure_service_bus_broker.DefaultAzureCredential",
            return_value=AsyncMock(),
        ) as mock_cred_class,
        patch(
            "app.core.azure_service_bus_broker.ServiceBusClient", autospec=True
        ) as mock_sb_client_class,
    ):
        mock_credential = mock_cred_class.return_value
        mock_sb_client = mock_sb_client_class.return_value

        await broker.startup()

        mock_sb_client_class.assert_called_once_with(
            fully_qualified_namespace="test-namespace.servicebus.windows.net",
            credential=mock_credential,
        )
        assert broker.credential is mock_credential
        assert broker.service_bus_client is mock_sb_client


@pytest.mark.asyncio
async def test_startup_without_connection_string_or_namespace_raises():
    """
    Startup raises an error when neither connection string nor namespace is provided.

    This test verifies that the broker raises a MessageBrokerError when neither
    connection_string nor namespace parameters are provided.
    """
    broker = AzureServiceBusBroker()

    with pytest.raises(
        MessageBrokerError,
        match="Either connection_string or namespace must be provided",
    ):
        await broker.startup()


@pytest.mark.anyio
async def test_happy_startup(broker: AzureServiceBusBroker) -> None:
    """
    Test that the broker initializes correctly.

    This test checks that the broker's Service Bus client,
    sender and receiver are correctly initialized.

    :param broker: Azure Service Bus broker.
    """
    assert broker.service_bus_client is not None
    assert broker.sender is not None
    assert broker.priority_sender is not None
    assert broker.receiver is not None
    assert broker.priority_receiver is not None
    assert broker.low_priority_sender is not None
    assert broker.low_priority_receiver is not None


@pytest.mark.anyio
async def test_kick_success(
    broker: AzureServiceBusBroker,
) -> None:
    """
    Test that messages are published and read correctly.

    We kick the message and then try to listen to the queue,
    and check that message we got is the same as we sent.

    :param broker: current broker.
    """
    task_id = uuid7().hex
    task_name = uuid7().hex

    sent = BrokerMessage(
        task_id=task_id,
        task_name=task_name,
        message=b"my_msg",
        labels={
            "label1": "val1",
        },
    )

    await broker.kick(sent)

    message = await asyncio.wait_for(get_first_task(broker), timeout=1.0)

    assert message.data == sent.message
    await maybe_awaitable(message.ack())

    # Check that the message has been completed after acknowledgment
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(get_first_task(broker), timeout=1.0)


@pytest.mark.anyio
async def test_delayed_message(
    broker: AzureServiceBusBroker,
) -> None:
    """
    Test that delayed messages are delivered correctly.

    This test sends a message with a delay label,
    waits for the specified delay period and
    checks that the message was delivered to the queue.

    :param broker: current broker.
    """
    broker_msg = BrokerMessage(
        task_id="delayed-task",
        task_name="delayed-name",
        message=b"delayed-message",
        labels={"delay": "2"},
    )

    # Send the delayed message
    await broker.kick(broker_msg)

    # Try to get the message immediately - should not be available yet
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(get_first_task(broker), timeout=0.1)

    # Wait for the delay to pass
    await asyncio.sleep(3)  # Wait a bit longer than the delay

    # Now the message should be available
    message = await asyncio.wait_for(get_first_task(broker), timeout=5.0)

    assert message.data == b"delayed-message"
    await maybe_awaitable(message.ack())


@pytest.mark.anyio
async def test_priority_message_routes_to_priority_sender(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Priority messages go to the priority queue, normal messages to default."""
    assert broker.sender is not None
    assert broker.priority_sender is not None
    assert broker.low_priority_sender is not None
    default_sends: list[AmqpAnnotatedMessage] = []
    priority_sends: list[AmqpAnnotatedMessage] = []
    low_priority_sends: list[AmqpAnnotatedMessage] = []

    async def capture_default(message: AmqpAnnotatedMessage) -> None:
        default_sends.append(message)

    async def capture_priority(message: AmqpAnnotatedMessage) -> None:
        priority_sends.append(message)

    async def capture_low_priority(message: AmqpAnnotatedMessage) -> None:
        low_priority_sends.append(message)

    monkeypatch.setattr(broker.sender, "send_messages", capture_default)
    monkeypatch.setattr(broker.priority_sender, "send_messages", capture_priority)
    monkeypatch.setattr(
        broker.low_priority_sender, "send_messages", capture_low_priority
    )

    await broker.kick(
        BrokerMessage(
            task_id="priority-task",
            task_name="priority-name",
            message=b"priority-message",
            labels={"priority": "5"},
        )
    )
    await broker.kick(
        BrokerMessage(
            task_id="normal-task",
            task_name="normal-name",
            message=b"normal-message",
            labels={"priority": "1"},
        )
    )
    await broker.kick(
        BrokerMessage(
            task_id="low-priority-task",
            task_name="low-priority-name",
            message=b"low-priority-message",
            labels={"priority": "0"},
        )
    )
    await broker.kick(
        BrokerMessage(
            task_id="no-label-task",
            task_name="no-label-name",
            message=b"no-label-message",
            labels={},
        )
    )

    assert len(priority_sends) == 1
    assert len(default_sends) == 2
    assert len(low_priority_sends) == 1


@pytest.mark.anyio
async def test_unknown_priority_warns_and_falls_back_to_default(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unrecognised priority value logs a warning and routes to default."""
    assert broker.sender is not None
    assert broker.priority_sender is not None
    default_sends: list[AmqpAnnotatedMessage] = []
    priority_sends: list[AmqpAnnotatedMessage] = []

    async def capture_default(message: AmqpAnnotatedMessage) -> None:
        default_sends.append(message)

    async def capture_priority(message: AmqpAnnotatedMessage) -> None:
        priority_sends.append(message)

    monkeypatch.setattr(broker.sender, "send_messages", capture_default)
    monkeypatch.setattr(broker.priority_sender, "send_messages", capture_priority)

    with caplog.at_level("WARNING"):
        await broker.kick(
            BrokerMessage(
                task_id="unknown-priority",
                task_name="unknown-priority",
                message=b"oddball",
                labels={"priority": "99"},
            )
        )

        await broker.kick(
            BrokerMessage(
                task_id="unknown-priority-string",
                task_name="unknown-priority-string",
                message=b"oddball",
                labels={"priority": "normal"},
            )
        )

    assert len(default_sends) == 2
    assert len(priority_sends) == 0
    assert any("Unknown priority value" in record.message for record in caplog.records)


@pytest.mark.anyio
async def test_priority_scheduled_message_routes_to_priority_sender(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delayed priority messages must also hit the priority sender."""
    assert broker.sender is not None
    assert broker.priority_sender is not None
    default_schedules: list[AmqpAnnotatedMessage] = []
    priority_schedules: list[AmqpAnnotatedMessage] = []

    async def capture_default(
        message: AmqpAnnotatedMessage,
        scheduled_time: datetime | None = None,  # noqa: ARG001
    ) -> None:
        default_schedules.append(message)

    async def capture_priority(
        message: AmqpAnnotatedMessage,
        scheduled_time: datetime | None = None,  # noqa: ARG001
    ) -> None:
        priority_schedules.append(message)

    monkeypatch.setattr(broker.sender, "schedule_messages", capture_default)
    monkeypatch.setattr(broker.priority_sender, "schedule_messages", capture_priority)

    await broker.kick(
        BrokerMessage(
            task_id="delayed-priority",
            task_name="delayed-priority",
            message=b"hi",
            labels={"priority": "5", "delay": "2"},
        )
    )
    await broker.kick(
        BrokerMessage(
            task_id="delayed-normal",
            task_name="delayed-normal",
            message=b"hi",
            labels={"delay": "2"},
        )
    )

    assert len(priority_schedules) == 1
    assert len(default_schedules) == 1


@pytest.mark.anyio
async def test_listen_drains_priority_before_default(
    broker: AzureServiceBusBroker,
) -> None:
    """Priority messages must yield before any default-queue work."""
    await broker.kick(
        BrokerMessage(
            task_id="normal-1",
            task_name="normal",
            message=b"normal-1",
            labels={},
        )
    )
    await broker.kick(
        BrokerMessage(
            task_id="normal-2",
            task_name="normal",
            message=b"normal-2",
            labels={},
        )
    )
    await broker.kick(
        BrokerMessage(
            task_id="priority-1",
            task_name="priority",
            message=b"priority-1",
            labels={"priority": "5"},
        )
    )

    yielded: list[bytes] = []
    async for ackable in broker.listen():
        yielded.append(ackable.data)
        await maybe_awaitable(ackable.ack())
        if len(yielded) == 3:
            break

    assert yielded[0] == b"priority-1"
    assert set(yielded[1:]) == {b"normal-1", b"normal-2"}


@pytest.mark.anyio
async def test_listen_drains_default_before_low_priority(
    broker: AzureServiceBusBroker,
) -> None:
    """Default-queue messages must yield before any low priority work."""
    await broker.kick(
        BrokerMessage(
            task_id="low-1",
            task_name="low",
            message=b"low-1",
            labels={"priority": "0"},
        )
    )
    await broker.kick(
        BrokerMessage(
            task_id="normal-1",
            task_name="normal",
            message=b"normal-1",
            labels={},
        )
    )
    await broker.kick(
        BrokerMessage(
            task_id="priority-1",
            task_name="priority",
            message=b"priority-1",
            labels={"priority": "5"},
        )
    )

    yielded: list[bytes] = []
    async for ackable in broker.listen():
        yielded.append(ackable.data)
        await maybe_awaitable(ackable.ack())
        if len(yielded) == 3:
            break

    assert yielded == [b"priority-1", b"normal-1", b"low-1"]


@pytest.mark.anyio
async def test_listen_skips_paused_queue(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A paused queue's messages wait while the other queues are still received."""
    monkeypatch.setattr(broker_module.settings, "message_broker_paused_queues", {"low"})
    await kick_tasks(broker, ("low-1", "0"), ("normal-1", "1"), ("priority-1", "5"))

    listener = broker.listen()
    yielded: list[bytes] = []
    for _ in range(2):
        ackable = await anext(listener)
        yielded.append(ackable.data)
        await maybe_awaitable(ackable.ack())
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(anext(listener), timeout=1)
    monkeypatch.setattr(broker_module.settings, "message_broker_paused_queues", set())
    unpaused = await asyncio.wait_for(get_first_task(broker), timeout=5)
    yielded.append(unpaused.data)

    assert yielded == [b"priority-1", b"normal-1", b"low-1"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("paused", "expected_polls"),
    [
        (set(), {"high": [0.1], "normal": [0.1], "low": [0.1]}),
        ({"low"}, {"high": [0.1], "normal": [0.1]}),
        ({"high", "normal", "low"}, {}),
    ],
    ids=["none-paused", "low-paused", "all-paused"],
)
async def test_listen_polls_active_queues_once_then_sleeps_when_idle(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
    paused: set[str],
    expected_polls: dict[str, list[float]],
) -> None:
    """A pass that receives nothing polls each active queue once, then sleeps."""
    receiver_spies = {}
    for name, receiver in (
        ("high", broker.priority_receiver),
        ("normal", broker.receiver),
        ("low", broker.low_priority_receiver),
    ):
        assert receiver is not None
        receiver_spies[name] = AsyncMock(wraps=receiver.receive_messages)
        monkeypatch.setattr(receiver, "receive_messages", receiver_spies[name])
    monkeypatch.setattr(broker_module.settings, "message_broker_queue_max_wait", 0.1)
    monkeypatch.setattr(broker_module.settings, "message_broker_idle_sleep", 5)
    monkeypatch.setattr(broker_module.settings, "message_broker_paused_queues", paused)

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(get_first_task(broker), timeout=1)

    polls = {
        name: [call.kwargs["max_wait_time"] for call in spy.await_args_list]
        for name, spy in receiver_spies.items()
        if spy.await_args_list
    }
    assert polls == expected_polls


@pytest.mark.anyio
async def test_listen_does_not_sleep_after_receiving(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass that yields a message starts the next pass without the idle sleep."""
    monkeypatch.setattr(broker_module.settings, "message_broker_idle_sleep", 5)
    await kick_tasks(broker, ("normal-1", "1"), ("priority-1", "5"))

    listener = broker.listen()
    yielded: list[bytes] = []
    for _ in range(2):
        ackable = await asyncio.wait_for(anext(listener), timeout=2)
        yielded.append(ackable.data)
        await maybe_awaitable(ackable.ack())

    assert yielded == [b"priority-1", b"normal-1"]


@pytest.mark.anyio
async def test_listen_resumes_after_idle_sleep(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A message queued while the listener sleeps is received once the sleep ends."""
    monkeypatch.setattr(broker_module.settings, "message_broker_queue_max_wait", 0.1)
    monkeypatch.setattr(broker_module.settings, "message_broker_idle_sleep", 0.5)
    received = asyncio.create_task(asyncio.wait_for(get_first_task(broker), timeout=2))
    await asyncio.sleep(0.4)
    await kick_tasks(broker, ("normal-1", "1"))

    assert (await received).data == b"normal-1"


@pytest.mark.anyio
async def test_raise_custom_exception_on_oversized_message(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that messages that are too large raise a MessageTooLargeError."""

    async def mock_send_messages(message: AmqpAnnotatedMessage) -> None:  # noqa: ARG001
        raise MessageSizeExceededError(message="message size limit exceeded")

    monkeypatch.setattr(broker.sender, "send_messages", mock_send_messages)

    with pytest.raises(MessageTooLargeError, match="size limit exceeded"):
        await broker.kick(
            BrokerMessage(
                task_id=uuid7().hex,
                task_name=uuid7().hex,
                message=b"A big message we definitely cannot possibly process this",
                labels={
                    "label1": "val1",
                },
            )
        )


@pytest.mark.anyio
async def test_large_message_is_compressed_and_decompressed(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that messages over 200KB are compressed and decompressed."""
    assert broker.sender is not None
    sent_message = None

    original_send_messages = broker.sender.send_messages

    async def capture_send_messages(message: AmqpAnnotatedMessage) -> None:
        nonlocal sent_message
        sent_message = message
        await original_send_messages(message)

    monkeypatch.setattr(broker.sender, "send_messages", capture_send_messages)

    original_body = b"x" * (_COMPRESSION_THRESHOLD_BYTES + 1)

    await broker.kick(
        BrokerMessage(
            task_id="large-task",
            task_name="large-name",
            message=original_body,
            labels={},
        )
    )

    # Confirm the wire body is compressed (smaller than original) and flagged
    assert isinstance(sent_message, AmqpAnnotatedMessage)
    assert sent_message.application_properties.get("compressed") is True
    wire_body = b"".join(sent_message.body)
    assert len(wire_body) < len(original_body)

    # Confirm the received data is transparently decompressed back to the original
    message = await asyncio.wait_for(get_first_task(broker), timeout=1.0)
    assert message.data == original_body
    await maybe_awaitable(message.ack())


@pytest.mark.anyio
async def test_small_message_is_not_compressed(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test that messages at or below 200KB are sent without compression."""
    assert broker.sender is not None
    sent_message = None

    original_send_messages = broker.sender.send_messages

    async def capture_send_messages(message: AmqpAnnotatedMessage) -> None:
        nonlocal sent_message
        sent_message = message
        await original_send_messages(message)

    monkeypatch.setattr(broker.sender, "send_messages", capture_send_messages)

    small_body = b"small"
    await broker.kick(
        BrokerMessage(
            task_id="small-task",
            task_name="small-name",
            message=small_body,
            labels={},
        )
    )

    assert isinstance(sent_message, AmqpAnnotatedMessage)
    assert sent_message.application_properties.get("compressed") is False
    message = await asyncio.wait_for(get_first_task(broker), timeout=1.0)
    assert message.data == small_body
    await maybe_awaitable(message.ack())


@pytest.mark.anyio
@pytest.mark.parametrize("renew_lock", [True, False, None])
async def test_only_renew_lock_when_specified(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
    *,
    renew_lock: bool,
) -> None:
    """
    Test that message lock is renewed only when specified.

    This test sends a message with and without the renew_lock label,
    and checks that the lock renewal behavior is as expected.

    :param broker: current broker.
    """
    mock_lock_renewer = AsyncMock(spec=AutoLockRenewer)
    monkeypatch.setattr(broker, "auto_lock_renewer", mock_lock_renewer)

    msg = BrokerMessage(
        task_id="task-id",
        task_name="task-name",
        message=b"task-message",
        labels={"label": "foo"},
    )
    if renew_lock is not None:
        msg.labels["renew_lock"] = renew_lock

    await broker.kick(msg)
    await asyncio.wait_for(get_first_task(broker), timeout=1.0)
    if renew_lock:
        mock_lock_renewer.register.assert_called_once()
    else:
        mock_lock_renewer.register.assert_not_called()


@pytest.mark.anyio
async def test_message_lifecycle_logs_at_debug(
    broker: AzureServiceBusBroker,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-message broker chatter is half the worker's log volume, so it stays debug."""
    # structlog filters by level before stdlib sees the record, so caplog alone
    # cannot observe debug output from the module's configured logger.
    monkeypatch.setattr(
        "app.core.azure_service_bus_broker.logger",
        structlog.wrap_logger(
            logging.getLogger("app.core.azure_service_bus_broker"),
            wrapper_class=structlog.make_filtering_bound_logger(logging.DEBUG),
        ),
    )
    await broker.kick(
        BrokerMessage(
            task_id="lifecycle-1",
            task_name="normal",
            message=b"hi",
            labels={},
        )
    )

    with caplog.at_level(logging.DEBUG, logger="app.core.azure_service_bus_broker"):
        async for ackable in broker.listen():
            await maybe_awaitable(ackable.ack())
            break

    emitted = [
        record
        for record in caplog.records
        if record.name == "app.core.azure_service_bus_broker"
    ]

    for expected in (
        "Yielding normal priority message",
        "Attempting to complete message",
        "Completing message",
        "Completed message",
    ):
        matching = [record for record in emitted if expected in record.message]
        assert matching, f"{expected} was not logged at all"
        assert all(record.levelno == logging.DEBUG for record in matching)


def _fields(record: logging.LogRecord) -> dict[str, Any]:
    """Return the structlog event dict a record carries as its message."""
    return cast("dict[str, Any]", record.msg)


def _broker_records(
    caplog: pytest.LogCaptureFixture, event: str
) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "app.core.azure_service_bus_broker"
        and isinstance(record.msg, dict)
        and _fields(record)["event"] == event
    ]


async def _lock_renewal_failure_callback(
    broker: AzureServiceBusBroker, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Any]:
    """Receive a lock-renewing message and return its failure callback and message."""
    mock_lock_renewer = AsyncMock(spec=AutoLockRenewer)
    monkeypatch.setattr(broker, "auto_lock_renewer", mock_lock_renewer)
    await broker.kick(
        BrokerMessage(
            task_id="renewing",
            task_name="renewing",
            message=b"hi",
            labels={"renew_lock": True},
        )
    )
    await asyncio.wait_for(get_first_task(broker), timeout=1.0)
    (_receiver, sb_message), kwargs = mock_lock_renewer.register.call_args
    return kwargs["on_lock_renew_failure"], sb_message


@pytest.mark.anyio
async def test_lock_renewal_failure_logs_the_underlying_stack(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The error log's rendered exception has the stack of what actually failed."""
    callback, sb_message = await _lock_renewal_failure_callback(broker, monkeypatch)
    try:
        raise RuntimeError  # noqa: TRY301
    except RuntimeError as exc:
        # Built the way the SDK's renewer builds it: wrapped, never raised.
        failure = AutoLockRenewFailed("Failed to auto-renew lock", error=exc)

    with caplog.at_level(logging.INFO):
        await callback(sb_message, failure)

    [record] = _broker_records(caplog, "Lock renewal failed for message")
    assert record.levelno == logging.ERROR
    rendered = structlog.processors.ExceptionRenderer(
        structlog.tracebacks.ExceptionDictTransformer()
    )(None, "error", dict(_fields(record)))
    [exception] = rendered["exception"]
    assert exception["exc_type"] == "RuntimeError"
    assert exception["frames"]


@pytest.mark.anyio
async def test_lock_expiry_without_an_exception_still_logs_an_error(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The SDK passes no exception when a lock simply expires."""
    callback, sb_message = await _lock_renewal_failure_callback(broker, monkeypatch)

    with caplog.at_level(logging.INFO):
        await callback(sb_message, None)

    [record] = _broker_records(caplog, "Lock renewal failed for message")
    assert record.levelno == logging.ERROR


@pytest.mark.anyio
async def test_receive_connection_error_is_a_warning(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A dropped Service Bus connection is retried, so it doesn't alert."""
    assert broker.priority_receiver is not None
    monkeypatch.setattr(
        broker.priority_receiver,
        "receive_messages",
        AsyncMock(side_effect=ServiceBusConnectionError(message="socket closed")),
    )

    with caplog.at_level(logging.INFO), pytest.raises(TimeoutError):
        await asyncio.wait_for(get_first_task(broker), timeout=0.5)

    records = _broker_records(caplog, "Error receiving messages")
    assert records
    assert all(record.levelno == logging.WARNING for record in records)


@pytest.mark.anyio
@pytest.mark.usefixtures("_span_exporter")
async def test_unexpected_receive_error_is_an_error_with_a_trace(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Any other receive failure alerts, with a trace id to find it by."""
    assert broker.priority_receiver is not None
    monkeypatch.setattr(
        broker.priority_receiver,
        "receive_messages",
        AsyncMock(side_effect=RuntimeError("unexpected")),
    )

    with caplog.at_level(logging.INFO), pytest.raises(TimeoutError):
        await asyncio.wait_for(get_first_task(broker), timeout=0.5)

    records = _broker_records(caplog, "Error receiving messages")
    assert records
    assert all(record.levelno == logging.ERROR for record in records)
    assert all(_fields(record).get("trace_id") for record in records)


async def _listen_until_received(
    broker: AzureServiceBusBroker, receives: int, results: list[object]
) -> None:
    """
    Make the priority receiver return ``results`` in turn, then nothing.

    Listens until it has been asked for ``receives`` batches.
    """
    assert broker.priority_receiver is not None
    remaining = list(results)
    calls = 0
    done = asyncio.Event()

    async def receive_messages(**_kwargs: object) -> list[object]:
        nonlocal calls
        calls += 1
        if calls >= receives:
            done.set()
        result = remaining.pop(0) if remaining else []
        if isinstance(result, Exception):
            raise result
        return result  # type: ignore[return-value]

    broker.priority_receiver.receive_messages = receive_messages  # type: ignore[method-assign,assignment]
    listener = asyncio.create_task(get_first_task(broker))
    try:
        await asyncio.wait_for(done.wait(), timeout=5)
    finally:
        listener.cancel()


@pytest.mark.anyio
@pytest.mark.usefixtures("_span_exporter")
async def test_lasting_connection_failure_alerts_once(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Once connection errors outlast the threshold, one error log reports it."""
    monkeypatch.setattr(broker_module, "_CONNECTION_FAILURE_ALERT_SECONDS", 0)
    exception = ServiceBusConnectionError(message="socket closed")

    with caplog.at_level(logging.INFO):
        await _listen_until_received(broker, 3, [exception, exception, exception])

    [error] = _broker_records(caplog, "Service Bus connection has been failing")
    assert error.levelno == logging.ERROR
    assert _fields(error)["exc_info"] is exception
    assert _fields(error)["trace_id"]
    warnings = _broker_records(caplog, "Error receiving messages")
    assert len(warnings) == 2
    assert all(record.levelno == logging.WARNING for record in warnings)


@pytest.mark.anyio
async def test_connection_failure_alert_resets_after_a_successful_receive(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A new outage after the connection recovers alerts again."""
    monkeypatch.setattr(broker_module, "_CONNECTION_FAILURE_ALERT_SECONDS", 0)
    monkeypatch.setattr(broker_module.settings, "message_broker_idle_sleep", 0)
    exception = ServiceBusConnectionError(message="socket closed")

    with caplog.at_level(logging.INFO):
        await _listen_until_received(broker, 3, [exception, [], exception])

    assert len(_broker_records(caplog, "Service Bus connection has been failing")) == 2


@pytest.mark.anyio
async def test_connection_failure_on_one_queue_alerts_while_another_receives(
    broker: AzureServiceBusBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A healthy queue doesn't hide a failing one, and the log names the queue."""
    monkeypatch.setattr(broker_module.settings, "message_broker_idle_sleep", 0)
    monkeypatch.setattr(broker_module, "_CONNECTION_FAILURE_ALERT_SECONDS", 300)
    # Each failure reads the clock 300 seconds after the last.
    clock = iter(range(0, 10_000, 300))
    monkeypatch.setattr(
        broker_module, "time", SimpleNamespace(monotonic=lambda: next(clock))
    )
    assert broker.priority_receiver is not None
    assert broker.receiver is not None
    monkeypatch.setattr(
        broker.priority_receiver, "receive_messages", AsyncMock(return_value=[])
    )
    failures = 0
    failed_twice = asyncio.Event()

    async def failing_receive(**_kwargs: object) -> list[object]:
        nonlocal failures
        failures += 1
        if failures >= 2:
            failed_twice.set()
        raise ServiceBusConnectionError(message="socket closed")

    monkeypatch.setattr(broker.receiver, "receive_messages", failing_receive)

    with caplog.at_level(logging.INFO):
        listener = asyncio.create_task(get_first_task(broker))
        try:
            await asyncio.wait_for(failed_twice.wait(), timeout=5)
        finally:
            listener.cancel()

    [error] = _broker_records(caplog, "Service Bus connection has been failing")
    assert _fields(error)["priority"] == "normal"
