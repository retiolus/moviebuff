using MediaBrowser.Controller;
using MediaBrowser.Controller.Plugins;
using Microsoft.Extensions.DependencyInjection;
using MovieBuff.Jellyfin.Client;
using MovieBuff.Jellyfin.Push;

namespace MovieBuff.Jellyfin;

/// <summary>
/// Hands the parts of this plugin the server has to build itself to the server.
/// </summary>
/// <remarks>
/// A plugin class cannot also be the thing that listens for events, so the
/// listener is an ordinary hosted service and this is where the host is told it
/// exists. Without this the assembly loads, the dashboard page appears, and
/// nothing is ever pushed — a failure that looks exactly like a member who never
/// bound.
/// </remarks>
public class PluginServiceRegistrator : IPluginServiceRegistrator
{
    /// <inheritdoc />
    public void RegisterServices(IServiceCollection serviceCollection, IServerApplicationHost applicationHost)
    {
        serviceCollection.AddHostedService<Notifier>();
        serviceCollection.AddHostedService<ScriptInjector>();
    }
}
