# Project:   scalo
# File:      deployment/memory_profile.py
# Purpose:   The memory block of the deployment contract, as bench-memory measures it
# Language:  Python
#
# License:   Apache-2.0
# Copyright: (c) 2026 HYPERI PTY LIMITED

"""The memory a service holds under the standard load, scalo-rs's ``scalo::deployment::MemoryProfile``.

``<app> bench-memory`` runs the service under a fixed synthetic load, samples
its memory over a fixed window and writes a :class:`MemoryProfile` as JSON.
``<app> generate-artefacts --memory-profile <file>`` puts it in the contract as
``DeploymentContract.memory``, which is the only way figures get there.
"""

from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

_U32_MAX = 2**32 - 1
"""The largest value scalo-rs reads into a ``u32`` field."""

_U64_MAX = 2**64 - 1
"""The largest value scalo-rs reads into a ``u64`` field."""

MEMORY_LIMIT_HEADROOM_PERCENT = 25
"""Percent :meth:`MemoryProfile.limit_bytes` adds to ``max_bytes``, because a bench window samples the peak but never bounds it."""


class MemoryReading(StrEnum):
    """What a memory sample reads, the source the memory guard reads by default."""

    CGROUP_V2 = "cgroup-v2"
    """The cgroup v2 working set, ``memory.current`` less ``inactive_file``, which is what kubelet evicts on."""

    CGROUP_V1 = "cgroup-v1"
    """The cgroup v1 working set, ``memory.usage_in_bytes`` less ``total_inactive_file``."""

    PROC_STATUS = "proc-status"
    """The process's ``VmRSS`` from ``/proc/self/status``, on a Linux host with no cgroup memory controller of its own."""

    WORKING_SET = "working-set"
    """The process's working set on Windows."""

    TASK_INFO = "task-info"
    """The process's resident size on macOS."""


class BenchLoad(BaseModel):
    """The synthetic load ``bench-memory`` offers the pipeline."""

    model_config = ConfigDict(extra="forbid")

    records_per_second: int = Field(ge=0, le=_U64_MAX)
    """JSON records a second offered to the pipeline's source, across all producers."""

    record_bytes: int = Field(ge=0, le=_U64_MAX)
    """Bytes in each record."""

    sources: int = Field(ge=0, le=_U32_MAX)
    """Producers feeding the source at once, each offering an even share of the rate."""


class MemoryProfile(BaseModel):
    """Memory a service held over one ``bench-memory`` run, and the load it ran under.

    The scalo-service chart takes its memory request from ``avg_bytes`` and its
    limit from :meth:`limit_bytes`, below the contract's ``resources`` and the
    deployment's values. Construction rejects a zero figure, and min, average
    and max bytes that do not rise in that order, as scalo-rs's ``validate()``
    does.
    """

    model_config = ConfigDict(extra="forbid")

    min_bytes: int = Field(ge=0, le=_U64_MAX)
    """Lowest sample over the window, in bytes."""

    avg_bytes: int = Field(ge=0, le=_U64_MAX)
    """Mean of the samples, in bytes."""

    max_bytes: int = Field(ge=0, le=_U64_MAX)
    """Highest sample, in bytes."""

    load: BenchLoad
    """The load offered while the samples were taken."""

    sustained_records_per_second: int | None = Field(
        default=None, ge=0, le=_U64_MAX, exclude_if=lambda value: value is None
    )
    """Records a second the pipeline took from the source over the window, absent from a profile older than scalo-rs 2.14.70.

    A run more than the bench's margin behind ``load.records_per_second`` writes
    no profile.
    """

    warmup_seconds: int = Field(ge=0, le=_U32_MAX)
    """Seconds the load ran before the first sample."""

    window_seconds: int = Field(ge=0, le=_U32_MAX)
    """Seconds the samples span."""

    samples: int = Field(ge=0, le=_U32_MAX)
    """How many samples the figures come from."""

    reading: MemoryReading
    """What each sample read."""

    process_rss_bytes: int | None = Field(default=None, ge=0, le=_U64_MAX, exclude_if=lambda value: value is None)
    """Highest resident size of the bench process alone, absent from a profile older than scalo-rs 2.14.70.

    A cgroup ``reading`` counts every process in the cgroup, so this shows how
    much of ``max_bytes`` was the service.
    """

    def limit_bytes(self) -> int:
        """Return the memory limit the profile implies, ``max_bytes`` plus :data:`MEMORY_LIMIT_HEADROOM_PERCENT` rounded up."""
        # Saturates where scalo-rs's u64 arithmetic does, so both give one figure for any profile.
        scaled = min(_U64_MAX, self.max_bytes * MEMORY_LIMIT_HEADROOM_PERCENT)
        return min(_U64_MAX, self.max_bytes + -(-scaled // 100))

    @model_validator(mode="after")
    def _a_bench_run_writes_it(self) -> Self:
        """Refuse a zero figure, then min, average and max bytes that do not rise in that order, naming the field."""
        figures = (
            ("min_bytes", self.min_bytes),
            ("window_seconds", self.window_seconds),
            ("samples", self.samples),
            ("load.records_per_second", self.load.records_per_second),
            ("load.record_bytes", self.load.record_bytes),
            ("load.sources", self.load.sources),
            ("sustained_records_per_second", self.sustained_records_per_second),
            ("process_rss_bytes", self.process_rss_bytes),
        )
        if (zero := next((name for name, value in figures if value == 0), None)) is not None:
            raise ValueError(f"memory.{zero}: is 0, and a bench run never writes 0 there")
        if self.avg_bytes < self.min_bytes or self.max_bytes < self.avg_bytes:
            raise ValueError(
                f"memory.avg_bytes: min {self.min_bytes}, avg {self.avg_bytes} and max {self.max_bytes} "
                "must rise in that order"
            )
        return self


__all__ = ["MEMORY_LIMIT_HEADROOM_PERCENT", "BenchLoad", "MemoryProfile", "MemoryReading"]
