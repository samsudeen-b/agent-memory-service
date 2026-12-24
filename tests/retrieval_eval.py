"""Labelled Recall@5 fixture shared by the SQLite and PostgreSQL API tests."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    label: str
    query: str
    scope: str
    relevant: frozenset[tuple[str, int]]


CASES = (
    Case("paraphrase", "Where should I go for my morning workout?", "global", frozenset({("exercise", 1)})),
    Case("correction", "Which beverage does she order at breakfast?", "global", frozenset({("drink", 2)})),
    Case("expiry", "Which railway station does she use?", "travel", frozenset({("station", 1)})),
    Case("cross-user", "Which films does he enjoy?", "global", frozenset({("movies", 1)})),
    Case("expired-only scope", "Where is the old office?", "old-office", frozenset()),
)

FACTS = (
    ("global", "exercise", "Prefers exercising at the neighborhood gym at dawn."),
    ("global", "drink", "Orders espresso first thing."),
    ("travel", "station", "Catches trains from Victoria terminus."),
    ("travel", "old-station", "Which railway station does she use? North Station."),
    ("global", "movies", "Likes watching science fiction cinema."),
    ("old-office", "office", "Where is the old office? At King Street."),
    ("work", "gym", "Where should I go for my morning workout? Office gym."),
    ("global", "calendar", "I should go to the office for my morning meeting."),
    ("global", "commute", "Where should I go for my morning bus? Central Avenue."),
    ("global", "phone", "I should go to the store for my phone repair."),
    ("global", "shopping", "Where should I go for my groceries? Main Street."),
    ("global", "weather", "I should go inside for my morning weather report."),
    ("global", "car", "Where should I go for my car inspection? Collins Garage."),
)
CORRECTED_DRINK = "Usually has green tea upon waking."
OTHER_USER_FACT = "Which films does he enjoy? Westerns."


class FixtureEmbedder:
    """Maps labelled fixture phrases onto axes. Other inputs share a distractor axis."""

    model = "test/retrieval-fixture"
    revision = "1"

    def embed(self, text):
        phrases = (
            ("exercising", "workout"),
            ("green tea", "beverage"),
            ("terminus", "railway station"),
            ("cinema", "films"),
            ("old office",),
            ("espresso",),
            ("prefers python",),
            ("prefers go",),
            ("prefers java",),
        )
        axis = next((i for i, group in enumerate(phrases)
                     if any(phrase in text.casefold() for phrase in group)), len(phrases))
        return [2.0 if i == axis else 0.0 for i in range(384)]
