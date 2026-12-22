# api_token

## Description

The JSON API's tokens (DESIGN.md 2.11, P-33, P-72, P-73), managed on the API tokens page: a request's token is valid while its row is here and its owner has a role, or it's a service token, which has no owner. Only each token's digest is kept, never the token.

<details>
<summary><strong>Table Definition</strong></summary>

```sql
CREATE TABLE "api_token" (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        digest TEXT NOT NULL UNIQUE,
        owner TEXT CHECK (owner = lower(owner)),
        issuer TEXT NOT NULL CHECK (issuer = lower(issuer)),
        type TEXT NOT NULL CHECK (type IN ('read-only', 'read-write')),
        label TEXT NOT NULL CHECK (label != ''),
        created_at TEXT NOT NULL,
        last_used_at TEXT,
        CHECK (owner IS NOT NULL OR type = 'read-only')
    )
```

</details>

## Columns

| Name         | Type    | Default | Nullable | Children | Parents | Comment                                                                                                                                                                               |
| ------------ | ------- | ------- | -------- | -------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| id           | INTEGER |         | true     |          |         | The token's number, by which it's revoked, and which is never used again (AUTOINCREMENT).                                                                                             |
| digest       | TEXT    |         | false    |          |         | The token's SHA-256 digest, in hex (browl.api_tokens.digest), which a request's token is looked up by.                                                                                |
| owner        | TEXT    |         | true     |          |         | The email address of the user whose token it is, in its canonical form (browl.emails.canonical_email); NULL for a service token.                                                      |
| issuer       | TEXT    |         | false    |          |         | The email address of who created it, in its canonical form: its owner, or the admin who created it for a user or a service.                                                           |
| type         | TEXT    |         | false    |          |         | What it allows at most (browl.enums.TokenType): 'read-only', the API's read-only routes, or 'read-write', its admin routes too. Only an admin's is read-write, never a service token. |
| label        | TEXT    |         | false    |          |         | What it's called, to tell it apart; unique among its owner's tokens, or among the service tokens.                                                                                     |
| created_at   | TEXT    |         | false    |          |         | When it was created, ISO 8601 with a time zone.                                                                                                                                       |
| last_used_at | TEXT    |         | true     |          |         | When a request last used it, ISO 8601 with a time zone, to within LAST_USED_STEP (a minute); NULL if none has.                                                                        |

## Constraints

| Name                         | Type        | Definition                                      |
| ---------------------------- | ----------- | ----------------------------------------------- |
| id                           | PRIMARY KEY | PRIMARY KEY (id)                                |
| sqlite_autoindex_api_token_1 | UNIQUE      | UNIQUE (digest)                                 |
| -                            | CHECK       | CHECK (owner = lower(owner))                    |
| -                            | CHECK       | CHECK (issuer = lower(issuer))                  |
| -                            | CHECK       | CHECK (type IN ('read-only', 'read-write'))     |
| -                            | CHECK       | CHECK (label != '')                             |
| -                            | CHECK       | CHECK (owner IS NOT NULL OR type = 'read-only') |

## Indexes

| Name                         | Definition                                                                           |
| ---------------------------- | ------------------------------------------------------------------------------------ |
| api_token_service_label      | CREATE UNIQUE INDEX api_token_service_label ON api_token (label) WHERE owner IS NULL |
| api_token_owner_label        | CREATE UNIQUE INDEX api_token_owner_label ON api_token (owner, label)                |
| sqlite_autoindex_api_token_1 | UNIQUE (digest)                                                                      |

## Relations

```mermaid
erDiagram


"api_token" {
  INTEGER id
  TEXT digest
  TEXT owner
  TEXT issuer
  TEXT type
  TEXT label
  TEXT created_at
  TEXT last_used_at
}
```

---

> Generated by [tbls](https://github.com/k1LoW/tbls)
