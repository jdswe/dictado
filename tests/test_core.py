import numpy as np

from dictado.audio import BLOCK_SECONDS, RATE, Segmenter
from dictado.echo import echo_ratio, is_echo
from dictado.dictation import find_cut
from dictado.engine import choose_language, is_hallucination
from dictado.transcription import Line, Merger


def test_echo_detects_repeated_speech():
    system = "y entonces la función devuelve una promesa que se resuelve después"
    assert is_echo("entonces la función devuelve una promesa", [system])
    assert not is_echo("vale, yo creo que hay que cambiar el test", [system])
    assert not is_echo("sí", ["no lo sé"])
    assert is_echo("Sí.", ["sí"])
    assert echo_ratio("Canción", "cancion") == 1.0  # ignores accents and case


def test_merger_orders_and_drops_echo():
    out = []
    m = Merger(out.append, echo_filter=True)
    m.add(Line("mic", 10.0, 12.0, "hola qué tal"))
    m.add(Line("system", 5.0, 9.0, "bienvenidos a la clase de hoy"))
    m.add(Line("mic", 6.0, 8.5, "bienvenidos a la clase"))  # eco
    m.flush(11.0)  # nothing is safe yet within the echo margin
    assert [l.text for l in out] == []
    m.flush(100.0)
    assert [(l.source, l.text) for l in out] == [
        ("system", "bienvenidos a la clase de hoy"),
        ("mic", "hola qué tal"),
    ]


def test_merger_without_echo_filter_keeps_everything():
    out = []
    m = Merger(out.append, echo_filter=False)
    m.add(Line("mic", 1.0, 2.0, "uno"))
    m.add(Line("system", 0.5, 1.5, "uno"))
    m.flush_all()
    assert [l.source for l in out] == ["system", "mic"]


def test_segmenter_cuts_on_silence():
    chunks = []
    seg = Segmenter(lambda audio, t: chunks.append((audio.size / RATE, t)))
    n = int(RATE * BLOCK_SECONDS)
    t = 1000.0
    rng = np.random.default_rng(0)
    pattern = [0.0] * 10 + [0.2] * 15 + [0.0] * 12 + [0.2] * 5 + [0.0] * 10
    for amp in pattern:
        block = (rng.standard_normal(n) * amp).astype(np.float32) if amp else np.zeros(n, np.float32)
        seg.feed(block, t)
        t += BLOCK_SECONDS
    assert len(chunks) == 2
    first_len, first_start = chunks[0]
    assert abs(first_start - (1000.0 + 0.7)) < 0.01  # 0.3 s de margen antes de la voz
    assert 2.0 < first_len < 2.6


def test_hallucination_filter():
    assert is_hallucination("Subtítulos realizados por la comunidad de Amara.org")
    assert is_hallucination("...")
    assert not is_hallucination("Gracias.", no_speech_prob=0.05)
    assert is_hallucination("Gracias.", no_speech_prob=0.6)
    assert not is_hallucination("Hola, ¿cómo estás?")


def test_language_only_switches_when_sure():
    allowed = ["es", "en"]
    # A short unclear phrase: almost nothing for either language keeps Spanish.
    assert choose_language([("nn", 0.8), ("en", 0.03), ("es", 0.0)], allowed, "es") == "es"
    assert choose_language([("en", 0.09), ("es", 0.09)], allowed, "es") == "es"
    # A clear switch is followed.
    assert choose_language([("en", 0.99), ("es", 0.0)], allowed, "es") == "en"
    # The first phrase takes the best allowed language; Galician is not allowed.
    assert choose_language([("gl", 0.6), ("es", 0.3), ("en", 0.1)], allowed, None) == "es"
    assert choose_language([], allowed, "en") == "en"


def stamp(a, b):
    return {"start": int(a * RATE), "end": int(b * RATE)}


def test_cut_waits_for_enough_speech():
    assert find_cut([stamp(0, 3)], int(4 * RATE)) is None


def test_cut_goes_in_the_last_finished_pause():
    stamps = [stamp(0, 4), stamp(4.8, 7.5), stamp(8.4, 10)]
    cut = find_cut(stamps, int(10 * RATE))
    assert abs(cut / RATE - 7.95) < 0.01          # middle of the 7.5-8.4 pause, past 6 s
    # A pause still being heard (speech may resume) is not used.
    assert find_cut([stamp(0, 7)], int(7.5 * RATE)) is None
    assert find_cut([stamp(0, 7)], int(8 * RATE)) is not None


def test_cut_never_passes_whisper_window():
    stamps = [stamp(0, 12), stamp(12.3, 29.5)]    # no long pause at all
    cut = find_cut(stamps, int(29.5 * RATE))
    assert cut is not None and cut <= 28 * RATE
    assert abs(cut / RATE - 12.15) < 0.01         # the longest pause there is
