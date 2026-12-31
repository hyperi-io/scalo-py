#  Project:      scalo
#  File:         src/scalo/scaling/__init__.py
#  Purpose:      Scaling pressure module for KEDA autoscaling
#  Language:     Python
#
#  License:      Apache-2.0
#  Copyright:    (c) 2026 HYPERI PTY LIMITED

"""Scaling pressure calculator for KEDA autoscaling.

Calculates a composite 0-100 pressure score from weighted component
saturations, gated in the order scalo-rs's ``crates/scalo/src/sub/scaling/pressure.rs`` uses.

Quick start::

    from scalo.scaling import ScalingPressure, ScalingPressureConfig

    sp = ScalingPressure()
    sp.set_component("memory", 0.6)
    sp.set_component("queue", 0.8)
    sp.set_memory(used_bytes=512_000_000, limit_bytes=1_073_741_824)

    pressure = sp.calculate()  # 0-100 composite score
    snap = sp.snapshot()       # Frozen point-in-time state
"""

from .pressure import PressureSnapshot, ScalingPressure, ScalingPressureConfig

__all__ = [
    "PressureSnapshot",
    "ScalingPressure",
    "ScalingPressureConfig",
]
