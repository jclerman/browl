# Database schema: `state`

## Description

The schema of the SQLite database browl calls `state`, which holds the app's own persistent state. These pages are generated from the code by [tbls](https://github.com/k1LoW/tbls) (`make schema-docs`; overview in [docs/SCHEMA.md](../../SCHEMA.md)): edit `.tbls/state.yml`, not them.  
  
browl keeps this SQLite file, `DATA_DIR/state.sqlite3`, for the load job's state (stage, generation numbers, errors), shared by all the app's workers, the users added in the UI and their roles, when accounts signed out, and the JSON API's tokens, and the AI assistants connected by signing in. It's authoritative and persistent, and migrates forward from its recorded version when browl starts ([DESIGN.md 2.4](../../DESIGN.md#24-load-pipeline)).  


## Tables

| Name                                    | Columns | Comment                                                                                                                                                                                                                                                                                                       | Type  |
| --------------------------------------- | ------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----- |
| [job](job.md)                           | 25      | The latest load job (browl.jobs.JobState), at most one row: each job replaces the previous one's. Times are ISO 8601 with a time zone.                                                                                                                                                                        | table |
| [sign_out](sign_out.md)                 | 2       | When each account last signed out (DESIGN.md 2.11), whatever its role: a session for that email that started at or before then is refused, so signing out ends the account's sessions on every device.                                                                                                        | table |
| [account](account.md)                   | 5       | Users added in the UI (DESIGN.md 2.11), admins or not: a signed-in user whose verified email is here has its role, unless it's in SEED_ADMINS, which makes it an admin's. It's managed on the users page.                                                                                                     | table |
| [api_token](api_token.md)               | 8       | The JSON API's tokens (DESIGN.md 2.11, P-33, P-72, P-73), managed on the API tokens page: a request's token is valid while its row is here and its owner has a role, or it's a service token, which has no owner. Only each token's digest is kept, never the token.                                          | table |
| [served](served.md)                     | 17      | The load whose ontology the site serves (P-86; browl.jobs.ServedLoad), at most one row, kept apart from the latest job's: it's replaced as a load becomes ready, and deleted as one that may stop the serving starts its loading stage. No row if there's none to serve. Times are ISO 8601 with a time zone. | table |
| [oauth_code](oauth_code.md)             | 7       | The authorization codes of AI assistants that a user approved (DESIGN.md 2.11, P-92), until each is exchanged for tokens, within a minute (browl.connections.ConnectionStore). Only each code's digest is kept, never the code.                                                                               | table |
| [oauth_connection](oauth_connection.md) | 12      | The AI assistants connected by signing in (DESIGN.md 2.11, P-92), listed on the API tokens page. A connection's tokens are valid while its row is here, it's used at least every 30 days, and its account has a role. Only the tokens' digests are kept, never the tokens.                                    | table |

## Relations

```mermaid
erDiagram


"job" {
  INTEGER id
  INTEGER generation
  TEXT stage
  TEXT started_at
  TEXT finished_at
  TEXT failed_stage
  TEXT reason
  TEXT reasoner
  TEXT upload_name
  TEXT upload_syntax
  INTEGER upload_bytes
  TEXT imports
  INTEGER triples
  TEXT prefixes
  TEXT stage_started_at
  TEXT stage_seconds
  TEXT detail
  REAL fraction
  TEXT detail_iri
  TEXT declared_annotation_properties
  TEXT sha256
  INTEGER single_gzip_member
  INTEGER stop_serving
  INTEGER last_generation
  TEXT unregistered_tags
}
"sign_out" {
  TEXT email PK
  TEXT signed_out_at
}
"account" {
  TEXT email PK
  TEXT display_email
  TEXT role
  TEXT added_at
  TEXT added_by
}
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
"oauth_code" {
  TEXT digest PK
  TEXT owner
  TEXT client_id
  TEXT redirect_uri
  TEXT code_challenge
  TEXT resource
  TEXT expires_at
}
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
