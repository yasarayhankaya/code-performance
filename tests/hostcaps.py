"""Host-capability probes for skip markers shared across test modules.

Some tests pin behavior that only exists where the host grants a capability —
the same reality the production code handles with graceful degradation. On a host
without the capability those behaviors *cannot occur*, so the tests skip with the reason
named, exactly as the affinity/Docker/toolchain-gated tests already do. A skip here is
not lost coverage: the degraded-path behavior has its own deterministic tests
(``test_process_tree_visibility.py``), which run everywhere.
"""

from __future__ import annotations

import psutil
import pytest


def child_enumeration_permitted() -> bool:
    """Whether this host lets us enumerate a process's children at all.

    The probe is the exact call the sampler makes (``psutil.Process.children``);
    hardened kernels and sandbox policies deny it as policy, which the server
    reports as ``children_access_denied`` rather than publishing wrapper-only
    numbers. Tests asserting *visible-tree* behavior cannot pass there.
    """
    try:
        psutil.Process().children()
    except (psutil.AccessDenied, PermissionError):
        return False
    return True


requires_child_enumeration = pytest.mark.skipif(
    not child_enumeration_permitted(),
    reason=(
        "host denies process-tree child enumeration (hardened kernel/sandbox); "
        "the visible-tree behavior under test cannot occur here — the denial "
        "path itself is covered by test_process_tree_visibility.py"
    ),
)
