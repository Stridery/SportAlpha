"""Single unified clock for the whole process.

Both venue clients run in ONE event loop in ONE process, so every event is
stamped by the same wall clock (`recv_ts`) — that is what makes cross-venue
lead-lag measurable. `mono_ns` gives a strictly monotonic ordering key that is
immune to wall-clock adjustments.
"""
import time


def stamp() -> tuple[float, int]:
    """Return (wall_epoch_seconds, monotonic_ns) captured as close together as possible."""
    return time.time(), time.perf_counter_ns()
