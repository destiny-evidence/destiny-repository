"""
Azure Service Bus Broker for Taskiq.

This module defines a Taskiq Azure Service Bus Broker, which provides an asynchronous
broker implementation for Azure Service Bus, along with utility functions for parsing
values and handling messaging operations.
"""

import asyncio
import gzip
import time
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from azure.identity.aio import DefaultAzureCredential
from azure.servicebus import (
    ServiceBusReceivedMessage,
    ServiceBusReceiveMode,
)
from azure.servicebus.aio import (
    AutoLockRenewer,
    ServiceBusClient,
    ServiceBusReceiver,
    ServiceBusSender,
    ServiceBusSession,
)
from azure.servicebus.amqp import AmqpAnnotatedMessage, AmqpMessageBodyType
from azure.servicebus.exceptions import (
    MessageSizeExceededError,
    ServiceBusConnectionError,
)
from opentelemetry import trace
from pydantic import TypeAdapter
from taskiq import AckableMessage, AsyncBroker, BrokerMessage

from app.core.config import get_settings
from app.core.exceptions import MessageBrokerError, MessageTooLargeError
from app.core.telemetry.attributes import set_span_status
from app.core.telemetry.logger import get_logger
from app.core.telemetry.taskiq import TaskPriority

_T = TypeVar("_T")

settings = get_settings()
logger = get_logger(__name__)
tracer = trace.get_tracer(__name__)

_COMPRESSION_THRESHOLD_BYTES = 200 * 1024
# How long Service Bus connection errors can go on before they alert.
_CONNECTION_FAILURE_ALERT_SECONDS = 300


def _log_receive_error(event: str, exc: Exception, **fields: object) -> None:
    # The receive loop runs outside any task's trace.
    with tracer.start_as_current_span("Receive messages"):
        set_span_status(trace.StatusCode.ERROR, str(exc), exc)
        logger.error(event, exc_info=exc, **fields)


def parse_val(
    parse_func: Callable[[str], _T],
    target: str | None = None,
) -> _T | None:
    """
    Parse string to some value.

    :param parse_func: function to use if value is present.
    :param target: value to parse, defaults to None
    :return: Optional value.
    """
    if target is None:
        return None

    try:
        return parse_func(target)
    except ValueError:
        return None


class AzureServiceBusBroker(AsyncBroker):
    """
    Broker that works with Azure Service Bus.

    See https://taskiq-python.github.io/extending-taskiq/broker.html
    """

    def __init__(  # noqa: PLR0913
        self,
        max_lock_renewal_duration: int = 10800,  # 3 hours
        connection_string: str | None = None,
        namespace: str | None = None,
        queue_name: str = "taskiq",
        priority_queue_name: str = "taskiq-priority",
        low_priority_queue_name: str = "taskiq-low-priority",
    ) -> None:
        """
        Construct a new broker.

        :param connection_string: The connection string for Azure Service Bus.
            If None, the namespace parameter must be provided.
        :param namespace: The fully qualified namespace of the Service Bus.
            Used with DefaultAzureCredential if connection_string is None.
        :param queue_name: queue used to get normal priority incoming messages with.
        :param priority_queue_name: queue used to get high priority incoming
            messages with.
        :param low_priority_queue_name: queue used to get low priority incoming
            messages with.
        """
        super().__init__()

        self.connection_string = connection_string
        self.namespace = namespace
        self._queue_name = queue_name
        self._priority_queue_name = priority_queue_name
        self._low_priority_queue_name = low_priority_queue_name
        self.max_lock_renewal_duration = max_lock_renewal_duration

        self.service_bus_client: ServiceBusClient | None = None
        self.sender: ServiceBusSender | None = None
        self.receiver: ServiceBusReceiver | None = None
        self.priority_sender: ServiceBusSender | None = None
        self.priority_receiver: ServiceBusReceiver | None = None
        self.low_priority_sender: ServiceBusSender | None = None
        self.low_priority_receiver: ServiceBusReceiver | None = None
        self.credential: DefaultAzureCredential | None = None
        self.auto_lock_renewer: AutoLockRenewer | None = None

        self._send_lock = asyncio.Lock()
        self._receive_lock = asyncio.Lock()

    async def startup(self) -> None:
        """Initialize connections and create queues if needed."""
        await super().startup()

        if self.connection_string is not None:
            self.service_bus_client = ServiceBusClient.from_connection_string(
                self.connection_string,
            )
        elif self.namespace is not None:
            self.credential = DefaultAzureCredential()
            self.service_bus_client = ServiceBusClient(
                fully_qualified_namespace=self.namespace,
                credential=self.credential,
            )
        else:
            raise MessageBrokerError(
                detail="Either connection_string or namespace must be provided"
            )

        self.sender = self.service_bus_client.get_queue_sender(
            queue_name=self._queue_name
        )

        self.priority_sender = self.service_bus_client.get_queue_sender(
            queue_name=self._priority_queue_name
        )

        self.low_priority_sender = self.service_bus_client.get_queue_sender(
            queue_name=self._low_priority_queue_name
        )

        if self.is_worker_process:
            self.receiver = self.service_bus_client.get_queue_receiver(
                queue_name=self._queue_name,
                receive_mode=ServiceBusReceiveMode.PEEK_LOCK,
            )

            self.priority_receiver = self.service_bus_client.get_queue_receiver(
                queue_name=self._priority_queue_name,
                receive_mode=ServiceBusReceiveMode.PEEK_LOCK,
            )

            self.low_priority_receiver = self.service_bus_client.get_queue_receiver(
                queue_name=self._low_priority_queue_name,
                receive_mode=ServiceBusReceiveMode.PEEK_LOCK,
            )

            if not self.auto_lock_renewer:
                self.auto_lock_renewer = AutoLockRenewer(
                    max_lock_renewal_duration=self.max_lock_renewal_duration
                )

    async def shutdown(self) -> None:
        """Close all connections on shutdown."""
        await super().shutdown()

        if self.sender:
            await self.sender.close()
        if self.priority_sender:
            await self.priority_sender.close()
        if self.low_priority_sender:
            await self.low_priority_sender.close()
        if self.receiver:
            await self.receiver.close()
        if self.priority_receiver:
            await self.priority_receiver.close()
        if self.low_priority_receiver:
            await self.low_priority_receiver.close()
        if self.service_bus_client:
            await self.service_bus_client.close()
        if self.credential:
            await self.credential.close()

    def _resolve_priority(self, message: BrokerMessage) -> TaskPriority:
        """
        Resolve the ``priority`` label on a broker message to a TaskPriority.

        Unrecognised or unparseable values log a warning and fall back to
        ``TaskPriority.NORMAL``.
        """
        raw_priority = parse_val(str, message.labels.get("priority"))

        if raw_priority is None:
            return TaskPriority.NORMAL

        try:
            return TaskPriority(int(raw_priority))
        except ValueError:
            logger.warning(
                "Unknown priority value, defaulting to NORMAL",
                priority=raw_priority,
                task_id=message.task_id,
            )
            return TaskPriority.NORMAL

    async def kick(self, message: BrokerMessage) -> None:
        """
        Send message to the queue.

        This function constructs a service bus message and sends it with the
        appropriate metadata and routing.

        Messages with TaskPriority.HIGH label are sent to the priority queue,
        and messages with TaskPriority.LOW label to the low priority queue.

        :raises MessageBrokerError:detail= if startup wasn't called.
        :raises MessageTooLargeError:detail= if the message is too large.
        :param message: message to send.
        """
        if (
            self.sender is None
            or self.priority_sender is None
            or self.low_priority_sender is None
            or self.service_bus_client is None
        ):
            raise MessageBrokerError(detail="Please run startup before kicking.")

        priority = self._resolve_priority(message)
        if priority == TaskPriority.NORMAL:
            sender = self.sender
        elif priority > TaskPriority.NORMAL:
            sender = self.priority_sender
        else:
            sender = self.low_priority_sender

        body = message.message
        compressed = False
        if len(body) > _COMPRESSION_THRESHOLD_BYTES:
            body = gzip.compress(body)
            compressed = True

        # Create service bus message
        service_bus_message = AmqpAnnotatedMessage(
            data_body=body,
            properties={
                "message_id": message.task_id,
                "correlation_id": message.task_id,
            },
            application_properties={
                "message_id": message.task_id,
                "renew_lock": str(message.labels.get("renew_lock", False)),
                "compressed": compressed,
            },
        )

        try:
            # Handle delay
            delay = parse_val(int, message.labels.get("delay"))
            logger.debug(
                "Sending message...",
                task_id=message.task_id,
                delay=delay,
                priority=priority,
            )

            if delay is None:
                async with self._send_lock:
                    await sender.send_messages(service_bus_message)
            else:
                # Use Azure's built-in scheduled messages feature
                scheduled_time = datetime.now(UTC) + timedelta(seconds=delay)
                async with self._send_lock:
                    await sender.schedule_messages(service_bus_message, scheduled_time)
        except MessageSizeExceededError as exc:
            raise MessageTooLargeError(detail=exc.message) from exc

    def _build_ackable(
        self,
        sb_message: ServiceBusReceivedMessage,
        receiver: ServiceBusReceiver,
    ) -> AckableMessage:
        """
        Wrap a received Service Bus message as an AckableMessage.

        Captures ``receiver`` in the ack closure so completion and lock
        renewal re-registration target the queue the message was received from.
        """
        if self.auto_lock_renewer is None:
            msg = "auto_lock_renewer must be set on the worker process"
            raise MessageBrokerError(detail=msg)

        async def ack_message(
            sb_message: ServiceBusReceivedMessage = sb_message,
            receiver: ServiceBusReceiver = receiver,
        ) -> None:
            task_id = sb_message.application_properties.get(
                b"message_id",
                sb_message.application_properties.get("message_id"),
            )
            logger.debug("Attempting to complete message", task_id=task_id)
            async with self._receive_lock:
                logger.debug("Completing message", task_id=task_id)
                await receiver.complete_message(sb_message)
                logger.debug("Completed message", task_id=task_id)

        async def lock_renewal_failure_callback(
            sb_message: ServiceBusReceivedMessage | ServiceBusSession,
            exception: Exception | None = None,
        ) -> None:
            logger.error(
                "Lock renewal failed for message",
                task_id=sb_message.application_properties.get(
                    b"message_id",
                    sb_message.application_properties.get("message_id"),
                ),
                # The SDK wraps the failure without raising the wrapper, so only the
                # inner exception has a stack trace.
                exc_info=getattr(exception, "inner_exception", None) or exception,
            )
            logger.info("Attempting to re-register lock renewal")
            if self.auto_lock_renewer is not None:
                self.auto_lock_renewer.register(
                    receiver,
                    sb_message,
                    # Don't try it again if it fails
                    on_lock_renew_failure=None,
                )
                logger.info("Re-registered lock renewal")

        properties = sb_message.application_properties
        if properties and TypeAdapter(bool).validate_python(
            # Try binary then string key
            properties.get(b"renew_lock", properties.get("renew_lock", False))
        ):
            logger.info("Registering message for auto lock renewal")
            self.auto_lock_renewer.register(
                receiver,
                sb_message,
                on_lock_renew_failure=lock_renewal_failure_callback,
            )
            logger.info("Registered message for auto lock renewal")

        body_type = sb_message.body_type
        raw_body = sb_message.body

        if body_type == AmqpMessageBodyType.DATA:
            # Join all byte chunks together
            data = b"".join(raw_body)
        else:
            logger.warning(
                "Unsupported body type, defaulting to string encoding",
                body_type=body_type,
            )
            data = str(raw_body).encode("utf-8")

        if TypeAdapter(bool).validate_python(
            properties.get(b"compressed", properties.get("compressed", False))
            if properties
            else False
        ):
            data = gzip.decompress(data)

        return AckableMessage(data=data, ack=ack_message)

    async def listen(self) -> AsyncGenerator[AckableMessage, None]:
        """
        Listen on the priority, default and low priority queues in that order.

        Each iteration polls each queue with the same short wait, and sleeps
        if none of them returned messages.

        If messages are received from a queue, restart the iteration so that
        every higher priority queue is fully consumed before polling a lower
        priority queue. Queues in ``message_broker_paused_queues`` are skipped.

        :yields: parsed broker message.
        :raises MessageBrokerError:detail= if startup wasn't called.
        """
        if (
            self.receiver is None
            or self.priority_receiver is None
            or self.low_priority_receiver is None
            or self.auto_lock_renewer is None
        ):
            raise MessageBrokerError(detail="Call startup before starting listening.")

        queues = tuple(
            (receiver, priority)
            for receiver, priority in (
                (self.priority_receiver, "high"),
                (self.receiver, "normal"),
                (self.low_priority_receiver, "low"),
            )
            if priority not in settings.message_broker_paused_queues
        )
        if settings.message_broker_paused_queues:
            logger.warning(
                "Task queues paused",
                paused=sorted(settings.message_broker_paused_queues),
            )

        connection_failing_since: dict[str, float] = {}
        connection_failure_reported: set[str] = set()
        while True:
            try:
                for receiver, priority in queues:
                    async with self._receive_lock:
                        batch = await receiver.receive_messages(
                            max_wait_time=settings.message_broker_queue_max_wait
                        )
                    connection_failing_since.pop(priority, None)
                    connection_failure_reported.discard(priority)
                    for sb_message in batch:
                        logger.debug("Yielding %s priority message", priority)
                        yield self._build_ackable(sb_message, receiver)
                    if batch:
                        # Restart from the highest priority queue
                        break
                else:
                    await asyncio.sleep(settings.message_broker_idle_sleep)
            except ServiceBusConnectionError as exc:
                now = time.monotonic()
                failing_seconds = now - connection_failing_since.setdefault(
                    priority, now
                )
                if (
                    priority not in connection_failure_reported
                    and failing_seconds >= _CONNECTION_FAILURE_ALERT_SECONDS
                ):
                    connection_failure_reported.add(priority)
                    _log_receive_error(
                        "Service Bus connection has been failing",
                        exc,
                        priority=priority,
                        failing_seconds=round(failing_seconds),
                    )
                else:
                    # Dropped connections usually recover on the next receive.
                    logger.warning(
                        "Error receiving messages", priority=priority, exc_info=True
                    )
                await asyncio.sleep(1)
            except Exception as exc:  # noqa: BLE001
                _log_receive_error("Error receiving messages", exc, priority=priority)
                await asyncio.sleep(1)
