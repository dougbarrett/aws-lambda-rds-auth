using Amazon;
using Amazon.RDS.Util;
using MySqlConnector;

namespace IamAuthMysqlDemo;

// Mirrors python/iam_mysql_auth/iam_mysql_auth/connector.py: same two steps
// (generate a 15-minute IAM token, open one new TLS connection with it), same
// env var names, just ported to the .NET SDK + MySqlConnector instead of
// boto3 + PyMySQL. Credentials come from whatever the ambient AWS credential
// chain provides -- an assumed role locally, an instance role on EC2/ECS, etc.
public static class IamMysqlConnectionFactory
{
    public static string GenerateAuthToken(RegionEndpoint region, string host, int port, string dbUser) =>
        RDSAuthTokenGenerator.GenerateAuthToken(region, host, port, dbUser);

    public static async Task<MySqlConnection> OpenConnectionAsync(
        RegionEndpoint region, string host, int port, string dbUser, string database, string sslCaPath)
    {
        var token = GenerateAuthToken(region, host, port, dbUser);

        var builder = new MySqlConnectionStringBuilder
        {
            Server = host,
            Port = (uint)port,
            UserID = dbUser,
            Password = token,
            Database = database,
            SslMode = MySqlSslMode.VerifyFull,
            SslCa = sslCaPath,
        };

        var connection = new MySqlConnection(builder.ConnectionString);
        await connection.OpenAsync();
        return connection;
    }
}

internal static class Program
{
    private static async Task Main()
    {
        var region = RegionEndpoint.GetBySystemName(Environment.GetEnvironmentVariable("AWS_REGION") ?? "us-east-1");
        var host = RequireEnv("DB_HOST");
        var port = int.Parse(Environment.GetEnvironmentVariable("DB_PORT") ?? "3306");
        var dbUser = RequireEnv("DB_IAM_USER");
        var database = RequireEnv("DB_NAME");
        var sslCaPath = Environment.GetEnvironmentVariable("DB_SSL_CA_PATH") ?? "global-bundle.pem";

        await using var connection = await IamMysqlConnectionFactory.OpenConnectionAsync(
            region, host, port, dbUser, database, sslCaPath);

        var runId = Environment.GetEnvironmentVariable("DEMO_RUN_ID");

        if (string.IsNullOrEmpty(runId))
        {
            await using var command = new MySqlCommand("SELECT NOW() AS server_time, CURRENT_USER() AS db_user", connection);
            await using var reader = await command.ExecuteReaderAsync();
            if (await reader.ReadAsync())
            {
                Console.WriteLine($"Connected via IAM auth. server_time={reader["server_time"]} db_user={reader["db_user"]}");
            }
            return;
        }

        // Read back the rows the Lambda and the Databricks job wrote for this run, proving
        // all three runtimes are reading and writing one shared dataset.
        await using var q = new MySqlCommand(
            "SELECT source, note, amount FROM demo_events WHERE run_id=@run ORDER BY id", connection);
        q.Parameters.AddWithValue("@run", runId);

        Console.WriteLine($"Rows visible to .NET for run {runId}:");
        var count = 0;
        await using (var reader = await q.ExecuteReaderAsync())
        {
            while (await reader.ReadAsync())
            {
                count++;
                Console.WriteLine($"  [{reader["source"]}] {reader["note"]} (amount={reader["amount"]})");
            }
        }
        Console.WriteLine($"total rows read by .NET: {count}");
    }

    private static string RequireEnv(string name) =>
        Environment.GetEnvironmentVariable(name)
        ?? throw new InvalidOperationException($"Missing required environment variable: {name}");
}
