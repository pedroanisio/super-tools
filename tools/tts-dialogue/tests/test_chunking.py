"""Sentence-boundary chunking under a character limit: numbers, names and abbreviations stay whole."""
from __future__ import annotations

import pytest

from ttsdialogue.chunking import DEFAULT_LIMIT, chunk_text


def joined(c) -> str:
    return " ".join(c.parts)


class TestShort:
    def test_short_text_is_one_chunk(self):
        assert chunk_text("Olá, mundo.").parts == ["Olá, mundo."]

    def test_empty(self):
        assert chunk_text("").parts == [] and chunk_text("   ").parts == []

    def test_whitespace_is_normalised(self):
        assert chunk_text("a  b\n c").parts == ["a b c"]

    def test_exactly_at_the_limit_is_not_split(self):
        text = ("a" * 29 + " ") * 9 + "a" * 29
        assert len(text) == 299
        assert chunk_text(text, 299).parts == [text]

    def test_limit_must_be_sane(self):
        with pytest.raises(ValueError):
            chunk_text("x", limit=5)


class TestSentences:
    S = "A Presidência vai ao segundo turno. A Câmara tem 513 deputados eleitos. O Senado renovou 54 cadeiras. "

    def test_breaks_at_sentence_ends_and_packs_greedily(self):
        c = chunk_text((self.S * 4).strip(), 120)
        assert all(len(p) <= 120 for p in c.parts) and len(c.parts) > 1
        assert all(p.rstrip()[-1] in ".!?" for p in c.parts)          # every chunk ends on a sentence end
        assert joined(c) == (self.S * 4).strip()                       # nothing lost, nothing added
        assert not c.forced

    def test_a_chunk_never_exceeds_the_limit(self):
        for limit in (60, 90, 150, 300):
            for p in chunk_text((self.S * 8).strip(), limit).parts:
                assert len(p) <= limit

    def test_question_and_exclamation_marks_end_sentences(self):
        c = chunk_text("Quem venceu? Ninguém venceu! Houve segundo turno. " * 3, 60)
        assert all(p.endswith(("?", "!", ".")) for p in c.parts)


class TestNumbersStayWhole:
    def test_decimal_percentage_and_thousand_separators(self):
        text = "Flávio Bolsonaro teve 47,03% dos votos válidos e a diferença foi de 2.224.965 votos entre os dois primeiros colocados do primeiro turno."
        for limit in range(40, len(text)):
            c = chunk_text(text, limit)
            assert joined(c) == text
            for p in c.parts:
                assert p.count("47,03%") in (0, 1) and not p.endswith("47,") and not p.startswith("03%")
            assert any("47,03%" in p for p in c.parts)
            assert any("2.224.965" in p for p in c.parts)

    def test_a_dot_inside_a_number_is_not_a_sentence_end(self):
        c = chunk_text("Foram 2.224.965 votos de diferença no total apurado pelo tribunal. Depois veio o segundo turno.", 70)
        assert any("2.224.965" in p for p in c.parts) and joined(c).count("2.224.965") == 1

    def test_a_figure_stays_with_its_unit(self):
        # the exact rule, with digits: "54 mil" and "12 por cento" are never cut apart
        t2 = "Os eleitos agora somam 54 mil votos de diferença, 12 por cento do total apurado."
        for limit in range(25, len(t2)):
            for p in chunk_text(t2, limit).parts:
                assert not p.endswith(" 54") and not p.endswith(" 12") and not p.endswith(" 12 por")

    def test_dates(self):
        text = "O mandato vai de 1º/02/2027 a 31/01/2035 para os cinquenta e quatro senadores eleitos agora."
        for limit in range(30, len(text)):
            ps = chunk_text(text, limit).parts
            assert any("1º/02/2027" in p for p in ps) and any("31/01/2035" in p for p in ps)


class TestNamesStayWhole:
    def test_a_full_name_is_never_split(self):
        text = "Quem presidiu a sessão foi Luiz Inácio Lula da Silva, ao lado de Jair Messias Bolsonaro e de Fernando Haddad."
        for limit in range(30, len(text)):
            ps = chunk_text(text, limit).parts
            for name in ("Luiz Inácio Lula da Silva", "Jair Messias Bolsonaro", "Fernando Haddad"):
                assert any(name in p for p in ps), (limit, name, ps)

    def test_institution_names(self):
        text = "A proposta foi votada na Câmara dos Deputados e depois no Senado Federal sem alteração do texto original."
        for limit in range(30, len(text)):
            ps = chunk_text(text, limit).parts
            assert any("Câmara dos Deputados" in p for p in ps) and any("Senado Federal" in p for p in ps)

    def test_initials_and_titles_do_not_end_a_sentence(self):
        text = "O Sr. Souza falou com a Dra. Maria e com J. K. Rowling sobre o art. 60 da Constituição Federal vigente hoje."
        for limit in range(30, len(text)):
            for p in chunk_text(text, limit).parts:
                assert not p.endswith(("Sr.", "Dra.", "J.", "K.", "art."))


class TestLongSentences:
    LONG = ("Esta é uma frase longa sem ponto final no meio, que continua com várias orações separadas por vírgulas, "
            "e segue adiante com mais uma oração; depois outra, e mais uma, até passar bastante do limite de caracteres permitido para uma só síntese")

    def test_breaks_at_a_clause_mark_near_the_limit(self):
        c = chunk_text(self.LONG, 120)
        assert len(c.parts) >= 2 and all(len(p) <= 120 for p in c.parts)
        assert all(p.endswith((",", ";")) for p in c.parts[:-1])
        assert joined(c) == self.LONG

    def test_without_punctuation_it_cuts_at_a_space(self):
        text = " ".join(["palavra"] * 80)
        c = chunk_text(text, 100)
        assert all(len(p) <= 100 for p in c.parts) and joined(c) == text and not c.forced

    def test_an_unbreakable_run_is_forced_and_reported(self):
        text = " ".join(["Maria", "Silva", "Souza", "Costa", "Pereira", "Santos", "Oliveira", "Ferreira"] * 3)   # one long name-like run
        c = chunk_text(text, 60)
        assert all(len(p) <= 60 for p in c.parts) and joined(c) == text
        assert c.forced, "cutting inside a name run must be reported"

    def test_default_limit_is_the_demo_limit(self):
        assert DEFAULT_LIMIT == 300

    def test_a_300_character_paragraph_of_real_text(self):
        text = ("Na Câmara, o PL elegeu 121 de 513 deputados. A federação PT, PCdoB e PV tem 88. A federação União e PP tem 87. "
                "No Senado, 54 cadeiras foram decididas agora e 27 seguem até 2031. Somando, o PL fica com 28, o PT com 9 e o MDB com 8. "
                "Para emendar a Constituição são necessários 308 deputados e 49 senadores.")
        c = chunk_text(text, DEFAULT_LIMIT)
        assert len(text) > DEFAULT_LIMIT and len(c.parts) == 2 and all(len(p) <= DEFAULT_LIMIT for p in c.parts)
        assert joined(c) == text
