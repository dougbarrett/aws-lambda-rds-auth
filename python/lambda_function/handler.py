import json
import os
import uuid

from iam_mysql_auth import get_connection

DB_HOST = os.environ["DB_HOST"]
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_IAM_USER = os.environ["DB_IAM_USER"]
DB_NAME = os.environ["DB_NAME"]
DB_SSL_CA_PATH = os.environ.get(
    "DB_SSL_CA_PATH", os.path.join(os.path.dirname(__file__), "global-bundle.pem")
)
REGION = os.environ["AWS_REGION"]  # set automatically by the Lambda runtime

TABLE = "demo_events"

DDL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
  id         BIGINT AUTO_INCREMENT PRIMARY KEY,
  run_id     VARCHAR(64)  NOT NULL,
  source     VARCHAR(32)  NOT NULL,
  note       VARCHAR(255),
  amount     INT          NOT NULL DEFAULT 0,
  created_at DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX idx_run_id (run_id)
) ENGINE=InnoDB
"""


def _connect():
    return get_connection(
        host=DB_HOST,
        port=DB_PORT,
        region=REGION,
        db_user=DB_IAM_USER,
        database=DB_NAME,
        ssl_ca_path=DB_SSL_CA_PATH,
    )


def handler(event, context):
    """CRUD demo. action=write (default) creates the table and writes rows;
    action=read returns rows for a given run_id so another runtime can verify them."""
    action = (event or {}).get("action", "write")
    connection = _connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT CURRENT_USER()")
            db_user = cursor.fetchone()[0]

            if action == "read":
                run_id = event["run_id"]
                cursor.execute(
                    f"SELECT run_id, source, note, amount FROM {TABLE} "
                    "WHERE run_id=%s ORDER BY id",
                    (run_id,),
                )
                rows = [
                    {"run_id": r[0], "source": r[1], "note": r[2], "amount": r[3]}
                    for r in cursor.fetchall()
                ]
                return {"statusCode": 200, "body": json.dumps(
                    {"action": "read", "db_user": db_user, "run_id": run_id, "rows": rows})}

            run_id = (event or {}).get("run_id") or str(uuid.uuid4())

            cursor.execute(DDL)  # CREATE

            cursor.executemany(  # INSERT
                f"INSERT INTO {TABLE} (run_id, source, note, amount) VALUES (%s,%s,%s,%s)",
                [
                    (run_id, "lambda", "written by aws lambda execution role", 100),
                    (run_id, "lambda", "second row", 250),
                    (run_id, "lambda", "row to be deleted", 999),
                ],
            )
            inserted = cursor.rowcount

            cursor.execute(  # UPDATE
                f"UPDATE {TABLE} SET amount=amount+1 WHERE run_id=%s AND note='second row'",
                (run_id,),
            )
            updated = cursor.rowcount

            cursor.execute(  # DELETE
                f"DELETE FROM {TABLE} WHERE run_id=%s AND note='row to be deleted'",
                (run_id,),
            )
            deleted = cursor.rowcount

            connection.commit()

            cursor.execute(
                f"SELECT COUNT(*), COALESCE(SUM(amount),0) FROM {TABLE} WHERE run_id=%s",
                (run_id,),
            )
            remaining, total = cursor.fetchone()

        return {
            "statusCode": 200,
            "body": json.dumps({
                "action": "write",
                "db_user": db_user,
                "run_id": run_id,
                "inserted": inserted,
                "updated": updated,
                "deleted": deleted,
                "remaining_rows": remaining,
                "total_amount": int(total),
            }),
        }
    finally:
        connection.close()
