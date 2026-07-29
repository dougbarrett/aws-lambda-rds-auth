using System.Diagnostics;
using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Amazon;
using Amazon.Runtime;
using Amazon.S3;
using Amazon.S3.Model;
using IamAuthMysqlDemo;
using MySqlConnector;

// Long-running .NET service on EC2, authenticating to Aurora with IAM tokens supplied by
// an instance profile. This exists because every other runtime in this repo is short-lived
// (Lambda invocations, Databricks job runs, a laptop process) and therefore never exercises
// the thing a real service has to survive: TWO independent rotation layers running at
// different speeds for hours.
//
//   Layer 1  AWS credentials from the instance profile (IMDS)  -- hours, refreshed by the SDK
//   Layer 2  The RDS auth token                                -- 15 min, refreshed by us
//
// Conflating them is the classic bug: cache the resolved credentials to "avoid overhead"
// and IMDS refresh is silently defeated, which works fine right up until it doesn't.
//
// Runs unattended: results stream to S3 so nothing depends on an interactive session.

namespace Ec2LongRunTest;

internal static class Program
{
    private static string Env(string n, string? fallback = null) =>
        Environment.GetEnvironmentVariable(n) is { Length: > 0 } v ? v
        : fallback ?? throw new InvalidOperationException($"Missing env var: {n}");

    private static readonly string Host = Env("DB_HOST");
    private static readonly string DbUser = Env("DB_IAM_USER");
    private static readonly string DbName = Env("DB_NAME");
    private static readonly string SslCa = Env("DB_SSL_CA_PATH");
    private static readonly string BucketName = Env("RESULTS_BUCKET");
    private static readonly string ResultsKey = Env("RESULTS_KEY");
    private static readonly RegionEndpoint Region =
        RegionEndpoint.GetBySystemName(Env("AWS_REGION", "us-east-2"));

    private static readonly int DurationMinutes = int.Parse(Env("DURATION_MINUTES", "120"), CultureInfo.InvariantCulture);
    private static readonly int RefreshSeconds = int.Parse(Env("TOKEN_REFRESH_SECONDS", "60"), CultureInfo.InvariantCulture);
    private static readonly int CycleSeconds = int.Parse(Env("CYCLE_SECONDS", "30"), CultureInfo.InvariantCulture);
    private static readonly int UploadEveryCycles = int.Parse(Env("UPLOAD_EVERY_CYCLES", "5"), CultureInfo.InvariantCulture);

    private const int Port = 3306;
    private static readonly HttpClient Http = new() { Timeout = TimeSpan.FromSeconds(5) };
    private static readonly JsonSerializerOptions Json = new() { WriteIndented = true };

    /// <summary>
    /// Stable, non-reversible label for an access key id. Lets us detect that credentials
    /// ROTATED without ever writing a credential into the results.
    /// </summary>
    private static string Fingerprint(string? value)
    {
        if (string.IsNullOrEmpty(value)) return "(none)";
        var hash = SHA256.HashData(Encoding.UTF8.GetBytes(value));
        return $"{value[..Math.Min(4, value.Length)]}..{Convert.ToHexString(hash)[..8]}";
    }

    // ---- IMDSv2 -----------------------------------------------------------
    // Read directly rather than through the SDK so we can see the raw expiry the SDK is
    // working from, independent of whatever it has cached.
    private static async Task<string?> ImdsTokenAsync()
    {
        try
        {
            using var req = new HttpRequestMessage(HttpMethod.Put, "http://169.254.169.254/latest/api/token");
            req.Headers.Add("X-aws-ec2-metadata-token-ttl-seconds", "300");
            var res = await Http.SendAsync(req);
            return res.IsSuccessStatusCode ? await res.Content.ReadAsStringAsync() : null;
        }
        catch { return null; }
    }

    private static async Task<string?> ImdsGetAsync(string path, string? token)
    {
        try
        {
            using var req = new HttpRequestMessage(HttpMethod.Get, $"http://169.254.169.254/latest/{path}");
            if (token is not null) req.Headers.Add("X-aws-ec2-metadata-token", token);
            var res = await Http.SendAsync(req);
            return res.IsSuccessStatusCode ? await res.Content.ReadAsStringAsync() : null;
        }
        catch { return null; }
    }

    private static async Task<JsonObject> ImdsCredentialStateAsync()
    {
        var o = new JsonObject();
        var token = await ImdsTokenAsync();
        o["imdsv2_available"] = token is not null;

        var role = await ImdsGetAsync("meta-data/iam/security-credentials/", token);
        o["instance_profile_role"] = role;
        if (string.IsNullOrWhiteSpace(role)) return o;

        var body = await ImdsGetAsync($"meta-data/iam/security-credentials/{role.Trim()}", token);
        if (body is null) return o;

        try
        {
            var doc = JsonNode.Parse(body)!.AsObject();
            // Only the fingerprint and the expiry. Never AccessKeyId in full, never the
            // SecretAccessKey or the session token.
            o["imds_access_key_fingerprint"] = Fingerprint(doc["AccessKeyId"]?.GetValue<string>());
            o["imds_expiration"] = doc["Expiration"]?.GetValue<string>();
            o["imds_last_updated"] = doc["LastUpdated"]?.GetValue<string>();
            if (DateTimeOffset.TryParse(doc["Expiration"]?.GetValue<string>(), CultureInfo.InvariantCulture,
                    DateTimeStyles.AdjustToUniversal, out var exp))
                o["imds_seconds_until_expiry"] = Math.Round((exp - DateTimeOffset.UtcNow).TotalSeconds, 1);
        }
        catch (Exception e) { o["imds_parse_error"] = e.Message; }
        return o;
    }

    /// <summary>
    /// What the SDK's own credential chain currently resolves to. If this fingerprint
    /// tracks the IMDS one across a rotation, the SDK is refreshing correctly and the
    /// process does NOT need a restart.
    /// </summary>
    private static async Task<JsonObject> SdkCredentialStateAsync()
    {
        var o = new JsonObject();
        try
        {
            var creds = FallbackCredentialsFactory.GetCredentials();
            var typeName = creds.GetType().Name;
            o["sdk_credentials_type"] = typeName;
            // Deriving from RefreshingAWSCredentials is ONE way the SDK self-refreshes, not
            // the only one: DefaultInstanceProfileAWSCredentials refreshes on its own timer
            // and does NOT derive from it. Reporting only the base-class check would read as
            // "credentials will go stale" when the opposite is true, so report both.
            o["sdk_derives_from_refreshing_base"] = creds is RefreshingAWSCredentials;
            o["sdk_is_self_refreshing"] =
                creds is RefreshingAWSCredentials ||
                typeName is "DefaultInstanceProfileAWSCredentials" or "InstanceProfileAWSCredentials";
            var immutable = await creds.GetCredentialsAsync();
            o["sdk_access_key_fingerprint"] = Fingerprint(immutable.AccessKey);
            o["sdk_uses_session_token"] = !string.IsNullOrEmpty(immutable.Token);
            o["sdk_key_class"] = immutable.AccessKey.Length >= 4 ? immutable.AccessKey[..4] : "?";
        }
        catch (Exception e) { o["sdk_error"] = $"{e.GetType().Name}: {e.Message}"; }
        return o;
    }

    /// <summary>Server-side sessions for this DB user, observed on a NON-pooled connection
    /// so the measurement does not perturb the pool under test.</summary>
    private static async Task<int> ServerSideConnectionsAsync()
    {
        var token = Amazon.RDS.Util.RDSAuthTokenGenerator.GenerateAuthToken(Region, Host, Port, DbUser);
        var cs = new MySqlConnectionStringBuilder
        {
            Server = Host, Port = Port, UserID = DbUser, Password = token, Database = DbName,
            SslMode = MySqlSslMode.VerifyFull, SslCa = SslCa, ConnectionTimeout = 60, Pooling = false,
        }.ConnectionString;
        await using var c = new MySqlConnection(cs);
        await c.OpenAsync();
        await using var cmd = new MySqlCommand(
            "SELECT COUNT(*) FROM information_schema.processlist WHERE user = @u", c);
        cmd.Parameters.AddWithValue("@u", DbUser);
        var n = Convert.ToInt32(await cmd.ExecuteScalarAsync());
        return n - 1; // exclude this observing connection
    }

    private static async Task UploadAsync(IAmazonS3 s3, JsonObject payload, string key)
    {
        try
        {
            await s3.PutObjectAsync(new PutObjectRequest
            {
                BucketName = BucketName,
                Key = key,
                ContentBody = payload.ToJsonString(Json),
                ContentType = "application/json",
            });
        }
        catch (Exception e)
        {
            Console.WriteLine($"  upload failed: {e.GetType().Name}: {e.Message}");
        }
    }

    private static async Task<int> Main()
    {
        var started = DateTimeOffset.UtcNow;
        var sw = Stopwatch.StartNew();
        var result = new JsonObject
        {
            ["started_utc"] = started.ToString("o"),
            ["host"] = Host,
            ["duration_minutes"] = DurationMinutes,
            ["token_refresh_seconds"] = RefreshSeconds,
            ["cycle_seconds"] = CycleSeconds,
        };
        var cycles = new JsonArray();
        result["cycles"] = cycles;

        var s3 = new AmazonS3Client(Region);
        var imdsFingerprints = new HashSet<string>();
        var sdkFingerprints = new HashSet<string>();
        var generations = new HashSet<long>();
        var backendIds = new HashSet<int>();
        var poolSamples = new List<int>();
        var failures = new JsonArray();

        try
        {
            var instanceId = await ImdsGetAsync("meta-data/instance-id", await ImdsTokenAsync());
            result["instance_id"] = instanceId;
            result["environment"] = instanceId is null ? "not-ec2" : "ec2";

            await using var factory = new IamTokenConnectionFactory(
                Region, Host, Port, DbUser, DbName, SslCa,
                refreshInterval: TimeSpan.FromSeconds(RefreshSeconds),
                connectionTimeout: TimeSpan.FromSeconds(60));

            var cycle = 0;
            while (sw.Elapsed.TotalMinutes < DurationMinutes)
            {
                cycle++;
                var entry = new JsonObject
                {
                    ["cycle"] = cycle,
                    ["elapsed_seconds"] = Math.Round(sw.Elapsed.TotalSeconds, 1),
                    ["utc"] = DateTimeOffset.UtcNow.ToString("o"),
                };

                try
                {
                    await using var conn = await factory.OpenConnectionAsync();
                    await using var cmd = new MySqlCommand(
                        "SELECT CONNECTION_ID(), CURRENT_USER(), NOW()", conn);
                    await using var r = await cmd.ExecuteReaderAsync();
                    if (await r.ReadAsync())
                    {
                        var backendId = Convert.ToInt32(r.GetValue(0));
                        backendIds.Add(backendId);
                        entry["backend_connection_id"] = backendId;
                        entry["db_user"] = r.GetValue(1).ToString();
                        entry["server_time"] = r.GetValue(2).ToString();
                    }
                    entry["query_ok"] = true;
                }
                catch (Exception e)
                {
                    entry["query_ok"] = false;
                    entry["error"] = $"{e.GetType().Name}: {e.Message}";
                    failures.Add((JsonNode)entry.DeepClone());
                }

                var id = factory.CurrentIdentity;
                generations.Add(id.Generation);
                entry["token_generation"] = id.Generation;
                entry["pool_key_fingerprint"] = id.PoolKeyFingerprint;

                var imds = await ImdsCredentialStateAsync();
                var sdk = await SdkCredentialStateAsync();
                if (imds["imds_access_key_fingerprint"]?.GetValue<string>() is { } ifp) imdsFingerprints.Add(ifp);
                if (sdk["sdk_access_key_fingerprint"]?.GetValue<string>() is { } sfp) sdkFingerprints.Add(sfp);
                entry["imds"] = imds;
                entry["sdk"] = sdk;

                if (cycle % UploadEveryCycles == 0 || cycle == 1)
                {
                    try
                    {
                        var open = await ServerSideConnectionsAsync();
                        poolSamples.Add(open);
                        entry["server_side_connections"] = open;
                    }
                    catch (Exception e) { entry["server_side_connections_error"] = e.Message; }
                }

                cycles.Add(entry);
                Console.WriteLine($"cycle {cycle,4} t+{sw.Elapsed.TotalMinutes,6:F1}m gen={id.Generation} " +
                                  $"ok={entry["query_ok"]} imds_exp_in={imds["imds_seconds_until_expiry"]} " +
                                  $"conns={entry["server_side_connections"]}");

                if (cycle % UploadEveryCycles == 0)
                {
                    result["progress_cycles"] = cycle;
                    await UploadAsync(s3, result, ResultsKey + ".progress.json");
                }

                var remaining = DurationMinutes * 60 - sw.Elapsed.TotalSeconds;
                if (remaining <= 0) break;
                await Task.Delay(TimeSpan.FromSeconds(Math.Min(CycleSeconds, remaining)));
            }

            result["summary"] = new JsonObject
            {
                ["cycles_completed"] = cycle,
                ["queries_failed"] = failures.Count,
                ["distinct_token_generations"] = generations.Count,
                ["distinct_backend_connections"] = backendIds.Count,
                ["server_side_connection_samples"] = new JsonArray(poolSamples.Select(x => (JsonNode)x).ToArray()),
                ["server_side_connections_max"] = poolSamples.Count > 0 ? poolSamples.Max() : -1,
                ["pool_bounded"] = poolSamples.Count > 0 && poolSamples.Max() <= 3,
                ["distinct_imds_key_fingerprints"] = imdsFingerprints.Count,
                ["distinct_sdk_key_fingerprints"] = sdkFingerprints.Count,
                // The headline question. If IMDS rotated and the SDK tracked it, both counts
                // exceed 1 and no query failed -- proof the process survives rotation without
                // a restart. If neither rotated inside the window, that is reported honestly
                // rather than dressed up as a pass.
                ["credentials_rotated_during_run"] = imdsFingerprints.Count > 1,
                ["sdk_tracked_rotation"] = imdsFingerprints.Count > 1 && sdkFingerprints.Count > 1,
                ["survived_without_restart"] = failures.Count == 0,
            };
            result["failures"] = failures;
        }
        catch (Exception e)
        {
            result["fatal_error"] = $"{e.GetType().Name}: {e.Message}";
            result["fatal_stack"] = e.StackTrace;
        }
        finally
        {
            result["finished_utc"] = DateTimeOffset.UtcNow.ToString("o");
            result["elapsed_minutes"] = Math.Round(sw.Elapsed.TotalMinutes, 2);
            await UploadAsync(s3, result, ResultsKey);
            Console.WriteLine($"final results -> s3://{BucketName}/{ResultsKey}");
        }

        return result["fatal_error"] is null ? 0 : 1;
    }
}
