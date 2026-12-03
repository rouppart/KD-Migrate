import argparse
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import psycopg
import results
from psycopg import sql
from results.dbdiff import Migration
from results.dbdiff.changes import Changes
from results.dbdiff.statements import Statements
from results.dbdiff.util import differences


@dataclass(frozen=True)
class Config:
    host: str
    db: str
    user: str
    password: str
    diffhost: str
    diffdb: str
    diffuser: str
    diffpassword: str
    schema_sql: Path


def load_config(env_file: Path) -> Config:
    if not env_file.is_file():
        raise FileNotFoundError(f"Env file not found: {env_file}")

    data = tomllib.loads(env_file.read_text(encoding="utf-8"))

    required_keys = ["host", "db", "user", "password", "diffdb"]
    missing_keys = [key for key in required_keys if not data.get(key)]

    if missing_keys:
        missing = ", ".join(missing_keys)
        raise ValueError(f"Missing required env key(s): {missing}")

    return Config(
        host=data["host"],
        db=data["db"],
        user=data["user"],
        password=data["password"],
        diffhost=data.get("diffhost", data["host"]),
        diffdb=data["diffdb"],
        diffuser=data.get("diffuser", data["user"]),
        diffpassword=data.get("diffpassword", data["password"]),
        schema_sql=resolve_relative_path(env_file, data.get("schema_sql", "schema.sql")),
    )


def resolve_relative_path(env_file: Path, value: str) -> Path:
    path = Path(value)

    if path.is_absolute():
        return path

    return env_file.parent / path


def database_url(host: str, user: str, password: str, database_name: str) -> str:
    return f"postgresql://{quote(user)}:{quote(password)}@{host}/{quote(database_name)}"


def source_url(config: Config) -> str:
    return database_url(config.host, config.user, config.password, config.db)


def diff_url(config: Config) -> str:
    return database_url(config.diffhost, config.diffuser, config.diffpassword, config.diffdb)


def execute_sql(connection_url: str, sql: str) -> None:
    with psycopg.connect(connection_url, autocommit=True) as connection:
        connection.execute(sql)  # ty:ignore[no-matching-overload]


def drop_all_schemas(config: Config) -> None:
    with psycopg.connect(diff_url(config), autocommit=True) as connection:
        schema_names = connection.execute(
            """
            SELECT nspname
            FROM pg_namespace
            WHERE nspname <> 'public' AND nspname <> 'information_schema' AND nspname NOT LIKE 'pg_%'
            """
        ).fetchall()

        if not schema_names:
            return

        drop_sql = sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
            sql.SQL(", ").join(sql.Identifier(schema_name) for (schema_name,) in schema_names)
        )
        connection.execute(drop_sql)


def build_diff_database(config: Config) -> None:
    if not config.schema_sql.is_file():
        raise FileNotFoundError(f"Schema SQL file not found: {config.schema_sql}")

    schema_sql = load_sql_file(config.schema_sql)
    execute_sql(diff_url(config), schema_sql)


def load_sql_file(path: Path, seen: set[Path] | None = None) -> str:
    path = path.resolve()
    seen = seen or set()

    if path in seen:
        raise ValueError(f"Recursive SQL include detected: {path}")

    if not path.is_file():
        raise FileNotFoundError(f"SQL file not found: {path}")

    seen.add(path)
    output: list[str] = []

    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()

        if stripped.startswith(r"\i "):
            include_path = Path(stripped[2:].strip())

            if not include_path.is_absolute():
                include_path = path.parent / include_path

            output.append(load_sql_file(include_path, seen))
            continue

        output.append(line)

    seen.remove(path)

    return "\n".join(output) + "\n"


def generate_migration_script(config: Config, keep_fk_recreations: bool) -> str:
    source_db = results.db(source_url(config))
    target_db = results.db(diff_url(config))

    # Same steps as results' schemadiff_as_statements, but keeping the Migration
    # around so its inspected schemas can be used to filter the statements
    migration = Migration(source_db, target_db)
    migration.set_safety(False)
    migration.add_all_changes_ordered()
    statements = migration.statements

    if not keep_fk_recreations:
        redundant = redundant_fk_statements(migration.changes)
        statements = Statements(s for s in statements if s not in redundant)

    return statements.sql


def redundant_fk_statements(changes: Changes) -> set[str]:
    """
    Since results 2.0.1789346060, every unchanged foreign key on or referencing a
    modified table is dropped and recreated, even when the table change cannot affect it
    (e.g. adding a column). Return the drop/add/validate statements of those foreign
    keys, except when a recreation is actually needed: the referenced key changed, either
    table is rebuilt, or the type/collation/enum of one of the foreign key columns changed.
    """
    i_from = changes.i_from
    i_target = changes.i_target

    _, _, modified_tables, _ = differences(i_from.tables, i_target.tables)
    rebuilt_tables = {
        key
        for key, table in modified_tables.items()
        if not table.is_alterable or table.is_partitioned != i_from.tables[key].is_partitioned
    }

    key_changed_tables = set(rebuilt_tables)
    _, removed_constraints, modified_constraints, _ = differences(
        i_from.constraints, i_target.constraints
    )
    for constraint in (*removed_constraints.values(), *modified_constraints.values()):
        if constraint.constraint_type in ("PRIMARY KEY", "UNIQUE"):
            key_changed_tables.add(constraint.quoted_full_table_name)
    _, removed_indexes, modified_indexes, _ = differences(i_from.indexes, i_target.indexes)
    for index in (*removed_indexes.values(), *modified_indexes.values()):
        if index.is_unique:
            key_changed_tables.add(index.quoted_full_table_name)

    def columns_changed(table_name: str, column_names: list[str]) -> bool:
        # Only changes to a column's type, collation or enum can affect a foreign key.
        # Nullability, default, comment, identity, etc. changes don't need a recreation.
        if table_name not in modified_tables:
            return False

        from_columns = i_from.tables[table_name].columns
        target_columns = i_target.tables[table_name].columns

        for name in column_names:
            before = from_columns.get(name)
            after = target_columns.get(name)

            if before is None or after is None:
                return True

            if (
                before.dbtypestr != after.dbtypestr
                or before.collation != after.collation
                or before.enum != after.enum
            ):
                return True

        return False

    _, _, _, unmodified_constraints = differences(i_from.constraints, i_target.constraints)
    redundant: set[str] = set()

    for key, fk in unmodified_constraints.items():
        if fk.constraint_type != "FOREIGN KEY":
            continue

        table = fk.quoted_full_table_name
        foreign_table = fk.quoted_full_foreign_table_name

        if table in key_changed_tables or foreign_table in key_changed_tables:
            continue

        if columns_changed(table, fk.fk_columns_local) or columns_changed(
            foreign_table, fk.fk_columns_foreign
        ):
            continue

        redundant.add(i_from.constraints[key].drop_statement)
        redundant.update(fk.safer_create_statements)

    return redundant


def ask_choice() -> str:
    choices = {
        "1": "apply",
        "2": "write",
        "3": "cancel",
    }

    while True:
        print("1) Apply migration")
        print("2) Write to migration.sql")
        print("3) Cancel")

        choice = input("#? ").strip()

        if choice in choices:
            return choices[choice]

        print("Invalid choice.")


def run(config: Config, keep_fk_recreations: bool) -> int:
    print("Clearing diff database")
    drop_all_schemas(config)

    print("Building diff database")
    build_diff_database(config)

    print()
    print("Comparing")
    print()

    migration_script = generate_migration_script(config, keep_fk_recreations)

    if not migration_script.strip():
        print("No migration needed.")
        return 0

    print(migration_script)

    print()
    print("Migration script generated. What would you like to do?")

    choice = ask_choice()

    if choice == "apply":
        execute_sql(source_url(config), migration_script)
        print("Migration applied.")
        return 0

    if choice == "write":
        migration_output = Path("migration.sql")
        migration_output.write_text(f"{migration_script}\n", encoding="utf-8")
        print(f"Migration written to {migration_output}.")
        return 0

    print("Canceled.")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate and optionally apply a database migration."
    )
    parser.add_argument("env_file", type=Path, help="Path to a TOML env file.")
    parser.add_argument(
        "--keep-fk-recreations",
        action="store_true",
        help="Keep the drop/add of unchanged foreign keys on modified tables.",
    )

    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)

    try:
        config = load_config(args.env_file.resolve())
        return run(config, args.keep_fk_recreations)
    except Exception as error:  # noqa: BLE001 - top-level CLI guard
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
