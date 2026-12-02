# Queries and workloads

A workload is an ordered collection of query entries. Entries optionally carry an
integer `pattern_id`, useful for relating generated query instances to a shared shape.

```python
from bondi.mongodb import MongoCollectionRef, MongoFindQuery
from bondi.workload import Workload, WorkloadEntry

business = MongoCollectionRef("demo", "business")
workload = Workload(
    [
        WorkloadEntry(MongoFindQuery(business, {"city": "Sydney"}), pattern_id=0),
        WorkloadEntry(MongoFindQuery(business, {"city": "Melbourne"}), pattern_id=0),
    ]
)
print(len(workload))
print(workload[0].query.filter)
```

All entries must use the same backend. MongoDB find, aggregation and command queries can
coexist in one workload. SQL++ and PostgreSQL SQL each use their own backend. The shared `Query` protocol describes
common behavior without translating query languages.

## Save and load

```python
workload.save("workload.jsonl")
restored = Workload.load("workload.jsonl")
assert restored[0].query.fingerprint() == workload[0].query.fingerprint()
```

Each JSONL line stores a version, a native query envelope and a pattern ID. Loading
reconstructs concrete query objects and BSON values where applicable. It does not
connect to a database. PostgreSQL workloads restore `PostgresQuery` statements and positional scalar bindings. Pattern objects and generation statistics are not stored.

The workload copies the entry list but keeps references to entries and queries.
Edits are visible through those references; validation occurs at explicit checkpoints,
including saving and execution. Do not mutate a workload while it is running.

## Experiment artifact integration

Inside a Yanex experiment, pass the class methods directly as artifact callbacks:

```python
yanex.save_artifact(workload, "workload.jsonl", saver=Workload.save)
restored = yanex.load_artifact("workload.jsonl", loader=Workload.load)
```

Yanex supplies the workload and path to `Workload.save`; no wrapper function is
needed. Yanex remains an optional consumer-project dependency.

Next: [execute the workload](executor.md) or [generate patterns](workload-generation.md).
See the [reference](reference/queries.md) for custom queries, validation and persistence errors.
