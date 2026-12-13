"""Integrity checking and SQL export driven by the schema registry."""
import json

from app.core.schema import COLLECTIONS, Collection

SQL_TYPES = {"text": "TEXT", "int": "INTEGER", "real": "REAL", "bool": "INTEGER",
             "date": "TEXT", "ts": "TEXT", "json": "TEXT"}


# ------------------------------------------------------------------ checking
def check_integrity(data: dict) -> list[str]:
    """Return human-readable problems: missing required fields, duplicate
    keys, unique-constraint violations and dangling foreign keys."""
    problems = []
    ids = {name: {r.get("id") for r in data[name]}
           for name, c in COLLECTIONS.items() if c.kind == "table"}
    for name, coll in COLLECTIONS.items():
        if coll.kind != "table":
            continue
        records = data[name]
        seen_ids = set()
        for record in records:
            for req in coll.required:
                if record.get(req) in (None, ""):
                    problems.append(f"{name}[{record.get('id')}]: missing required '{req}'")
            if record.get("id") in seen_ids:
                problems.append(f"{name}: duplicate id {record.get('id')}")
            seen_ids.add(record.get("id"))
            for fld, target in coll.fks.items():
                ref_coll, _ = target.split(".")
                value = record.get(fld)
                if value not in (None, "") and value not in ids.get(ref_coll, set()):
                    problems.append(f"{name}[{record.get('id')}].{fld} -> {target}: '{value}' not found")
            for child_field, child in coll.children.items():
                for item in record.get(child_field, []) or []:
                    for fld, target in child.fks.items():
                        ref_coll, _ = target.split(".")
                        value = item.get(fld)
                        if value not in (None, "") and value not in ids.get(ref_coll, set()):
                            problems.append(
                                f"{name}[{record.get('id')}].{child_field}.{fld} -> {target}: '{value}' not found")
        for cols in coll.unique:
            keys = [tuple(r.get(c) for c in cols) for r in records]
            keys = [k for k in keys if all(v not in (None, "") for v in k)]
            if len(keys) != len(set(keys)):
                problems.append(f"{name}: unique constraint {cols} violated")
    return problems


# ----------------------------------------------------------------- exporting
def _q(identifier: str) -> str:
    return f'"{identifier}"'


def _literal(value, ftype: str) -> str:
    if value is None:
        return "NULL"
    if ftype == "bool":
        return "1" if value else "0"
    if ftype in ("int", "real"):
        return str(value)
    if ftype == "json" or isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return "'" + str(value).replace("'", "''") + "'"


def _table_ddl(table: str, fields: dict, pk: list[str], fks: list[tuple], uniques, extra_cols) -> str:
    lines = [f"  {_q(col)} {SQL_TYPES[t]}" for col, t in fields.items()]
    lines += [f"  {_q(col)} {typ}" for col, typ in extra_cols]
    lines.append(f"  PRIMARY KEY ({', '.join(_q(c) for c in pk)})")
    for cols in uniques:
        lines.append(f"  UNIQUE ({', '.join(_q(c) for c in cols)})")
    for col, ref_table, ref_col in fks:
        lines.append(f"  FOREIGN KEY ({_q(col)}) REFERENCES {_q(ref_table)} ({_q(ref_col)})")
    return f"CREATE TABLE {_q(table)} (\n" + ",\n".join(lines) + "\n);"


def _topological(names: list[str]) -> list[str]:
    ordered, visiting, done = [], set(), set()

    def visit(name):
        if name in done:
            return
        if name in visiting:  # circular reference: break the cycle
            return
        visiting.add(name)
        for target in COLLECTIONS[name].fks.values():
            dep = target.split(".")[0]
            if dep != name and dep in names:
                visit(dep)
        visiting.discard(name)
        done.add(name)
        ordered.append(name)

    for name in names:
        visit(name)
    return ordered


def export_sql(data: dict) -> str:
    """Return SQLite/PostgreSQL-compatible DDL plus INSERTs for all data.

    Foreign keys that cannot be ordered (cycles, e.g. appointments <->
    encounters) are emitted as ``DEFERRABLE INITIALLY DEFERRED`` is not
    portable to SQLite, so the script wraps inserts in a transaction with
    ``PRAGMA defer_foreign_keys = ON``; on PostgreSQL drop that pragma and use
    ``SET CONSTRAINTS ALL DEFERRED`` after adding DEFERRABLE.
    """
    tables = [n for n, c in COLLECTIONS.items() if c.kind == "table"]
    ordered = _topological(tables)
    ddl, inserts = [], []
    for name in ordered:
        coll: Collection = COLLECTIONS[name]
        fk_list = [(col, tgt.split(".")[0], tgt.split(".")[1]) for col, tgt in coll.fks.items()]
        ddl.append(_table_ddl(name, coll.fields, ["id"], fk_list, coll.unique, [("extra", "TEXT")]))
        for record in data[name]:
            declared = {k: record.get(k) for k in coll.fields}
            extra = {k: v for k, v in record.items()
                     if k not in coll.fields and k not in coll.children}
            cols = list(coll.fields) + ["extra"]
            values = [_literal(declared[k], coll.fields[k]) for k in coll.fields]
            values.append(_literal(extra or None, "json"))
            inserts.append(f"INSERT INTO {_q(name)} ({', '.join(_q(c) for c in cols)}) "
                           f"VALUES ({', '.join(values)});")
        for child_field, child in coll.children.items():
            child_fields = {"parent_id": "text", "position": "int", **child.fields}
            child_fks = [("parent_id", name, "id")] + [
                (c, t.split(".")[0], t.split(".")[1]) for c, t in child.fks.items()]
            ddl.append(_table_ddl(child.table, child_fields, ["parent_id", "position"],
                                  child_fks, (), [("extra", "TEXT")]))
            for record in data[name]:
                for position, item in enumerate(record.get(child_field, []) or []):
                    row = {"parent_id": record["id"], "position": position,
                           **{k: item.get(k) for k in child.fields}}
                    extra = {k: v for k, v in item.items() if k not in child.fields}
                    cols = list(child_fields) + ["extra"]
                    values = [_literal(row[k], child_fields[k]) for k in child_fields]
                    values.append(_literal(extra or None, "json"))
                    inserts.append(
                        f"INSERT INTO {_q(child.table)} ({', '.join(_q(c) for c in cols)}) "
                        f"VALUES ({', '.join(values)});")
    singletons = [n for n, c in COLLECTIONS.items() if c.kind == "singleton"]
    ddl.append('CREATE TABLE "settings" (\n  "name" TEXT PRIMARY KEY,\n  "value" TEXT\n);')
    for name in singletons:
        inserts.append(f"INSERT INTO \"settings\" (\"name\", \"value\") VALUES "
                       f"({_literal(name, 'text')}, {_literal(data[name], 'json')});")
    header = ("-- Generated by `flask data export-sql`. Loads into SQLite as-is.\n"
              "-- PostgreSQL: replace INTEGER booleans with BOOLEAN and TEXT json with JSONB.\n")
    return (header + "\n\n".join(ddl) + "\n\nBEGIN;\nPRAGMA defer_foreign_keys = ON;\n"
            + "\n".join(inserts) + "\nCOMMIT;\n")
