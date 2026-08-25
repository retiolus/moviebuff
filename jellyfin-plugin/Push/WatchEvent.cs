using System.Text.Json.Serialization;

namespace MovieBuff.Jellyfin.Push;

/// <summary>
/// One thing that happened here, in the words the other side reads.
/// </summary>
/// <remarks>
/// This is a contract, not a convenience. A copy of this plugin installed today
/// goes on running against a MovieBuff that will be months newer, on a machine
/// nobody here can reach to upgrade — so a field may be added and none may ever
/// change meaning. <see cref="Version"/> is what lets the far side tell an old
/// sender from a new one without guessing from the shape of the document.
/// </remarks>
public class WatchEvent
{
    /// <summary>Gets or sets the shape of this document.</summary>
    [JsonPropertyName("version")]
    public int Version { get; set; } = 1;

    /// <summary>Gets or sets what happened.</summary>
    /// <remarks>
    /// Watched through, marked watched, marked unwatched, rated, or edited some
    /// other way. Playing something to the end and ticking it by hand are two
    /// verbs rather than one because the far side lets a member accept either
    /// without the other.
    /// </remarks>
    [JsonPropertyName("event")]
    public string Event { get; set; } = string.Empty;

    /// <summary>Gets or sets the account here it happened to.</summary>
    /// <remarks>
    /// Sent so the far side can refuse an event naming an account other than the
    /// one it was bound to. A household shares a media server, and this is what
    /// stops a flatmate's evening landing on somebody else's shelves.
    /// </remarks>
    [JsonPropertyName("user_id")]
    public string UserId { get; set; } = string.Empty;

    /// <summary>Gets or sets what it happened to.</summary>
    [JsonPropertyName("item")]
    public WatchItem Item { get; set; } = new WatchItem();

    /// <summary>Gets or sets where the member stands on it now.</summary>
    [JsonPropertyName("state")]
    public WatchState State { get; set; } = new WatchState();
}

/// <summary>
/// A film, a series, a season or an episode, named the way a catalogue can find it.
/// </summary>
public class WatchItem
{
    /// <summary>Gets or sets the kind: Movie, Series, Season or Episode.</summary>
    [JsonPropertyName("type")]
    public string Type { get; set; } = string.Empty;

    /// <summary>Gets or sets the title as this server holds it.</summary>
    [JsonPropertyName("name")]
    public string Name { get; set; } = string.Empty;

    /// <summary>Gets or sets the year, when the server knows one.</summary>
    [JsonPropertyName("year")]
    public int? Year { get; set; }

    /// <summary>Gets or sets the catalogue numbers this item carries.</summary>
    /// <remarks>
    /// The whole reason a plugin of our own is worth the trouble. Sent here, the
    /// far side matches on a number instead of on a title and a year, and the two
    /// servers agree about which film they mean without either of them guessing.
    /// </remarks>
    [JsonPropertyName("provider_ids")]
    public System.Collections.Generic.Dictionary<string, string> ProviderIds { get; set; } = new();

    /// <summary>Gets or sets the season number, for a season or an episode.</summary>
    [JsonPropertyName("season")]
    public int? Season { get; set; }

    /// <summary>Gets or sets the episode number within its season.</summary>
    [JsonPropertyName("episode")]
    public int? Episode { get; set; }

    /// <summary>Gets or sets the series an episode or a season belongs to.</summary>
    /// <remarks>
    /// Carried inline rather than left to be looked up: an episode's own provider
    /// ids are frequently empty, and its series' are not, so this is often the only
    /// thing that makes the event resolvable at all.
    /// </remarks>
    [JsonPropertyName("series")]
    public WatchItem? Series { get; set; }
}

/// <summary>
/// What the member's own data says about the item once the event has landed.
/// </summary>
/// <remarks>
/// Sent as state rather than as a delta because a push can be lost. A far side
/// reading "played, four stars, starred" arrives at the right answer whether it
/// missed the two events before this one or not; a far side reading "+1 play"
/// does not.
/// </remarks>
public class WatchState
{
    /// <summary>Gets or sets whether the member has played it through.</summary>
    [JsonPropertyName("played")]
    public bool Played { get; set; }

    /// <summary>Gets or sets whether the member has starred it.</summary>
    /// <remarks>
    /// The field the third-party plugin never sent, and the reason a switch on the
    /// far side has been import-only since it was written.
    /// </remarks>
    [JsonPropertyName("favourite")]
    public bool Favourite { get; set; }

    /// <summary>Gets or sets the member's rating, out of ten, when they gave one.</summary>
    [JsonPropertyName("rating")]
    public double? Rating { get; set; }

    /// <summary>Gets or sets when it was last played, when the server knows.</summary>
    [JsonPropertyName("played_at")]
    public string? PlayedAt { get; set; }
}
