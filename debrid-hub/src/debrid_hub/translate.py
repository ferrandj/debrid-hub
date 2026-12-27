"""Offline translation of the summaries that addons send, English <-> French.

Runs on this machine with small OPUS-MT models (CTranslate2): no key, no quota,
nothing sent outside. The Docker image ships the models; without them (or
without the `translate` extra) texts are simply returned as they are."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from collections import OrderedDict
from pathlib import Path

log = logging.getLogger("debrid_hub")

LANGUAGES = ("en", "fr")
_CACHE_SIZE = 1000
_IDLE_SECONDS = 600  # a loaded model takes about 400 MB of memory: give it back when unused

# Short words that are frequent in one language and do not exist in the other.
_WORDS = {
    "en": set("the and of to is his her with who by from their they he she an at it its this that when after must are "
              "was for has be into him where while as out up two finds "
              "until but which between each world life lives young new lost becomes other".split()),
    "fr": set("le les du une et est dans qui que pour avec sur son sa ses au aux par il elle ils leur leurs "
              "ce cette mais où après lorsque quand doit deux être ne pas plus à "
              "monde vie jeune dont sont alors puis entre fait".split()),
}
_SENTENCE = re.compile(r"(?<=[.!?…])(?<!\b[A-Z]\.)(?<!\b(?:Dr|Mr|Ms|St|Jr|Lt|vs)\.)(?<!\bMrs\.)\s+(?=[\"'«“(]?\s?[A-ZÀ-Ý0-9])")


def detect(text: str) -> str | None:
    """"en", "fr", or None when unsure (another language, or too short)."""
    words = re.findall(r"[a-zà-ÿœ]+", text.lower())
    score = {lang: sum(w in known for w in words) for lang, known in _WORDS.items()}
    best, other = sorted(LANGUAGES, key=lambda lang: -score[lang])
    if score[best] < 2 or score[best] < 2 * score[other] or score[best] < len(words) * 0.1:
        return None
    return best


class Translator:
    def __init__(self, models_dir: str | None = None) -> None:
        self._dir = Path(models_dir or os.getenv("DEBRID_HUB_MODELS_DIR", "").strip() or "/opt/models")
        self._models: dict[str, tuple] = {}
        self._cache: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._lock = threading.Lock()  # one translation at a time: this runs on small machines
        self._unload: asyncio.TimerHandle | None = None

    async def translate(self, text: str, lang: str) -> str:
        """`text` in `lang`. Unchanged if it already is, or if it cannot be translated."""
        src = detect(text)
        if lang not in LANGUAGES or src is None or src == lang:
            return text
        key = (lang, text)
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        try:
            if not (self._dir / f"{src}-{lang}" / "model.bin").is_file():
                return text
            done = await asyncio.to_thread(self._run, text, src, lang)
        except Exception as exc:  # noqa: BLE001 -- a summary in the wrong language beats no summary
            log.warning("Translation %s-%s failed: %s", src, lang, type(exc).__name__)
            return text
        self._cache[key] = done
        while len(self._cache) > _CACHE_SIZE:
            self._cache.popitem(last=False)
        if self._unload:
            self._unload.cancel()
        self._unload = asyncio.get_running_loop().call_later(_IDLE_SECONDS, self._models.clear)
        return done

    def _run(self, text: str, src: str, lang: str) -> str:
        with self._lock:
            model, encode, decode = self._load(f"{src}-{lang}")
            # The models translate one sentence at a time; line breaks are kept.
            lines = [_SENTENCE.split(line.strip()) if line.strip() else [] for line in text.split("\n")]
            sentences = [s for line in lines for s in line]
            results = model.translate_batch([encode(s) + ["</s>"] for s in sentences], beam_size=4, max_batch_size=8)
            out = iter(decode(r.hypotheses[0]).strip() for r in results)
            return "\n".join(" ".join(next(out) for _ in line) for line in lines)

    def _load(self, pair: str) -> tuple:
        if pair not in self._models:
            import ctranslate2
            import sentencepiece

            path = self._dir / pair
            source = sentencepiece.SentencePieceProcessor(model_file=str(path / "source.spm"))
            target = sentencepiece.SentencePieceProcessor(model_file=str(path / "target.spm"))
            model = ctranslate2.Translator(
                str(path), device="cpu", compute_type="int8", intra_threads=min(4, max(1, (os.cpu_count() or 2) // 2)))
            self._models[pair] = (model, lambda s: source.encode(s, out_type=str), target.decode)
        return self._models[pair]

    def close(self) -> None:
        if self._unload:
            self._unload.cancel()
        self._models.clear()
