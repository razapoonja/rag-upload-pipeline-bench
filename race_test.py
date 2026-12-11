import os
import argparse
import json
import threading
import time
import uuid

import psycopg
from psycopg_pool import ConnectionPool

DSN = os.environ.get("PG_DSN", "host=127.0.0.1 port=5433 user=postgres dbname=postgres")

CLAIM = ("update uploads set state='SCANNING', attempt=attempt+1, lease_until=now() + interval '1 second' "
         "where id=%s and (state='UPLOADED' or (state='SCANNING' and lease_until < now())) returning attempt")
FINISH_FENCED = ("update uploads set state='CLEAN', lease_until=null, version_id=%s "
                 "where id=%s and state='SCANNING' and attempt=%s")
FINISH_NAIVE = ("update uploads set state='CLEAN', lease_until=null, version_id=%s "
                "where id=%s and state='SCANNING' and %s > 0")


def main(pairs, naive):
    with psycopg.connect(DSN, autocommit=True) as c:
        c.execute(open("schema.sql").read())
        ids = [uuid.uuid4() for _ in range(pairs)]
        with c.cursor().copy("copy uploads (id, tenant_id, state) from stdin") as cp:
            for i in ids:
                cp.write_row((i, 1, "UPLOADED"))
    pool = ConnectionPool(DSN, min_size=20, max_size=60, open=True)
    finish_sql = FINISH_NAIVE if naive else FINISH_FENCED
    out = {"a_accepted": 0, "b_accepted": 0, "a_rejected": 0, "b_rejected": 0}
    lock = threading.Lock()

    def one(uid):
        def claim():
            with pool.connection() as conn:
                return conn.execute(CLAIM, (uid,)).fetchone()[0]

        def finish(who, attempt):
            with pool.connection() as conn:
                n = conn.execute(finish_sql, (f"result-from-{who}-attempt-{attempt}", uid, attempt)).rowcount
            with lock:
                out[f"{who}_{'accepted' if n == 1 else 'rejected'}"] += 1

        a_attempt = claim()
        res = {}

        def b():
            time.sleep(1.2)
            res["b"] = claim()
            time.sleep(0.8)
            finish("b", res["b"])

        tb = threading.Thread(target=b)
        tb.start()
        time.sleep(1.5)
        finish("a", a_attempt)
        tb.join()

    threads = [threading.Thread(target=one, args=(u,)) for u in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    with pool.connection() as conn:
        stale = conn.execute(
            "select count(*) from uploads where version_id like 'result-from-a-%'"
        ).fetchone()[0]
    pool.close()
    out["mode"] = "naive" if naive else "fenced"
    out["final_rows_holding_stale_result"] = stale
    print(json.dumps(out))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--pairs", type=int, default=500)
    ap.add_argument("--naive", action="store_true")
    a = ap.parse_args()
    main(a.pairs, a.naive)
