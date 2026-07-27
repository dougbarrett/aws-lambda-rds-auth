using Amazon;
using Amazon.RDS.Util;
using MySqlConnector;

// Does ADO.NET connection pooling break when IAM tokens rotate?
//
// MySqlConnector keys its pools by connection string. The IAM token is the *password*
// inside that string, so every rotation produces a different key -- and therefore,
// potentially, a brand new pool while the old one keeps its physical connections alive.
// These tests measure whether that actually happens and whether ClearPool fixes it.

namespace PoolingTest;

internal static class Program
{
    private static readonly RegionEndpoint Region =
        RegionEndpoint.GetBySystemName(Environment.GetEnvironmentVariable("AWS_REGION") ?? "us-east-2");
    private static readonly string Host = Req("DB_HOST");
    private static readonly string User = Req("DB_IAM_USER");
    private static readonly string Database = Req("DB_NAME");
    private static readonly string SslCa = Environment.GetEnvironmentVariable("DB_SSL_CA_PATH") ?? "global-bundle.pem";
    private const int Port = 3306;

    private static string Req(string n) => Environment.GetEnvironmentVariable(n)
        ?? throw new InvalidOperationException($"Missing env var: {n}");

    private static string BuildConnectionString(string token) =>
        new MySqlConnectionStringBuilder
        {
            Server = Host,
            Port = (uint)Port,
            UserID = User,
            Password = token,
            Database = Database,
            SslMode = MySqlSslMode.VerifyFull,
            SslCa = SslCa,
            // MySqlConnector defaults to 15 s, which a cluster resuming from 0 ACU can
            // exceed -- the first connection after an idle period has to wake it.
            ConnectionTimeout = 60,
        }.ConnectionString;

    private static string NewToken() =>
        RDSAuthTokenGenerator.GenerateAuthToken(Region, Host, Port, User);

    /// <summary>Opens, reads the backend connection id, and closes (returning it to the pool).</summary>
    private static async Task<int> OpenAndGetBackendIdAsync(string connectionString)
    {
        await using var conn = new MySqlConnection(connectionString);
        await conn.OpenAsync();
        await using var cmd = new MySqlCommand("SELECT CONNECTION_ID()", conn);
        return Convert.ToInt32(await cmd.ExecuteScalarAsync());
    }

    /// <summary>Counts this user's live server-side sessions, using a NON-pooled connection
    /// so the observation itself doesn't disturb the pools under test.</summary>
    private static async Task<int> ServerSideConnectionsAsync()
    {
        var cs = BuildConnectionString(NewToken()) + ";Pooling=false";
        await using var conn = new MySqlConnection(cs);
        await conn.OpenAsync();
        await using var cmd = new MySqlCommand(
            "SELECT COUNT(*) FROM information_schema.processlist WHERE user = @u", conn);
        cmd.Parameters.AddWithValue("@u", User);
        // subtract 1 to exclude this very connection
        return Convert.ToInt32(await cmd.ExecuteScalarAsync()) - 1;
    }

    private static async Task Main()
    {
        Console.WriteLine($"host={Host} region={Region.SystemName}\n");

        // --- A: stable token -> pool should reuse ONE physical connection ---------
        Console.WriteLine("A. Same token, 10 open/close cycles");
        var stable = BuildConnectionString(NewToken());
        var idsA = new List<int>();
        for (var i = 0; i < 10; i++) idsA.Add(await OpenAndGetBackendIdAsync(stable));
        Console.WriteLine($"   distinct backend connection ids: {idsA.Distinct().Count()} (of {idsA.Count})");
        Console.WriteLine($"   => pooling {(idsA.Distinct().Count() == 1 ? "WORKS: one physical connection reused" : "did NOT reuse")}\n");

        MySqlConnection.ClearAllPools();
        await Task.Delay(1000);
        var baseline = await ServerSideConnectionsAsync();
        Console.WriteLine($"   baseline server-side connections for {User}: {baseline}\n");

        // --- B: rotated tokens -> new pool each time? ----------------------------
        // Tokens embed X-Amz-Date at 1-second resolution, so space them out to be sure
        // each rotation really produces a different string.
        Console.WriteLine("B. Rotated token every cycle (5 rotations)");
        var idsB = new List<int>();
        var strings = new List<string>();
        for (var i = 0; i < 5; i++)
        {
            var cs = BuildConnectionString(NewToken());
            strings.Add(cs);
            idsB.Add(await OpenAndGetBackendIdAsync(cs));
            await Task.Delay(1500);
        }
        Console.WriteLine($"   distinct connection strings: {strings.Distinct().Count()} (of {strings.Count})");
        Console.WriteLine($"   distinct backend connection ids: {idsB.Distinct().Count()} (of {idsB.Count})");
        var afterRotation = await ServerSideConnectionsAsync();
        Console.WriteLine($"   server-side connections after rotation: {afterRotation} (baseline {baseline}, delta {afterRotation - baseline})");
        Console.WriteLine($"   => {(idsB.Distinct().Count() > 1 ? "each rotation created a NEW pool + physical connection" : "connections were reused across rotations")}\n");

        // --- C: does the old pool hold its connection open? ----------------------
        Console.WriteLine("C. Are stale pools retained?");
        Console.WriteLine($"   {afterRotation - baseline} idle connection(s) still held after 5 rotations");
        Console.WriteLine($"   => {(afterRotation - baseline >= 2 ? "YES - stale pools retain physical connections (leak risk)" : "NO significant retention observed")}\n");

        // --- D: mitigation -- ClearPool on the old string before rotating --------
        Console.WriteLine("D. Same rotation, but ClearPool() on the previous string first");
        MySqlConnection.ClearAllPools();
        await Task.Delay(1500);
        var before = await ServerSideConnectionsAsync();
        string? previous = null;
        for (var i = 0; i < 5; i++)
        {
            var cs = BuildConnectionString(NewToken());
            await OpenAndGetBackendIdAsync(cs);
            if (previous is not null)
            {
                await using var stale = new MySqlConnection(previous);
                MySqlConnection.ClearPool(stale);   // drop the superseded pool
            }
            previous = cs;
            await Task.Delay(1500);
        }
        var afterMitigated = await ServerSideConnectionsAsync();
        Console.WriteLine($"   server-side connections: before={before} after={afterMitigated} delta={afterMitigated - before}");
        Console.WriteLine($"   => ClearPool {(afterMitigated - before <= 1 ? "PREVENTS accumulation" : "did not prevent accumulation")}");

        // --- E: are stale pools reaped on their own? ------------------------------
        // MySqlConnector closes idle sessions after ConnectionIdleTimeout (default 180 s).
        // If that reclaims them, the accumulation in C is self-limiting rather than a leak.
        if (Environment.GetEnvironmentVariable("SKIP_IDLE_TEST") is null)
        {
            Console.WriteLine("\nE. Do stale pools self-reap after ConnectionIdleTimeout (~180 s)?");
            MySqlConnection.ClearAllPools();
            await Task.Delay(2000);
            var eBase = await ServerSideConnectionsAsync();
            for (var i = 0; i < 5; i++)
            {
                await OpenAndGetBackendIdAsync(BuildConnectionString(NewToken()));
                await Task.Delay(1500);
            }
            var eAfter = await ServerSideConnectionsAsync();
            Console.WriteLine($"   immediately after 5 rotations: {eAfter} (baseline {eBase})");
            Console.WriteLine("   waiting 210 s without touching the pools...");
            await Task.Delay(TimeSpan.FromSeconds(210));
            var eReaped = await ServerSideConnectionsAsync();
            Console.WriteLine($"   after 210 s idle: {eReaped}");
            Console.WriteLine($"   => stale connections {(eReaped < eAfter ? $"ARE reaped ({eAfter} -> {eReaped}); accumulation is self-limiting" : "were NOT reaped; treat as a real leak")}");
        }

        // --- F: the production fix, under the same conditions as B/C --------------
        // Same 5 rotations that leaked 5 connections above, but driven through
        // IamTokenConnectionFactory, which clears the superseded pool on every rotation.
        Console.WriteLine("\nF. IamTokenConnectionFactory (the fix) under the same 5 rotations");
        MySqlConnection.ClearAllPools();
        await Task.Delay(2000);
        var fBase = await ServerSideConnectionsAsync();

        var generations = new List<long>();
        var fingerprints = new List<string>();
        int fAfter;
        await using (var factory = new IamAuthMysqlDemo.IamTokenConnectionFactory(
            Region, Host, Port, User, Database, SslCa,
            refreshInterval: TimeSpan.FromMinutes(10),
            connectionTimeout: TimeSpan.FromSeconds(60)))
        {
            for (var i = 0; i < 5; i++)
            {
                await using (var c = await factory.OpenConnectionAsync())
                {
                    await using var cmd = new MySqlCommand("SELECT CONNECTION_ID()", c);
                    await cmd.ExecuteScalarAsync();
                }
                var id = factory.CurrentIdentity;
                generations.Add(id.Generation);
                fingerprints.Add(id.PoolKeyFingerprint);
                await factory.RefreshTokenAsync();   // force rotation, as a 15-min timer would
                await Task.Delay(1500);
            }
            fAfter = await ServerSideConnectionsAsync();
            Console.WriteLine($"   token generations: [{string.Join(", ", generations)}] -> now {factory.CurrentIdentity.Generation}");
            Console.WriteLine($"   distinct pool keys: {fingerprints.Distinct().Count()} (proves rotation really changed the pool key)");
            Console.WriteLine($"   server-side connections: before={fBase} after 5 rotations={fAfter} delta={fAfter - fBase}");
        }
        await Task.Delay(1500);
        var fDisposed = await ServerSideConnectionsAsync();
        Console.WriteLine($"   after factory disposal: {fDisposed}");
        Console.WriteLine($"   => naive rotation leaked 5; factory delta={fAfter - fBase} "
                          + $"({(fAfter - fBase <= 1 ? "LEAK FIXED" : "STILL LEAKING")})");

        MySqlConnection.ClearAllPools();
    }
}
