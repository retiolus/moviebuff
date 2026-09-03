"""One grade, taken of three populations, read side by side.

A film and a series each carry two figures that are not the same measurement:
what members here gave the thing, and what accounts on other servers gave it.
Both pages used to stack them — the members' figure large at the top, the peers'
one on a line below — which said which was which but let a reader compare
neither, and never said what the title stands at once both are counted.

So the card shows three, on one line: this server, other servers, every server.
The first two are handed in, each as the ``(average, graders)`` pair its own app
already knows how to take. The third is not a third measurement but the first
two put back together, weighted by how many people stand behind each — the
figure averaging everybody at once would give, and not the mean of two means,
which would let one grader on a quiet peer outweigh forty members here.

The words are the ones the feed uses for the same two populations, so a reader
learns "this server" and "every server" once rather than twice. The labels
themselves stay in the template, where each reader gets them in their own
language.
"""

from __future__ import annotations

# Left to right on the page, and the order the split is read in: the room you
# are in, everywhere else, then both at once.
HERE = "here"
ELSEWHERE = "elsewhere"
EVERYWHERE = "everywhere"


def rating_scopes(here, elsewhere):
    """Return the three figures a rating card draws, left to right.

    ``here`` and ``elsewhere`` are each an ``(average, graders)`` pair, where
    ``graders`` counts people rather than grades — somebody who logged a film
    three times, or graded nine episodes of a season, is one grader on both
    sides. That is what makes the two comparable, and what makes weighting them
    against each other mean anything.

    Nobody having graded it anywhere gives an empty list: there is nothing to
    compare, and a card drawing three dashes says less than a sentence does.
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
