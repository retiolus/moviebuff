using System;
using System.Collections.Generic;
using System.Globalization;
using MediaBrowser.Common.Configuration;
using MediaBrowser.Common.Plugins;
using MediaBrowser.Model.Plugins;
using MediaBrowser.Model.Serialization;
using MovieBuff.Jellyfin.Configuration;

namespace MovieBuff.Jellyfin;

/// <summary>
/// The plugin itself: what the server loads, and where its settings live.
/// </summary>
/// <remarks>
/// One elevated action is unavoidable — installing anything at all on Jellyfin
/// requires an administrator, and no plugin can write its way around a policy the
/// server enforces. What this one refuses to require is a <em>second</em> such
/// action. The page it adds to the dashboard sets what applies to the whole
/// machine and nothing about any one person; every member then binds their own
/// account from a page of their own, authorised as themselves. An administrator
/// who installs this once never has to be asked for anything again.
///
/// That is a promise about the interface, and deliberately not a promise about
/// the machine. A plugin's settings are an XML file on a disk somebody else owns,
/// and whoever owns it can read it. What holds instead is that a member's binding
/// is worth nothing anywhere but their own account, that they can revoke it
/// alone, and that an administrator gains no power here they did not already have
/// — they run the server that makes the events in the first place.
/// </remarks>
public class Plugin : BasePlugin<PluginConfiguration>, IHasWebPages
{
    /// <summary>
    /// Initializes a new instance of the <see cref="Plugin"/> class.
    /// </summary>
    /// <param name="applicationPaths">Where the server keeps its data.</param>
    /// <param name="xmlSerializer">How the server reads and writes the settings.</param>
    public Plugin(IApplicationPaths applicationPaths, IXmlSerializer xmlSerializer)
        : base(applicationPaths, xmlSerializer)
    {
        Instance = this;
    }

    /// <summary>
    /// Gets the loaded plugin, for the parts of it the server constructs separately.
    /// </summary>
    /// <remarks>
    /// Controllers and hosted services are made by the host's own container, which
    /// knows nothing of this class, so this is how they reach the settings. Set in
    /// the constructor because Jellyfin builds exactly one of these.
    /// </remarks>
    public static Plugin? Instance { get; private set; }

    /// <inheritdoc />
    public override string Name => "MovieBuff";

    /// <inheritdoc />
    /// <remarks>
    /// Minted once and never again. The server files a plugin's settings under this
    /// number rather than under its name, so changing it would orphan every binding
    /// every member has made and silently stop the pushing with them.
    /// </remarks>
    public override Guid Id => Guid.Parse("49fa2047-d3d7-4882-a397-8d415329a9ed");

    /// <inheritdoc />
    public override string Description =>
        "Tells a MovieBuff account what you watch here, as you watch it.";

    /// <inheritdoc />
    public IEnumerable<PluginPageInfo> GetPages() => new[]
    {
        new PluginPageInfo
        {
            Name = Name,
            EmbeddedResourcePath = string.Format(
                CultureInfo.InvariantCulture,
                "{0}.Configuration.configPage.html",
                GetType().Namespace),
        },
    };
}
