from assistant.logic import rules
from typing import Callable, Iterator, Optional


Rule = Callable[[str, dict], Optional[str]]

# Rules that never touch the network. Always active.
OFFLINE_RULES: list[Rule] = [
    rules.current_time,
    rules.current_date,
]

# Rules that need the internet (Wikipedia, weather).
# Only active when the profile does NOT say `no_internet: true`.
# Order matters: choose_location must come before weather.
ONLINE_RULES: list[Rule] = [
    rules.choose_location,
    rules.weather,
    rules.capital_question,
    rules.what_is_who_is,
]

# rules.greeting is intentionally left out: it bypasses the personality
# (the LLM should greet in character) and it crashes on dict-style nicknames.


def _answer_from_rules(text: str, profile: dict) -> Optional[str]:
    """Try the rule-based answers. Returns the answer, or None if no rule matched."""
    if profile.get("no_internet", False):
        active_rules = OFFLINE_RULES
    else:
        active_rules = OFFLINE_RULES + ONLINE_RULES

    for rule in active_rules:
        result = rule(text, profile)
        if result:
            return result
    return None


def handle(text: str, profile: dict, llm=None) -> str:
    """
    Answer `text` and return the complete reply: rules first, then the LLM.
    (run.py uses handle_stream() instead, so Alex can start talking sooner.)
    """
    text = text.lower().strip()

    result = _answer_from_rules(text, profile)
    if result:
        return result

    if llm is None:
        raise RuntimeError("No LLM available for fallback")
    return llm.generate(text, profile)


def handle_stream(text: str, profile: dict, llm=None) -> Iterator[str]:
    """
    Answer `text` as a stream of sentences: a rule's answer arrives as one piece;
    an LLM answer arrives sentence by sentence while the model is still writing.
    """
    text = text.lower().strip()

    result = _answer_from_rules(text, profile)
    if result:
        yield result
        return

    if llm is None:
        raise RuntimeError("No LLM available for fallback")
    yield from llm.generate_stream(text, profile)