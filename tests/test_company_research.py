"""
Tests for grounded company research.

The point of this module is that a model asked for an insight about a company
will invent one. `supports` is the check that stops an invented claim reaching
a real HR inbox, so it carries most of the tests.
"""

from agents.company_research import Finding, _clean


SENTENCES = (
    "We build supply chain software that helps mid-market manufacturers cut "
    "inventory costs across their distribution network.",
    "Our platform serves over 300 customers across India and Southeast Asia.",
)


class TestGroundingCheck:
    def _finding(self):
        return Finding(company="Acme", url="https://acme.test", sentences=SENTENCES)

    def test_accepts_a_grounded_claim(self):
        claim = "your supply chain platform serving manufacturers across India"
        assert self._finding().supports(claim)

    def test_rejects_an_invented_claim(self):
        """The failure this whole module exists to prevent."""
        claim = "your recent Series C funding and expansion into fintech lending"
        assert not self._finding().supports(claim)

    def test_rejects_an_empty_claim(self):
        assert not self._finding().supports("")

    def test_stopwords_alone_do_not_ground_a_claim(self):
        assert not self._finding().supports("that this with from their")

    def test_a_company_with_no_readable_site_grounds_nothing(self):
        empty = Finding(company="Acme", url="", sentences=())
        assert not empty.usable
        assert not empty.supports("anything at all about them")


class TestSentenceCleaning:
    def test_drops_boilerplate(self):
        text = ("We use cookies to improve your experience on this website and to "
                "personalise the content that you see when browsing.")
        assert _clean(text) == []

    def test_keeps_a_substantive_sentence(self):
        text = ("We provide analytics software to more than 200 clients across "
                "manufacturing and logistics in the Asia Pacific region.")
        assert len(_clean(text)) == 1

    def test_drops_fragments_that_are_too_short(self):
        assert _clean("We build things.") == []
