"""Central policy thresholds for automatic evolution."""

from memsync import ontology

UNUSED_DAYS = 60  # Guess: two months without retrieval suggests an inactive record.
STALE_DAYS = 14  # Guess: two weeks allows occasional offline hosts without hiding gaps.
NEVER_CITED_MIN = 5  # Guess: five retrievals provide a useful signal of unused context.
SIMILARITY = 0.80  # Guess: a conservative embedding prefilter limits unrelated matches.
CANDIDATE_EXPIRY_DAYS = 90  # Guess: three months bounds accumulation of weak candidates.
STATED_PER_WEEK = 20  # Plan decision (2026-11-27): the digest lists at most 20 rules stated once each week.
LESSONS_ACTIVATE = False  # User decision: activation has not been authorized.
LESSON_WINDOW_DAYS = ontology.LESSON_WINDOW_DAYS
