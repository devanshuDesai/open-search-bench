# pg_calipers under Citus, on one computer

A coordinator and four workers, each a container with one CPU thread and 2 GB, in a pod that has only a loopback network. The image is
Citus's own (15.0.0 for Postgres 18) with pgvector from apt.postgresql.org and the published pg_calipers 0.6.0 package.

```
podman --root $PWD/storage --runroot $PWD/run build -t citus-calipers -f Containerfile .
bash up.sh
podman --root $PWD/storage --runroot $PWD/run exec -i n0 python3 -W ignore -I - < plans.py
```

| Script | What it checks |
|---|---|
| `plans.py` | Makes the tables; the plan on each shard; exact answers; what `SET calipers.recall` reaches; searches for one tenant |
| `moves.py` | Moves four shards, then empties a worker, under two searchers and a writer; counts wrong answers, errors and lost rows |
| `down.py` | One search over all shards and one for each of two tenants (run it before and after `podman kill n2`) |
| `topics.py` | Rows on shards by topic: how many shards a search asks, and its recall |
| `settings.py` | The recall by `ALTER ROLE`, inserts by topic, and a worker that is filled again (after `moves.py`) |

The vectors are made up (100,000 of 768 dimensions). The times on such a computer do not show what five machines would give: use
`lab/vec/shardscale.py` for the cost of a shard. Results: JOURNAL P173, raw outputs in `results/`.
