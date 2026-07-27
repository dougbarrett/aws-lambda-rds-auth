"""
Databricks Job entry point (Python script / Python wheel task) proving the IAM
auth path works from a Databricks cluster. Uses the exact same iam_mysql_auth.get_connection
call as the Lambda handler -- the only difference is where parameters come from
(argparse here, environment variables there) and where credentials come from
(the cluster's instance profile here, the Lambda execution role there).
"""

import argparse
import os
import sys

# When this runs as a Databricks workspace file, iam_mysql_auth/ sits next to this
# script rather than being pip-installed. Putting this file's directory on sys.path
# makes that import work without a wheel build; it's a no-op everywhere else.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from iam_mysql_auth import get_connection  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="Verify IAM-auth connectivity to Aurora MySQL from a Databricks job")
    parser.add_argument("--db-host", required=True)
    parser.add_argument("--db-port", type=int, default=3306)
    parser.add_argument("--region", required=True)
    parser.add_argument("--db-user", required=True)
    parser.add_argument("--db-name", required=True)
    parser.add_argument("--ssl-ca-path", default="/dbfs/FileStore/rds-ca/global-bundle.pem")
    args = parser.parse_args()

    connection = get_connection(
        host=args.db_host,
        port=args.db_port,
        region=args.region,
        db_user=args.db_user,
        database=args.db_name,
        ssl_ca_path=args.ssl_ca_path,
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT NOW() AS server_time, CURRENT_USER() AS db_user")
            server_time, db_user = cursor.fetchone()
        print(f"Connected via IAM auth. server_time={server_time} db_user={db_user}")
    finally:
        connection.close()


if __name__ == "__main__":
    main()
