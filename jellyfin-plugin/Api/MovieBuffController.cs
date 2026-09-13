using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Json;
using System.Reflection;
using System.Security.Claims;
using System.Text.Json.Serialization;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using MediaBrowser.Controller.Library;
using Microsoft.Extensions.Logging;
using MovieBuff.Jellyfin.Configuration;
using MovieBuff.Jellyfin.Library;

namespace MovieBuff.Jellyfin.Api;

/// <summary>
/// What the member's own panel talks to, and the script that draws it.
/// </summary>
/// <remarks>
/// Every action below except the script itself is <see cref="AuthorizeAttribute"/>
/// with the server's default policy, which on Jellyfin means any signed-in
/// account and not only an administrator. That single word is the whole of why
/// this plugin exists: a member binds themselves, from their own session, and
/// nobody has to be asked for anything.
///
/// The account is never taken from the request body. It is read off the claim the
/// server itself put there, so there is nowhere for a member to type somebody
/// else's id, and no version of these calls that could bind an account that is not
/// the caller's own.
/// </remarks>
[ApiController]
[Route("MovieBuff")]
public class MovieBuffController : ControllerBase
{
    // Two members pressing Connect in the same second would otherwise read the
    // same array, each add their own row to their own copy, and the second save
    // would drop the first. A lock is enough: the whole critical section is a
    // handful of array operations against a file.
    private static readonly SemaphoreSlim Writing = new SemaphoreSlim(1, 1);

    private readonly ILogger<MovieBuffController> _logger;
    private readonly IHttpClientFactory _clients;
    private readonly IUserManager _users;
    private readonly Finder _finder;

    /// <summary>
    /// Initializes a new instance of the <see cref="MovieBuffController"/> class.
    /// </summary>
    /// <param name="logger">Where a refused binding is explained.</param>
    /// <param name="clients">Makes the one call this ever sends outward.</param>
    /// <param name="users">Turns the caller's claim into the account whose library to read.</param>
    /// <param name="library">What this server holds, for the one action that looks in it.</param>
    public MovieBuffController(
        ILogger<MovieBuffController> logger,
        IHttpClientFactory clients,
        IUserManager users,
        ILibraryManager library)
    {
        _logger = logger;
        _clients = clients;
        _users = users;
        _finder = new Finder(library);
    }

    /// <summary>
    /// Serves the script the web client loads.
    /// </summary>
    /// <returns>The script, as JavaScript.</returns>
    /// <remarks>
    /// Anonymous of necessity: a browser fetching a script tag sends no
    /// authorization, so demanding one here would mean the panel never loads for
    /// anybody. Nothing in the file is secret — it draws a panel and calls the
    /// actions below, every one of which checks who is calling.
    /// </remarks>
    [HttpGet("script")]
    [AllowAnonymous]
    [Produces("application/javascript")]
    public ActionResult Script()
    {
        // Looked up by what it ends with rather than by a name assembled here.
        // The full name is decided by the build out of a namespace and a folder,
        // and a rename of either would otherwise turn this into a silent 404 that
        // looks exactly like a member whose menu entry does nothing.
        var assembly = Assembly.GetExecutingAssembly();
        var name = assembly.GetManifestResourceNames()
            .FirstOrDefault(one => one.EndsWith(".moviebuff.js", StringComparison.Ordinal));
        var stream = name is null ? null : assembly.GetManifestResourceStream(name);
        if (stream is null)
        {
            return NotFound();
        }

        return File(stream, "application/javascript");
    }

    /// <summary>
    /// Says where the calling member stands.
    /// </summary>
    /// <returns>What the panel needs to draw itself.</returns>
    [HttpGet("state")]
    [Authorize]
    public ActionResult<PanelState> State()
    {
        var configuration = Plugin.Instance?.Configuration;
        if (configuration is null)
        {
            return NotFound();
        }

        var mine = Mine(configuration);
        return new PanelState
        {
            MayBind = configuration.MembersMayBind,
            MayChooseServer = configuration.MembersMayChooseServer,
            ServerUrl = Tidy(configuration.ServerUrl),
            Servers = Offered(configuration),
            Connected = mine is not null,
            Account = mine?.Account ?? string.Empty,
            // Empty on a row written before the field existed, and the plugin's
            // own default is the honest thing to show for it: that is where the
            // code was spent, because there was nowhere else it could have been.
            BoundTo = Tidy(mine?.ServerUrl is { Length: > 0 } said ? said : configuration.ServerUrl),
            Live = mine?.Live ?? true,
            SendPlays = mine?.SendPlays ?? true,
            SendMarks = mine?.SendMarks ?? true,
            SendRatings = mine?.SendRatings ?? true,
            SendFavourites = mine?.SendFavourites ?? true,
        };
    }

    /// <summary>
    /// Binds the calling member to a MovieBuff account, using a code from it.
    /// </summary>
    /// <param name="asked">The code the member read on MovieBuff.</param>
    /// <returns>What the panel needs to redraw itself.</returns>
    /// <remarks>
    /// The code is short and is worth nothing on its own: it opens no account and
    /// authorises nothing until it is spent, and it is spent by this server asking
    /// MovieBuff about it. What comes back is a link that carries a secret, and
    /// that link is the only thing kept.
    /// </remarks>
    [HttpPost("bind")]
    [Authorize]
    public async Task<ActionResult<PanelState>> Bind([FromBody] BindRequest asked)
    {
        var configuration = Plugin.Instance?.Configuration;
        if (configuration is null)
        {
            return NotFound();
        }

        if (!configuration.MembersMayBind)
        {
            return StatusCode(403, new Refusal
            {
                Reason = "The administrator of this server has turned MovieBuff connections off.",
            });
        }

        var code = (asked?.Code ?? string.Empty).Trim();
        if (code.Length == 0)
        {
            return BadRequest(new Refusal { Reason = "Enter the code MovieBuff showed you." });
        }

        var user = CallerId();
        if (user.Length == 0)
        {
            return Unauthorized();
        }

        var server = Permitted(configuration, asked?.Server);
        if (server.Length == 0)
        {
            return BadRequest(new Refusal
            {
                Reason = configuration.MembersMayChooseServer
                    ? "That is not an address this can report to. It has to start with https://."
                    : "The administrator of this server has said which MovieBuff servers may be "
                        + "used, and that is not one of them.",
            });
        }

        Claimed? claimed;
        try
        {
            claimed = await Claim(server, code, user).ConfigureAwait(false);
        }
        catch (NotMovieBuff)
        {
            // The single most likely thing to be wrong, and the one a member has
            // no way of guessing: the address in the settings points somewhere
            // that is not a MovieBuff, or is a MovieBuff too old to know about
            // this. Telling them to check their code would send them to the one
            // place that is fine.
            return StatusCode(502, new Refusal
            {
                Reason = $"{configuration.ServerUrl} did not answer as MovieBuff. Whoever "
                    + "administers this server sets that address under Dashboard, Plugins, "
                    + "then MovieBuff.",
            });
        }
        catch (Exception error) when (error is HttpRequestException or TaskCanceledException)
        {
            _logger.LogWarning("MovieBuff could not be reached to spend a code: {Reason}.", error.Message);
            return StatusCode(502, new Refusal
            {
                Reason = $"{server} could not be reached from this server. "
                    + "Check the address, or try again in a moment.",
            });
        }

        if (claimed is null || string.IsNullOrEmpty(claimed.HookUrl))
        {
            return BadRequest(new Refusal
            {
                Reason = "MovieBuff did not know that code. It may have run out — ask for another.",
            });
        }

        await Writing.WaitAsync().ConfigureAwait(false);
        try
        {
            var kept = configuration.Subscriptions
                .Where(one => !Same(one.UserId, user))
                .Append(new Binding
                {
                    UserId = user,
                    HookUrl = claimed.HookUrl,
                    Account = claimed.Account ?? string.Empty,
                    ServerUrl = server,
                    Live = true,
                })
                .ToArray();
            configuration.Subscriptions = kept;
            Plugin.Instance!.UpdateConfiguration(configuration);
        }
        finally
        {
            Writing.Release();
        }

        return State();
    }

    /// <summary>
    /// Says where in this library a MovieBuff link lands, if it lands anywhere.
    /// </summary>
    /// <param name="kind">Film, series, season or episode.</param>
    /// <param name="tmdb">Its TMDB number, if the catalogue holds one.</param>
    /// <param name="imdb">Its IMDb number, if the catalogue holds one.</param>
    /// <param name="tvdb">Its TheTVDB number, if the catalogue holds one.</param>
    /// <param name="season">Which season, for a season or an episode.</param>
    /// <param name="episode">Which episode of that season.</param>
    /// <returns>What to open, or a refusal saying it is not here.</returns>
    /// <remarks>
    /// Asked by the script in the web client, as the member reading the page, so
    /// nothing is answered about a library they cannot see. It is the one action
    /// here that reads anything: everything else writes a binding.
    ///
    /// A <c>404</c> is an answer rather than a fault — the link was understood and
    /// this library does not hold the thing — and the script says so where the
    /// member is looking instead of dropping them somewhere.
    /// </remarks>
    [HttpGet("find")]
    [Authorize]
    public ActionResult<Found> Find(
        [FromQuery] string? kind,
        [FromQuery] string? tmdb,
        [FromQuery] string? imdb,
        [FromQuery] string? tvdb,
        [FromQuery] int? season,
        [FromQuery] int? episode)
    {
        var caller = CallerId();
        if (caller.Length == 0 || !Guid.TryParse(caller, out var id))
        {
            return Unauthorized();
        }

        var user = _users.GetUserById(id);
        if (user is null)
        {
            return Unauthorized();
        }

        // Named the way Jellyfin names them, though the comparison that matters
        // is case-insensitive: what a member's library was scraped from decides
        // which of the three is there, and this side has no say in it.
        var numbers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
        {
            ["Tmdb"] = tmdb ?? string.Empty,
            ["Imdb"] = imdb ?? string.Empty,
            ["Tvdb"] = tvdb ?? string.Empty,
        };

        var found = _finder.Find(user, kind ?? string.Empty, numbers, season, episode);
        if (found is null)
        {
            return NotFound(new Refusal { Reason = "This library does not hold that." });
        }

        return new Found
        {
            Id = found.Id.ToString("N", CultureInfo.InvariantCulture),
            Name = found.Name ?? string.Empty,
        };
    }

    /// <summary>
    /// Unbinds the calling member.
    /// </summary>
    /// <returns>What the panel needs to redraw itself.</returns>
    /// <remarks>
    /// Deliberately unilateral and deliberately complete: the row goes, so nothing
    /// is left on this machine that could push anywhere. The account on the far
    /// side is untouched — disconnecting a media server is not deleting a history,
    /// and a member who wanted the second thing did not ask for it here.
    /// </remarks>
    [HttpPost("unbind")]
    [Authorize]
    public async Task<ActionResult<PanelState>> Unbind()
    {
        var configuration = Plugin.Instance?.Configuration;
        if (configuration is null)
        {
            return NotFound();
        }

        var user = CallerId();
        if (user.Length == 0)
        {
            return Unauthorized();
        }

        await Writing.WaitAsync().ConfigureAwait(false);
        try
        {
            configuration.Subscriptions = configuration.Subscriptions
                .Where(one => !Same(one.UserId, user))
                .ToArray();
            Plugin.Instance!.UpdateConfiguration(configuration);
        }
        finally
        {
            Writing.Release();
        }

        return State();
    }

    /// <summary>
    /// Says what the calling member wants sent as they watch.
    /// </summary>
    /// <param name="asked">Which of the switches to change, and to what.</param>
    /// <returns>What the panel needs to redraw itself.</returns>
    [HttpPost("live")]
    [Authorize]
    public async Task<ActionResult<PanelState>> Live([FromBody] LiveRequest asked)
    {
        var configuration = Plugin.Instance?.Configuration;
        if (configuration is null)
        {
            return NotFound();
        }

        var user = CallerId();
        if (user.Length == 0)
        {
            return Unauthorized();
        }

        await Writing.WaitAsync().ConfigureAwait(false);
        try
        {
            var mine = Mine(configuration);
            if (mine is null)
            {
                return NotFound();
            }

            mine.Live = asked?.Enabled ?? mine.Live;
            mine.SendPlays = asked?.SendPlays ?? mine.SendPlays;
            mine.SendMarks = asked?.SendMarks ?? mine.SendMarks;
            mine.SendRatings = asked?.SendRatings ?? mine.SendRatings;
            mine.SendFavourites = asked?.SendFavourites ?? mine.SendFavourites;
            Plugin.Instance!.UpdateConfiguration(configuration);
        }
        finally
        {
            Writing.Release();
        }

        return State();
    }

    private static bool Same(string one, string other) =>
        string.Equals(one, other, StringComparison.OrdinalIgnoreCase);

    /// <summary>The servers this plugin will let a member report to, in order.</summary>
    /// <remarks>
    /// The default first, always, so a panel offering a list offers the
    /// administrator's own answer at the top. Duplicates are dropped rather than
    /// shown twice, since an administrator listing the default again is stating a
    /// preference, not asking for two identical entries.
    /// </remarks>
    internal static string[] Offered(PluginConfiguration configuration)
    {
        var said = new[] { configuration.ServerUrl }
            .Concat(configuration.AllowedServers ?? Array.Empty<string>())
            .Select(Tidy)
            .Where(one => one.Length > 0);
        return said.Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
    }

    private static string Tidy(string? said) => (said ?? string.Empty).Trim().TrimEnd('/');

    /// <summary>Return the address to use, or empty when it may not be used.</summary>
    /// <remarks>
    /// Checked here rather than only drawn in the panel, because a panel is a
    /// suggestion and this is the rule. Anything that reaches this method arrived
    /// in a request body, and a member who can press a button can send one by
    /// hand — so an allow-list that lived in the page would be no list at all.
    ///
    /// Plain http is refused except against this machine itself. What comes back
    /// from the exchange is an address carrying a secret that writes to the
    /// member's account, and there is no version of that worth sending in the
    /// clear across somebody's network.
    /// </remarks>
    internal static string Permitted(PluginConfiguration configuration, string? asked)
    {
        var wanted = Tidy(asked);
        if (wanted.Length == 0)
        {
            wanted = Tidy(configuration.ServerUrl);
        }

        if (!Uri.TryCreate(wanted, UriKind.Absolute, out var address))
        {
            return string.Empty;
        }

        var local = address.IsLoopback;
        if (address.Scheme == Uri.UriSchemeHttp && !local)
        {
            return string.Empty;
        }

        if (address.Scheme != Uri.UriSchemeHttps && !local)
        {
            return string.Empty;
        }

        if (configuration.MembersMayChooseServer)
        {
            return wanted;
        }

        return Offered(configuration).Any(one => Same(one, wanted)) ? wanted : string.Empty;
    }

    private Binding? Mine(PluginConfiguration configuration)
    {
        var user = CallerId();
        return user.Length == 0
            ? null
            : configuration.Subscriptions.FirstOrDefault(one => Same(one.UserId, user));
    }

    private string CallerId()
    {
        // Read off the claim the server itself wrote, never off the request. This
        // is the whole of the guarantee that a member can only bind themselves.
        var said = User.FindFirstValue("Jellyfin-UserId");
        return Guid.TryParse(said, out var parsed)
            ? parsed.ToString("N", CultureInfo.InvariantCulture)
            : string.Empty;
    }

    private string Reached()
    {
        // The address this request came in at, which is the one address nobody
        // can usefully be asked to type. A member binds from their own browser,
        // so what they are looking at right now *is* where they watch — behind a
        // proxy, on a LAN address, through a tunnel, under a path prefix. The
        // published address in this plugin's settings is not a substitute: it is
        // set for clients on the outside, when it is set at all, and it is empty
        // on most home servers.
        //
        // Sent so that MovieBuff can offer a link back here from a film's page.
        // Nothing on that side dials it — a living-room server cannot be dialled
        // — so what it is judged against there is only whether a browser can
        // open it.
        if (!Request.Host.HasValue)
        {
            return string.Empty;
        }

        var under = Request.PathBase.HasValue ? Request.PathBase.Value ?? string.Empty : string.Empty;
        return Request.Scheme + "://" + Request.Host.Value + under;
    }

    private async Task<Claimed?> Claim(string server, string code, string user)
    {
        var client = _clients.CreateClient();
        client.Timeout = TimeSpan.FromSeconds(10);
        var url = server.TrimEnd('/') + "/connections/plugin/claim/";
        using var answer = await client.PostAsJsonAsync(url, new
        {
            code,
            user_id = user,
            user_name = User.Identity?.Name ?? string.Empty,
            browse_url = Reached(),
        }).ConfigureAwait(false);

        // A refusal and a wrong address are two different sentences, and what
        // tells them apart is the shape of the answer rather than its status.
        // MovieBuff refuses a code in JSON, saying why; anything else answering
        // on that address — a web server's own 404 page, a router's captive
        // portal, another site entirely — sends back a document, and a member
        // told to check their code would be checking the one thing that is fine.
        var kind = answer.Content.Headers.ContentType?.MediaType ?? string.Empty;
        if (!kind.Contains("json", StringComparison.OrdinalIgnoreCase))
        {
            throw new NotMovieBuff();
        }

        if (!answer.IsSuccessStatusCode)
        {
            return null;
        }

        return await answer.Content.ReadFromJsonAsync<Claimed>().ConfigureAwait(false);
    }
}

/// <summary>Raised when the address in the settings answers, but not as MovieBuff.</summary>
public class NotMovieBuff : Exception
{
    /// <summary>Initializes a new instance of the <see cref="NotMovieBuff"/> class.</summary>
    public NotMovieBuff()
        : base("The configured address did not answer as MovieBuff.")
    {
    }

    /// <summary>Initializes a new instance of the <see cref="NotMovieBuff"/> class.</summary>
    /// <param name="message">What went wrong.</param>
    public NotMovieBuff(string message)
        : base(message)
    {
    }

    /// <summary>Initializes a new instance of the <see cref="NotMovieBuff"/> class.</summary>
    /// <param name="message">What went wrong.</param>
    /// <param name="innerException">What caused it.</param>
    public NotMovieBuff(string message, Exception innerException)
        : base(message, innerException)
    {
    }
}

/// <summary>What the panel draws itself from.</summary>
public class PanelState
{
    /// <summary>Gets or sets a value indicating whether this server allows binding at all.</summary>
    [JsonPropertyName("may_bind")]
    public bool MayBind { get; set; }

    /// <summary>Gets or sets the MovieBuff offered by default.</summary>
    [JsonPropertyName("server_url")]
    public string ServerUrl { get; set; } = string.Empty;

    /// <summary>Gets or sets a value indicating whether a member may type their own.</summary>
    [JsonPropertyName("may_choose_server")]
    public bool MayChooseServer { get; set; }

    /// <summary>Gets or sets the servers to pick from when they may not type one.</summary>
    [JsonPropertyName("servers")]
    public string[] Servers { get; set; } = Array.Empty<string>();

    /// <summary>Gets or sets the server this member is already reporting to.</summary>
    [JsonPropertyName("bound_to")]
    public string BoundTo { get; set; } = string.Empty;

    /// <summary>Gets or sets a value indicating whether the caller is bound.</summary>
    [JsonPropertyName("connected")]
    public bool Connected { get; set; }

    /// <summary>Gets or sets the account they are bound to, for showing back.</summary>
    [JsonPropertyName("account")]
    public string Account { get; set; } = string.Empty;

    /// <summary>Gets or sets a value indicating whether the live half is on.</summary>
    [JsonPropertyName("live")]
    public bool Live { get; set; }

    /// <summary>Gets or sets whether what the member plays through is sent.</summary>
    [JsonPropertyName("send_plays")]
    public bool SendPlays { get; set; }

    /// <summary>Gets or sets whether marks made by hand are sent.</summary>
    [JsonPropertyName("send_marks")]
    public bool SendMarks { get; set; }

    /// <summary>Gets or sets whether ratings are sent.</summary>
    [JsonPropertyName("send_ratings")]
    public bool SendRatings { get; set; }

    /// <summary>Gets or sets whether stars are sent.</summary>
    [JsonPropertyName("send_favourites")]
    public bool SendFavourites { get; set; }
}

/// <summary>Where a MovieBuff link lands in this library.</summary>
public class Found
{
    /// <summary>Gets or sets the item's id here, which is what the web client opens.</summary>
    [JsonPropertyName("id")]
    public string Id { get; set; } = string.Empty;

    /// <summary>Gets or sets what this server calls it, which need not be what MovieBuff calls it.</summary>
    [JsonPropertyName("name")]
    public string Name { get; set; } = string.Empty;
}

/// <summary>Why something was refused, in a sentence a member can act on.</summary>
public class Refusal
{
    /// <summary>Gets or sets the sentence.</summary>
    [JsonPropertyName("reason")]
    public string Reason { get; set; } = string.Empty;
}

/// <summary>The code a member read on MovieBuff, and where they read it.</summary>
public class BindRequest
{
    /// <summary>Gets or sets the code.</summary>
    [JsonPropertyName("code")]
    public string Code { get; set; } = string.Empty;

    /// <summary>Gets or sets the server it came from.</summary>
    /// <remarks>
    /// Empty means the one the administrator set, which is what an older panel
    /// sends and what most members will never change.
    /// </remarks>
    [JsonPropertyName("server")]
    public string Server { get; set; } = string.Empty;
}

/// <summary>What a member wants sent, and whether anything is.</summary>
/// <remarks>
/// Every field is nullable so that a panel may say one thing without restating
/// the rest, and so that an older panel — which sends only ``enabled`` — leaves
/// the four below exactly as the member set them.
/// </remarks>
public class LiveRequest
{
    /// <summary>Gets or sets whether anything leaves this server at all.</summary>
    [JsonPropertyName("enabled")]
    public bool? Enabled { get; set; }

    /// <summary>Gets or sets whether what is played through is sent.</summary>
    [JsonPropertyName("send_plays")]
    public bool? SendPlays { get; set; }

    /// <summary>Gets or sets whether marks made by hand are sent.</summary>
    [JsonPropertyName("send_marks")]
    public bool? SendMarks { get; set; }

    /// <summary>Gets or sets whether ratings are sent.</summary>
    [JsonPropertyName("send_ratings")]
    public bool? SendRatings { get; set; }

    /// <summary>Gets or sets whether stars are sent.</summary>
    [JsonPropertyName("send_favourites")]
    public bool? SendFavourites { get; set; }
}

/// <summary>What MovieBuff hands back when a code is spent.</summary>
public class Claimed
{
    /// <summary>Gets or sets the address this member's events are posted to.</summary>
    [JsonPropertyName("hook_url")]
    public string HookUrl { get; set; } = string.Empty;

    /// <summary>Gets or sets the account the code belonged to.</summary>
    [JsonPropertyName("account")]
    public string Account { get; set; } = string.Empty;
}
