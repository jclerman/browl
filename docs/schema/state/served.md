# served

## Description

The load whose ontology the site serves (P-86; browl.jobs.ServedLoad), at most one row, kept apart from the latest job's: it's replaced as a load becomes ready, and deleted as one that may stop the serving starts its loading stage. No row if there's none to serve. Times are ISO 8601 with a time zone.

<details>
<summary><strong>Table Definition</strong></summary>

```sql
CREATE TABLE served (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        generation INTEGER NOT NULL,
        started_at TEXT NOT NULL,
        ready_at TEXT NOT NULL,
        usable INTEGER NOT NULL,
        reasoner TEXT NOT NULL,
        upload_name TEXT,
        upload_syntax TEXT,
        upload_bytes INTEGER,
        imports TEXT NOT NULL,
        triples INTEGER,
        prefixes TEXT NOT NULL,
        stage_seconds TEXT NOT NULL,
        declared_annotation_properties TEXT,
        sha256 TEXT NOT NULL,
        single_gzip_member INTEGER NOT NULL
    , unregistered_tags TEXT NOT NULL DEFAULT '[]')
```

</details>

## Columns

| Name                           | Type    | Default | Nullable | Children | Parents | Comment                                                                                                                                                                     |
| ------------------------------ | ------- | ------- | -------- | -------- | ------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| id                             | INTEGER |         | true     |          |         | Always 1, so the table has at most one row.                                                                                                                                 |
| generation                     | INTEGER |         | false    |          |         | The load's generation number.                                                                                                                                               |
| started_at                     | TEXT    |         | false    |          |         | When its job started.                                                                                                                                                       |
| ready_at                       | TEXT    |         | false    |          |         | When it was ready, or its rebuild after a restart was.                                                                                                                      |
| usable                         | INTEGER |         | false    |          |         | 1 if its derived database is current; 0 from the start of its rebuild after a restart until that succeeds, when the site can't serve it.                                    |
| reasoner                       | TEXT    |         | false    |          |         | The reasoner the admin chose, as in job.                                                                                                                                    |
| upload_name                    | TEXT    |         | true     |          |         | The uploaded file's name, as in job.                                                                                                                                        |
| upload_syntax                  | TEXT    |         | true     |          |         | The file's syntax, as in job.                                                                                                                                               |
| upload_bytes                   | INTEGER |         | true     |          |         | The file's size; NULL if it had none.                                                                                                                                       |
| imports                        | TEXT    |         | false    |          |         | The ontology's imports, as in job.                                                                                                                                          |
| triples                        | INTEGER |         | true     |          |         | How many triples the store's default graph holds, as in job.                                                                                                                |
| prefixes                       | TEXT    |         | false    |          |         | The prefixes the ontology file declares, as in job.                                                                                                                         |
| stage_seconds                  | TEXT    |         | false    |          |         | How long each of its stages took, as in job.                                                                                                                                |
| declared_annotation_properties | TEXT    |         | true     |          |         | The IRIs declared annotation properties, as in job.                                                                                                                         |
| sha256                         | TEXT    |         | false    |          |         | The SHA-256 of each file it kept to download, as in job. One that's lacking, as in a load stored before they were recorded, is added at startup (DESIGN.md 2.4, Downloads). |
| single_gzip_member             | INTEGER |         | false    |          |         | Whether the upload is gzipped as one gzip member, as in job.                                                                                                                |
| unregistered_tags              | TEXT    | '[]'    | false    |          |         | The language tags to warn admins about, as in job.                                                                                                                          |

## Constraints

| Name | Type        | Definition       |
| ---- | ----------- | ---------------- |
| id   | PRIMARY KEY | PRIMARY KEY (id) |
| -    | CHECK       | CHECK (id = 1)   |

## Relations

```mermaid
erDiagram


"served" {
  INTEGER id
  INTEGER generation
  TEXT started_at
  TEXT ready_at
  INTEGER usable
  TEXT reasoner
  TEXT upload_name
  TEXT upload_syntax
  INTEGER upload_bytes
  TEXT imports
  INTEGER triples
  TEXT prefixes
  TEXT stage_seconds
  TEXT declared_annotation_properties
  TEXT sha256
  INTEGER single_gzip_member
  TEXT unregistered_tags
}
```

---

> Generated by [tbls](https://github.com/k1LoW/tbls)
