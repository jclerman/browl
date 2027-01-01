# oauth_connection

## Description

The AI assistants connected by signing in (DESIGN.md 2.11, P-92), listed on the API tokens page. A connection's tokens are valid while its row is here, it's used at least every 30 days, and its account has a role. Only the tokens' digests are kept, never the tokens.

<details>
<summary><strong>Table Definition</strong></summary>

```sql
CREATE TABLE oauth_connection (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner TEXT NOT NULL,
        client_id TEXT NOT NULL,
        resource TEXT NOT NULL,
        created_at TEXT NOT NULL,
        last_used_at TEXT NOT NULL,
        code_digest TEXT NOT NULL UNIQUE,
        access_digest TEXT NOT NULL UNIQUE,
        access_expires_at TEXT NOT NULL,
        family_digest TEXT NOT NULL UNIQUE,
        refresh_digest TEXT NOT NULL,
        retry_digest TEXT
    )
```

</details>

## Columns

| Name              | Type    | Default | Nullable | Children | Parents | Comment                                                                                                                                                                                   |
| ----------------- | ------- | ------- | -------- | -------- | ------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| id                | INTEGER |         | true     |          |         | The connection's number, by which it's disconnected, and which is never used again (AUTOINCREMENT).                                                                                       |
| owner             | TEXT    |         | false    |          |         | The account that the assistant acts for, by its key (browl.accounts.AccountStore.key).                                                                                                    |
| client_id         | TEXT    |         | false    |          |         | The URL that identifies the assistant, where it publishes its metadata document.                                                                                                          |
| resource          | TEXT    |         | false    |          |         | The URL of the MCP endpoint that the tokens are for; they don't work at another.                                                                                                          |
| created_at        | TEXT    |         | false    |          |         | When the assistant was connected, ISO 8601 with a time zone.                                                                                                                              |
| last_used_at      | TEXT    |         | false    |          |         | When it last made a request, to within LAST_USED_STEP (a minute), or refreshed its tokens, ISO 8601 with a time zone.                                                                     |
| code_digest       | TEXT    |         | false    |          |         | The digest of the code it was made with, so that using the code again is noticed, and ends it.                                                                                            |
| access_digest     | TEXT    |         | false    |          |         | The current access token's SHA-256 digest, in hex, which a request's token is looked up by.                                                                                               |
| access_expires_at | TEXT    |         | false    |          |         | When the access token stops working, ISO 8601 with a time zone.                                                                                                                           |
| family_digest     | TEXT    |         | false    |          |         | The digest of the part that all the connection's refresh tokens share, so that using a replaced one is noticed, and ends the connection.                                                  |
| refresh_digest    | TEXT    |         | false    |          |         | The current refresh token's digest.                                                                                                                                                       |
| retry_digest      | TEXT    |         | true     |          |         | The digest of the refresh token before the current one, while no request has used the current access token: an assistant that never got its new tokens may use it again. NULL after that. |

## Constraints

| Name                                | Type        | Definition             |
| ----------------------------------- | ----------- | ---------------------- |
| id                                  | PRIMARY KEY | PRIMARY KEY (id)       |
| sqlite_autoindex_oauth_connection_3 | UNIQUE      | UNIQUE (family_digest) |
| sqlite_autoindex_oauth_connection_2 | UNIQUE      | UNIQUE (access_digest) |
| sqlite_autoindex_oauth_connection_1 | UNIQUE      | UNIQUE (code_digest)   |

## Indexes

| Name                                | Definition                                                      |
| ----------------------------------- | --------------------------------------------------------------- |
| oauth_connection_owner              | CREATE INDEX oauth_connection_owner ON oauth_connection (owner) |
| sqlite_autoindex_oauth_connection_3 | UNIQUE (family_digest)                                          |
| sqlite_autoindex_oauth_connection_2 | UNIQUE (access_digest)                                          |
| sqlite_autoindex_oauth_connection_1 | UNIQUE (code_digest)                                            |

## Relations

```mermaid
erDiagram


"oauth_connection" {
  INTEGER id
  TEXT owner
  TEXT client_id
  TEXT resource
  TEXT created_at
  TEXT last_used_at
  TEXT code_digest
  TEXT access_digest
  TEXT access_expires_at
  TEXT family_digest
  TEXT refresh_digest
  TEXT retry_digest
}
```

---

> Generated by [tbls](https://github.com/k1LoW/tbls)
