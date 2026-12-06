"""Pretend content used by the fake workers and the demo seed. Phase 0 only."""

SOURCE_HOOK = "This game just got delayed again, and the reason is worse than you think."
SOURCE_BEATS = [
    "The studio said today it needs until 2027.",
    "That is the third date they have given us.",
    "Here is the part nobody is talking about: the co-op mode is gone.",
    "So is it still worth waiting for? I think so, and here is why.",
]

# Beats separated by one blank line. Index 0 is the canonical rewrite; `rewrite` rotates through the rest.
REWRITES = [
    "This RPG just slipped again, and the reason is worse than you'd expect.\n\n"
    "The studio confirmed today it needs until 2027.\n\n"
    "That makes three release dates so far.\n\n"
    "Here's the part people are missing: co-op has been cut.\n\n"
    "So is it still worth the wait? I think it is, and here's why.",
    "Another delay, and the reason stings more than the date.\n\n"
    "The studio says it now needs until 2027.\n\n"
    "That is the third release date we have been handed.\n\n"
    "What nobody is saying out loud: the co-op mode got cut.\n\n"
    "Still worth waiting for? I would say yes, and I will tell you why.",
    "Bad news for this game: it slipped again, and the cause is rough.\n\n"
    "The team told fans it needs until 2027.\n\n"
    "Three different dates now, which says a lot.\n\n"
    "Quietly buried in the news is the loss of co-op.\n\n"
    "Should you still wait? Honestly, yes. Here is my case.",
]

# Pretend shot content for the shot-plan worker. Slot 3 is the "solo lobby screen" the demo footage failure refers to.
SHOT_WHAT = [
    "Studio logo over key art",
    "Trailer shot of the open world",
    "Article headline screenshot",
    "Solo lobby screen",
    "Skill tree menu",
    "Closing call to action card",
]
SRC_TRAILER = "Official trailer \u00b7 IGN"
SRC_ARTICLE = "Article screenshot"
SRC_LIBRARY = "Your library"
SRC_THIRD = "Third-party clip"
SHOT_SOURCES = [SRC_TRAILER, SRC_ARTICLE, SRC_LIBRARY, SRC_THIRD, SRC_TRAILER, SRC_THIRD]
