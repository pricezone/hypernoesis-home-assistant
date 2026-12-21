"""Short spoken replies for when the assistant cannot answer.

They are spoken in the language of the request, which can differ from the
language of the Home Assistant interface, so they are not translation strings.
"""

from typing import Final

from .api import (
    HyperNoesisAuthError,
    HyperNoesisDailyLimitError,
    HyperNoesisError,
    HyperNoesisNoCreditsError,
    HyperNoesisRateLimitError,
)

NO_CREDITS: Final = "no_credits"
DAILY_LIMIT: Final = "daily_limit"
AUTH: Final = "auth"
RATE_LIMIT: Final = "rate_limit"
UNAVAILABLE: Final = "unavailable"
TOO_MANY_STEPS: Final = "too_many_steps"

REPLIES: Final[dict[str, dict[str, str]]] = {
    "en": {
        NO_CREDITS: (
            "Your HyperNoesis credits have run out, you can add more at hypernoesis.ai."
        ),
        DAILY_LIMIT: (
            "You have reached today's HyperNoesis limit, please try again tomorrow."
        ),
        AUTH: (
            "The connection to your HyperNoesis account was lost, "
            "please reconnect it in the Home Assistant settings."
        ),
        RATE_LIMIT: "Too many requests right now, please try again in a moment.",
        UNAVAILABLE: "I can't reach HyperNoesis right now, please try again soon.",
        TOO_MANY_STEPS: "That took too many steps, please try asking more simply.",
    },
    "el": {
        NO_CREDITS: (
            "Τελείωσαν οι μονάδες σου στο HyperNoesis, "
            "μπορείς να βάλεις κι άλλες στο hypernoesis.ai."
        ),
        DAILY_LIMIT: "Έφτασες το σημερινό όριο του HyperNoesis, δοκίμασε ξανά αύριο.",
        AUTH: (
            "Χάθηκε η σύνδεση με τον λογαριασμό σου στο HyperNoesis, "
            "σύνδεσέ τον ξανά από τις ρυθμίσεις του Home Assistant."
        ),
        RATE_LIMIT: "Πολλά αιτήματα μαζί αυτή τη στιγμή, δοκίμασε ξανά σε λίγο.",
        UNAVAILABLE: (
            "Δεν μπορώ να φτάσω στο HyperNoesis αυτή τη στιγμή, δοκίμασε ξανά σε λίγο."
        ),
        TOO_MANY_STEPS: "Χρειάστηκαν πολλά βήματα, δοκίμασε να το πεις πιο απλά.",
    },
}


def reply(key: str, language: str) -> str:
    """Return a reply in Greek or English."""
    return REPLIES["el" if language.lower().startswith("el") else "en"][key]


def reply_for_error(error: HyperNoesisError, language: str) -> str:
    """Return the reply that explains an error."""
    if isinstance(error, HyperNoesisNoCreditsError):
        return reply(NO_CREDITS, language)
    if isinstance(error, HyperNoesisDailyLimitError):
        return reply(DAILY_LIMIT, language)
    if isinstance(error, HyperNoesisAuthError):
        return reply(AUTH, language)
    if isinstance(error, HyperNoesisRateLimitError):
        return reply(RATE_LIMIT, language)
    return reply(UNAVAILABLE, language)
