# Upload pipeline benchmarks

Benchmarks and failure tests for the state table, outbox and scanner checks described in the article [What a production-grade RAG pipeline looks like, from upload to search](https://medium.com/p/317536e99939).

## Setup

- VM: 2 vCPUs (Intel Xeon 2.1 GHz), 7 GB RAM. Postgres and the Python test driver share the same 2 cores.
- Postgres 16.15, `fsync` and `synchronous_commit` on (default durability), `shared_buffers = 1GB`.
- Python 3.13, psycopg 3.3, pikepdf 10.16, oletools, yara-x, magika 0.6.

## Files

- `schema.sql`: uploads, outbox and finishes tables.
- `pipeline_bench.py`: confirm with outbox row, relay with `FOR UPDATE SKIP LOCKED`, claim with lease and attempt, fenced finish, sweeper. Optional failure injection.
- `race_test.py`: the slow-worker race, with and without the attempt check.
- `make_corpus.py`: generates 692 test files (clean Office, PDF, text, HTML, zips, plus planted bad samples and two zip bombs).
- `scanner.py`, `scan_bench.py`: the scanner checks and their per-file CPU cost.

## Results

### Throughput (no failures injected)

50,000 files through create, confirm (state change plus outbox row in one transaction), relay (batches of 500), claim and fenced finish.

| Metric | Value |
| --- | --- |
| Files per second, end to end | 864 |
| Transactions per second | about 2,750 |
| Confirm transaction p50 / p99 | 7.6 ms / 29.3 ms |
| Claim p50 / p99 | 5.1 ms / 23.9 ms |
| Fenced finish p50 / p99 | 6.8 ms / 28.6 ms |
| Relay batch of 500 p50 / p99 | 8.6 ms / 28.9 ms |

A million files a day averages 12 files a second; 864 is about 7 times a 10x peak.

### Everything failing at once

20,000 files, 32 workers, 2-second leases, 3-second queue visibility timeout:

- 20% duplicate storage events (4,009)
- 10% duplicate queue deliveries (2,151)
- relay crashing after publishing, before marking rows sent, in 5% of batches (181 crashes)
- 3% of workers dying mid-scan (640)
- 2% of workers stalling past their lease (402)

Result: all 20,000 files reached CLEAN, each with exactly one accepted finish, and every accepted finish carried the file's final attempt number. No outbox row was left unsent.

### Without lease takeover (first-draft claim: `state = 'UPLOADED'` only)

Same failures: 588 files stuck in SCANNING for good, one for every worker that died.

### The slow-worker race, 500 times

Worker A claims, stalls past its 1-second lease; worker B takes over; A wakes up and finishes; B finishes.

| Finish condition | A's stale finish | B's finish | Files left holding A's stale result |
| --- | --- | --- | --- |
| `attempt = :attempt` | 500 rejected | 500 accepted | 0 |
| no attempt check | 500 accepted | 500 rejected | 500 |

### Scanner checks (single process, CPU time per file)

692 files: 470 clean (Office, PDF, text, HTML, zips) and 222 planted bad samples.

| Category | Files | p50 CPU | p99 CPU | Verdict |
| --- | --- | --- | --- | --- |
| Clean DOCX | 150 | 2.4 ms | 3.2 ms | all clean |
| Clean XLSX | 100 | 1.8 ms | 7.0 ms | all clean |
| Clean PDF (1 to 100 pages) | 150 | 9.6 ms | 99.5 ms | all clean |
| PDF with OpenAction JavaScript | 20 | 3.1 ms | 97.5 ms | all blocked |
| PDF with JavaScript inside object streams | 20 | 21.9 ms | 71.9 ms | all blocked |
| PDF with page /AA trigger | 20 | 7.3 ms | 94.3 ms | all blocked |
| PDF with white 1-point text | 20 | 1.6 ms | 10.0 ms | all flagged (warn) |
| DOCX with vbaProject.bin part | 20 | 2.0 ms | 2.3 ms | all blocked |
| DOCX with remote template | 20 | 2.1 ms | 2.2 ms | all blocked |
| EICAR test file | 20 | under 0.1 ms | 0.1 ms | all blocked |
| EICAR inside a zip inside a zip | 20 | 0.1 ms | 0.2 ms | all blocked |
| HTML with script, SVG with onload | 40 | under 0.1 ms | 2.0 ms | all blocked |
| .pdf that is really a zip | 20 | under 0.1 ms | under 0.1 ms | all blocked |

Overall: mean 8.3 ms, p50 2.0 ms, p99 97.6 ms. No clean file was flagged.

- PDF structure checks alone: p50 0.46 ms, p99 2.8 ms. Walking every page's content stream for white or tiny text costs about 1 ms per page, so the p99 is the 100-page PDFs.
- Magika type detection: about 7.6 ms CPU per file (p50), on top of the checks above. It labelled every .pdf-named zip as a zip.
- Zip bombs: a quoted-overlap zip was rejected by Python 3.13's zipfile ("Overlapped entries ... possible zip bomb"); a zip whose directory claims 1,000 bytes for 512 MB of zeros was rejected with a CRC error after reading 1,000 bytes. Both in under 5 ms.

The bad samples are synthetic. They show the checks run and what they cost; they say nothing about catching real-world malware.

## Run it

Start Postgres 16 and install the packages:

```
docker run -d --name pg16 -e POSTGRES_HOST_AUTH_METHOD=trust -p 5433:5432 postgres:16
pip install -r requirements.txt
```

Set `PG_DSN` to use another database. Results are written to `result_<mode>.json`; the runs above are in `results/`. `make_corpus.py` writes the test files to `corpus/`, including the EICAR test string and two zip bombs, so it isn't checked in.

```
python3 pipeline_bench.py --mode throughput --n 50000
python3 pipeline_bench.py --mode chaos --n 20000 --lease 2 --visibility 3 --scan-ms 5 --event-dup 0.2 --broker-dup 0.1 --relay-crash 0.05 --relay-batch 200 --die-p 0.03 --slow-p 0.02 --sweep 0.5 --workers 32
python3 pipeline_bench.py --mode naive_claim --naive-claim --n 20000 --lease 2 --visibility 3 --scan-ms 5 --event-dup 0.2 --broker-dup 0.1 --relay-crash 0.05 --relay-batch 200 --die-p 0.03 --slow-p 0.02 --sweep 0.5 --workers 32 --timeout 90
python3 race_test.py --pairs 500
python3 race_test.py --pairs 500 --naive
python3 make_corpus.py && python3 scan_bench.py
```

