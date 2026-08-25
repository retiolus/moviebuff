using System;
using System.IO;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using MediaBrowser.Common.Configuration;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace MovieBuff.Jellyfin.Client;

/// <summary>
/// Puts this plugin's script into the web client, so a member can find it at all.
/// </summary>
/// <remarks>
/// Jellyfin has no supported way for a plugin to add anything to the interface a
/// member uses — plugin pages live in the dashboard, which is the one place a
/// member cannot go. So the script tag is written into <c>index.html</c> at
/// startup. Every plugin that puts something in front of members does this; it is
/// a convention rather than an API, and it is written here as plainly as possible
/// so that whoever inherits it knows it is load-bearing.
///
/// Done at every start rather than once at install, because the web client lives
/// inside the server's own image: pulling a new Jellyfin throws the edit away
/// silently, and a member would be left with a menu entry that vanished for no
/// reason they could see. Rewriting on each start makes an upgrade self-healing.
///
/// The old tag is removed before the new one goes in, so this can run a hundred
/// times and leave one tag. The version rides in the tag's own attribute so that
/// upgrading the plugin does not serve a member yesterday's cached script.
/// </remarks>
public class ScriptInjector : IHostedService
{
    private readonly IApplicationPaths _paths;
    private readonly ILogger<ScriptInjector> _logger;

    /// <summary>
    /// Initializes a new instance of the <see cref="ScriptInjector"/> class.
    /// </summary>
    /// <param name="paths">Where the server keeps the web client.</param>
    /// <param name="logger">Where a refused edit is explained.</param>
    public ScriptInjector(IApplicationPaths paths, ILogger<ScriptInjector> logger)
    {
        _paths = paths;
        _logger = logger;
    }

    /// <inheritdoc />
    public Task StartAsync(CancellationToken cancellationToken)
    {
        Inject();
        return Task.CompletedTask;
    }

    /// <inheritdoc />
    public Task StopAsync(CancellationToken cancellationToken) => Task.CompletedTask;

    private void Inject()
    {
        var index = Path.Combine(_paths.WebPath, "index.html");
        if (!File.Exists(index))
        {
            _logger.LogWarning(
                "No index.html under {Path}, so the MovieBuff entry cannot be added to the "
                + "interface. Members can still be bound from the dashboard page.",
                _paths.WebPath);
            return;
        }

        try
        {
            var page = File.ReadAllText(index);
            var version = typeof(ScriptInjector).Assembly.GetName().Version?.ToString() ?? "1";
            var tag = $"<script plugin=\"MovieBuff\" version=\"{version}\" "
                + $"src=\"../MovieBuff/script?v={version}\" defer></script>";

            var already = new Regex("<script[^>]*plugin=\"MovieBuff\"[^>]*>\\s*</script>\\r?\\n?");
            var without = already.Replace(page, string.Empty);

            const string Closing = "</body>";
            if (!without.Contains(Closing, StringComparison.OrdinalIgnoreCase))
            {
                _logger.LogWarning("index.html has no closing body tag, so nothing was added to it.");
                return;
            }

            var wanted = without.Replace(Closing, tag + "\n" + Closing, StringComparison.OrdinalIgnoreCase);
            if (string.Equals(wanted, page, StringComparison.Ordinal))
            {
                return;
            }

            File.WriteAllText(index, wanted);
            _logger.LogInformation("The MovieBuff entry was added to the web client.");
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            // Worth a sentence rather than a stack trace: the answer is almost
            // always that the web client is on a read-only layer, and the person
            // reading this log is the one who can do something about it.
            _logger.LogWarning(
                "The web client could not be edited ({Reason}), so the MovieBuff entry will not "
                + "appear in the interface. This is usually a read-only web root.",
                error.Message);
        }
    }
}
