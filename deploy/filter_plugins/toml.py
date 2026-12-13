"""A `to_toml` filter for the flat, one-level tables coulomb-serve's
config file uses (see coulomb.serve.CONFIG): strings, booleans, numbers
and lists of those, at the top or in [tables]. Keys whose value is None
or "" are left out, so a var can switch a setting off."""


def _value(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_value(x) for x in v) + "]"
    s = str(v)
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def _skip(v):
    return v is None or v == ""


def to_toml(doc):
    lines, tables = [], []
    for k, v in doc.items():
        if isinstance(v, dict):
            tables.append((k, v))
        elif not _skip(v):
            lines.append(f"{k} = {_value(v)}")
    for name, items in tables:
        body = [f"{k} = {_value(v)}" for k, v in items.items() if not _skip(v)]
        if body:
            lines += ["", f"[{name}]", *body]
    return "\n".join(lines) + "\n"


class FilterModule:
    def filters(self):
        return {"to_toml": to_toml}
