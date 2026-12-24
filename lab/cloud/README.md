# pg_proven under load on AWS: a test you can run in two to three days

This directory holds a test plan and its scripts. You rent the machines. The scripts load the data, run the load, cause failures, and
judge the results against criteria that were fixed before the run.

The subject is [pg_proven](https://github.com/devanshuDesai/pg_proven) 0.3.1, a vector index for Postgres 17 and 18. The tests use
Postgres 18 and the released packages, with checksums.
Before the run, set `config.env` to 0.3.2 and its checksums if that release is out: it repairs what
`proven.recall` finds past a million rows, which stage a measures beside the tuned settings.

**State on 2026-12-24: nothing here has run on real AWS.** See "What has run, and what has not" before you spend money.

## The stages

| Stage | Machines | Question |
|---|---|---|
| smoke | 1 x c8i.2xlarge | Do all scripts run on a real machine? Its numbers mean nothing. |
| a | i7i.4xlarge, i8g.4xlarge, c8i.4xlarge | At equal recall, is pg_proven faster than HNSW, and where does it lose to any engine? |
| b | 3 x i8g.4xlarge in 3 zones, c8i.4xlarge, c8g.2xlarge | Does a cluster keep every commit and give correct answers for a day, through failures? |
| c | i7i.8xlarge, c8i.4xlarge | Does it hold recall and latency on 100 million rows? |
| c4 | 4 x i8g.4xlarge, added to stage c | Do four machines answer more queries than one? |
| d (optional) | RDS, 2 x c8i.2xlarge | Can a machine with pg_proven serve searches for a managed Postgres that cannot load it? |

**Stage a.** Data: Cohere, 10 million rows of 768 dimensions, and OpenAI, 1 million rows of 1,536 dimensions, both as 16-bit floats.
10,000 rows of each set leave the table and become extra queries. Their true neighbors are computed exactly and compared with sequential
scans on 20 queries. Engines: pg_proven (its default lists, and 4 x sqrt(rows) lists), pgvector 0.8.7 HNSW with (m, ef_construction) of
(16, 64), (16, 200) and (32, 400), pgvector 1.0.0 HNSW with (16, 200), VectorChord 1.1.1, PRISM (pg_vectorsearch 0.3.0), and Qdrant
1.20.3 (int8 with rescoring, m 32). One half of the queries tunes each engine. The report uses the other half. Engines run in turn, in
alternating order, for three rounds. Each engine runs with one client, then with more clients until its capacity is found, then in an
open loop at 50%, 70% and 90% of that capacity. A second pass holds the server to 16 GB of memory. All servers write durably.

**Stage b.** Patroni and etcd run on three nodes: one primary, one synchronous standby, one asynchronous standby. The table has 10 million
rows with tenants and a status column. The searches run in an open loop at half of the measured capacity, 90% on the primary and 10% on a
standby. Writers change 500 rows a second. Two checkers run all the time or after each event:

- An index search that reads every list must equal a sequential scan in the same snapshot.
- Each writer keeps what every row must be after each acknowledged commit. The whole table must equal that.

Events, two rounds each: switchover, SIGKILL of the primary, loss of the primary's machine, a cut network, `REINDEX CONCURRENTLY`, a full
disk, a point-in-time restore on a spare machine, and an extension update and back (only if you name a next release).

**Stage c.** LAION, 100 million rows of 768 dimensions, L2, as 16-bit floats. pg_proven first, then PRISM, then HNSW (16, 64) if its build
ends in 8 hours. Then the same rows as four shards of 25 million.

**Stage d.** A table on RDS goes to a machine with pg_proven by logical replication. The stage measures the copy, the lag under 500 changed
rows a second, and what happens when the machine is off for 30 minutes.

## Pass criteria

They are in [criteria.json](criteria.json). Each result line carries the checksum of that file. `report.py` fails a run whose lines carry
another checksum, so a change after the start shows.

| Stage | Criterion |
|---|---|
| a | At measured recall of 0.95, 0.99 and 0.995: at least 1.5 times the queries a second of the best HNSW build |
| a | p95 and p99 no worse than that build, with one client and at 50%, 70% and 90% of capacity |
| b | 0 acknowledged commits lost; 0 wrong exact answers in at least 1,000 checks |
| b | No search answered for at most 30 s in an unplanned event, 5 s in a planned event |
| b | p99 back within 1.5 times its value before, in 10 minutes, after each event |
| b | Memory of the server's processes grows by at most 10% from hour 4 to hour 24 |
| c | 100 million rows hold recall 0.95 and 0.99; p95 at 0.95 under 50 ms |
| c | Four machines give at least 3 times the queries a second of one, at the same recall |
| d | Lag p95 at most 1 s; the slot survives 30 minutes; level again in 15 minutes; 0 rows differ; 0 wrong answers |

Three rules need a warning:

- **Stage a, latency.** Each engine runs at a share of its *own* capacity. An engine with three times the capacity then gets three times the
  queries. The rule is strict for the faster engine. In the local dry run pg_proven had 3.3 times the queries a second and still failed some
  of these checks.
- **Stage c, four machines.** This criterion will probably fail, for a reason of arithmetic. Each query goes to all four shards. A shard has a
  quarter of the rows, but a list index does about half of the work on a quarter of the rows. The four machines have 64 vCPUs against 32.
  So expect about 2 to 4 times, not a safe 3. The result lines also hold one shard alone and the queries a second for each vCPU.
- **Stage c, one build.** One machine and one build give no spread. A second build can differ by some percent.

## Cost

On-demand prices in us-east-1 from the AWS price list of 2026-12-24.

| Stage | USD an hour | Hours | Machines | Worst case (`aws.sh plan`) |
|---|---|---|---|---|
| smoke | 0.3748 | 1 | 0.37 | 0.77 (2 h) |
| a | 1.5101 + 1.3728 + 0.7497 = 3.6326 | 24 | 87.18 | 95.83 (26 h) |
| b | 3 x 1.3728 + 0.7497 + 0.3190 = 5.1871 | 30 | 155.61 | 239.07 (32 h, 70.00 of it traffic) |
| c | 3.0202 + 0.7497 = 3.7699 | 16 | 60.32 | 64.44 (17 h) |
| c4 | 4 x 1.3728 = 5.4912 | 5 | 27.46 | 33.20 (6 h) |
| d | 2 x 0.3748 = 0.7496, and RDS | 4 | 3.00, and RDS | 6.14 (5 h, with RDS at an assumed 0.35 an hour) |
| **Sum** | | | **333.94, and RDS** | **439.45** |

The worst case is every machine up to its deadline, with disks, public addresses and traffic. The default budget is 450 USD.

- **Traffic** is the least certain number. Stage b sends the write-ahead log to two standbys in other zones. The local dry run made 8.4 KB of
  log for each changed row. At 500 rows a second for 30 hours to two standbys that is about 900 GB, or 18 USD. On 10 million rows more pages
  are written in full after each checkpoint. The plan therefore counts 3,500 GB, or 70 USD.
- Two prices are not from the list above: a public IPv4 address (0.005 an hour) and RDS storage (0.115 per GB-month). Check them.
- The price of RDS is not set. `aws.sh up d` refuses until you put it into `PRICE_RDS_HOUR` in `config.env`.

## Timetable

| When | What |
|---|---|
| 3 to 5 days before | Ask for the vCPU quota. Make the IAM user and the budget alarm. |
| Day 0, 1 h | smoke. Read every failure before you rent more. |
| Day 1, hour 0 | Start a, b and c, if the quota allows all three. Else run them one after another. |
| Day 1, hours 1 to 4 | Stage b's first round. Run `run.sh event lose` and `run.sh event cut` once each. |
| Day 1, while HNSW builds in c | Start c4. |
| Day 2, about hour 26 | Stage b's second round. Run `event lose` and `event cut` again. |
| Day 2 | End a and c. Run d if you want it. |
| Day 3 | `run.sh report`, then `aws.sh down`. |

Hours are estimates from local runs and from earlier 10-million-row runs. Stage a is the least certain: about 8 hours of builds and 13.5
hours of measurement. A stage that is cut short keeps its lines, and a new start goes on from them.

## Before you start

**1. Your computer** needs the AWS CLI version 2, ssh, rsync and Python 3 (for `report.py`, no packages).

**2. Quota.** The quota is "Running On-Demand Standard (A, C, D, H, I, M, R, T, Z) instances", code `L-1216C47A`. AWS counts it in vCPUs. A new
account often has a low quota.

| | smoke | a | b | c | c4 | d |
|---|---|---|---|---|---|---|
| vCPUs | 8 | 48 | 72 | 48 | 64 | 16 |

Ask for **256**. Stages a, b, c and c4 together need 232. If you run one stage at a time, 112 is enough (c with c4); ask for 128.

```sh
./aws.sh quota          # what you have
./aws.sh quota 256      # asks for more. The same with the plain CLI:
aws service-quotas request-service-quota-increase --region us-east-1 --service-code ec2 --quota-code L-1216C47A --desired-value 256
```

**3. An IAM user** with [iam-policy.json](iam-policy.json) and nothing else. It can rent only the six machine types of the plan, only in
us-east-1, and only with the tag `Project=proven-lab`. It can stop, change and end only what has that tag. If you change `REGION` or a machine
type, change the policy too.

**4. A budget alarm**: `./aws.sh alarm you@example.com`. It mails you at 50%, 80% and 100%. AWS updates costs some hours late, so the alarm is a
second net. It counts the whole account, not only this test.

**5. Settings**: read [config.env](config.env). `BUDGET_USD` is the limit that `aws.sh up` obeys.

## Run it

```sh
./run.sh start smoke            # rent, set up, start. Then:
./run.sh watch smoke            # follow the log. Ctrl-C does not stop the stage
./run.sh done smoke             # prints 0 when it has ended well
./aws.sh down                   # end the machine

./run.sh start a
./run.sh start b
./run.sh start c
./run.sh event lose             # stage b, in hours 0 to 4 and again after hour 24
./run.sh event cut              # the same
./run.sh start c4               # when stage c builds HNSW
./run.sh report                 # fetches the results and judges them. You can do this at any time
./aws.sh down                   # ends everything, then lists what is left. Exit 1 if anything is
```

- **Run `./aws.sh down` after the smoke stage and at the end. Read its list.** Fetch the results first: `down` deletes the disks.
- If a step fails, repeat it: `run.sh setup STAGE` or `run.sh go STAGE`. Both skip what is done.
- `event lose` and `event cut` need your computer to stay on until they end. If it goes off between the two parts, run `aws.sh start b NODE` or
  `aws.sh heal b NODE`, then `aws.sh ssh b lg "cd /lab/cloud && /lab/venv/bin/python -I stage_b.py finish lose NODE"`.
- To test an extension update, set `NEXT_VERSION` and `NEXT_SHA256_arm64` in `config.env` before you start stage b.

## What protects your money

- `up` adds the worst case of the new stage to what is committed. If the sum passes `BUDGET_USD` it refuses and makes nothing.
- Each machine has a timer that powers it off at its deadline. A power-off terminates it. `up` ends a machine whose timer it cannot confirm.
- Every resource has the tags `Project=proven-lab` and `Run=ID`. `down` works by tag. `aws.sh list` shows what any run left behind.
- RDS has no such timer. Stage d costs money until you run `down`.
- A machine that hangs may not power off. Look at the console after the deadline.

Security: SSH is open only to your address. All other ports are open only to the machines of the run. The machines use IMDSv2 only and have no
IAM role. Postgres trusts the addresses of the run's machines without a password, so do not put your own data on them.

## Read the result

`report.py` prints the measurements, every loss of pg_proven against any engine, and one line for each criterion: `pass`, `FAIL` or
`not run`. It exits with 0 if all passed, 1 if one failed, and 2 if none failed but one was not run. It drops no line. It counts lines that it
cannot read, and it fails the run for them.

- **"proven" is judged by its best build, HNSW by its best build.** Both are chosen by queries a second at that target.
- **A failed criterion is a result.** Do not change `criteria.json` and run the report again.
- **`not run`** on the update events is normal if there is no next release.
- Compare the two processors of stage a separately. Do not average them.
- The soak's searches ask some tenants for more rows than they have. The report prints how many searches gave fewer rows than asked.
- A gap at `reindex` or `switchover` counts from the first unanswered search to the next answer from any connection.

## What this does not prove

- It does not prove correctness in general. Stage b can show a lost commit or a wrong answer. It cannot show that there are none.
- It says nothing about other data, dimensions above 1,536, `vector` (32-bit) columns, or Postgres 17.
- One day is not a year. Slow leaks under 10% a day pass.
- Three machine types in one region. Network disks (EBS) are not tested: all data is on local NVMe drives.
- It does not test a loss of two nodes, a corrupt disk, or an operator's mistake.
- Qdrant, VectorChord and PRISM run with settings from their documents. Their authors may know better ones.
- The choices in this plan can favor pg_proven without intent. Let a person outside the project read `criteria.json` and `stage_a.py` before
  the run.

## Risks

| Risk | What happens | What to do |
|---|---|---|
| No capacity for a machine type in a zone | `up` tries other zones, then ends what it made | Try later, or change the zone or type |
| Quota too low | `up` fails with `VcpuLimitExceeded` and ends what it made | Ask for the quota first |
| Stage a is slower than planned | The deadline ends it; its lines stay on the load generator and go with it | Run `run.sh report` often. It fetches the lines |
| A machine dies on its own | Its NVMe data is gone | Stage b goes on. Stages a and c: `down`, then start again |
| Your address changes | ssh stops working | `./aws.sh status --here` adds the new address |
| `.state/` is lost | The scripts no longer know the run | `./aws.sh list`, then `./aws.sh down --run ID` |
| The download site changes a file | The checksum fails and the stage stops | Do not remove the check |

## What has run, and what has not

All of this ran on 2026-12-24 on one shared 4-core x86 machine that other jobs kept busy. The speeds below are not results.

| Part | How it was tried | Result |
|---|---|---|
| `aws.sh`, `run.sh` | moto, a mock of AWS on loopback, with stand-ins for ssh and rsync (`dryrun.sh`) | up, refusal over the budget, status, stop, start, cut, heal, RDS, down, the list of leftovers: all checks pass. The mock does not know EC2 quotas |
| `loadgen` | A real Postgres 18.7 with 49,000 rows; a real Qdrant | Closed loop, open loop, Zipf parameter, shards. A SIGKILL of the server in the open loop: one gap of 2.10 s in the log, 164 errors, all queries answered later |
| stage a | 49,000 rows, all six engines at recall 0.95, with short times; pg_proven and one HNSW build at 0.99 too | Runs from end to end. Not tried: the 16 GB limit, the full matrix |
| stage b | Three Patroni nodes and one etcd on loopback, 20,000 rows, soaks of 2 to 3 minutes | Switchover (gap 2.5 s), SIGKILL (gap 3.1 s), Patroni and Postgres of the primary killed together (gap 19.4 s: the leader key lives 20 s), reindex, point-in-time restore: 0 acknowledged commits lost, 0 wrong answers. Each event ran one to three times |
| stage c | 8,000 rows on one server and on four shards; the real LAION queries and neighbors were read | Runs from end to end. No LAION row file was loaded |
| stage d | 4,000 rows between two local servers, off for 12 s | Runs from end to end, 0 rows differ |
| `report.py` | The real lines of stage a, and 22 made-up sets | Each made-up failure gives a `FAIL` and exit 1; a missing event gives exit 2 |
| `smoke.sh` | Parts b, c and d | c and d passed. b ran to the end but did not pass: the local disk had no room for a new table, so it reused one that was loaded with another number of tenants, and the row check reported that difference. Part a has not run |

The unpacking of Qdrant's image ran here for both architectures; its x86 binary starts on Ubuntu 24.04.

**Never run anywhere:** `node.sh setup` as a whole (apt.postgresql.org, drives, kernel settings), the systemd services and their memory
limit, etcd and Patroni as services on three machines, any Arm machine, the IAM policy, a real forced stop, the packet filter of `cut`, the
full-disk event, the update events, a real RDS, and any run at full size. Expect the smoke stage to find errors in these parts.

## Files

| File | What it does |
|---|---|
| `config.env`, `smoke.env` | Settings, prices, pinned versions with checksums; the small sizes of the smoke stage |
| `criteria.json` | The pass criteria |
| `aws.sh` | Rents, reaches and ends machines |
| `run.sh` | Sets up and starts a stage from your computer; stage b's two machine events |
| `node.sh` | What runs on a machine: drives, Postgres, extensions, engines, Patroni, services, counters |
| `lab.py` | Shared: data with checksums, exact truth, loading, tuning, result lines |
| `loadgen.c` | The load generator |
| `image.py` | Qdrant's Docker image as files, without Docker |
| `stage_a.py` to `stage_d.py`, `smoke.sh` | The stages |
| `report.py` | Judges the results |
| `dryrun.sh` | Tries `aws.sh` and `run.sh` on a mock of AWS |
| `iam-policy.json` | The least rights that the scripts need |
| `data.etags` | Size and checksum of each of the 118 data files (268.8 GB) |
