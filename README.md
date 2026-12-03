# kd-migrate

Declarative schema migrations for PostgreSQL.

Write your whole schema as plain SQL in a `schema.sql` file. kd-migrate builds that schema in
a scratch database, compares it with your real database, and generates the `ALTER` / `CREATE`
/ `DROP` statements needed to bring the real database in line. Then you choose whether to apply
them or save them to a file.

There are no migration files to write and no version table to maintain: `schema.sql` is
the source of truth.

The comparison is done by [results](https://pypi.org/project/results/).

## Installation

```bash
pip install kd-migrate
# or
uv tool install kd-migrate
```

Requires Python 3.12+.

## Quick start

1. Create an empty **diff database**, which kd-migrate uses as a scratch area:

   ```sql
   CREATE DATABASE myapp_diff;
   ```

   > ⚠️ Every schema in the diff database except `public` is dropped each time kd-migrate
   > runs. Never point `diffdb` at a database that holds data you care about.

2. Write your schema in `schema.sql`, using named schemas rather than `public`:

   ```sql
   CREATE SCHEMA app;

   CREATE TABLE app.customer (
       id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
       name  text NOT NULL,
       email text UNIQUE
   );
   ```

   The `public` schema of the diff database isn't cleared between runs, so objects created
   there would still exist on the next run and `CREATE` would fail.

3. Create a config file, for example `migrate.toml`, next to it:

   ```toml
   host     = "localhost"
   db       = "myapp"
   user     = "postgres"
   password = "secret"
   diffdb   = "myapp_diff"
   ```

4. Run it:

   ```bash
   kd-migrate migrate.toml
   ```

kd-migrate prints the generated SQL and asks what to do:

```
1) Apply migration
2) Write to migration.sql
3) Cancel
```

If the database already matches the schema, it prints `No migration needed.` and exits.

## Configuration

The config file is TOML.

| Key            | Required | Default             | Description                                                    |
|----------------|----------|---------------------|----------------------------------------------------------------|
| `host`         | yes      |                     | Host of the database to migrate (`host` or `host:port`).       |
| `db`           | yes      |                     | Name of the database to migrate.                               |
| `user`         | yes      |                     | User for the database to migrate.                              |
| `password`     | yes      |                     | Password for the database to migrate.                          |
| `diffdb`       | yes      |                     | Name of the scratch database the schema is built in.           |
| `diffhost`     | no       | value of `host`     | Host of the diff database.                                     |
| `diffuser`     | no       | value of `user`     | User for the diff database.                                    |
| `diffpassword` | no       | value of `password` | Password for the diff database.                                |
| `schema_sql`   | no       | `schema.sql`        | Path to the schema file, relative to the config file's folder. |

Keep the config file out of version control if it contains real credentials.

## Splitting the schema across files

`schema.sql` can include other files with psql's `\i` command. Relative paths are resolved
from the folder of the file doing the include, and includes can be nested:

```sql
-- schema.sql
\i schemas/app.sql
\i schemas/billing.sql
```

## Options

```
kd-migrate [-h] [--keep-fk-recreations] env_file
```

- `env_file`: path to the TOML config file.
- `--keep-fk-recreations`: keep every foreign key drop and re-create statement that results
  generates. By default, kd-migrate removes those statements for foreign keys that haven't
  changed and can't be affected by the migration, such as when a column is only added to a
  table. Foreign keys are still recreated when they need to be: the referenced key changed,
  one of the tables is rebuilt, or the type, collation or enum of one of their columns changed.

## Notes

- Review the generated SQL before applying it. Destructive statements such as
  `DROP TABLE` and `DROP COLUMN` are included when the schema calls for them.
- "Write to migration.sql" writes the file to the current working directory.

## License

[MIT](LICENSE)
