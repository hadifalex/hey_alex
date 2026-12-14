import json
import re
from typing import Iterator, List, Tuple

import requests


# ---------------------------------------------------------------------------
# Cutting a streamed reply into sentences
# ---------------------------------------------------------------------------

_ABBREVIATIONS = {"mr", "mrs", "ms", "dr", "st", "vs", "e.g", "i.e"}
_BOUNDARY = re.compile(r"([.!?]+[\"')\]]*)\s+")     # sentence end followed by whitespace
_LAST_WORD = re.compile(r"(\w+(?:\.\w+)*)$")
_CLAUSE = re.compile(r"([,;:])\s+")                  # a comma/semicolon/colon followed by a new word

# A sentence that is still unfinished but already longer than CLAUSE_TRIGGER characters
# is spoken in clauses: the first comma (or ; :) at least CLAUSE_MIN characters in ends
# the first chunk. That way Alex starts talking sooner on very long sentences.
# Cutting too eagerly makes speech sound chopped, so these are deliberately generous
# (roughly 9 seconds of speech before cutting, first piece at least ~5 seconds).
# Set the trigger to 0 to disable cutting at clauses completely.
CLAUSE_TRIGGER = 110
CLAUSE_MIN = 60


def split_sentences(buffer: str, clause_trigger: int = CLAUSE_TRIGGER,
                    clause_min: int = CLAUSE_MIN) -> Tuple[List[str], str]:
    """
    Split text that is still arriving into (finished sentences, unfinished remainder).

    A sentence counts as finished once its end mark (. ! ?) is followed by whitespace,
    which means the next word has started. Common abbreviations ("Dr."), initials
    ("J. K.") and list numbers ("1.") are not treated as sentence ends.

    A very long unfinished sentence is cut at a clause boundary (see CLAUSE_TRIGGER),
    but never in the middle of a *starred* passage.
    """
    sentences = []
    start = 0
    for match in _BOUNDARY.finditer(buffer):
        if match.group(1) == ".":
            last = _LAST_WORD.search(buffer[start:match.start(1)])
            if last:
                word = last.group(1)
                if (word.lower() in _ABBREVIATIONS
                        or word.isdigit()
                        or (len(word) == 1 and word.isupper())):
                    continue
        sentence = buffer[start:match.end(1)].strip()
        if sentence:
            sentences.append(sentence)
        start = match.end()

    rest = buffer[start:]
    while clause_trigger and len(rest) > clause_trigger:
        clause = next((m for m in _CLAUSE.finditer(rest, clause_min)
                       if rest[:m.start()].count("*") % 2 == 0), None)
        if clause is None:
            break
        chunk = rest[:clause.end(1)].strip()
        if chunk:
            sentences.append(chunk)
        rest = rest[clause.end():]

    return sentences, rest


# ---------------------------------------------------------------------------
# The LLM wrapper
# ---------------------------------------------------------------------------

class PersistentLLM:
    """Thin wrapper around a local Ollama server that remembers the conversation."""

    def __init__(self, model_name="llama3", profile: dict = None,
                 keep_alive="30m", timeout=180, max_memory=40, options: dict = None,
                 clause_trigger=CLAUSE_TRIGGER, clause_min=CLAUSE_MIN):
        """
        :param model_name: the Ollama model to use (must already be pulled)
        :param profile: the personality profile (used for the system prompt)
        :param keep_alive: how long Ollama keeps the model loaded in RAM while idle.
                           Ollama's default is 5 minutes; after that the next question
                           has to wait for the model to load again (slow on a Pi).
        :param timeout: seconds to wait for an answer before giving up
        :param max_memory: maximum number of messages kept in memory (2 per exchange)
        :param options: extra Ollama sampling options, e.g. {"temperature": 0.7, "num_predict": 120}
        :param clause_trigger: speak a still-unfinished sentence in pieces once it is longer than
                               this many characters (0 = only ever speak whole sentences)
        :param clause_min: the first piece of such a sentence is at least this many characters
        """
        self.model_name = model_name
        self.url = "http://localhost:11434/api/chat"
        self.generate_url = "http://localhost:11434/api/generate"
        self.keep_alive = keep_alive
        self.timeout = timeout
        self.max_memory = max_memory
        self.options = options or {}
        self.clause_trigger = clause_trigger
        self.clause_min = clause_min
        self.system_prompt = (profile or {}).get("system_prompt", "")

        # conversation history: a list of {"role": "user"/"assistant", "content": ...}
        # (the system prompt and examples are NOT stored here; they are added fresh on every request)
        self.memory: List[dict] = []

        print(f"[LLM] Connected to Ollama model '{self.model_name}'")

    # -- helpers ------------------------------------------------------------

    def warm_up(self):
        """Load the model into memory now, so the first real question is fast."""
        try:
            requests.post(
                self.generate_url,
                json={"model": self.model_name, "keep_alive": self.keep_alive},
                timeout=(5, self.timeout),
            )
        except requests.exceptions.RequestException as e:
            print(f"[LLM] Warm-up failed: {e}")

    @staticmethod
    def _example_messages(profile: dict) -> List[dict]:
        """
        Turn the profile's `examples:` list into chat messages. Showing a model a few
        sample exchanges teaches it the desired behaviour far better than rules alone,
        especially for small models.
        """
        messages = []
        for example in (profile or {}).get("examples") or []:
            if not isinstance(example, dict):
                continue
            user, assistant = example.get("user"), example.get("assistant")
            if user and assistant:
                messages.append({"role": "user", "content": str(user)})
                messages.append({"role": "assistant", "content": str(assistant)})
        return messages

    def _prepare(self, user_text: str, profile: dict, n_memory: int, stream: bool):
        """Build the request. Returns (payload, one_shot)."""
        system_prompt = (profile or {}).get("system_prompt", self.system_prompt)
        one_shot = n_memory <= 0
        history = [] if one_shot else self.memory[-n_memory:]

        payload = {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                *self._example_messages(profile),
                *history,
                {"role": "user", "content": user_text},
            ],
            "stream": stream,
            "keep_alive": self.keep_alive,
        }
        if self.options:
            payload["options"] = self.options
        return payload, one_shot

    def _remember(self, user_text: str, response: str):
        self.memory.append({"role": "user", "content": user_text})
        self.memory.append({"role": "assistant", "content": response})
        self.memory = self.memory[-self.max_memory:]

    def _error_reply(self, error: Exception) -> str:
        """Print the technical problem for the developer; return a line Alex can say."""
        if isinstance(error, requests.exceptions.ConnectionError):
            print("[LLM] Can't reach Ollama at localhost:11434. Is it running?")
            return "Hmm, my brain isn't answering right now."
        if isinstance(error, requests.exceptions.Timeout):
            print(f"[LLM] No answer after {self.timeout}s.")
            return "Sorry, I took too long thinking about that one."
        if isinstance(error, requests.exceptions.HTTPError):
            print(f"[LLM] Ollama returned an error: {error}")
            print(f"[LLM] Is the model installed? Try: ollama pull {self.model_name}")
            return "Hmm, something went wrong in my head."
        print(f"[LLM] Unexpected problem: {error!r}")
        return "Hmm, something went wrong in my head."

    # -- asking the model ----------------------------------------------------

    def generate(self, user_text: str, profile: dict = None, n_memory: int = 20) -> str:
        """
        Ask the model for a reply and return it once it is complete.

        :param n_memory: how many of the most recent messages to send as context
                         (20 messages = about 10 back-and-forth exchanges).
                         n_memory=0 makes it a one-shot question: no history is sent
                         and nothing is saved to memory.
        """
        payload, one_shot = self._prepare(user_text, profile, n_memory, stream=False)

        try:
            r = requests.post(self.url, json=payload, timeout=(5, self.timeout))
            r.raise_for_status()
            response = r.json()["message"]["content"].strip()
        except (requests.exceptions.RequestException, KeyError, ValueError) as e:
            return self._error_reply(e)

        if not one_shot:
            self._remember(user_text, response)
        return response

    def generate_stream(self, user_text: str, profile: dict = None, n_memory: int = 20) -> Iterator[str]:
        """
        Like generate(), but yields the reply one finished sentence at a time while the
        model is still writing, so Alex can start talking after the first sentence.
        The complete reply is saved to memory once the stream has been fully consumed.
        If something goes wrong, a single in-character fallback line is yielded instead.
        """
        payload, one_shot = self._prepare(user_text, profile, n_memory, stream=True)

        pieces = []         # everything the model wrote (for memory)
        buffer = ""         # text that is not yet a finished sentence

        try:
            with requests.post(self.url, json=payload, timeout=(5, self.timeout), stream=True) as r:
                r.raise_for_status()
                for line in r.iter_lines():
                    if not line:
                        continue
                    data = json.loads(line)
                    if "error" in data:
                        raise ValueError(data["error"])

                    chunk = (data.get("message") or {}).get("content", "")
                    if chunk:
                        pieces.append(chunk)
                        buffer += chunk
                        sentences, buffer = split_sentences(buffer, self.clause_trigger, self.clause_min)
                        yield from sentences

                    if data.get("done"):
                        break
        except (requests.exceptions.RequestException, KeyError, ValueError) as e:
            yield self._error_reply(e)
            return

        tail = buffer.strip()
        if tail:
            yield tail

        response = "".join(pieces).strip()
        if response and not one_shot:
            self._remember(user_text, response)