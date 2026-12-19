import re
import threading
import uuid
from datetime import UTC, datetime

from codefactory.contracts import ErrorInfo
from codefactory.core import CodeFactoryError, ConfigError, SandboxError, SystemClock, new_id
from codefactory.core.testing import FakeClock

UUID7 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def test_error_carries_code_message_and_retryable() -> None:
    error = SandboxError("docker_unavailable", "Docker is not running. Start Docker Desktop.", retryable=True)
    assert isinstance(error, CodeFactoryError)
    assert (error.code, error.retryable) == ("docker_unavailable", True)
    assert str(error) == "Docker is not running. Start Docker Desktop."
    assert error.to_info() == ErrorInfo(code="docker_unavailable", message=error.message)
    assert ConfigError("c", "m").retryable is False


def test_new_id_is_uuid7() -> None:
    value = new_id()
    assert UUID7.match(value)
    parsed = uuid.UUID(value)
    assert parsed.version == 7
    assert parsed.variant == uuid.RFC_4122


def test_new_id_timestamp_is_now() -> None:
    before = datetime.now(UTC).timestamp() * 1000
    millis = uuid.UUID(new_id()).int >> 80
    after = datetime.now(UTC).timestamp() * 1000
    assert before - 1 <= millis <= after + 1


def test_new_ids_sort_in_creation_order_and_are_unique() -> None:
    ids = [new_id() for _ in range(20_000)]  # many per millisecond
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_new_id_is_unique_across_threads() -> None:
    results: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        made = [new_id() for _ in range(2_000)]
        with lock:
            results.extend(made)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(set(results)) == len(results)


def test_system_clock_is_utc_aware() -> None:
    clock = SystemClock()
    assert clock.now().tzinfo is UTC
    first = clock.monotonic()
    assert clock.monotonic() >= first


def test_fake_clock_moves_only_when_told() -> None:
    clock = FakeClock()
    start, mono = clock.now(), clock.monotonic()
    assert clock.now() == start
    clock.advance(90)
    assert (clock.now() - start).total_seconds() == 90
    assert clock.monotonic() - mono == 90
