# entity

## Description

The ontology itself, every declared class, property and named individual, and every annotation property the ontology or its imports use, declared or not (U-55), with the URL its IRI implies (DESIGN.md 2.3, browl.urls), filled by the entities pre-caching hook. An IRI declared with several types (punning) has a row for each. Several IRIs can share a URL, e.g. the http and https forms of one (U-15).

<details>
<summary><strong>Table Definition</strong></summary>

```sql
CREATE TABLE entity (
    id INTEGER PRIMARY KEY,
    iri TEXT NOT NULL,
    type TEXT NOT NULL,
    path TEXT NOT NULL,
    fragment TEXT,
    display_name TEXT,
    curie TEXT,
    undeclared INTEGER NOT NULL DEFAULT 0,
    deprecated INTEGER NOT NULL DEFAULT 0
)
```

</details>

## Columns

| Name         | Type    | Default | Nullable | Children                                                                                                                                                                                                                                                                                                                                                                                      | Parents | Comment                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ------------ | ------- | ------- | -------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| id           | INTEGER |         | true     | [list_item](list_item.md) [member](member.md) [name_value](name_value.md) [annotation_value](annotation_value.md) [mention_id](mention_id.md) [search_value](search_value.md) [search_local_part](search_local_part.md) [edge](edge.md) [equiv_group](equiv_group.md) [counts](counts.md) [root](root.md) [usage_root](usage_root.md) [usage_ref](usage_ref.md) [usage_blank](usage_blank.md) |         | The entity's number, dense, in the order the entity list returned it, then the used annotation properties not declared as such, by IRI; the other tables refer to it.                                                                                                                                                                                                                                                            |
| iri          | TEXT    |         | false    |                                                                                                                                                                                                                                                                                                                                                                                               |         | The entity's IRI, as the ontology has it.                                                                                                                                                                                                                                                                                                                                                                                        |
| type         | TEXT    |         | false    |                                                                                                                                                                                                                                                                                                                                                                                               |         | Its type (browl.enums.EntityType): ontology, class, object_property, data_property, annotation_property or named_individual.                                                                                                                                                                                                                                                                                                     |
| path         | TEXT    |         | false    |                                                                                                                                                                                                                                                                                                                                                                                               |         | Its URL's path from the site's root (BASE_URL), in URI form (non-ASCII percent-encoded as UTF-8). For a fallback URL, the path and query string, /{RESERVED_PREFIX}/iri?iri={the percent-encoded IRI}.                                                                                                                                                                                                                           |
| fragment     | TEXT    |         | true     |                                                                                                                                                                                                                                                                                                                                                                                               |         | The fragment of a hash IRI's URL, in URI form; NULL for any other, and for every fallback URL.                                                                                                                                                                                                                                                                                                                                   |
| display_name | TEXT    |         | true     |                                                                                                                                                                                                                                                                                                                                                                                               |         | Its display name (DESIGN.md 2.7): its best name value, else its CURIE, else its IRI; for the ontology, its title (meta.title) if it has one.                                                                                                                                                                                                                                                                                     |
| curie        | TEXT    |         | true     |                                                                                                                                                                                                                                                                                                                                                                                               |         | Its CURIE, from the longest namespace in the prefix table that covers it; NULL if none does. The names hook sets it, then creates the entity_type_curie index, through which search finds entities by CURIE, exact or by its start, per type (U-21).                                                                                                                                                                             |
| undeclared   | INTEGER | 0       | false    |                                                                                                                                                                                                                                                                                                                                                                                               |         | 1 if it's an annotation property the ontology or its imports use but don't declare, though OWL 2 DL requires it to, else 0: not declared in the files as uploaded, before a reasoner declares every entity. A built-in one, such as rdfs:label, needs no declaration, so it's always 0.                                                                                                                                          |
| deprecated   | INTEGER | 0       | false    |                                                                                                                                                                                                                                                                                                                                                                                               |         | 1 if its IRI is deprecated, else 0: the ontology or its imports annotate it owl:deprecated with "true" or "1" as an xsd:boolean, or a plain "true" (xsd:string, or rdf:PlainLiteral with "true@" too), case ignored (U-46). Only annotation assertions on the IRI count, not an axiom's annotation, and every pun of the IRI shares it. Set by the deprecation pre-caching hook (browl.precache.deprecated) from one bulk query. |

## Constraints

| Name | Type        | Definition       |
| ---- | ----------- | ---------------- |
| id   | PRIMARY KEY | PRIMARY KEY (id) |

## Indexes

| Name                    | Definition                                                                        |
| ----------------------- | --------------------------------------------------------------------------------- |
| entity_deprecated_curie | CREATE INDEX entity_deprecated_curie ON entity (type, curie) WHERE deprecated = 1 |
| entity_type_curie       | CREATE INDEX entity_type_curie ON entity (type, curie)                            |
| entity_path             | CREATE INDEX entity_path ON entity (path, fragment)                               |
| entity_iri_type         | CREATE UNIQUE INDEX entity_iri_type ON entity (iri, type)                         |

## Relations

```mermaid
erDiagram

"list_item" |o--o| "entity" : "list_item.entity references entity.id"
"member" }o--|| "entity" : "member.individual references entity.id"
"name_value" }o--|| "entity" : "name_value.entity references entity.id"
"annotation_value" }o--|| "entity" : "annotation_value.entity references entity.id"
"mention_id" }o--|| "entity" : "mention_id.entity references entity.id"
"search_value" }o--|| "entity" : "search_value.entity references entity.id"
"search_local_part" |o--|| "entity" : "search_local_part.entity references entity.id"
"edge" }o--|| "entity" : "edge.parent references entity.id"
"edge" }o--|| "entity" : "edge.child references entity.id"
"equiv_group" |o--|| "entity" : "equiv_group.entity references entity.id"
"equiv_group" }o--|| "entity" : "equiv_group.representative references entity.id"
"counts" }o--|| "entity" : "counts.node references entity.id"
"root" }o--|| "entity" : "root.node references entity.id"
"usage_root" }o--o| "entity" : "usage_root.owner references entity.id"
"usage_ref" }o--|| "entity" : "usage_ref.entity references entity.id"
"usage_blank" |o--|| "entity" : "usage_blank.entity references entity.id"

"entity" {
  INTEGER id
  TEXT iri
  TEXT type
  TEXT path
  TEXT fragment
  TEXT display_name
  TEXT curie
  INTEGER undeclared
  INTEGER deprecated
}
"list_item" {
  INTEGER position
  INTEGER entity
  INTEGER datatype
}
"member" {
  INTEGER class PK
  INTEGER position PK
  INTEGER individual
  INTEGER type_index
  INTEGER type_count
}
"name_value" {
  INTEGER entity
  TEXT property
  TEXT value
  TEXT normalized
  TEXT language
  INTEGER direct
}
"annotation_value" {
  INTEGER entity
  INTEGER property
  TEXT value
  TEXT language
}
"mention_id" {
  INTEGER name PK
  TEXT type PK
  INTEGER entity PK
}
"search_value" {
  TEXT type PK
  INTEGER property PK
  INTEGER language_rank PK
  INTEGER word PK
  INTEGER length PK
  TEXT normalized PK
  TEXT value PK
  INTEGER deprecated PK
  INTEGER entity PK
  TEXT normalized_rest
  TEXT value_rest
  TEXT language
  INTEGER word_start PK
}
"search_local_part" {
  TEXT type PK
  TEXT normalized PK
  INTEGER deprecated PK
  INTEGER entity PK
}
"edge" {
  TEXT hierarchy PK
  INTEGER parent PK
  INTEGER child PK
}
"equiv_group" {
  INTEGER entity
  INTEGER representative
}
"counts" {
  TEXT hierarchy PK
  INTEGER node PK
  INTEGER children
  INTEGER descendants
}
"root" {
  TEXT hierarchy PK
  INTEGER node PK
}
"usage_root" {
  INTEGER id
  TEXT kind
  TEXT label
  INTEGER owner
  TEXT owner_iri
  TEXT predicate
  TEXT object
}
"usage_ref" {
  INTEGER entity PK
  INTEGER root PK
}
"usage_blank" {
  INTEGER entity
  INTEGER object
  INTEGER predicate
}
```

---

> Generated by [tbls](https://github.com/k1LoW/tbls)
