"""Indexing profiles as scheduling policies over the existing work ledger.

A profile changes which background work is eligible and how the durable
fairness slots mix it. It never changes mapping confidence, language filters,
publication rules or provider/canonical rate limits.
"""

from dataclasses import dataclass, replace

INDEXING_PROFILES = ("lightweight", "balanced", "complete")

# Existing worker behavior: explicit demand first, targeted feed work, due
# detail work, and a reserved slice for retries/older inventory.
_LEGACY_SIGNAL_PLAN = (
    ("targeted", "new", "history"),
    ("targeted", "new", "history"),
    ("new", "targeted", "history"),
    ("new", "targeted", "history"),
    ("history", "new", "targeted"),
)

# Existing canonical rotation: two first-pass slots, then new due work, retries
# and maintenance/older refresh. ORDER BY keeps first-pass/missing work
# prioritized without starving retries or refresh across slots and restarts.
_LEGACY_CANONICAL_PRIORITIES = (
    "m.checked_at IS NULL",
    "m.checked_at IS NULL",
    "m.next_due=0 AND m.checked_at IS NOT NULL",
    "m.failures>0",
    "m.checked_at IS NOT NULL AND m.next_due>0 AND m.failures=0",
)


@dataclass(frozen=True)
class IndexingPolicy:
    name: str
    signal_background: bool = True
    targeted_background: bool = True
    unchecked_background: bool = True
    batch_bootstrap: bool = True
    deferred_background: bool = True
    # Complete also treats deferred unchecked descendants as eligible before
    # history slots so a continuous history queue cannot pin them forever.
    deferred_in_new: bool = False
    # Share of the hourly provider budget reserved for reconciliation work.
    # This only subdivides the configured limit; it never raises it.
    reconciliation_divisor: int = 5
    signal_plan: tuple[tuple[str, ...], ...] = _LEGACY_SIGNAL_PLAN
    canonical_unchecked_background: bool = True
    canonical_priorities: tuple[str, ...] = _LEGACY_CANONICAL_PRIORITIES
    canonical_order: str = ""
    recent_requests: bool = False

    def signal_choices(self, slot: int) -> tuple[str, ...]:
        return self.signal_plan[slot % len(self.signal_plan)]

    def canonical_priority(self, slot: int) -> str:
        return self.canonical_priorities[slot % len(self.canonical_priorities)]

    def canonical_slot_count(self) -> int:
        return len(self.canonical_priorities)


LEGACY = IndexingPolicy("legacy")

# Current behavior is the balanced default: explicit requests win, recent feed
# work is targeted, new details fill the queue and refreshes stay bounded.
BALANCED = replace(LEGACY, name="balanced", recent_requests=True)

# Inventory is discovered, but details and mappings wait for demand. Required
# retries and bounded maintenance of already prepared pages still run.
LIGHTWEIGHT = IndexingPolicy(
    "lightweight",
    signal_background=False,
    targeted_background=False,
    unchecked_background=False,
    batch_bootstrap=False,
    deferred_background=False,
    signal_plan=(("targeted", "new", "history"),) * 5,
    canonical_unchecked_background=False,
)

# Pursue every eligible category in fair slices: more first-pass canonical
# coverage, deferred descendants before history when due work is exhausted,
# and a larger (still fractional) slice of the existing hourly budget for
# older-inventory reconciliation.
COMPLETE = IndexingPolicy(
    "complete",
    deferred_in_new=True,
    recent_requests=True,
    reconciliation_divisor=2,
    canonical_priorities=(
        "m.checked_at IS NULL",
        "m.checked_at IS NULL",
        "m.checked_at IS NULL",
        "m.failures>0",
        "m.next_due=0 AND m.checked_at IS NOT NULL",
        "m.checked_at IS NULL",
        "m.checked_at IS NULL",
        "m.checked_at IS NULL",
        "m.failures>0",
        "m.checked_at IS NOT NULL AND m.next_due>0 AND m.failures=0",
    ),
    canonical_order=",CASE WHEN m.checked_at IS NULL THEN 0 ELSE 1 END",
)

_BY_NAME = {
    "lightweight": LIGHTWEIGHT,
    "balanced": BALANCED,
    "complete": COMPLETE,
}


def policy_for(name: str | None = None) -> IndexingPolicy:
    if name is None or name == "legacy":
        return LEGACY
    try:
        return _BY_NAME[name]
    except KeyError:
        raise ValueError("unknown indexing profile") from None
