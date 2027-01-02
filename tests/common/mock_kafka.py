#  Project:   scalo
#  File:      tests/common/mock_kafka.py
#  Purpose:   librdkafka's own mock broker, reached through ctypes
#  Language:  Python
#
#  License:   Apache-2.0
#  Copyright: (c) 2026 HYPERI PTY LIMITED

"""A Kafka broker from the librdkafka that confluent-kafka ships, with errors to order.

The Python client can start the mock cluster, but can't make it answer with an error.
"""

import array
import contextlib
import ctypes
from collections.abc import Generator
from pathlib import Path

import confluent_kafka

PRODUCE = 0
INIT_PRODUCER_ID = 22

CLUSTER_AUTHORIZATION_FAILED = 31
OUT_OF_ORDER_SEQUENCE_NUMBER = 45

_PRODUCER = 0


def _librdkafka() -> ctypes.CDLL:
    package = Path(confluent_kafka.__file__).parent
    bundled = [*package.parent.glob("confluent_kafka.libs/librdkafka*"), *package.glob(".dylibs/librdkafka*")]
    assert len(bundled) == 1, f"confluent-kafka ships one librdkafka, found {bundled}"
    return ctypes.CDLL(str(bundled[0]))


class MockKafka:
    """One running mock broker."""

    def __init__(self, lib: ctypes.CDLL, cluster: int) -> None:
        self._lib = lib
        self._cluster = ctypes.c_void_p(cluster)
        lib.rd_kafka_mock_cluster_bootstraps.restype = ctypes.c_char_p
        self.servers: str = lib.rd_kafka_mock_cluster_bootstraps(self._cluster).decode()

    def create_topic(self, name: str) -> None:
        """Create a topic of one partition."""
        error = self._lib.rd_kafka_mock_topic_create(self._cluster, name.encode(), 1, 1)
        assert error == 0

    def answer_with(self, request: int, *errors: int) -> None:
        """Answer the next requests of one kind with ``errors``, one each."""
        # Collecting a ctypes array type while confluent-kafka raises would lose its error.
        codes = array.array("i", errors)
        self._lib.rd_kafka_mock_push_request_errors_array(
            self._cluster,
            ctypes.c_int16(request),
            ctypes.c_size_t(len(errors)),
            ctypes.c_void_p(codes.buffer_info()[0]),
        )

    def answer_after(self, request: int, *answers: tuple[int, int]) -> None:
        """Answer the next requests of one kind with each (error, milliseconds to wait), where error 0 is none."""
        pairs = [ctypes.c_int(number) for answer in answers for number in answer]
        push = self._lib.rd_kafka_mock_broker_push_request_error_rtts
        push.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_int16, ctypes.c_size_t]
        error = push(self._cluster, 1, request, len(answers), *pairs)
        assert error == 0


@contextlib.contextmanager
def mock_kafka() -> Generator[MockKafka]:
    """Run a mock cluster of one broker."""
    lib = _librdkafka()
    for name in ("rd_kafka_conf_new", "rd_kafka_new", "rd_kafka_mock_cluster_new"):
        getattr(lib, name).restype = ctypes.c_void_p
    conf = ctypes.c_void_p(lib.rd_kafka_conf_new())
    lib.rd_kafka_conf_set_log_cb(conf, None)
    why = ctypes.create_string_buffer(512)
    owner = lib.rd_kafka_new(_PRODUCER, conf, why, ctypes.c_size_t(len(why)))
    assert owner, why.value
    try:
        cluster = lib.rd_kafka_mock_cluster_new(ctypes.c_void_p(owner), 1)
        assert cluster, "no mock cluster"
        try:
            yield MockKafka(lib, cluster)
        finally:
            lib.rd_kafka_mock_cluster_destroy(ctypes.c_void_p(cluster))
    finally:
        lib.rd_kafka_destroy(ctypes.c_void_p(owner))
