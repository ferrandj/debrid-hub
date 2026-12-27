"""Summaries follow the language of the interface. The real models are tested when
DEBRID_HUB_MODELS_DIR points at them."""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from debrid_hub.api import create_app
from debrid_hub.translate import _SENTENCE, Translator, detect

EN = "A young woman crosses the world to find the baby dragon she had rescued."
FR = "Une jeune femme traverse le monde pour retrouver le bébé dragon qu'elle avait recueilli."


@pytest.mark.parametrize("text,lang", [
    (EN, "en"), (FR, "fr"), ("Le film Fight Club est un classique dans son genre.", "fr"),
    ("The heist at the Louvre is led by a man from Le Havre.", "en"),
    ("Survivors face roaming scavengers. The pilot survived the flu but lost his wife.", "en"),
    ("Una joven recorre el mundo en busca de su dragón perdido y de sus recuerdos.", None),
    ("Ein Mann sucht nach seiner Familie in einer zerstörten Stadt.", None), ("Sintel", None), ("", None),
])
def test_detect(text, lang):
    assert detect(text) == lang


def test_sentences():
    assert _SENTENCE.split("Dr. Who meets Mr. T. Mrs. Hall and J. Doe run! Then? 7 days pass... The end.") == [
        "Dr. Who meets Mr. T. Mrs. Hall and J. Doe run!", "Then?", "7 days pass...", "The end."]


def fake(tmp_path, fail=False):
    """A translator whose model answers in capitals."""
    for pair in ("en-fr", "fr-en"):
        (tmp_path / pair).mkdir()
        (tmp_path / pair / "model.bin").touch()
    tr = Translator(str(tmp_path))
    calls = []

    class Result:
        def __init__(self, tokens):
            self.hypotheses = [[t.upper() for t in tokens if t != "</s>"]]

    class Model:
        def translate_batch(self, batch, **_):
            calls.append(batch)
            if fail:
                raise RuntimeError("no")
            return [Result(b) for b in batch]

    tr._load = lambda pair: (Model(), str.split, " ".join)
    return tr, calls


async def test_translated_once_and_lines_kept(tmp_path):
    tr, calls = fake(tmp_path)
    text = "He is the one. She is his friend.\n\nThey run."
    for _ in range(2):
        assert await tr.translate(text, "fr") == text.upper()
    assert len(calls) == 1 and len(calls[0]) == 3
    tr.close()


async def test_left_alone(tmp_path):
    tr, calls = fake(tmp_path)
    assert await tr.translate(EN, "en") == EN
    assert await tr.translate(FR, "fr") == FR
    assert await tr.translate("Sintel", "fr") == "Sintel"
    assert calls == []


async def test_failure_or_no_model_gives_the_original(tmp_path):
    tr, _ = fake(tmp_path, fail=True)
    assert await tr.translate(EN, "fr") == EN
    assert await Translator(str(tmp_path / "none")).translate(EN, "fr") == EN


async def test_unreadable_models_give_the_original(tmp_path):
    class Denied:
        def __truediv__(self, _):
            return self

        def is_file(self):
            raise PermissionError

    tr, _ = fake(tmp_path)
    tr._dir = Denied()
    assert await tr.translate(EN, "fr") == EN


def test_api(settings, tmp_path):
    app = create_app(settings)
    tr, _ = fake(tmp_path)
    app.state.translator._dir, app.state.translator._load = tr._dir, tr._load
    with TestClient(app) as client:
        assert client.post("/api/translate", json={"text": EN, "lang": "fr"}).json() == {"text": EN.upper()}
        assert client.post("/api/translate", json={"text": EN, "lang": "xx"}).status_code == 422
        assert client.post("/api/translate", json={"text": "a" * 5001, "lang": "fr"}).status_code == 422


@pytest.mark.skipif(not os.getenv("DEBRID_HUB_MODELS_DIR"), reason="translation models not installed")
async def test_real_models():
    tr = Translator()
    french, english = await tr.translate(EN, "fr"), await tr.translate(FR, "en")
    tr.close()
    assert detect(french) == "fr" and "dragon" in french
    assert detect(english) == "en" and "dragon" in english
