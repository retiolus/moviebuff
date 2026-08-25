using System;
using System.Globalization;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Json;
using System.Threading;
using System.Threading.Tasks;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.Movies;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.Library;
using MediaBrowser.Model.Entities;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;
using MovieBuff.Jellyfin.Configuration;

namespace MovieBuff.Jellyfin.Push;

/// <summary>
/// Watches what members do here, and tells the account each of them bound.
/// </summary>
/// <remarks>
/// One subscription for the whole server, and the sorting happens per event. The
/// alternative — a watcher per member — would mean rebuilding the wiring every
/// time somebody binds or unbinds, for no gain: the server raises one event
/// stream regardless, and reading a member off it costs a dictionary lookup.
///
/// Nothing here retries. A media server is not a queue, and holding failed
/// pushes would mean keeping a member's viewing history on somebody else's disk
/// until it drained. The far side has a backfill for exactly the gap a lost push
/// leaves, and it is a better answer than a spool.
/// </remarks>
public class Notifier : IHostedService, IDisposable
{
    private readonly IUserDataManager _userDataManager;
    private readonly ILogger<Notifier> _logger;
    private readonly HttpClient _client;

    /// <summary>
    /// Initializes a new instance of the <see cref="Notifier"/> class.
    /// </summary>
    /// <param name="userDataManager">Raises the events this listens to.</param>
    /// <param name="logger">Where a refused push is written down.</param>
    public Notifier(
        IUserDataManager userDataManager,
        ILogger<Notifier> logger)
    {
        _userDataManager = userDataManager;
        _logger = logger;
        // The address is a member's own and is dialled from inside their network,
        // so the bound here is about not holding a thread rather than about trust.
        _client = new HttpClient { Timeout = TimeSpan.FromSeconds(10) };
    }

    /// <inheritdoc />
    public Task StartAsync(CancellationToken cancellationToken)
    {
        _userDataManager.UserDataSaved += OnUserDataSaved;
        return Task.CompletedTask;
    }

    /// <inheritdoc />
    public Task StopAsync(CancellationToken cancellationToken)
    {
        _userDataManager.UserDataSaved -= OnUserDataSaved;
        return Task.CompletedTask;
    }

    /// <inheritdoc />
    public void Dispose()
    {
        Dispose(true);
        GC.SuppressFinalize(this);
    }

    /// <summary>
    /// Releases the resources held for the life of the plugin.
    /// </summary>
    /// <param name="disposing">Whether managed resources are being released.</param>
    protected virtual void Dispose(bool disposing)
    {
        if (disposing)
        {
            _client.Dispose();
        }
    }

    private static bool Wanted(string verb, Binding binding) => verb switch
    {
        "watched" => binding.SendPlays,
        "marked_watched" or "marked_unwatched" => binding.SendMarks,
        "rated" => binding.SendRatings,
        "marked" => binding.SendFavourites,
        // A verb this version does not know about is sent, because the member
        // cannot have switched off something that did not exist when they last
        // looked, and the far side reads its own switches anyway.
        _ => true,
    };

    private static string? Verb(UserDataSaveReason reason, UserItemData data) => reason switch
    {
        // Playback that ran to the end is the one event a member means by "I
        // watched this". A start is not one, and is deliberately dropped: the far
        // side logs a viewing, not an attempt.
        UserDataSaveReason.PlaybackFinished => data.Played ? "watched" : null,

        // Kept apart from the one above, and it matters: the far side offers two
        // separate switches, one for what a member actually played here and one
        // for what they ticked by hand. Collapsing both into a single verb would
        // make one of those switches govern the other's events, so somebody who
        // asked for their marks and not their playback would get both.
        UserDataSaveReason.TogglePlayed => data.Played ? "marked_watched" : "marked_unwatched",

        UserDataSaveReason.UpdateUserRating => "rated",

        // Starring, unstarring, and every other edit of a member's own data. The
        // whole state travels with it, so the far side does not have to be told
        // which of them it was.
        UserDataSaveReason.UpdateUserData => "marked",
        _ => null,
    };

    private void OnUserDataSaved(object? sender, UserDataSaveEventArgs e)
    {
        if (e.Item is null || e.UserData is null)
        {
            return;
        }

        var configuration = Plugin.Instance?.Configuration;
        if (configuration is null || !configuration.MembersMayBind)
        {
            return;
        }

        var user = e.UserId.ToString("N", CultureInfo.InvariantCulture);
        var binding = configuration.Subscriptions
            .FirstOrDefault(one => string.Equals(one.UserId, user, StringComparison.OrdinalIgnoreCase));
        if (binding is null || string.IsNullOrEmpty(binding.HookUrl))
        {
            return;
        }

        // The member's own switch, and the only thing it governs. Sending a
        // history is a separate act with a separate button, and somebody who has
        // turned this off has not asked for that to stop working too.
        if (!binding.Live)
        {
            return;
        }

        var verb = Verb(e.SaveReason, e.UserData);
        if (verb is null || !Wanted(verb, binding))
        {
            return;
        }

        var described = Describe(e.Item);
        if (described is null)
        {
            // A photo, a music track, a live channel: things this server holds and
            // the far side has no shelf for. Passed over silently, because a member
            // playing an album has not done anything worth a line in a log.
            return;
        }

        // Deliberately not awaited. This runs on the server's own event thread, and
        // a member's evening must not wait on somebody else's web request.
        _ = Send(binding.HookUrl, new WatchEvent
        {
            Event = verb,
            UserId = user,
            Item = described,
            State = new WatchState
            {
                Played = e.UserData.Played,
                Favourite = e.UserData.IsFavorite,
                Rating = e.UserData.Rating,
                PlayedAt = e.UserData.LastPlayedDate?.ToString("o", CultureInfo.InvariantCulture),
            },
        });
    }

    private static WatchItem? Describe(BaseItem item) => item switch
    {
        Movie movie => Named(movie, "Movie"),
        Series series => Named(series, "Series"),
        Season season => WithSeries(Named(season, "Season"), season.IndexNumber, null, season.Series),
        Episode episode => WithSeries(
            Named(episode, "Episode"),
            episode.ParentIndexNumber,
            episode.IndexNumber,
            episode.Series),
        _ => null,
    };

    private static WatchItem Named(BaseItem item, string type) => new WatchItem
    {
        Type = type,
        Name = item.Name ?? string.Empty,
        Year = item.ProductionYear,
        ProviderIds = item.ProviderIds is null
            ? new()
            : item.ProviderIds
                .Where(pair => !string.IsNullOrEmpty(pair.Value))
                .ToDictionary(pair => pair.Key, pair => pair.Value, StringComparer.OrdinalIgnoreCase),
    };

    private static WatchItem WithSeries(WatchItem described, int? season, int? episode, Series? series)
    {
        described.Season = season;
        described.Episode = episode;
        described.Series = series is null ? null : Named(series, "Series");
        return described;
    }

    private async Task Send(string url, WatchEvent watched)
    {
        try
        {
            using var answer = await _client.PostAsJsonAsync(url, watched).ConfigureAwait(false);
            if (!answer.IsSuccessStatusCode)
            {
                // The address is never logged. It carries the member's own secret,
                // and a log on somebody else's machine is exactly where it must not
                // end up — so what is written down is what went wrong and nothing
                // about who it went wrong for.
                _logger.LogWarning(
                    "MovieBuff refused an event with status {Status}.",
                    (int)answer.StatusCode);
            }
        }
        catch (Exception error) when (error is HttpRequestException or TaskCanceledException)
        {
            _logger.LogWarning("An event could not be delivered to MovieBuff: {Reason}.", error.Message);
        }
    }
}
