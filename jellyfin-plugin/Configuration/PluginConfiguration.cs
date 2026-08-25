using System;
using MediaBrowser.Model.Plugins;

namespace MovieBuff.Jellyfin.Configuration;

/// <summary>
/// What the administrator sets once, and what each member binds for themselves.
/// </summary>
/// <remarks>
/// The two halves are kept apart on purpose. Everything an administrator touches
/// is about the machine — where MovieBuff is, whether members may bind at all —
/// and nothing in it names a person. Everything about a person lives in
/// <see cref="Subscriptions"/>, is written by the member's own request, and is
/// never drawn on the dashboard page.
///
/// What is deliberately absent is any say over what gets recorded. A member
/// chooses that in MovieBuff, where the switches already are; repeating them here
/// would make two answers to one question and guarantee they drift apart. This
/// side decides whether an event leaves the building. The other side decides what
/// becomes of it.
/// </remarks>
public class PluginConfiguration : BasePluginConfiguration
{
    /// <summary>
    /// Gets or sets the MovieBuff server offered to members who bind here.
    /// </summary>
    /// <remarks>
    /// Filled in once by the administrator so that nobody else has to type it, and
    /// so that a household all lands on the same server rather than on four
    /// spellings of it.
    /// </remarks>
    public string ServerUrl { get; set; } = "https://moviebuff.social";

    /// <summary>
    /// Gets or sets a value indicating whether members may bind their own account.
    /// </summary>
    /// <remarks>
    /// The one switch that is genuinely the administrator's to hold: it is their
    /// machine, and viewing habits leaving it is their call to allow. Off means the
    /// member's page refuses politely rather than disappearing, because a page that
    /// is merely missing reads as a fault.
    /// </remarks>
    public bool MembersMayBind { get; set; } = true;

    /// <summary>
    /// Gets or sets the accounts that have bound themselves, and where each pushes.
    /// </summary>
    /// <remarks>
    /// An array rather than a dictionary because this is serialised to XML by the
    /// host, which has opinions about dictionaries and none about arrays.
    /// </remarks>
    public Binding[] Subscriptions { get; set; } = Array.Empty<Binding>();
}

/// <summary>
/// One member's account here, tied to the one place it reports to.
/// </summary>
public class Binding
{
    /// <summary>
    /// Gets or sets the Jellyfin account this belongs to.
    /// </summary>
    /// <remarks>
    /// Taken from the request that made the binding rather than from anything typed,
    /// so that a member can only ever bind themselves — the account is whoever the
    /// server says is calling, and there is nowhere to claim to be somebody else.
    /// </remarks>
    public string UserId { get; set; } = string.Empty;

    /// <summary>
    /// Gets or sets the MovieBuff account this reports to, for showing back.
    /// </summary>
    /// <remarks>
    /// Kept beside the link purely so the panel can say who a member is connected
    /// as. Somebody who has two accounts needs to be told which one this is before
    /// they can be sure they have not bound the wrong one.
    /// </remarks>
    public string Account { get; set; } = string.Empty;

    /// <summary>
    /// Gets or sets whether what happens here leaves as it happens.
    /// </summary>
    /// <remarks>
    /// The member's own switch, and it governs the live half only. Sending a
    /// history is a separate act with a separate button, and turning this off must
    /// never be read as a reason to stop them doing that — the two are different
    /// decisions and a member who wants one without the other is not confused.
    /// </remarks>
    public bool Live { get; set; } = true;

    /// <summary>
    /// Gets or sets where this member's events are posted.
    /// </summary>
    /// <remarks>
    /// Handed over by MovieBuff at the end of the binding exchange, never typed by
    /// the member and never shown back to them. It carries its own secret, which is
    /// why nothing here writes it to a log and why the dashboard page does not list
    /// it.
    /// </remarks>
    public string HookUrl { get; set; } = string.Empty;
}
