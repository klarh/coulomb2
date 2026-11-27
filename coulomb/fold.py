"""Current-state fold: accepted ops for one entity -> ArchiveEntry (design §4, §5).

Pure and order-independent: the result depends only on the *set* of ops.

Rule @3 makes the archive entry a sufficient statistic of the ops it covers:

  * precedence is `(at, op_id)` -- both are in the entry (`m`/`d` and `op`), so
    nothing about the ops below a checkpoint is needed to fold new ones on top;
  * the live value is the max-precedence op among *all* creates and edits
    (creates of one entity share its value, so this only matters for the
    timestamp), and `c` is the minimum create time;
  * builders never cover an edit whose entity has no covered create (see
    `Store.advance`), so an entity absent from a covered archive has no covered
    ops at all.

Hence `fold(ops) == fold(ops_above, base=fold(ops_below))` for any split at a
checkpoint frontier: a device can start from a signed checkpoint instead of
history (shallow writers, cold builders).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AcceptedOp:
    op: dict
    writer: bytes
    op_id: bytes

    @property
    def precedence(self):
        return (self.op["at"], self.op_id)


def fold(ops: list[AcceptedOp], base: dict | None = None) -> dict | None:
    """Returns {"s": "live", "v", "c", "m", "op"} or {"s": "del", "op", "d"}, or
    None if the entity has no effective state (e.g. only orphan edits).
    `base`: the entity's entry folded from earlier ops (e.g. from a checkpoint)."""
    dele = (base["d"], base["op"]) if base is not None and base["s"] == "del" else None
    for o in ops:
        if o.op["op"] == "delete" and (dele is None or o.precedence < dele):
            dele = o.precedence
    if dele is not None:
        return {"s": "del", "op": dele[1], "d": dele[0]}
    live = base if base is not None and base["s"] == "live" else None
    created = live["c"] if live else None
    win = (live["m"], live["op"], live["v"]) if live else None
    for o in ops:
        kind = o.op["op"]
        if kind == "create":
            created = o.op["at"] if created is None else min(created, o.op["at"])
        if kind in ("create", "edit") and (win is None or o.precedence > win[:2]):
            win = (o.op["at"], o.op_id, o.op["v"])
    if created is None:
        return None
    return {"s": "live", "v": win[2], "c": created, "m": win[0], "op": win[1]}
