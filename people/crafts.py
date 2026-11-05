"""What the jobs TMDB credits are called here, and which of them a page names first.

TMDB credits a crew in English, under a dozen departments and a few hundred
jobs. A page names five crafts by themselves — who directed, wrote, scored,
shot and cut the thing — and folds the rest away by department. French names
are activities rather than titles ("Réalisation", not "Réalisateur"), which
reads the same whoever holds the job.
"""

from django.utils.translation import gettext_lazy as _

# Each craft a page names on its own: its key, its label, and the TMDB jobs it
# gathers, the first of them ranking first.
KEY_CRAFTS = (
    ("directing", _("Directing"), ("Director",)),
    (
        "writing",
        _("Writing"),
        (
            "Screenplay",
            "Writer",
            "Teleplay",
            "Story",
            "Novel",
            "Author",
            "Book",
            "Characters",
            "Comic Book",
            "Graphic Novel",
            "Short Story",
            "Original Story",
            "Play",
            "Original Concept",
        ),
    ),
    ("music", _("Music"), ("Original Music Composer", "Music")),
    ("photography", _("Cinematography"), ("Director of Photography",)),
    ("editing", _("Editing"), ("Editor",)),
)

KEY_JOBS = tuple(job for _key, _label, jobs in KEY_CRAFTS for job in jobs)

# TMDB's departments, in the order a page lists them.
DEPARTMENTS = {
    "Directing": _("Directing"),
    "Writing": _("Writing"),
    "Production": _("Production"),
    "Sound": _("Sound"),
    "Camera": _("Camera"),
    "Editing": _("Editing"),
    "Art": _("Art direction"),
    "Costume & Make-Up": _("Costume and make-up"),
    "Visual Effects": _("Visual effects"),
    "Lighting": _("Lighting"),
    "Crew": _("Crew"),
    "Acting": _("Acting"),
    "Appearances": _("Appearances"),
    "Creator": _("Creation"),
}

# The jobs common enough to be worth a translation; any other one is shown in
# TMDB's own word.
JOBS = {
    "Creator": _("Creation"),
    "Director": _("Directing"),
    "Co-Director": _("Co-directing"),
    "First Assistant Director": _("First assistant director"),
    "Assistant Director": _("Assistant director"),
    "Screenplay": _("Screenplay"),
    "Writer": _("Writing"),
    "Teleplay": _("Teleplay"),
    "Story": _("Story"),
    "Novel": _("Novel"),
    "Author": _("Author"),
    "Book": _("Book"),
    "Characters": _("Characters"),
    "Comic Book": _("Comic book"),
    "Graphic Novel": _("Graphic novel"),
    "Short Story": _("Short story"),
    "Original Story": _("Original story"),
    "Play": _("Play"),
    "Original Concept": _("Original concept"),
    "Producer": _("Production"),
    "Executive Producer": _("Executive production"),
    "Co-Producer": _("Co-production"),
    "Associate Producer": _("Associate production"),
    "Line Producer": _("Line production"),
    "Casting": _("Casting"),
    "Original Music Composer": _("Original music"),
    "Music": _("Music"),
    "Music Supervisor": _("Music supervision"),
    "Director of Photography": _("Cinematography"),
    "Camera Operator": _("Camera operator"),
    "Editor": _("Editing"),
    "Production Design": _("Production design"),
    "Art Direction": _("Art direction"),
    "Set Decoration": _("Set decoration"),
    "Costume Design": _("Costume design"),
    "Makeup Artist": _("Make-up"),
    "Hairstylist": _("Hairstyling"),
    "Sound Designer": _("Sound design"),
    "Sound Mixer": _("Sound mixing"),
    "Supervising Sound Editor": _("Sound editing supervision"),
    "Visual Effects Supervisor": _("Visual effects supervision"),
    "Stunt Coordinator": _("Stunt coordination"),
    "Script Supervisor": _("Script supervision"),
    "Choreographer": _("Choreography"),
    "Storyboard Artist": _("Storyboard"),
    "Gaffer": _("Gaffer"),
}


def job_label(job: str) -> str:
    return str(JOBS.get(job, job))


def department_label(department: str) -> str:
    return str(DEPARTMENTS.get(department, department))


def department_rank(department: str) -> int:
    """Where a department stands in a list of them; one TMDB adds later goes last."""
    order = list(DEPARTMENTS)
    return order.index(department) if department in order else len(order)


def key_rank(job: str) -> int:
    """Where a job stands among the ones a page names first; any other comes after."""
    return KEY_JOBS.index(job) if job in KEY_JOBS else len(KEY_JOBS)
