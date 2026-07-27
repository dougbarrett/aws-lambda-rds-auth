using System.Security.Cryptography;
using System.Text;
using Amazon;
using Amazon.RDS.Util;
using MySqlConnector;

namespace IamAuthMysqlDemo;

/// <summary>
/// Opens IAM-authenticated Aurora MySQL connections in a way that keeps ADO.NET pooling
/// working.
/// </summary>
/// <remarks>
/// <para>
/// <see cref="IamMysqlConnectionFactory"/> mints a token per connection. That is correct
/// but it silently destroys pooling: MySqlConnector keys its pools by connection
/// <em>string</em>, and the IAM token is the password inside that string, so every token
/// is a different pool key. Measured against the live cluster (see <c>dotnet/PoolingTest</c>):
/// five rotations produced five pools and five server-side connections, and those
/// connections were <em>still open 210 s later</em> — MySqlConnector enforces
/// <c>ConnectionIdleTimeout</c> lazily, only when a pool is next asked for a session, so a
/// pool nobody will ever use again is never swept. Under a per-connection token that is an
/// unbounded connection leak.
/// </para>
/// <para>
/// This factory fixes it with three rules:
/// (1) one token, and therefore one stable connection string, is reused for the whole
/// refresh interval so the pool behaves like any ordinary fixed-password pool;
/// (2) on rotation the superseded pool key is passed to
/// <see cref="MySqlConnection.ClearPoolAsync(MySqlConnection, CancellationToken)"/>, which
/// is what actually prevents the accumulation;
/// (3) exactly one caller performs a given rotation, no matter how many are racing.
/// </para>
/// <para>
/// Thread-safe. Instances are meant to be long-lived — one per (endpoint, db user,
/// database) — and registered as a singleton.
/// </para>
/// </remarks>
public sealed class IamTokenConnectionFactory : IAsyncDisposable, IDisposable
{
    /// <summary>
    /// MySQL <c>ER_ACCESS_DENIED_ERROR</c>. Deliberately ambiguous on RDS: an expired token
    /// and an identity with no <c>rds-db:connect</c> were measured to produce byte-identical
    /// messages ("Access denied for user ... (using password: YES)"). The retry-once logic in
    /// <see cref="OpenConnectionAsync"/> exists precisely because the error cannot be classified.
    /// </summary>
    private const int AccessDeniedErrorNumber = 1045;

    /// <summary>Default refresh interval. See the <c>refreshInterval</c> ctor parameter.</summary>
    private static readonly TimeSpan DefaultRefreshInterval = TimeSpan.FromMinutes(10);

    /// <summary>
    /// Hard cap on the refresh interval: the token signs <c>X-Amz-Expires=900</c>, so 15 min
    /// is the longest lifetime AWS actually promises. RDS was observed still accepting a token
    /// at 19.34 min and rejecting at 20.35 min, but that grace is undocumented and must never
    /// be budgeted against.
    /// </summary>
    private static readonly TimeSpan MaxRefreshInterval = TimeSpan.FromMinutes(15);

    /// <summary>
    /// Default connect timeout. MySqlConnector defaults to 15 s; Aurora Serverless v2 with
    /// <c>min_capacity = 0</c> took 8 s just to resume from zero ACU on a cold connect, and the
    /// 15 s default produced a real failure during testing. 60 s costs nothing when the cluster
    /// is warm and removes a whole class of spurious startup errors.
    /// </summary>
    private static readonly TimeSpan DefaultConnectionTimeout = TimeSpan.FromSeconds(60);

    /// <summary>
    /// An immutable snapshot of "the token in force". Published as a single reference so a
    /// reader can never observe a half-updated token/connection-string/timestamp triple.
    /// </summary>
    private sealed record TokenState(
        string ConnectionString,
        long Generation,
        DateTimeOffset IssuedAtUtc,
        string PoolKeyFingerprint);

    private readonly RegionEndpoint _region;
    private readonly TimeSpan _refreshInterval;
    private readonly TimeSpan _connectionTimeout;
    private readonly string _sslCaPath;
    private readonly Action<MySqlConnectionStringBuilder>? _configure;
    private readonly Func<RegionEndpoint, string, int, string, string> _tokenGenerator;
    private readonly TimeProvider _time;

    /// <summary>
    /// Async-friendly mutual exclusion around rotation. A plain <c>lock</c> would block a
    /// thread-pool thread per waiter for the whole refresh — which on the very first call
    /// includes credential resolution (an STS AssumeRole round trip, ~400 ms measured in the
    /// Python port) — and could not be held across the <c>await</c> on ClearPoolAsync at all.
    /// </summary>
    private readonly SemaphoreSlim _refreshLock = new(1, 1);

    /// <summary>
    /// Pool keys this factory has handed out and is done with. Normally that is just the
    /// connection string superseded by the current rotation, but it also collects keys flagged
    /// by <see cref="OpenOnAsync"/> when a caller opened on a string that had already been
    /// retired (see the comment there). Every entry is cleared at the next rotation and at
    /// disposal, so a resurrected pool cannot survive.
    /// </summary>
    private readonly System.Collections.Concurrent.ConcurrentDictionary<string, byte> _retiredPoolKeys = new(StringComparer.Ordinal);

    /// <summary>
    /// Per-instance HMAC key for <see cref="ConnectionIdentity.PoolKeyFingerprint"/>. The
    /// fingerprint is derived from a string that contains the token, so it is salted with a
    /// value that never leaves the process: the digest is comparable only within this process
    /// and cannot be correlated with a token captured anywhere else.
    /// </summary>
    private readonly byte[] _fingerprintKey = RandomNumberGenerator.GetBytes(32);

    private TokenState? _state;
    private int _disposed;

    /// <summary>Creates a factory. Nothing is contacted and no token is minted until the first
    /// <see cref="OpenConnectionAsync"/> or <see cref="RefreshTokenAsync"/>.</summary>
    /// <param name="region">Region the token is signed for.</param>
    /// <param name="host">Cluster endpoint to sign and connect to. The IAM policy is scoped to
    /// the cluster resource id rather than to an endpoint, so a token signed for the writer
    /// endpoint was measured to authenticate against the reader endpoint as well. Pass the
    /// endpoint you actually intend to use; do not rely on cross-endpoint reuse.</param>
    /// <param name="port">MySQL port, normally 3306.</param>
    /// <param name="dbUser">MySQL user created with <c>IDENTIFIED WITH AWSAuthenticationPlugin</c>.</param>
    /// <param name="database">Default schema.</param>
    /// <param name="sslCaPath">Path to the RDS CA bundle. Required: IAM users are normally
    /// created <c>REQUIRE SSL</c>, and this factory always uses <c>SslMode=VerifyFull</c>.
    /// Existence is checked here so a missing bundle fails at startup rather than as a
    /// confusing handshake error on the first request.</param>
    /// <param name="refreshInterval">How long one token — and therefore one pool — is reused.
    /// Default 10 min. The token declares 900 s (15 min) of validity, so 10 min leaves a third
    /// of the lifetime as margin for clock skew and slow connects while never depending on the
    /// undocumented ~20 min grace RDS was observed to allow. Values above 15 min are rejected.
    /// Shorter intervals are safe but rotate pools more often; each rotation drops a warm pool.</param>
    /// <param name="connectionTimeout">Connect timeout, default 60 s. See
    /// <see cref="DefaultConnectionTimeout"/> for why the 15 s library default is not enough.</param>
    /// <param name="configureConnectionString">Optional hook for tuning
    /// (<c>MaximumPoolSize</c>, <c>MinimumPoolSize</c>, <c>ConnectionIdleTimeout</c>, …). It runs
    /// after the defaults but before the non-negotiable settings — server, port, user, password,
    /// TLS and <c>Pooling</c> are re-applied afterwards, so the hook cannot accidentally weaken
    /// authentication or transport security, nor disable the pooling this class is built around.</param>
    /// <param name="tokenGenerator">Test seam: <c>(region, host, port, dbUser) =&gt; token</c>.
    /// Defaults to <see cref="RDSAuthTokenGenerator"/>. Lets a test drive rotation without AWS.</param>
    /// <param name="timeProvider">Test seam for the refresh clock. Defaults to
    /// <see cref="TimeProvider.System"/>.</param>
    public IamTokenConnectionFactory(
        RegionEndpoint region,
        string host,
        int port,
        string dbUser,
        string database,
        string sslCaPath,
        TimeSpan? refreshInterval = null,
        TimeSpan? connectionTimeout = null,
        Action<MySqlConnectionStringBuilder>? configureConnectionString = null,
        Func<RegionEndpoint, string, int, string, string>? tokenGenerator = null,
        TimeProvider? timeProvider = null)
    {
        _region = region ?? throw new ArgumentNullException(nameof(region));
        Host = NotBlank(host, nameof(host));
        DbUser = NotBlank(dbUser, nameof(dbUser));
        Database = NotBlank(database, nameof(database));
        _sslCaPath = NotBlank(sslCaPath, nameof(sslCaPath));

        if (port is < 1 or > 65535)
            throw new ArgumentOutOfRangeException(nameof(port), port, "Port must be 1-65535.");
        Port = port;

        _refreshInterval = refreshInterval ?? DefaultRefreshInterval;
        if (_refreshInterval <= TimeSpan.Zero)
            throw new ArgumentOutOfRangeException(nameof(refreshInterval), _refreshInterval, "Refresh interval must be positive.");
        if (_refreshInterval > MaxRefreshInterval)
            throw new ArgumentOutOfRangeException(
                nameof(refreshInterval), _refreshInterval,
                $"Refresh interval must be <= {MaxRefreshInterval.TotalMinutes:0} min: the IAM token signs " +
                "X-Amz-Expires=900. RDS has been observed accepting tokens for ~20 min, but that grace is " +
                "undocumented and must not be relied on.");

        _connectionTimeout = connectionTimeout ?? DefaultConnectionTimeout;
        if (_connectionTimeout <= TimeSpan.Zero)
            throw new ArgumentOutOfRangeException(nameof(connectionTimeout), _connectionTimeout, "Connection timeout must be positive.");

        if (!File.Exists(_sslCaPath))
            throw new FileNotFoundException(
                $"RDS CA bundle not found at '{Path.GetFullPath(_sslCaPath)}'. SslMode=VerifyFull needs it; " +
                "download with: curl -o global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem",
                _sslCaPath);

        _configure = configureConnectionString;
        _tokenGenerator = tokenGenerator ?? ((r, h, p, u) => RDSAuthTokenGenerator.GenerateAuthToken(r, h, p, u));
        _time = timeProvider ?? TimeProvider.System;
    }

    /// <summary>Cluster endpoint tokens are signed for and connections are made to.</summary>
    public string Host { get; }

    /// <summary>MySQL port.</summary>
    public int Port { get; }

    /// <summary>MySQL user the token authenticates as.</summary>
    public string DbUser { get; }

    /// <summary>Default schema.</summary>
    public string Database { get; }

    /// <summary>Region the tokens are signed for.</summary>
    public string Region => _region.SystemName;

    /// <summary>How long one token, and therefore one pool, is reused.</summary>
    public TimeSpan RefreshInterval => _refreshInterval;

    /// <summary>
    /// Non-secret identity of the connection string currently in force. Everything here is
    /// safe to log; the token itself is never exposed, in this type or anywhere else.
    /// </summary>
    /// <param name="Generation">1 for the first token, incremented on every rotation. This is
    /// the reliable rotation signal: it always advances, even in the case below.</param>
    /// <param name="PoolKeyFingerprint">Salted, truncated HMAC of the connection string, i.e.
    /// of the MySqlConnector pool key. Two identities with different fingerprints used
    /// different pools. Note it can repeat across generations: tokens embed <c>X-Amz-Date</c>
    /// at 1-second resolution, so two rotations inside the same second produce the same string.</param>
    /// <param name="IssuedAtUtc">When this token was minted.</param>
    /// <param name="RefreshDueUtc">When the next <see cref="OpenConnectionAsync"/> will rotate.</param>
    public readonly record struct ConnectionIdentity(
        long Generation,
        string PoolKeyFingerprint,
        DateTimeOffset IssuedAtUtc,
        DateTimeOffset RefreshDueUtc)
    {
        /// <summary>The identity of a factory that has not minted a token yet.</summary>
        public static ConnectionIdentity None { get; } =
            new(0, "(none)", DateTimeOffset.MinValue, DateTimeOffset.MinValue);

        /// <summary>False before the first token is minted.</summary>
        public bool IsInitialized => Generation > 0;

        /// <inheritdoc/>
        public override string ToString() =>
            IsInitialized
                ? $"gen={Generation} poolKey={PoolKeyFingerprint} issued={IssuedAtUtc:O} refreshDue={RefreshDueUtc:O}"
                : "gen=0 (no token yet)";
    }

    /// <summary>
    /// Snapshot of the current pool identity, for tests, logs and health endpoints. Reading it
    /// never mints a token and never blocks — it is a single volatile read — so a test can call
    /// it before and after work to prove whether a rotation happened.
    /// </summary>
    public ConnectionIdentity CurrentIdentity
    {
        get
        {
            var state = Volatile.Read(ref _state);
            return state is null ? ConnectionIdentity.None : ToIdentity(state);
        }
    }

    /// <summary>
    /// Opens a pooled, IAM-authenticated, TLS-verified connection. The caller owns the returned
    /// connection and must dispose it; disposing returns it to the pool rather than closing the
    /// socket, which is the whole point of holding the connection string stable.
    /// </summary>
    /// <remarks>
    /// <para>
    /// A token is minted on first use and reused until <see cref="RefreshInterval"/> elapses.
    /// Only the caller that observes the expiry performs the rotation; everyone else either
    /// takes the cached string lock-free or waits on the semaphore and finds the new one
    /// already published.
    /// </para>
    /// <para>
    /// On MySQL error 1045 this makes <em>exactly one</em> retry with a freshly minted token.
    /// That is the only sound response to an error RDS refuses to disambiguate: an expired
    /// token and a missing <c>rds-db:connect</c> are indistinguishable, so try the cause that
    /// is self-healing, once. A second 1045 means the token is not the problem and is reported
    /// as <see cref="AuthenticationFailedException"/> with the remaining possibilities. There
    /// is no retry loop: retrying an authorization failure forever just melts the CPU and
    /// hides the misconfiguration.
    /// </para>
    /// <para>
    /// Note the token is only checked at connect time — an already-open connection keeps
    /// working past token expiry (measured) — so nothing here needs to touch live connections.
    /// </para>
    /// </remarks>
    /// <param name="cancellationToken">Cancels waiting for a rotation and the connect itself.</param>
    /// <exception cref="AuthenticationFailedException">Error 1045 twice, including once with a
    /// token seconds old.</exception>
    /// <exception cref="ObjectDisposedException">The factory has been disposed.</exception>
    public async Task<MySqlConnection> OpenConnectionAsync(CancellationToken cancellationToken = default)
    {
        var state = await AcquireStateAsync(rejected: null, mintedAfter: null, cancellationToken)
            .ConfigureAwait(false);

        try
        {
            return await OpenOnAsync(state, cancellationToken).ConfigureAwait(false);
        }
        catch (MySqlException first) when (first.Number == AccessDeniedErrorNumber)
        {
            // Could be an expired token (the cached one may have been minted just before a long
            // GC pause, a suspended VM, or a clock correction) or an authorization problem. Force
            // one rotation past the token that just failed. Passing the rejected state — rather
            // than "refresh unconditionally" — means a herd of simultaneous 1045s triggers one
            // rotation total: the rest find a generation newer than theirs and reuse it.
            var refreshed = await AcquireStateAsync(rejected: state, mintedAfter: null, cancellationToken)
                .ConfigureAwait(false);

            try
            {
                return await OpenOnAsync(refreshed, cancellationToken).ConfigureAwait(false);
            }
            catch (MySqlException second) when (second.Number == AccessDeniedErrorNumber)
            {
                throw new AuthenticationFailedException(
                    BuildAmbiguityDiagnostic(state, refreshed, second), second);
            }
        }
    }

    /// <summary>
    /// Rotates the token and returns the new identity. Useful after a credential change, from a
    /// "rotate now" admin endpoint, or in a test that needs a rotation without waiting out the
    /// refresh interval.
    /// </summary>
    /// <remarks>
    /// The guarantee is: <em>the returned token was minted at or after the moment you called</em>.
    /// It is deliberately not "one rotation per call" — concurrent callers share a rotation,
    /// because a single token minted after all of them asked satisfies all of them. A caller that
    /// arrives after that mint gets its own rotation, since only a newer token can satisfy it.
    /// Generation therefore advances at least once per call-batch, not necessarily once per call.
    /// How many rotations a batch costs is not a fixed number — it depends entirely on how far
    /// apart the callers latch their request instants, so do not plan against a figure. Measured
    /// with 50 simultaneous calls: 1 rotation when every caller latched before the first mint
    /// finished, and 20 on a run where a cold thread pool spread the arrivals out; the ceiling is
    /// one rotation per caller. The churn is harmless — each rotation clears the pool it
    /// supersedes, and server-side connections did not grow — but it is why this is an
    /// administrative call, not something to put on a hot path.
    /// The ordinary expiry path does collapse to exactly one rotation: 30 concurrent
    /// <see cref="OpenConnectionAsync"/> calls against an aged-out token minted one token.
    /// </remarks>
    public async Task<ConnectionIdentity> RefreshTokenAsync(CancellationToken cancellationToken = default)
    {
        // Latch the instant of the request before touching the state. Using "the generation I can
        // see right now" instead would chain rotations under concurrency (see AcquireStateAsync).
        var requestedAt = _time.GetUtcNow();
        var next = await AcquireStateAsync(rejected: null, mintedAfter: requestedAt, cancellationToken)
            .ConfigureAwait(false);
        return ToIdentity(next);
    }

    /// <summary>
    /// Returns the cached state, minting a new token only when there is none, when the current
    /// one has aged out, or when the caller proves the current one does not work.
    /// </summary>
    /// <param name="rejected">A state the caller has just seen fail. Any state at or below its
    /// generation is unusable. This is the right test after an error, because it names the exact
    /// token that failed: everyone who failed on that same token collapses onto one rotation.</param>
    /// <param name="mintedAfter">The caller requires a token minted no earlier than this instant.
    /// This is the right test for a deliberate refresh, and it is NOT interchangeable with
    /// <paramref name="rejected"/>: rejecting "whatever generation I saw on entry" chains, because
    /// a caller arriving just after someone else's rotation supersedes that one too. Measured with
    /// the generation form: 50 concurrent RefreshTokenAsync calls produced 8 rotations. With the
    /// timestamp form any single new token satisfies every caller who asked before it existed.</param>
    private async ValueTask<TokenState> AcquireStateAsync(
        TokenState? rejected, DateTimeOffset? mintedAfter, CancellationToken cancellationToken)
    {
        ThrowIfDisposed();

        // Fast path: no lock at all, which is where ~99.99% of calls end up.
        var current = Volatile.Read(ref _state);
        if (IsUsable(current, rejected, mintedAfter))
            return current!;

        await _refreshLock.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            ThrowIfDisposed();

            // Second half of the double-checked pattern: whoever held the semaphore may already
            // have done the rotation we are here to do. Without this re-read, N racing callers
            // would mint N tokens and create N pools — the exact failure this class exists to fix.
            current = Volatile.Read(ref _state);
            if (IsUsable(current, rejected, mintedAfter))
                return current!;

            return await MintAsync(current, cancellationToken).ConfigureAwait(false);
        }
        finally
        {
            _refreshLock.Release();
        }
    }

    private bool IsUsable(TokenState? state, TokenState? rejected, DateTimeOffset? mintedAfter)
    {
        if (state is null)
            return false;

        // The caller demonstrated that this generation (or an older one) is not acceptable.
        if (rejected is not null && state.Generation <= rejected.Generation)
            return false;

        // The caller asked for a refresh before this token existed, so it does not count.
        if (mintedAfter is not null && state.IssuedAtUtc < mintedAfter.Value)
            return false;

        return _time.GetUtcNow() - state.IssuedAtUtc < _refreshInterval;
    }

    /// <summary>Mints a token, publishes it, and releases the pools it supersedes.
    /// Callers must hold <see cref="_refreshLock"/>.</summary>
    private async Task<TokenState> MintAsync(TokenState? superseded, CancellationToken cancellationToken)
    {
        // Local SigV4 signing — no network call once the credential chain has resolved. Only the
        // first call is expensive (an assume-role profile pays an STS round trip, ~400 ms), which
        // is another reason to serialize on a semaphore rather than let every caller do it.
        var token = _tokenGenerator(_region, Host, Port, DbUser);
        if (string.IsNullOrEmpty(token))
            throw new InvalidOperationException("IAM auth token generator returned an empty token.");

        var connectionString = BuildConnectionString(token);
        var next = new TokenState(
            connectionString,
            (superseded?.Generation ?? 0) + 1,
            _time.GetUtcNow(),
            Fingerprint(connectionString));

        // Publish BEFORE clearing pools, so the window in which another caller can still be
        // holding the retired string is as short as possible.
        Volatile.Write(ref _state, next);

        if (superseded is not null)
            _retiredPoolKeys.TryAdd(superseded.ConnectionString, 0);

        foreach (var key in _retiredPoolKeys.Keys)
        {
            // Tokens embed X-Amz-Date at 1-second resolution, so two rotations inside the same
            // second yield the *same* connection string. Never clear the key just published.
            if (string.Equals(key, connectionString, StringComparison.Ordinal))
            {
                _retiredPoolKeys.TryRemove(key, out _);
                continue;
            }

            // The measured fix. Without this the retired pool keeps its physical connections
            // forever: MySqlConnector only applies ConnectionIdleTimeout when a pool is next
            // asked for a session, and this pool never will be. Connections currently checked
            // out are not killed — they are discarded when their owner returns them.
            await ClearPoolAsync(key, cancellationToken).ConfigureAwait(false);
            _retiredPoolKeys.TryRemove(key, out _);
        }

        return next;
    }

    private async Task<MySqlConnection> OpenOnAsync(TokenState state, CancellationToken cancellationToken)
    {
        var connection = new MySqlConnection(state.ConnectionString);
        try
        {
            await connection.OpenAsync(cancellationToken).ConfigureAwait(false);
            return connection;
        }
        catch
        {
            await connection.DisposeAsync().ConfigureAwait(false);
            throw;
        }
        finally
        {
            // Read-state-then-open is not atomic: a rotation can land in between, in which case
            // this open just re-created the pool MintAsync had already cleared, and that pool
            // would then sit on an idle connection forever. Rare, but permanent when it happens,
            // so flag the key to be cleared at the next rotation or at disposal.
            if (!ReferenceEquals(Volatile.Read(ref _state), state))
                _retiredPoolKeys.TryAdd(state.ConnectionString, 0);
        }
    }

    private string BuildConnectionString(string token)
    {
        var builder = new MySqlConnectionStringBuilder
        {
            Database = Database,
            ConnectionTimeout = (uint)Math.Ceiling(_connectionTimeout.TotalSeconds),
        };

        // Tuning first, invariants last: the hook can size the pool but cannot downgrade TLS,
        // retarget the server, or replace the credentials.
        _configure?.Invoke(builder);

        builder.Server = Host;
        builder.Port = (uint)Port;
        builder.UserID = DbUser;
        builder.Password = token;
        builder.SslMode = MySqlSslMode.VerifyFull;
        builder.SslCa = _sslCaPath;
        // Re-applied after the hook rather than merely defaulted before it. Pooling being ON is
        // the entire reason this class holds the connection string stable, and Pooling=false
        // would additionally turn every ClearPool below into a silent no-op (MySqlConnector
        // returns no pool for an unpooled connection string), so the leak this class exists to
        // prevent would come back with no visible signal.
        builder.Pooling = true;

        return builder.ConnectionString;
    }

    private static async Task ClearPoolAsync(string connectionString, CancellationToken cancellationToken)
    {
        // ClearPool works off an unopened MySqlConnection purely as a carrier for the pool key.
        await using var carrier = new MySqlConnection(connectionString);
        await MySqlConnection.ClearPoolAsync(carrier, cancellationToken).ConfigureAwait(false);
    }

    private static void ClearPoolSync(string connectionString)
    {
        using var carrier = new MySqlConnection(connectionString);
        MySqlConnection.ClearPool(carrier);
    }

    private ConnectionIdentity ToIdentity(TokenState state) =>
        new(state.Generation, state.PoolKeyFingerprint, state.IssuedAtUtc, state.IssuedAtUtc + _refreshInterval);

    /// <summary>Non-reversible, process-local identifier for a pool key. Never derived from, and
    /// never revealing, the token itself.</summary>
    private string Fingerprint(string connectionString)
    {
        var digest = HMACSHA256.HashData(_fingerprintKey, Encoding.UTF8.GetBytes(connectionString));
        // 8 bytes is plenty: this only ever answers "same pool key or a different one?".
        return Convert.ToHexString(digest.AsSpan(0, 8)).ToLowerInvariant();
    }

    private string BuildAmbiguityDiagnostic(TokenState firstAttempt, TokenState retryAttempt, MySqlException inner)
    {
        var retryAgeSeconds = (_time.GetUtcNow() - retryAttempt.IssuedAtUtc).TotalSeconds;

        return
            $"IAM authentication to {Host}:{Port} as MySQL user '{DbUser}' failed with MySQL error " +
            $"{AccessDeniedErrorNumber} twice: once with the cached token (generation {firstAttempt.Generation}) " +
            $"and again with a token minted {retryAgeSeconds:0.0} s ago (generation {retryAttempt.Generation}). " +
            $"Server said: \"{inner.Message}\"" + Environment.NewLine + Environment.NewLine +
            "Error 1045 is ambiguous on RDS -- an expired token and an unauthorized caller return the " +
            "identical message -- so work through the causes in this order:" + Environment.NewLine +
            Environment.NewLine +
            "  1. Token expiry is effectively RULED OUT. The retry used a token seconds old against a " +
            "declared lifetime of 900 s. (If the host clock is badly skewed, SigV4 signing itself would " +
            "be wrong -- check `date -u` against real UTC.)" + Environment.NewLine +
            "  2. Missing rds-db:connect -- the most likely cause. Check who you are with " +
            "`aws sts get-caller-identity`, then confirm that identity has an Allow for action " +
            $"rds-db:connect on arn:aws:rds-db:{Region}:<account-id>:dbuser:<cluster-resource-id>/{DbUser}. " +
            "The resource uses the cluster RESOURCE ID (cluster-XXXXXXXX from " +
            "`aws rds describe-db-clusters --query 'DBClusters[].DbClusterResourceId'`), not the cluster " +
            "name, and the trailing segment is the MySQL user, not an IAM user." + Environment.NewLine +
            $"  3. The MySQL user is not set up for IAM: it must exist as CREATE USER '{DbUser}'@'%' " +
            "IDENTIFIED WITH AWSAuthenticationPlugin AS 'RDS', and the cluster needs " +
            "iam_database_authentication_enabled = true." + Environment.NewLine +
            $"  4. Region mismatch: this token was signed for '{Host}' in {Region}. Note the IAM " +
            "policy is scoped to the cluster resource id, not to an endpoint, so writer-vs-reader " +
            "is NOT a likely cause here (one token was measured to work against both)." + Environment.NewLine +
            "  TLS is not a candidate here: this factory always connects with SslMode=VerifyFull, and a " +
            "user created REQUIRE SSL would otherwise also report 1045.";
    }

    /// <summary>
    /// Raised when a connection attempt hit MySQL error 1045 twice, the second time with a token
    /// that had just been minted. The message enumerates the causes RDS makes indistinguishable
    /// and how to separate them. It never contains the token.
    /// </summary>
    public sealed class AuthenticationFailedException : Exception
    {
        /// <summary>Creates the exception. Preserve <paramref name="inner"/>: it carries the
        /// server's own wording, which is the only evidence of what RDS actually said.</summary>
        public AuthenticationFailedException(string message, Exception inner) : base(message, inner)
        {
        }
    }

    /// <summary>
    /// Releases every pool this factory created. Call it on shutdown: without it the process
    /// leaves server-side sessions parked until Aurora's own timeout reaps them, and on a
    /// scale-to-zero cluster those sessions keep it awake.
    /// </summary>
    public async ValueTask DisposeAsync()
    {
        if (Interlocked.Exchange(ref _disposed, 1) == 1)
            return;

        // Serialize against an in-flight rotation so we do not clear a pool it is publishing.
        await _refreshLock.WaitAsync().ConfigureAwait(false);
        try
        {
            var current = Volatile.Read(ref _state);
            if (current is not null)
                _retiredPoolKeys.TryAdd(current.ConnectionString, 0);
            Volatile.Write(ref _state, null);

            foreach (var key in _retiredPoolKeys.Keys)
            {
                await ClearPoolAsync(key, CancellationToken.None).ConfigureAwait(false);
                _retiredPoolKeys.TryRemove(key, out _);
            }
        }
        finally
        {
            _refreshLock.Release();
        }

        _refreshLock.Dispose();
    }

    /// <summary>
    /// Synchronous <see cref="DisposeAsync"/>, for <c>using</c> blocks and DI containers that
    /// only call <see cref="IDisposable"/>. Prefer the async form; this one does the same pool
    /// clearing through MySqlConnector's synchronous path rather than blocking on a Task.
    /// </summary>
    public void Dispose()
    {
        if (Interlocked.Exchange(ref _disposed, 1) == 1)
            return;

        _refreshLock.Wait();
        try
        {
            var current = Volatile.Read(ref _state);
            if (current is not null)
                _retiredPoolKeys.TryAdd(current.ConnectionString, 0);
            Volatile.Write(ref _state, null);

            foreach (var key in _retiredPoolKeys.Keys)
            {
                ClearPoolSync(key);
                _retiredPoolKeys.TryRemove(key, out _);
            }
        }
        finally
        {
            _refreshLock.Release();
        }

        _refreshLock.Dispose();
    }

    private void ThrowIfDisposed() =>
        ObjectDisposedException.ThrowIf(Volatile.Read(ref _disposed) == 1, this);

    private static string NotBlank(string value, string paramName) =>
        string.IsNullOrWhiteSpace(value)
            ? throw new ArgumentException("Must not be null or blank.", paramName)
            : value;
}
