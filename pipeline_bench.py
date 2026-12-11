import os
import argparse
import json
import queue
import random
import statistics
import threading
import time
import uuid

import psycopg
from psycopg_pool import ConnectionPool

DSN = os.environ.get("PG_DSN", "host=127.0.0.1 port=5433 user=postgres dbname=postgres")


def pct(values, p):
    if not values:
        return 0.0
    s = sorted(values)
    k = min(len(s) - 1, max(0, int(round(p / 100 * (len(s) - 1)))))
    return s[k]


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.lat = {}
        self.count = {}

    def add(self, name, ms):
        with self.lock:
            self.lat.setdefault(name, []).append(ms)

    def inc(self, name, n=1):
        with self.lock:
            self.count[name] = self.count.get(name, 0) + n


class Broker:
    def __init__(self, visibility_s, dup_p, stats):
        self.q = queue.Queue()
        self.visibility_s = visibility_s
        self.dup_p = dup_p
        self.stats = stats

    def publish(self, msg):
        self.q.put(msg)
        if self.dup_p and random.random() < self.dup_p:
            self.q.put(dict(msg))
            self.stats.inc("broker_duplicates")

    def redeliver_later(self, msg):
        t = threading.Timer(self.visibility_s, self.q.put, args=(msg,))
        t.daemon = True
        t.start()


def timed(stats, name, fn):
    t0 = time.perf_counter()
    r = fn()
    stats.add(name, (time.perf_counter() - t0) * 1000)
    return r


def run(args):
    random.seed(args.seed)
    stats = Stats()
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute(open("schema.sql").read())

    pool = ConnectionPool(DSN, min_size=args.workers + args.confirmers + 4, max_size=args.workers + args.confirmers + 8, open=True)
    broker = Broker(args.visibility, args.broker_dup, stats)
    stop = threading.Event()
    ids = [uuid.uuid4() for _ in range(args.n)]
    tenants = [random.randint(1, 50) for _ in range(args.n)]

    t_start = time.perf_counter()
    with pool.connection() as conn:
        with conn.cursor() as cur:
            t0 = time.perf_counter()
            with cur.copy("copy uploads (id, tenant_id, state) from stdin") as cp:
                for i, t in zip(ids, tenants):
                    cp.write_row((i, t, "CREATED"))
            conn.commit()
            stats.add("create_bulk_total", (time.perf_counter() - t0) * 1000)

    events = queue.Queue()
    for i in ids:
        events.put(i)
        if args.event_dup and random.random() < args.event_dup:
            events.put(i)
            stats.inc("event_duplicates")

    def confirmer():
        while not stop.is_set():
            try:
                uid = events.get(timeout=0.2)
            except queue.Empty:
                if events.empty():
                    return
                continue
            version = "v1"

            def tx():
                with pool.connection() as conn:
                    with conn.transaction():
                        cur = conn.execute(
                            "update uploads set state='UPLOADED', version_id=%s, size=%s, updated_at=now() "
                            "where id=%s and state='CREATED'",
                            (version, random.randint(10_000, 5_000_000), uid),
                        )
                        if cur.rowcount == 1:
                            conn.execute(
                                "insert into outbox (topic, key, payload, traceparent) values ('scan', %s, %s, %s)",
                                (str(uid), json.dumps({"upload_id": str(uid), "version_id": version}), "00-" + uuid.uuid4().hex + "-" + uuid.uuid4().hex[:16] + "-01"),
                            )
                            return True
                        return False

            moved = timed(stats, "confirm_tx", tx)
            stats.inc("confirm_moved" if moved else "confirm_noop")

    def relay():
        while not stop.is_set():
            def batch():
                with pool.connection() as conn:
                    with conn.transaction():
                        rows = conn.execute(
                            "select id, payload from outbox where sent_at is null order by id limit %s for update skip locked",
                            (args.relay_batch,),
                        ).fetchall()
                        if not rows:
                            return 0
                        for _, payload in rows:
                            broker.publish(payload)
                        if args.relay_crash and random.random() < args.relay_crash:
                            stats.inc("relay_crashes_after_publish")
                            raise RuntimeError("relay crash")
                        conn.execute(
                            "update outbox set sent_at=now() where id = any(%s)", ([r[0] for r in rows],)
                        )
                        return len(rows)

            try:
                n = timed(stats, "relay_batch", batch)
            except RuntimeError:
                continue
            stats.inc("relayed", n)
            if n == 0:
                time.sleep(0.02)

    def worker():
        while not stop.is_set():
            try:
                msg = broker.q.get(timeout=0.2)
            except queue.Empty:
                continue
            uid = msg["upload_id"]

            def claim():
                with pool.connection() as conn:
                    with conn.transaction():
                        row = conn.execute(
                            "update uploads set state='SCANNING', attempt=attempt+1, "
                            "lease_until=now() + make_interval(secs => %s), updated_at=now() "
                            + ("where id=%s and state='UPLOADED' " if args.naive_claim else "where id=%s and (state='UPLOADED' or (state='SCANNING' and lease_until < now())) ")
                            + "returning attempt",
                            (args.lease, uid),
                        ).fetchone()
                        return row[0] if row else None

            attempt = timed(stats, "claim_tx", claim)
            if attempt is None:
                stats.inc("claim_noop")
                continue
            stats.inc("claims")
            if args.scan_ms:
                time.sleep(random.uniform(0, 2 * args.scan_ms) / 1000)
            r = random.random()
            if r < args.die_p:
                stats.inc("worker_deaths")
                broker.redeliver_later(msg)
                continue
            if r < args.die_p + args.slow_p:
                stats.inc("slow_workers")
                time.sleep(args.lease + random.uniform(0.5, 2.0))

            def finish():
                with pool.connection() as conn:
                    with conn.transaction():
                        cur = conn.execute(
                            "update uploads set state='CLEAN', lease_until=null, updated_at=now() "
                            + ("where id=%s and state='SCANNING' and %s > 0" if args.naive_finish else "where id=%s and state='SCANNING' and attempt=%s"),
                            (uid, attempt),
                        )
                        if cur.rowcount == 1:
                            conn.execute("insert into finishes (upload_id, attempt) values (%s, %s)", (uid, attempt))
                            return True
                        return False

            ok = timed(stats, "finish_tx", finish)
            stats.inc("finish_ok" if ok else "finish_fenced_out")

    def sweeper():
        while not stop.is_set():
            time.sleep(args.sweep)
            with pool.connection() as conn:
                rows = conn.execute(
                    "select id, version_id from uploads where state='SCANNING' and lease_until < now() limit 5000"
                ).fetchall()
                conn.commit()
            for uid, ver in rows:
                broker.q.put({"upload_id": str(uid), "version_id": ver})
            if rows:
                stats.inc("sweeper_requeued", len(rows))

    threads = [threading.Thread(target=confirmer, daemon=True) for _ in range(args.confirmers)]
    threads += [threading.Thread(target=relay, daemon=True) for _ in range(args.relays)]
    threads += [threading.Thread(target=worker, daemon=True) for _ in range(args.workers)]
    if args.sweep:
        threads.append(threading.Thread(target=sweeper, daemon=True))
    for t in threads:
        t.start()

    deadline = time.time() + args.timeout
    clean = 0
    while time.time() < deadline:
        time.sleep(0.5)
        with pool.connection() as conn:
            clean = conn.execute("select count(*) from uploads where state='CLEAN'").fetchone()[0]
        if clean == args.n:
            break
    elapsed = time.perf_counter() - t_start
    stop.set()
    time.sleep(0.5)

    with pool.connection() as conn:
        states = dict(conn.execute("select state, count(*) from uploads group by 1").fetchall())
        multi = conn.execute(
            "select count(*) from (select upload_id from finishes group by 1 having count(*) > 1) x"
        ).fetchone()[0]
        finished = conn.execute("select count(distinct upload_id) from finishes").fetchone()[0]
        unsent = conn.execute("select count(*) from outbox where sent_at is null").fetchone()[0]
        outbox_rows = conn.execute("select count(*) from outbox").fetchone()[0]
        max_attempt = conn.execute("select max(attempt) from uploads").fetchone()[0]
        mismatched = conn.execute(
            "select count(*) from uploads u join finishes f on f.upload_id=u.id where f.attempt <> u.attempt"
        ).fetchone()[0]
    pool.close()

    lat = {
        k: {"n": len(v), "p50_ms": round(pct(v, 50), 2), "p99_ms": round(pct(v, 99), 2), "mean_ms": round(statistics.mean(v), 2)}
        for k, v in stats.lat.items()
    }
    result = {
        "mode": args.mode,
        "n": args.n,
        "elapsed_s": round(elapsed, 2),
        "files_per_s": round(args.n / elapsed, 1),
        "states": states,
        "invariants": {
            "all_clean": states.get("CLEAN", 0) == args.n,
            "uploads_with_more_than_one_accepted_finish": multi,
            "uploads_with_accepted_finish": finished,
            "accepted_finish_attempt_differs_from_final_attempt": mismatched,
            "outbox_rows": outbox_rows,
            "outbox_unsent": unsent,
            "max_attempt": max_attempt,
        },
        "counts": stats.count,
        "latency": lat,
    }
    print(json.dumps(result, indent=2))
    with open(f"result_{args.mode}.json", "w") as f:
        json.dump(result, f, indent=2)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="throughput")
    ap.add_argument("--n", type=int, default=20000)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--confirmers", type=int, default=8)
    ap.add_argument("--relays", type=int, default=2)
    ap.add_argument("--relay-batch", type=int, default=500)
    ap.add_argument("--lease", type=float, default=120)
    ap.add_argument("--visibility", type=float, default=3)
    ap.add_argument("--scan-ms", type=float, default=0)
    ap.add_argument("--event-dup", type=float, default=0)
    ap.add_argument("--broker-dup", type=float, default=0)
    ap.add_argument("--relay-crash", type=float, default=0)
    ap.add_argument("--die-p", type=float, default=0)
    ap.add_argument("--slow-p", type=float, default=0)
    ap.add_argument("--sweep", type=float, default=0)
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--naive-claim", action="store_true")
    ap.add_argument("--naive-finish", action="store_true")
    run(ap.parse_args())
