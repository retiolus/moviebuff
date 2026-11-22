"""One grade taken of three populations: this server, other servers, every server.

The third weights the two by graders, not a mean of means.
"""

from __future__ import annotations

# Left to right on the page, and the order the split is read in.
HERE = "here"
ELSEWHERE = "elsewhere"
EVERYWHERE = "everywhere"


def rating_scopes(here, elsewhere):
    """Return the three figures a rating card draws, left to right.

    ``here`` and ``elsewhere`` are ``(average, graders)`` pairs counting people, not grades.
    """
    here_average, here_graders = here
    elsewhere_average, elsewhere_graders = elsewhere
    counted = [(average, graders) for average, graders in (here, elsewhere) if graders]
    if not counted:
        return []
    graded = sum(graders for _, graders in counted)
    return [
        {"scope": HERE, "average": here_average, "graders": here_graders},
        {"scope": ELSEWHERE, "average": elsewhere_average, "graders": elsewhere_graders},
        {
            "scope": EVERYWHERE,
            "average": sum(average * graders for average, graders in counted) / graded,
            "graders": graded,
        },
    ]
