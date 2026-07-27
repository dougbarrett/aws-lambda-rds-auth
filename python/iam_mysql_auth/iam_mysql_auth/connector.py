import threading
import weakref

import boto3
import pymysql

# Building a boto3 Session + client per call costs ~400ms, because credential resolution
# for an assume-role profile makes an STS call. The signing itself is local and takes
# ~0.08ms. Caching the client keeps that cost to first use only. Clients refresh their
# own credentials, so a cached one stays valid for the life of the process.
_DEFAULT_CLIENTS = {}                      # region -> client (no explicit session)
_SESSION_CLIENTS = weakref.WeakKeyDictionary()  # session -> {region: client}
_LOCK = threading.Lock()


def _rds_client(region, session=None):
    with _LOCK:
        if session is None:
            client = _DEFAULT_CLIENTS.get(region)
            if client is None:
                client = boto3.Session().client("rds", region_name=region)
                _DEFAULT_CLIENTS[region] = client
            return client

        per_region = _SESSION_CLIENTS.get(session)
        if per_region is None:
            per_region = {}
            _SESSION_CLIENTS[session] = per_region
        client = per_region.get(region)
        if client is None:
            client = session.client("rds", region_name=region)
            per_region[region] = client
        return client


def generate_auth_token(*, host, port, region, db_user, session=None):
    """Generate a 15-minute IAM auth token for the given DB user.

    Credentials come from whatever the ambient environment provides (a Lambda
    execution role, a Databricks cluster instance profile, a Unity Catalog service
    credential, or a locally-assumed role) -- nothing here is runtime-specific.
    """
    client = _rds_client(region, session)
    return client.generate_db_auth_token(DBHostname=host, Port=port, DBUsername=db_user)


def get_connection(*, host, port, region, db_user, database, ssl_ca_path, connect_timeout=10, session=None):
    """Generate a fresh token and open one new IAM-authenticated connection.

    The token is only checked when a connection is established, not for the
    lifetime of an open connection -- call this once per new connection, not
    once per query, and don't try to swap the token on an already-open one.
    """
    token = generate_auth_token(host=host, port=port, region=region, db_user=db_user, session=session)
    return pymysql.connect(
        host=host,
        port=port,
        user=db_user,
        password=token,
        database=database,
        ssl_ca=ssl_ca_path,
        connect_timeout=connect_timeout,
    )
