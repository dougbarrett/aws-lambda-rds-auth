# Migrating a .NET codebase

How to move an existing .NET application from a stored MySQL password to Aurora MySQL IAM authentication with MySqlConnector, including the connection-pool leak that this change introduces if you do it the obvious way.

Everything measured below was run against a live Aurora Serverless v2 cluster (`8.0.mysql_aurora.3.08.0`, `min_capacity=0`, `max_capacity=1`) using MySqlConnector 2.3.x. Prerequisites — the `AWSAuthenticationPlugin` database user, the `rds-db:connect` policy, and the cluster resource id in the ARN — are not repeated here.

## What actually changes

| | Before | After |
|---|---|---|
| Password | Static secret from config/Secrets Manager | SigV4 presigned URL, generated locally per connect |
| Lifetime | Indefinite | Declares 900 s (15 min) |
| Where it is checked | Connect time | Connect time only — an already-open connection survives expiry (measured: 22 probes over 21.4 min, 7 of them past the TTL, all succeeded) |
| Failure mode | Wrong password → 1045 | Expired token *or* missing `rds-db:connect` → the same 1045 |
| Connection string | Constant | Changes on every rotation — this is the whole problem |

A token is signed for a specific hostname, port, region and database user. The IAM policy is cluster-scoped, not endpoint-scoped: one token authenticated against both the writer and the reader endpoint (measured). The recommendation is nonetheless to sign the endpoint you will actually connect to — nothing beyond that one writer/reader case was tested, so do not build on cross-host reuse.

## NuGet packages

```xml
<ItemGroup>
  <PackageReference Include="AWSSDK.RDS" Version="3.7.*" />
  <!-- Loaded BY REFLECTION when the credential chain resolves a profile that assumes a
       role (role_arn + source_profile). Omitting it compiles fine and throws at runtime. -->
  <PackageReference Include="AWSSDK.SecurityToken" Version="3.7.*" />
  <PackageReference Include="MySqlConnector" Version="2.3.*" />
</ItemGroup>
```

`AWSSDK.SecurityToken` is the trap. Nothing in your source references it, so the compiler is happy; the SDK reaches for it by reflection only when credential resolution needs `sts:AssumeRole`. Local development against an assume-role profile, and any deployment whose credentials come from a role chain, will fail at the first token generation. A build that passes proves nothing here — exercise the code path.

Note the shape of the failure: `RDSAuthTokenGenerator.GenerateAuthToken` signs locally and never contacts RDS. It succeeds for any principal, including one with no `rds-db:connect` at all. The database is what rejects an unauthorized token, so every authorization problem surfaces as a connect-time 1045, never as an error from the token call.

## Before and after

Before — password in configuration, one connection string for the process lifetime:

```csharp
using Microsoft.Extensions.Configuration;
using MySqlConnector;

public sealed class OrderRepository
{
    // "Server=<your-cluster-endpoint>;Port=3306;Database=<database>;
    //  User ID=<db-user>;Password=<secret>;SslMode=Required"
    private readonly string _connectionString;

    public OrderRepository(IConfiguration config) =>
        _connectionString = config.GetConnectionString("Aurora")
            ?? throw new InvalidOperationException("Missing connection string 'Aurora'.");

    public async Task<string?> GetStatusAsync(int orderId, CancellationToken ct)
    {
        await using var connection = new MySqlConnection(_connectionString);
        await connection.OpenAsync(ct);

        await using var command = new MySqlCommand(
            "SELECT status FROM orders WHERE id = @id", connection);
        command.Parameters.AddWithValue("@id", orderId);
        return (string?)await command.ExecuteScalarAsync(ct);
    }
}
```

After — the connection comes from a factory, and the repository no longer knows what a password is:

```csharp
using IamAuthMysqlDemo;
using MySqlConnector;

public sealed class OrderRepository
{
    private readonly IamTokenConnectionFactory _connections;

    public OrderRepository(IamTokenConnectionFactory connections) => _connections = connections;

    public async Task<string?> GetStatusAsync(int orderId, CancellationToken ct)
    {
        // Pooled: disposing returns the connection to the pool, it does not close the socket.
        await using var connection = await _connections.OpenConnectionAsync(ct);

        await using var command = new MySqlCommand(
            "SELECT status FROM orders WHERE id = @id", connection);
        command.Parameters.AddWithValue("@id", orderId);
        return (string?)await command.ExecuteScalarAsync(ct);
    }
}
```

The literal translation of "password becomes token" is this — the shape `dotnet/IamAuthMysqlDemo/Program.cs` uses for the one-shot demo (there it is the static `IamMysqlConnectionFactory`), with an explicit `ConnectionTimeout` added:

```csharp
using Amazon;
using Amazon.RDS.Util;
using MySqlConnector;

public static class MinimalIamConnection
{
    public static async Task<MySqlConnection> OpenAsync(
        RegionEndpoint region,
        string host,
        int port,
        string dbUser,
        string database,
        string sslCaPath,
        CancellationToken ct = default)
    {
        // Local SigV4 signing. No AWS API call, so this works without NAT/internet egress.
        var token = RDSAuthTokenGenerator.GenerateAuthToken(region, host, port, dbUser);

        var builder = new MySqlConnectionStringBuilder
        {
            Server = host,
            Port = (uint)port,
            UserID = dbUser,
            Password = token,
            Database = database,
            SslMode = MySqlSslMode.VerifyFull,
            SslCa = sslCaPath,
            // 15 s (the library default) is not enough for a cluster resuming from 0 ACU.
            ConnectionTimeout = 60,
        };

        var connection = new MySqlConnection(builder.ConnectionString);
        await connection.OpenAsync(ct);
        return connection;
    }
}
```

This is correct for a CLI, a one-shot job, or a Lambda-style handler that opens a small, bounded number of connections and exits. In a long-running service it leaks, for the reason below.

## The pooling problem

MySqlConnector keys connection pools by **connection string**. The IAM token is the password *inside* that string. Therefore every token rotation produces a new pool key, and the pool you were using becomes unreachable — nothing will ever ask it for a connection again.

That would be survivable if the orphaned pool were swept. It is not:

- Same token, 10 open/close cycles: **1** server-side connection. Pooling works normally when the string is stable.
- 5 rotated tokens: **5** distinct pools and **5** server-side connections.
- Those 5 connections were **still open after 210 s idle**, against a default `ConnectionIdleTimeout` of 180 s.

`ConnectionIdleTimeout` is enforced **lazily** — MySqlConnector checks it when a pool is next asked for a connection. An orphaned pool is by definition never asked again, so its idle timeout never fires and its physical connections stay open until the server ends them. In a process that rotates every 10 minutes and runs for days, that is unbounded growth.

The ceiling this runs into is real and it is not an auth error. At `max_capacity=1` ACU, `@@max_connections` measured 90; connection 91 failed with MySQL **1040 "Too many connections"**, not 1045. A leaking .NET service will therefore eventually take the whole cluster down with an error that looks nothing like a token problem.

### Measured comparison

Identical test in `dotnet/PoolingTest`: open a connection, rotate the token, repeat five times, then count server-side sessions.

| Pattern | Server-side connection delta | Notes |
|---|---|---|
| New token per rotation, nothing else | **+5** | All 5 still open after 210 s idle |
| New token per rotation + `MySqlConnection.ClearPool(old)` on the superseded string | **+1** | Prevents accumulation |
| `IamTokenConnectionFactory` | **0** | Token generations advanced 1 → 6, so rotation genuinely happened |

One quirk worth knowing before you write assertions: those 5 rotations produced only **4 distinct pool keys**. The token embeds `X-Amz-Date` at 1-second resolution, so two rotations inside the same second yield a byte-identical token and therefore an identical connection string. Do not assert "N rotations produce N distinct pool keys" — it is false. Assert on a monotonic generation counter instead, which is why `ConnectionIdentity` exposes both.

### Rules that follow

Recommendations, not measurements:

1. Mint one token, hold the resulting connection string stable for its whole refresh interval, and let the pool behave like an ordinary fixed-password pool. Do **not** generate a token per `OpenAsync()`.
2. When you rotate, call `MySqlConnection.ClearPool` / `ClearPoolAsync` on the *superseded* string. This is the step that actually prevents accumulation.
3. Refresh at 10-12 minutes. The token declares 900 s; treat 15 minutes as the contract. RDS was observed still accepting a token at 19.34 min and rejecting at 20.35 min, bracketing 900 + 300 s of clock-skew tolerance, but that grace is undocumented and must never be budgeted against.
4. Clear the pools on shutdown too. Parked server-side sessions keep a scale-to-zero cluster awake.

## The production pattern

`dotnet/IamAuthMysqlDemo/IamTokenConnectionFactory.cs` in this repo implements all four rules. It is a single file with no dependencies beyond the three packages above; copy it rather than reimplementing the concurrency.

Public API, exactly as it exists:

| Member | Signature | Purpose |
|---|---|---|
| Constructor | `(RegionEndpoint region, string host, int port, string dbUser, string database, string sslCaPath, TimeSpan? refreshInterval = null, TimeSpan? connectionTimeout = null, Action<MySqlConnectionStringBuilder>? configureConnectionString = null, Func<RegionEndpoint, string, int, string, string>? tokenGenerator = null, TimeProvider? timeProvider = null)` | Nothing is contacted and no token minted until first use |
| `OpenConnectionAsync` | `Task<MySqlConnection> OpenConnectionAsync(CancellationToken ct = default)` | Pooled, IAM-authenticated, `VerifyFull` connection. Caller disposes |
| `RefreshTokenAsync` | `Task<ConnectionIdentity> RefreshTokenAsync(CancellationToken ct = default)` | Administrative "rotate now" |
| `CurrentIdentity` | `ConnectionIdentity` property | Non-blocking snapshot; mints nothing |
| `Host`, `Port`, `DbUser`, `Database`, `Region`, `RefreshInterval` | read-only properties | Configuration echo (`Region` is the system name string) |
| `ConnectionIdentity` | `readonly record struct (long Generation, string PoolKeyFingerprint, DateTimeOffset IssuedAtUtc, DateTimeOffset RefreshDueUtc)` | Plus `ConnectionIdentity.None` and `IsInitialized`. Contains no token; safe to log |
| `AuthenticationFailedException` | nested `sealed class : Exception` | Thrown on 1045 twice, second time with a seconds-old token |
| `DisposeAsync` / `Dispose` | `IAsyncDisposable`, `IDisposable` | Clears every pool the factory created |

Behaviour worth knowing before you wire it up:

- **Defaults.** `refreshInterval` 10 min, hard-rejected above 15 min. `connectionTimeout` 60 s.
- **Non-negotiable settings.** `configureConnectionString` runs *before* server, port, user, password, `SslMode=VerifyFull`, `SslCa` and `Pooling=true` are applied, so the hook can size the pool but cannot downgrade TLS, retarget the server, or disable pooling. Use it for `MaximumPoolSize`, `MinimumPoolSize`, `ConnectionIdleTimeout`.
- **Startup validation.** The constructor throws `FileNotFoundException` if `sslCaPath` does not exist, so a missing CA bundle fails at startup rather than as a confusing handshake error on the first request.
- **Rotation is collapsed.** The common path is a lock-free read of the cached string. Only the caller that observes expiry rotates; concurrent callers wait and find the new string already published.
- **`RefreshTokenAsync` guarantees "minted at or after the moment you called"** — not "one rotation per call". Concurrent callers share a rotation, because a single token minted after all of them asked satisfies all of them. It is an admin/credential-change call, not something for a hot path.
- **Test seams.** `tokenGenerator` is `(region, host, port, dbUser) => token`, so rotation logic can be driven with no AWS at all; `timeProvider` fakes the refresh clock.

### Complete usage example

```csharp
using Amazon;
using IamAuthMysqlDemo;
using MySqlConnector;

var builder = WebApplication.CreateBuilder(args);

// One instance per (endpoint, db user, database). Singleton: the whole point is that the
// connection string — and therefore the pool — is shared and stable across the process.
// The DI container disposes it at shutdown, which clears the pools.
builder.Services.AddSingleton(_ => new IamTokenConnectionFactory(
    region: RegionEndpoint.GetBySystemName("<region>"),
    host: "<your-cluster-endpoint>",
    port: 3306,
    dbUser: "<db-iam-user>",
    database: "<database>",
    sslCaPath: "/etc/ssl/rds/global-bundle.pem",
    refreshInterval: TimeSpan.FromMinutes(10),
    connectionTimeout: TimeSpan.FromSeconds(60),
    configureConnectionString: cs =>
    {
        // Aurora measured @@max_connections = 90 at 1 ACU; size pools so that
        // instances * MaximumPoolSize stays under it with headroom.
        cs.MaximumPoolSize = 20;
        cs.MinimumPoolSize = 0;
    }));

builder.Services.AddScoped<OrderRepository>();

var app = builder.Build();

app.MapGet("/orders/{id:int}", async (int id, OrderRepository repo, CancellationToken ct) =>
{
    var status = await repo.GetStatusAsync(id, ct);
    return status is null ? Results.NotFound() : Results.Ok(new { id, status });
});

// Diagnostics. ConnectionIdentity is derived from the token but never reveals it:
// PoolKeyFingerprint is a salted, process-local HMAC, useful only for "same pool or not".
app.MapGet("/internal/db-identity", (IamTokenConnectionFactory factory) =>
{
    var identity = factory.CurrentIdentity;
    return Results.Ok(new
    {
        identity.Generation,
        identity.PoolKeyFingerprint,
        identity.IssuedAtUtc,
        identity.RefreshDueUtc,
        identity.IsInitialized,
    });
});

app.Run();

public sealed class OrderRepository(IamTokenConnectionFactory connections)
{
    public async Task<string?> GetStatusAsync(int orderId, CancellationToken ct)
    {
        await using var connection = await connections.OpenConnectionAsync(ct);

        await using var command = new MySqlCommand(
            "SELECT status FROM orders WHERE id = @id", connection);
        command.Parameters.AddWithValue("@id", orderId);
        return (string?)await command.ExecuteScalarAsync(ct);
    }
}
```

Download the CA bundle the `sslCaPath` points at as part of your image build:

```bash
mkdir -p /etc/ssl/rds
curl -fsSL -o /etc/ssl/rds/global-bundle.pem \
  https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
```

## Connection string settings that matter

| Setting | Value | Why |
|---|---|---|
| `Password` | the token | Never log the connection string — it now contains a live credential |
| `SslMode` | `VerifyFull` | The IAM user is normally created `REQUIRE SSL`; `VerifyFull` also checks the hostname |
| `SslCa` | path to the RDS CA bundle | Required by `VerifyFull` |
| `ConnectionTimeout` | 60 | MySqlConnector defaults to 15 s. A cold connect after auto-pause from 0 ACU measured 8 s, and the 15 s default caused a real test failure here. 60 s costs nothing when the cluster is warm |
| `Pooling` | `true` | Keep it on and keep the string stable; `Pooling=false` also makes `ClearPool` a silent no-op |

Connect latency did not degrade under load: median stayed around 1.5 s from 10 to 90 concurrent connections. IAM auth is not the scaling bottleneck — `max_connections` is.

## Handling error 1045

An expired token and an identity with no `rds-db:connect` produce **byte-identical** errors: MySQL 1045, `Access denied for user ... (using password: YES)`. The server will not disambiguate them, so code cannot classify the failure.

The only sound response is to try the cause that is self-healing, **exactly once**:

```csharp
try
{
    await using var connection = await factory.OpenConnectionAsync(ct);
    // ... work ...
}
catch (IamTokenConnectionFactory.AuthenticationFailedException ex)
{
    // Two 1045s, the second with a token minted seconds ago. Expiry is ruled out;
    // the message enumerates the remaining causes in likelihood order.
    logger.LogError(ex, "IAM authentication to Aurora failed");
    throw;
}
```

`OpenConnectionAsync` already implements the retry: on 1045 it forces one rotation past the token that just failed and retries once; a second 1045 becomes `AuthenticationFailedException`, whose message walks through the remaining causes (missing `rds-db:connect`, the ARN using the cluster *name* instead of the cluster resource id, a database user not created with `AWSAuthenticationPlugin`, endpoint/region mismatch). The inner exception carries the server's own wording.

Do not put a retry loop around 1045. A missing IAM permission does not become present because you asked again; a loop burns CPU, hammers the cluster, and hides the misconfiguration behind latency instead of surfacing it as an error. One retry distinguishes "token aged out during a GC pause or a clock correction" from "this is a configuration problem" — that is all the information a retry can buy you.

If you roll your own instead of using the factory, the shape is: catch `MySqlException` where `Number == 1045`, mint a fresh token, retry once, and on the second 1045 throw with a diagnostic that names the ARN format and the database user.

## Failover and expiry

IAM auth needs no special failover handling. Measured on a forced failover: the writer was promoted in 36.3 s, the held connection died at 24.7 s, and a **new** IAM connection was writable 1.2 s after promotion. Because tokens are checked only at connect time and the policy is cluster-scoped, whatever reconnect logic you already have is sufficient — the token does not need to know a failover happened. Repeated or concurrent failovers, and failover under active write load, were not tested.

If you also route reads to the reader endpoint, use a second factory instance for that hostname: a factory targets one host, and a separate instance keeps the two pools separate. The same IAM policy covers it — the policy is cluster-scoped (measured). Writes sent to the reader fail with errno 1290 (`--read-only`), which is a routing bug, not an auth bug.

## Token generation cost

Signing itself is trivial — pure SigV4 signing measured 0.08 ms. The expensive part is credential resolution: in the Python port, constructing a fresh session per call cost 409 ms median because an assume-role profile triggers an STS call, dropping to 2.17 ms once the session was reused. The equivalent .NET numbers were **not measured**, but the structure is the same, which is why the factory serializes minting behind a semaphore and reuses one token for the whole refresh interval rather than letting every caller resolve credentials.

## Migration checklist

- [ ] Add `AWSSDK.RDS`, `MySqlConnector`, **and** `AWSSDK.SecurityToken`; run the token path at least once, since a clean build does not prove the reflection dependency is satisfied.
- [ ] Confirm the runtime identity holds `rds-db:connect` on `arn:aws:rds-db:<region>:<account-id>:dbuser:<cluster-resource-id>/<db-user>` — the cluster **resource** id (`cluster-XXXX`), not the cluster name.
- [ ] Ship the RDS CA bundle with the app and point `SslCa` at it; set `SslMode=VerifyFull`.
- [ ] Set `ConnectionTimeout=60`.
- [ ] Delete the password from config, Secrets Manager references, `appsettings*.json`, and CI variables.
- [ ] Replace every `new MySqlConnection(connectionString)` with a call through one long-lived factory; grep for stray direct constructions.
- [ ] Register the factory as a **singleton**, one per (endpoint, db user, database), and let the container dispose it so pools are cleared at shutdown.
- [ ] Never generate a token per `OpenAsync()`; hold one connection string for the whole refresh interval.
- [ ] Call `ClearPool`/`ClearPoolAsync` on the superseded connection string at every rotation if you are not using the factory.
- [ ] Set `refreshInterval` to 10-12 minutes; do not rely on the undocumented ~20 minute grace.
- [ ] Retry 1045 exactly once with a fresh token, then fail loudly.
- [ ] Ensure nothing logs the connection string; log `CurrentIdentity` instead.
- [ ] Size `MaximumPoolSize` against the server's `@@max_connections` (90 measured at 1 ACU) across all instances.
- [ ] Add a test that rotates several times and asserts server-side session count is flat — assert on `Generation`, not on distinct pool keys (the 1-second `X-Amz-Date` quirk).

Related: [Python migration](04-python-migration.md), [troubleshooting](06-troubleshooting.md), [test results and raw measurements](07-test-results.md).
