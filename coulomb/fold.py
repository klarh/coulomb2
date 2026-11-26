"""Current-state fold: accepted ops for one entity -> ArchiveEntry (design §4, §5).

Pure and order-independent: the result depends only on the *set* of ops.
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
        return (self.op["at"], self.writer, self.op_id)


def fold(ops: list[AcceptedOp]) -> dict | None:
    """Returns {"s": "live", "v", "c", "m", "op"} or {"s": "del", "op", "d"}, or
    None if the entity has no effective state (e.g. only orphan edits)."""
    creates = [o for o in ops if o.op["op"] == "create"]
    deletes = [o for o in ops if o.op["op"] == "delete"]
    edits = [o for o in ops if o.op["op"] == "edit"]
    if deletes:
        d = min(deletes, key=lambda o: o.precedence)
        return {"s": "del", "op": d.op_id, "d": d.op["at"]}
    if not creates:
        return None
    first = min(creates, key=lambda o: o.precedence)
    win = max([first, *edits], key=lambda o: o.precedence)
    return {"s": "live", "v": win.op["v"], "c": first.op["at"], "m": win.op["at"], "op": win.op_id}
