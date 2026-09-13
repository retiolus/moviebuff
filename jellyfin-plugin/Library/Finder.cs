using System;
using System.Collections.Generic;
using System.Linq;
using Jellyfin.Data.Enums;
using Jellyfin.Database.Implementations.Entities;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.TV;
using MediaBrowser.Controller.Library;

namespace MovieBuff.Jellyfin.Library;

/// <summary>
/// Finds what a MovieBuff link names, in this server's own library.
/// </summary>
/// <remarks>
/// This used to be six lines of JavaScript asking <c>/Items</c> with
/// <c>AnyProviderIdEquals</c>, and it opened the wrong series. Jellyfin 12 dropped
/// that parameter; ASP.NET ignores a query parameter it does not know, so the
/// filter fell away, <c>Limit=1</c> stood, and the first series in the library came
/// back wearing another title's name. The library answered exactly what it was
/// asked. What was wrong was believing it.
///
/// Hence both halves of what follows. The look-up moved in here, where the
/// library is a query object rather than a URL — a compiler says when a property
/// is gone, a web server says nothing at all. And nothing this returns is
/// returned because a filter was applied: every candidate is checked against the
/// numbers that were asked for, and a season or an episode is checked for being
/// under the series it was reached through. The filter is an optimisation and the
/// verification is the guarantee, in that order and never the other way round.
///
/// The fallback matters for the same reason. If a filter stops working again —
/// another major, another rename — the first query comes back with nothing that
/// verifies, and the library is read and matched here instead. Slower, bounded,
/// and right, which is the trade a member wants on a click that was supposed to
/// open the film they were looking at.
/// </remarks>
public class Finder
{
    /// <summary>What a MovieBuff film page asks for.</summary>
    public const string MovieKind = "movie";

    /// <summary>What a MovieBuff series page asks for.</summary>
    public const string ShowKind = "show";

    /// <summary>What a MovieBuff season page asks for.</summary>
    public const string SeasonKind = "season";

    /// <summary>What a MovieBuff episode page asks for.</summary>
    public const string EpisodeKind = "episode";

    // How many the filtered question may hand back. More than one because a
    // filter may match loosely and the verification below is what settles it;
    // far fewer than a library, because if the answer is not in the first fifty
    // the filter is not working and the scan is the honest road.
    private const int Candidates = 50;

    // How far the fallback reads. It exists to bound a library nobody here has
    // seen, not to express an opinion about how many films anybody owns.
    private const int ScanCap = 20000;

    private readonly Func<InternalItemsQuery, IReadOnlyList<BaseItem>> _items;

    /// <summary>
    /// Initializes a new instance of the <see cref="Finder"/> class.
    /// </summary>
    /// <param name="library">The library this server holds.</param>
    public Finder(ILibraryManager library)
        : this(Reading(library))
    {
    }

    /// <summary>
    /// Initializes a new instance of the <see cref="Finder"/> class over one reader.
    /// </summary>
    /// <param name="items">Answers a query with what the library holds for it.</param>
    /// <remarks>
    /// The seam a test stands in: what this class needs of a whole library
    /// manager is one question, and handing it that question rather than the
    /// manager is what lets a test prove the case that caused all this — a filter
    /// that is quietly ignored.
    /// </remarks>
    public Finder(Func<InternalItemsQuery, IReadOnlyList<BaseItem>> items)
    {
        ArgumentNullException.ThrowIfNull(items);
        _items = items;
    }

    /// <summary>
    /// Returns what the link names, or <c>null</c> when this library does not hold it.
    /// </summary>
    /// <param name="user">Whose library to read, so that nothing they cannot see is found.</param>
    /// <param name="kind">One of the four kinds a MovieBuff page asks about.</param>
    /// <param name="ids">The numbers the catalogue on the other side files it under.</param>
    /// <param name="season">Which season, for a season or an episode.</param>
    /// <param name="episode">Which episode of that season.</param>
    /// <returns>The item, or <c>null</c>.</returns>
    public BaseItem? Find(
        User user,
        string kind,
        IReadOnlyDictionary<string, string> ids,
        int? season = null,
        int? episode = null)
    {
        var wanted = Tidy(ids);
        if (wanted.Count == 0)
        {
            return null;
        }

        switch (kind)
        {
            case MovieKind:
                return Anchored(user, BaseItemKind.Movie, wanted);
            case ShowKind:
                return Anchored(user, BaseItemKind.Series, wanted);
            case SeasonKind:
            case EpisodeKind:
                return Under(user, kind, wanted, season, episode);
            default:
                return null;
        }
    }

    private static Func<InternalItemsQuery, IReadOnlyList<BaseItem>> Reading(ILibraryManager library)
    {
        ArgumentNullException.ThrowIfNull(library);
        return query => library.GetItemList(query);
    }

    /// <summary>Drop what cannot be asked with, and keep the rest as it will be compared.</summary>
    private static Dictionary<string, string> Tidy(IReadOnlyDictionary<string, string> ids)
    {
        var kept = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        if (ids is null)
        {
            return kept;
        }

        foreach (var pair in ids)
        {
            var value = pair.Value?.Trim();
            if (!string.IsNullOrEmpty(pair.Key) && !string.IsNullOrEmpty(value))
            {
                kept[pair.Key] = value;
            }
        }

        return kept;
    }

    /// <summary>
    /// Whether this item is filed under one of the numbers that were asked for.
    /// </summary>
    /// <remarks>
    /// Walked rather than looked up, because the comparer on somebody else's
    /// dictionary is somebody else's decision: Jellyfin builds these
    /// case-insensitively today and nothing here should depend on that holding.
    /// Six entries against three, on a click.
    /// </remarks>
    private static bool Carries(BaseItem? item, Dictionary<string, string> wanted)
    {
        var held = item?.ProviderIds;
        if (held is null)
        {
            return false;
        }

        foreach (var mine in held)
        {
            foreach (var asked in wanted)
            {
                if (string.Equals(mine.Key, asked.Key, StringComparison.OrdinalIgnoreCase)
                    && string.Equals(mine.Value?.Trim(), asked.Value, StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }
            }
        }

        return false;
    }

    /// <summary>The film or series those numbers name, asked for twice if need be.</summary>
    private BaseItem? Anchored(User user, BaseItemKind kind, Dictionary<string, string> wanted)
    {
        var filtered = Ask(new InternalItemsQuery(user)
        {
            IncludeItemTypes = [kind],
            Recursive = true,
            Limit = Candidates,
            // Both, because they are two spellings of one intention — one value
            // per provider, or several — and which of them this server's query
            // engine reads is its business rather than ours. Neither is trusted:
            // what comes back is verified below either way.
            HasAnyProviderId = wanted,
            HasAnyProviderIds = wanted.ToDictionary(
                pair => pair.Key, pair => new[] { pair.Value }, StringComparer.OrdinalIgnoreCase),
        });

        var found = filtered.FirstOrDefault(item => Carries(item, wanted));
        if (found is not null)
        {
            return found;
        }

        var everything = Ask(new InternalItemsQuery(user)
        {
            IncludeItemTypes = [kind],
            Recursive = true,
            Limit = ScanCap,
        });
        return everything.FirstOrDefault(item => Carries(item, wanted));
    }

    /// <summary>The season or episode under the series those numbers name.</summary>
    private BaseItem? Under(
        User user, string kind, Dictionary<string, string> wanted, int? season, int? episode)
    {
        var series = Anchored(user, BaseItemKind.Series, wanted);
        if (series is null || season is null)
        {
            return null;
        }

        if (kind == SeasonKind)
        {
            return Beneath(user, series, BaseItemKind.Season)
                .FirstOrDefault(item => item.IndexNumber == season);
        }

        if (episode is null)
        {
            return null;
        }

        return Beneath(user, series, BaseItemKind.Episode)
            .FirstOrDefault(item => item.IndexNumber == episode && item.ParentIndexNumber == season);
    }

    /// <summary>
    /// What this series holds of that kind — and nothing that turns out not to be its.
    /// </summary>
    /// <remarks>
    /// The parent is a filter and filters are not believed here. An episode five
    /// of season two exists in a great many series, so a <c>Parent</c> that stopped
    /// being honoured would open somebody else's episode with perfect
    /// confidence — the same failure as before, one level down.
    /// </remarks>
    private IEnumerable<BaseItem> Beneath(User user, BaseItem series, BaseItemKind kind)
    {
        var under = Ask(new InternalItemsQuery(user)
        {
            Parent = series,
            IncludeItemTypes = [kind],
            Recursive = true,
            Limit = ScanCap,
        });
        return under.Where(item => Belongs(item, series.Id));
    }

    private static bool Belongs(BaseItem item, Guid series) => item switch
    {
        Season season => season.SeriesId == series,
        Episode episode => episode.SeriesId == series,
        _ => false,
    };

    private IReadOnlyList<BaseItem> Ask(InternalItemsQuery query)
        => _items(query) ?? Array.Empty<BaseItem>();
}
