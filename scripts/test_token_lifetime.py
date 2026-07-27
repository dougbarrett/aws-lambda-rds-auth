"""Find the ACTUAL point at which RDS stops accepting an IAM auth token.

The token embeds X-Amz-Expires=900 (15 minutes), but that is what the token *claims*,
not necessarily what the server enforces. This generates one token and retries a NEW
connection with it on a fixed interval until it is refused, reporting the elapsed time
of the last acceptance and the first rejection.

Usage:
  python test_token_lifetime.py --db-host ... --region ... --db-user ... --db-name ... \
      --ssl-ca-path ... [--max-min 45] [--interval 60]
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone

import pymysql

from iam_mysql_auth import generate_auth_token


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db-host", required=True)
    p.add_argument("--db-port", type=int, default=3306)
    p.add_argument("--region", required=True)
    p.add_argument("--db-user", required=True)
    p.add_argument("--db-name", required=True)
    p.add_argument("--ssl-ca-path", required=True)
    p.add_argument("--max-min", type=float, default=45.0)
    p.add_argument("--interval", type=int, default=60)
    p.add_argument("--out", default="-")
    a = p.parse_args()

    token = generate_auth_token(host=a.db_host, port=a.db_port,
                                region=a.region, db_user=a.db_user)
    start = time.monotonic()
    generated_utc = datetime.now(timezone.utc).isoformat()
    print(f"token generated at {generated_utc}", flush=True)

    attempts = []
    last_accepted = None
    first_rejected = None

    while (time.monotonic() - start) < a.max_min * 60:
        elapsed = time.monotonic() - start
        rec = {"elapsed_seconds": round(elapsed, 1),
               "elapsed_minutes": round(elapsed / 60, 2)}
        try:
            c = pymysql.connect(host=a.db_host, port=a.db_port, user=a.db_user,
                                password=token, database=a.db_name,
                                ssl_ca=a.ssl_ca_path, connect_timeout=15)
            c.close()
            rec["accepted"] = True
            last_accepted = rec["elapsed_seconds"]
        except Exception as e:  # noqa: BLE001
            rec["accepted"] = False
            rec["error"] = f"{type(e).__name__}: {e}"[:200]
            if first_rejected is None:
                first_rejected = rec["elapsed_seconds"]
        attempts.append(rec)
        print(f"t+{elapsed/60:5.1f} min  accepted={rec['accepted']}"
              + ("" if rec["accepted"] else f"  {rec.get('error','')[:90]}"), flush=True)

        # Stop once we have two consecutive rejections (boundary confirmed).
        if len(attempts) >= 2 and not attempts[-1]["accepted"] and not attempts[-2]["accepted"]:
            break

        time.sleep(a.interval)

    out = {
        "token_generated_utc": generated_utc,
        "token_claims_expires_seconds": 900,
        "interval_seconds": a.interval,
        "last_accepted_seconds": last_accepted,
        "first_rejected_seconds": first_rejected,
        "boundary_between_seconds": [last_accepted, first_rejected]
        if first_rejected else None,
        "attempts": attempts,
    }
    text = json.dumps(out, indent=2)
    if a.out == "-":
        print(text)
    else:
        with open(a.out, "w") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
