using System;
using System.Collections.Generic;
using System.Linq;
using Jellyfin.Data.Enums;
using MediaBrowser.Controller.Entities;
using MediaBrowser.Controller.Entities.Movies;
using MediaBrowser.Controller.Entities.TV;
using MovieBuff.Jellyfin.Library;
using Xunit;

namespace MovieBuff.Jellyfin.Tests;

/// <summary>
/// Finding what a MovieBuff link names, and refusing to find anything else.
/// </summary>
/// <remarks>
/// Written after a link to Kaamelott opened 3 Body Problem. The script asked
/// <c>/Items</c> for a series whose TMDB number was 11466, with a limit of one;
/// Jellyfin 12 had dropped the parameter that carried the number, ASP.NET
/// ignored what it did not recognise, and what came back was simply the first
/// series in the library. Every test below is some version of that: a filter
/// that does not filter must cost a member a sentence, never the wrong title.
/// </remarks>
public class FinderTests
{
    private const string Tmdb = "Tmdb";
    private const string Tvdb = "Tvdb";

    private static Movie Film(string name, string tmdb)
    {
        var made = new Movie { Name = name, Id = Guid.NewGuid() };
        made.ProviderIds[Tmdb] = tmdb;
        return made;
    }

    private static Series Show(string name, string tmdb)
    {
        var made = new Series { Name = name, Id = Guid.NewGuid() };
        made.ProviderIds[Tmdb] = tmdb;
        return made;
    }

    private static Dictionary<string, string> Asking(string tmdb = "", string tvdb = "")
        => new(StringComparer.OrdinalIgnoreCase) { [Tmdb] = tmdb, [Tvdb] = tvdb };

    /// <summary>A library that honours what it is asked, the way a working filter would.</summary>
    private static Finder Honouring(params BaseItem[] held) => new(query =>
    {
        var kept = held.Where(item => Kind(item) == query.IncludeItemTypes.FirstOrDefault());
        // Read back as ParentId, because Parent is write-only: setting it is how
        // a caller names a parent, and the id is what the query then carries.
        if (query.ParentId != Guid.Empty)
        {
            kept = kept.Where(item => Parent(item) == query.ParentId);
        }

        if (query.HasAnyProviderId is { Count: > 0 })
        {
            kept = kept.Where(item => query.HasAnyProviderId.Any(asked =>
                item.ProviderIds.TryGetValue(asked.Key, out var mine) && mine == asked.Value));
        }

        return kept.Take(query.Limit ?? int.MaxValue).ToList();
    });

    /// <summary>A library that drops the provider filter on the floor — Jellyfin 12.</summary>
    private static Finder Ignoring(params BaseItem[] held) => new(query =>
        held.Where(item => Kind(item) == query.IncludeItemTypes.FirstOrDefault())
            .Take(query.Limit ?? int.MaxValue)
            .ToList());

    /// <summary>A library that drops the parent filter too, which is the same bug one level down.</summary>
    private static Finder IgnoringEverything(params BaseItem[] held) => new(query =>
        held.Where(item => Kind(item) == query.IncludeItemTypes.FirstOrDefault()).ToList());

    private static BaseItemKind Kind(BaseItem item) => item switch
    {
        Movie => BaseItemKind.Movie,
        Series => BaseItemKind.Series,
        Season => BaseItemKind.Season,
        Episode => BaseItemKind.Episode,
        _ => BaseItemKind.Folder,
    };

    private static Guid Parent(BaseItem item) => item switch
    {
        Season season => season.SeriesId,
        Episode episode => episode.SeriesId,
        _ => Guid.Empty,
    };

    [Fact]
    public void A_film_is_found_by_the_number_it_is_filed_under()
    {
        var wanted = Film("Heat", "949");
        var finder = Honouring(Film("Alien", "348"), wanted);

        Assert.Same(wanted, finder.Find(null!, Finder.MovieKind, Asking(tmdb: "949")));
    }

    [Fact]
    public void A_filter_that_is_ignored_does_not_open_the_first_thing_in_the_library()
    {
        // The Kaamelott case, exactly: the library hands back everything it has
        // and the first row is somebody else's series.
        var finder = Ignoring(Show("3 Body Problem", "108545"), Show("Kaamelott", "11466"));

        var found = finder.Find(null!, Finder.ShowKind, Asking(tmdb: "11466"));

        Assert.NotNull(found);
        Assert.Equal("Kaamelott", found!.Name);
    }

    [Fact]
    public void A_library_that_holds_nothing_asked_for_finds_nothing()
    {
        var finder = Ignoring(Show("3 Body Problem", "108545"));

        Assert.Null(finder.Find(null!, Finder.ShowKind, Asking(tmdb: "11466")));
    }

    [Fact]
    public void Any_of_the_three_numbers_may_be_the_one_this_library_was_built_from()
    {
        // A library scraped from TheTVDB carries no TMDB number at all.
        var wanted = new Series { Name = "Kaamelott", Id = Guid.NewGuid() };
        wanted.ProviderIds[Tvdb] = "79175";
        var finder = Honouring(wanted);

        Assert.Same(wanted, finder.Find(null!, Finder.ShowKind, Asking(tmdb: "11466", tvdb: "79175")));
    }

    [Fact]
    public void Nothing_to_ask_with_is_nothing_found()
    {
        var finder = Ignoring(Show("3 Body Problem", "108545"));

        Assert.Null(finder.Find(null!, Finder.ShowKind, Asking()));
    }

    [Fact]
    public void A_kind_nobody_asked_about_is_refused()
    {
        var finder = Ignoring(Show("Kaamelott", "11466"));

        Assert.Null(finder.Find(null!, "collection", Asking(tmdb: "11466")));
    }

    [Fact]
    public void A_season_is_reached_by_its_number_under_its_series()
    {
        var show = Show("Kaamelott", "11466");
        var first = new Season { Name = "Livre I", Id = Guid.NewGuid(), IndexNumber = 1, SeriesId = show.Id };
        var second = new Season { Name = "Livre II", Id = Guid.NewGuid(), IndexNumber = 2, SeriesId = show.Id };
        var finder = Honouring(show, first, second);

        Assert.Same(second, finder.Find(null!, Finder.SeasonKind, Asking(tmdb: "11466"), season: 2));
    }

    [Fact]
    public void An_episode_is_reached_by_both_its_numbers()
    {
        var show = Show("Kaamelott", "11466");
        var wanted = new Episode
        {
            Name = "Le Banquet des chefs", Id = Guid.NewGuid(),
            IndexNumber = 5, ParentIndexNumber = 2, SeriesId = show.Id,
        };
        var decoy = new Episode
        {
            Name = "Another fifth", Id = Guid.NewGuid(),
            IndexNumber = 5, ParentIndexNumber = 1, SeriesId = show.Id,
        };
        var finder = Honouring(show, decoy, wanted);

        Assert.Same(wanted, finder.Find(null!, Finder.EpisodeKind, Asking(tmdb: "11466"), season: 2, episode: 5));
    }

    [Fact]
    public void An_episode_of_another_series_is_never_opened_in_its_place()
    {
        // Episode five of season two exists in half the libraries in the world,
        // so a parent filter that stops being honoured has to cost nothing.
        var show = Show("Kaamelott", "11466");
        var stranger = Show("3 Body Problem", "108545");
        var theirs = new Episode
        {
            Name = "Somebody else's", Id = Guid.NewGuid(),
            IndexNumber = 5, ParentIndexNumber = 2, SeriesId = stranger.Id,
        };
        var finder = IgnoringEverything(show, stranger, theirs);

        Assert.Null(finder.Find(null!, Finder.EpisodeKind, Asking(tmdb: "11466"), season: 2, episode: 5));
    }

    [Fact]
    public void A_season_that_was_never_catalogued_here_is_not_guessed_at()
    {
        var show = Show("Kaamelott", "11466");
        var only = new Season { Name = "Livre I", Id = Guid.NewGuid(), IndexNumber = 1, SeriesId = show.Id };
        var finder = Honouring(show, only);

        Assert.Null(finder.Find(null!, Finder.SeasonKind, Asking(tmdb: "11466"), season: 7));
    }

    [Fact]
    public void A_number_that_differs_only_in_case_or_spacing_still_matches()
    {
        var wanted = new Series { Name = "Kaamelott", Id = Guid.NewGuid() };
        wanted.ProviderIds["tmdb"] = " 11466 ";
        var finder = Ignoring(wanted);

        Assert.Same(wanted, finder.Find(null!, Finder.ShowKind, Asking(tmdb: "11466")));
    }
}
