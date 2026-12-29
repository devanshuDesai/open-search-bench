# pg_calipers under load: a test you can run at home for free, on AWS for under 20 USD, or on AWS in full

This directory holds a test plan and its scripts. You supply the machines. The scripts load the data, run the load, cause failures, and
judge the results against criteria that were fixed before the run.

The subject is [pg_calipers](https://github.com/devanshuDesai/pg_calipers) 0.6.0, a vector index for Postgres 17 and 18 (named pg_proven up
to 0.4.0). The tests use Postgres 18 and the released packages, with checksums.

**State on 2026-12-27: the smoke stage of way 1 has passed on a Fedora computer. No way has run in full, and nothing here has run on real AWS.** See "What has run, and what has not".

## Three ways

| | 1. Virtual machines on your computer | 2. AWS, small | 3. AWS, in full |
|---|---|---|---|
| Cost | 0 USD, and electricity | about 10 USD, at most 11.32 | about 334 USD, at most 439, and RDS |
| Time | 2 to 4 days, mostly alone | 1 day | 2 to 3 days |
| You need | Fedora, 32 GB of memory, 560 GB free on an SSD | An AWS account | An AWS account, a higher quota |
| Stages | smoke, a, b, c and c4 (small) | smoke, a (small), b (5 hours) | all |
| Settings | `vm.env`, which `./vm.sh fit` writes | `cheap.env` | `config.env` |

What each can show:

| Question | 1. Virtual machines | 2. AWS, small | 3. AWS, in full |
|---|---|---|---|
| Is pg_calipers faster than HNSW at equal recall, all in memory? | Yes: 2M rows, x86 | Yes: 2M rows, Arm | Yes: 10M rows, x86 and Arm |
| And when HNSW does not fit in memory? | Yes: 10M rows on 20 GB | No | Yes: 10M rows held to 16 GB |
| Does a cluster keep every commit through failures? | Yes: 1M rows, 28 hours | Yes, but 5 hours are too short for three criteria | Yes: 10M rows, 28 hours |
| Does it keep them when a real machine is lost, or a real zone is cut off? | No: all machines share one kernel, one drive and one power supply | **Yes. This is why way 2 exists** | Yes |
| Does it run on Arm? | No | **Yes** | Yes |
| Does it hold 100M rows? | No: 4M rows show only that the steps work | No | Yes |
| Do four machines answer more than one? | No: they share the same cores | No | Yes |
| Does it serve a managed Postgres (stage d)? | Only in small, in the smoke stage | Only in small | Yes |

**Do way 1 first. Then way 2.** Way 1 finds errors in the scripts for free, and it alone can meet the length criteria of stage b at no
cost. Way 2 adds only what one computer cannot show. Way 3 is for a claim about 10 or 100 million rows on server machines.

A small run cannot pass a criterion that needs a long or a large run. `report.py` then says `not run (too short)`,
`not run (4M rows)` or `not run (one computer)`, and never `pass`. It still says `FAIL` for a wrong answer or a lost commit in a run of any size.

## Way 1: virtual machines on one Fedora computer

```sh
sudo dnf install qemu-system-x86-core qemu-img slirp4netns xorriso nftables iproute rsync openssh-clients curl util-linux python3
./vm.sh fit                     # reads this computer, says what fits, writes vm.env. It starts nothing
export LAB_PROVIDER=vm          # run.sh now uses vm.sh and vm.env

./run.sh start smoke            # about 1 to 2 hours. Read every failure before you go on
./run.sh watch smoke            # Ctrl-C does not stop the stage
./run.sh report; python3 report.py results/vm/smoke      # fetches the lines, then judges those of the smoke stage
./vm.sh down                    # fetch the results first: down deletes the drives

./run.sh start b                # 28 hours
./run.sh events                 # in a second terminal, with LAB_PROVIDER=vm there too: machine loss and network cut, now and after hour 24
./run.sh done b && ./run.sh report --stage b; ./vm.sh down

./run.sh start a                # 1 to 2 days. Close the browser and leave the computer alone
./run.sh done a && ./run.sh report --stage a; ./vm.sh down
```

Run **one stage at a time**. Two stages do not fit in the memory, and they would disturb each other's numbers.

`dnf` is the only step that needs `sudo`. If `fit` says that you may not use `/dev/kvm`, one more does: `sudo usermod -aG kvm $USER`. SELinux
stays on. libvirt is not needed and is not touched.

### What fits

`fit` reads the cores, the memory and the free disk. It takes at most 75% of the memory and 60% of the free disk. For 6 cores, 12 threads and 32 GB:

| Stage | Machines (threads, memory) | Together | Data |
|---|---|---|---|
| a | database 8, 20 GB; load generator 4, 4 GB | 24 GB | 2M rows, three rounds; then 10M rows, one round |
| b | 3 databases 2, 5 GB each; load generator 4, 5 GB; spare 2, 3 GB | 23 GB | 1M rows, 28 hours |
| c, c4 | large 4, 8 GB; load generator 4, 4 GB; 4 shards 2, 2.5 GB each | 12 GB, 22 GB with c4 | 4M rows |

Both threads of a core go to the same machine, so the load generator never shares a core with the database. (c4 is the exception.)

| Memory | What is different |
|---|---|
| 16 GB | a: 1M rows on 8.5 GB. b: 400,000 rows on 2.5 GB each, no spare machine, so no restore. No c. **It cannot show** sizes past memory |
| 32 GB | As above. **It cannot show** 10M rows all in memory |
| 64 GB | a: 5M rows and 10M rows on 40 GB. b: 2M rows on 11 GB each. **It cannot show** 100M rows, or scaling |

**Why 2M rows, and then 10M.** A comparison is fair when both engines have their index and the table in memory. The database machine has 20 GB,
of which 8 GB are for shared buffers and 8 GB for an index build. The columns are `halfvec(768)`.

| Rows | Table | pg_calipers's index | Sum | HNSW's index (m 16) | Sum | HNSW's graph while it builds |
|---|---|---|---|---|---|---|
| 2M | 3.1 GB | 1.5 GB | **4.6 GB, fits** | 3.9 GB | **7.0 GB, fits** | 4.3 GB, fits in 8 GB |
| 5M | 7.8 GB | 3.7 GB | 11.5 GB, fits | 9.8 GB | 17.6 GB, too close | 11 GB, does not fit |
| 10M | 15.6 GB | 7.3 GB | the index fits, the table does not | 19.5 GB | **does not fit** | 21 GB, does not fit |

The sizes at 10M are measured: 15.6, 7.3 and 19.5 GB (`research/vec/REPORT.md`). The others are shares of them. In that report HNSW's build
filled 6 GB of memory at 2.9M rows, went on at a tenth of its speed, and took about 11 hours. So read the two parts of stage a apart: the 2M
rows compare the engines on equal terms. The 10M rows show what happens on a machine that is too small for HNSW. They do not show
that HNSW is slow on a machine that is large enough. `report.py` writes a note for each index that does not fit.

### Before a run

- **Power.** Set the power mode to Performance (Settings, Power; or `powerprofilesctl set performance`). `fit` shows the mode.
- **Memory.** A desktop with a browser can hold 6 GB or more. Stage a needs 25.5 GB free. `up` refuses if the memory is not free.
- **Suspend.** From `up` to `down`, `systemd-inhibit` keeps the computer from going to sleep. It does not stop you from closing a
  laptop's lid, from a shutdown, or from a restart after an update. Turn automatic updates off for the time of the run.
- **systemd-oomd.** Fedora runs it by default. When memory runs short it ends whole groups of programs, and it can end a virtual machine. The
  test would then show a lost machine that no event caused. `fit` says if it is active. The free memory that `up` asks for is the first protection. For a run of
  a day you can also stop it (`sudo systemctl stop systemd-oomd.service systemd-oomd.socket`) and start it again afterwards.
- **SSD.** `fit` refuses a hard disk. Stage b writes about 200 row changes a second to three databases on one drive: by our figure of 8.4 KB of
  log for each change, about 170 GB of log in 28 hours for each database and 0.5 TB for all three, before checkpoints and index builds. Expect 1 to 2 TB
  for the stage. A usual 1 TB drive is rated for about 600 TB. This is also why the plan says 200 and not 500.
- **btrfs.** This is Fedora's default file system. It writes each changed block to a new place and adds a checksum. A drive image that a database
  writes to at random then falls into very many pieces and becomes slow, and that would change the results. `fit` turns this off for the image
  directory (`chattr +C` on the empty directory: it holds for files made later). The directory is `~/.local/share/calipers-lab`, or `VM_DIR`.

### Downloads

| What | Size | At 100 Mbit/s |
|---|---|---|
| Ubuntu 24.04 image, once (pinned by SHA-256) | 0.6 GB | 1 min |
| Packages, for each machine | about 0.5 GB (an estimate) | 1 min |
| Stage b: Cohere, 1M rows | 4.7 GB | 7 min |
| Stage a, only 2M rows | 9.5 GB | 13 min |
| Stage a, with 10M rows | 47.2 GB | 1 h 5 min |
| Stage c: LAION, 4 files, to three places | 25.5 GB | 34 min |
| **All** | **about 83 GB** | **about 2 h** |

On a slow line, take `cohere10m...` out of `A_RUNS` in `vm.env` and leave out stage c. Then it is about 20 GB. `fit` prints these numbers for your sizes.

### How it works, and what it leaves alone

- Each machine is a qemu process of your own user, with KVM. All share one read-only Ubuntu image. Each has its own system drive and a separate
  data drive in the place of the NVMe drive. `cache=none` keeps the host from holding writes that a killed machine would lose.
- **The network is in a private network namespace.** The machines reach each other and the internet. Nothing listens on your computer's
  addresses, and no rule, bridge or service of the computer changes. The kernel removes it all when the last process ends. This is simpler than
  libvirt's bridge: that one needs a helper with root's rights, and `cut` and the delay would need `sudo`.
- `stop` is `kill -9` of qemu, and a new empty data drive, as on AWS. `cut` takes the machine off the bridge. `heal` puts it back.
- Machines in different zones get a delay of 0.8 ms for a round trip (`VM_ZONE_RTT_MS`).
- `down` ends only the processes whose number and start time `up` wrote down. It deletes only its own files, and lists what is left.
  `down --image` deletes the Ubuntu image too.

A killed qemu is not a lost power supply. The writes that the guest had flushed are safe with the host's kernel. So this
way tests Postgres and Patroni, and not the drive's own promise to keep a flushed write.

## Way 2: AWS for under 20 USD

```sh
export LAB_EXTRA=cheap.env LAB_PROVIDER=aws
./aws.sh plan b                 # shows the machines and the worst case. It rents nothing
./run.sh start smoke; ./run.sh watch smoke; ./run.sh done smoke; ./run.sh report; python3 report.py results/cheap/smoke; ./aws.sh down
./run.sh start b                # then, in a second terminal:
./run.sh events                 # loss of the primary's machine, and a cut network, twice each
./run.sh start a                # can run beside b
./run.sh report; ./aws.sh down  # fetch first, then end everything. Read the list that down prints
```

| Stage | Machines | USD an hour | Hours | Machines | Worst case |
|---|---|---|---|---|---|
| smoke | i8g.large | 0.1716 | 2 | 0.34 | 0.54 (3 h) |
| b | 3 x i8g.large in 3 zones, c8i.large | 0.6085 | 6 | 3.65 | 8.50 (7 h, 4.00 of it traffic) |
| a | i8g.xlarge, c8i.large | 0.4369 | 4 | 1.75 | 2.28 (5 h) |
| **Sum** | | | | **5.74** | **11.32** |

With the traffic of stage b and the disks, expect about 10 USD. `up` refuses a stage that would pass 20 USD in the worst case.

- **It leaves out the speed test on x86.** Way 1 does that for nothing. Here stage a runs only on Arm, on the same 2M rows, with pg_calipers and two
  HNSW builds, so that you can compare the two processors.
- **Stage b runs for 5 hours**, with every event twice, except the restore: it needs a spare machine, and way 1 does it. Three criteria need 24 hours or 1,000
  checks. They come out as `not run (too short)`. The exit code is then 2, not 0. Judge those by way 1.
- **The smoke stage runs on Arm**, as nothing here has run on Arm before.
- The quota: 16 vCPUs for all three stages at once. Ask for 32 (`./aws.sh quota 32`). Everything under "Before you start" and "What protects your
  money" holds here too.
- The prices of the machines are from AWS's price list of 2026-12-24. Traffic is an estimate.

If way 1 has not run, run it first. Each error that it finds is an hour you do not rent.

## Way 3: AWS in full

### The stages

| Stage | Machines | Question |
|---|---|---|
| smoke | 1 x c8i.2xlarge | Do all scripts run on a real machine? Its numbers mean nothing. |
| a | i7i.4xlarge, i8g.4xlarge, c8i.4xlarge | At equal recall, is pg_calipers faster than HNSW, and where does it lose to any engine? |
| b | 3 x i8g.4xlarge in 3 zones, c8i.4xlarge, c8g.2xlarge | Does a cluster keep every commit and give correct answers for a day, through failures? |
| c | i7i.8xlarge, c8i.4xlarge | Does it hold recall and latency on 100 million rows? |
| c4 | 4 x i8g.4xlarge, added to stage c | Do four machines answer more queries than one? |
| d (optional) | RDS, 2 x c8i.2xlarge | Can a machine with pg_calipers serve searches for a managed Postgres that cannot load it? |

**Stage a.** Data: Cohere, 10 million rows of 768 dimensions, and OpenAI, 1 million rows of 1,536 dimensions, both as 16-bit floats.
10,000 rows of each set leave the table and become extra queries. Their true neighbors are computed exactly and compared with sequential
scans on 20 queries. Engines: pg_calipers (its default lists, and 4 x sqrt(rows) lists), pgvector 0.8.7 HNSW with (m, ef_construction) of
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

**Stage c.** LAION, 100 million rows of 768 dimensions, L2, as 16-bit floats. pg_calipers first, then PRISM, then HNSW (16, 64) if its build
ends in 8 hours. Then the same rows as four shards of 25 million.

**Stage d.** A table on RDS goes to a machine with pg_calipers by logical replication. The stage measures the copy, the lag under 500 changed
rows a second, and what happens when the machine is off for 30 minutes.

### Cost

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

### Timetable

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

### Run it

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

## Pass criteria

They are the same for all three ways.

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
| c | Four machines give at least 2 times the queries a second of one, at the same recall |
| d | Lag p95 at most 1 s; the slot survives 30 minutes; level again in 15 minutes; 0 rows differ; 0 wrong answers |

Three rules need a warning:

- **Stage a, latency.** Each engine runs at a share of its *own* capacity. An engine with three times the capacity then gets three times the
  queries. The rule is strict for the faster engine. In the local dry run pg_calipers had 3.3 times the queries a second and still failed some
  of these checks.
- **Stage c, four machines.** The criterion was 3 times. It was changed to 2 on 2026-12-24, before any run, for a reason of arithmetic. Each query
  goes to all four shards. A shard has a quarter of the rows, but a list index does about half of the work on a quarter of the rows. The four
  machines have 64 vCPUs against 32. That gives 2 x 2 = 4 times at the very best, and less with the cost of merging. The result lines also hold one shard
  alone and the queries a second for each vCPU.
- **Stage c, one build.** One machine and one build give no spread. A second build can differ by some percent.

## Before you start on AWS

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

**3. An IAM user** with [iam-policy.json](iam-policy.json) and nothing else. It can rent only the machine types of the two plans, only in
us-east-1, and only with the tag `Project=calipers-lab`. It can stop, change and end only what has that tag. If you change `REGION` or a machine
type, change the policy too.

**4. A budget alarm**: `./aws.sh alarm you@example.com`. It mails you at 50%, 80% and 100%. AWS updates costs some hours late, so the alarm is a
second net. It counts the whole account, not only this test.

**5. Settings**: read [config.env](config.env). `BUDGET_USD` is the limit that `aws.sh up` obeys.

## What protects your money

- `up` adds the worst case of the new stage to what is committed. If the sum passes `BUDGET_USD` it refuses and makes nothing.
- Each machine has a timer that powers it off at its deadline. A power-off terminates it. `up` ends a machine whose timer it cannot confirm.
- Every resource has the tags `Project=calipers-lab` and `Run=ID`. `down` works by tag. `aws.sh list` shows what any run left behind.
- RDS has no such timer. Stage d costs money until you run `down`.
- A machine that hangs may not power off. Look at the console after the deadline.

Security: SSH is open only to your address. All other ports are open only to the machines of the run. The machines use IMDSv2 only and have no
IAM role. Postgres trusts the addresses of the run's machines without a password, so do not put your own data on them.

## Read the result

`report.py` prints the measurements, every loss of pg_calipers against any engine, and one line for each criterion: `pass`, `FAIL` or
`not run`, with the reason if the run was too short or too small. It exits with 0 if all passed, 1 if one failed, and 2 if none failed but one was not run. It drops no line. It counts lines that it
cannot read, and it fails the run for them.

- **"calipers" is judged by its best build, HNSW by its best build.** Both are chosen by queries a second at that target.
- **A failed criterion is a result.** Do not change `criteria.json` and run the report again.
- **`not run`** on the update events is normal if there is no next release.
- Compare the two processors of stage a separately. Do not average them.
- The soak's searches ask some tenants for more rows than they have. The report prints how many searches gave fewer rows than asked.
- A gap at `reindex` or `switchover` counts from the first unanswered search to the next answer from any connection.

## What this does not prove

- It does not prove correctness in general. Stage b can show a lost commit or a wrong answer. It cannot show that there are none.
- It says nothing about other data, dimensions above 1,536, `vector` (32-bit) columns, or Postgres 17.
- One day is not a year. Slow leaks under 10% a day pass.
- One computer, or a few machine types in one region. Network disks (EBS) are not tested: all data is on local NVMe drives.
- It does not test a loss of two nodes, a corrupt disk, or an operator's mistake.
- Qdrant, VectorChord and PRISM run with settings from their documents. Their authors may know better ones.
- The choices in this plan can favor pg_calipers without intent. Let a person outside the project read `criteria.json` and `stage_a.py` before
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

**On 2026-12-27 the whole smoke stage passed on Fedora 41** (KVM, SELinux, btrfs, Ryzen 5 7600) with pg_calipers 0.6.0: all four parts, all engines as services, the 16 GB limit, and Postgres from apt.postgresql.org. 730 result
lines, no lost row, no wrong answer. The first try found three faults in the scripts, and the second two in the measure (P167 in `research/vec/results/JOURNAL.md`). Way 1 needs no `sudo` there: `genisoimage` serves in place of `xorriso`.

The rest of this section is from 2026-12-24, on one shared 4-core x86 machine that other jobs kept busy. The speeds below are not results.

| Part | How it was tried | Result |
|---|---|---|
| `aws.sh`, `run.sh` | moto, a mock of AWS on loopback, with stand-ins for ssh and rsync (`dryrun.sh`) | up, refusal over the budget, status, stop, start, cut, heal, `run.sh events`, RDS, down, the list of leftovers, and the plan for 20 USD with its refusal: all 42 checks pass. The mock does not know EC2 quotas |
| `vm.sh` | Two emulated machines on a computer without KVM and without Fedora, 1 virtual CPU and 1.8 GB each | up, ssh, push, status, list, stop, start, cut, heal, down: all work. A cut lost all packets, and heal lost none. After stop and start the data drive was blank and the system drive was whole. `fit` was tried with pretended sizes of 16, 32 and 64 GB |
| `node.sh setup` for a cluster machine | In one of those two machines | All steps but the last ended: packages, data drive, kernel settings, pgvector, the package of 0.3.1 (then pg_proven), etcd, Patroni; `loadgen` compiled. The Python packages were still being installed when the time for the test was over. `node.sh patroni START` then ran etcd and Patroni as systemd services for the first time: one node, leader with the lock, pg_calipers loaded, an index built and used. Three things differ from a real run: Postgres 18.7 came from a stand-in package of a local build, most of pgvector was compiled outside, and two of Ubuntu's background jobs were off, as they are slow under emulation |
| `loadgen` | A real Postgres 18.7 with 49,000 rows; a real Qdrant | Closed loop, open loop, Zipf parameter, shards. A SIGKILL of the server in the open loop: one gap of 2.10 s in the log, 164 errors, all queries answered later |
| stage a | 49,000 rows, all six engines at recall 0.95, with short times; pg_calipers and one HNSW build at 0.99 too | Runs from end to end. Not tried: the 16 GB limit, the full matrix |
| stage b | Three Patroni nodes and one etcd on loopback, 20,000 rows, soaks of 2 to 3 minutes | Switchover (gap 2.5 s), SIGKILL (gap 3.1 s), Patroni and Postgres of the primary killed together (gap 19.4 s: the leader key lives 20 s), reindex, point-in-time restore: 0 acknowledged commits lost, 0 wrong answers. Each event ran one to three times |
| stage c | 8,000 rows on one server and on four shards; the real LAION queries and neighbors were read | Runs from end to end. No LAION row file was loaded |
| stage d | 4,000 rows between two local servers, off for 12 s | Runs from end to end, 0 rows differ |
| `report.py` | The real lines of stage a, and 22 made-up sets; then 11 more sets for small runs | Each made-up failure gives a `FAIL` and exit 1. A missing event, a run that is too short or too small, and shards on one computer give `not run` with the reason, and exit 2 |
| `smoke.sh` | Parts b, c and d | c and d passed. b ran to the end but did not pass: the local disk had no room for a new table, so it reused one that was loaded with another number of tenants, and the row check reported that difference. Part a had not run then |

The unpacking of Qdrant's image ran here for both architectures; its x86 binary starts on Ubuntu 24.04.

**Never run anywhere:** `vm.sh` with more than two machines; stage a with 2 or 10 million rows, and stage c with 4 of its 100 files (only the exact search behind their truth was tested, on 5,000
rows); Patroni on three machines; any Arm machine; the IAM
policy; a real forced stop on AWS and the packet filter of `cut` there; the full-disk event with a drive for each node; the update events; a real RDS; any run at full size.
Expect errors in these parts.

## Files

| File | What it does |
|---|---|
| `config.env`, `smoke.env` | Settings, prices, pinned versions with checksums; the small sizes of the smoke stage |
| `vm.env`, `cheap.env` | The sizes of way 1 (`vm.sh fit` writes it) and of way 2 |
| `rehearse.env` | Stage b of way 1 in small: five machines and every event in 2.5 hours, on 13 GB of memory. Run it before the 28 hours |
| `criteria.json` | The pass criteria |
| `aws.sh` | Rents, reaches and ends machines |
| `vm.sh` | The same for virtual machines on this computer |
| `reach.sh` | Shared by both: ssh, copies to and from the machines |
| `run.sh` | Sets up and starts a stage, on AWS or in virtual machines; stage b's two machine events |
| `node.sh` | What runs on a machine: drives, Postgres, extensions, engines, Patroni, services, counters |
| `lab.py` | Shared: data with checksums, exact truth, loading, tuning, result lines |
| `loadgen.c` | The load generator |
| `image.py` | Qdrant's Docker image as files, without Docker |
| `stage_a.py` to `stage_d.py`, `smoke.sh` | The stages |
| `report.py` | Judges the results |
| `dryrun.sh` | Tries `aws.sh` and `run.sh` on a mock of AWS |
| `iam-policy.json` | The least rights that the scripts need |
| `data.etags` | Size and checksum of each of the 118 data files (268.8 GB) |
