"""
PDFs into Magic Import (#138): the text layer *and* the pages as pictures.

Three fixtures, each a real PDF rather than a mock, because the whole point of
this module is that PDFs are not what they look like:

* `newsletter_text_layer.pdf` — digital-native, carries extractable text.
* `newsletter_scan.pdf` — pixels only, no text layer at all.
* `newsletter_long.pdf` — seven pages, to exercise the cap.
"""
from __future__ import annotations

import json
import pathlib

import pytest

from skylight_local.db import sessionmaker
from skylight_local.models import Category, ListModel
from skylight_local.services import llm as llm_service, magic_import, pdf
from skylight_local.services.magic_import import _read_document

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
TEXT_PDF = (FIXTURES / "newsletter_text_layer.pdf").read_bytes()
SCAN_PDF = (FIXTURES / "newsletter_scan.pdf").read_bytes()
LONG_PDF = (FIXTURES / "newsletter_long.pdf").read_bytes()


# ---- the failure this module exists to stop --------------------------------

def test_a_pdf_decoded_as_text_is_noise_not_words():
    """
    The old behaviour, pinned so nobody reinstates it.

    A PDF's content streams are Flate-compressed, so `bytes.decode` yields file
    structure and replacement characters. The words are simply not there — and
    a model handed noise returns an empty list rather than an error, which is
    why this was silent.
    """
    decoded = TEXT_PDF.decode("utf-8", "replace")
    assert "Picture Day" not in decoded
    assert "%PDF" in decoded
    assert "�" in decoded


# ---- both halves, always ----------------------------------------------------

def test_a_digital_pdf_yields_its_exact_text():
    got = pdf.read(TEXT_PDF)
    assert "Picture Day" in got.text
    assert "Harvest Festival" in got.text


def test_a_digital_pdf_is_also_rendered():
    """
    Not either/or. Extracted text flattens columns, tables and emphasis into
    one stream in storage order, which need not be reading order — the picture
    is what carries the structure, and structure is meaning on a newsletter.
    """
    got = pdf.read(TEXT_PDF)
    assert got.pages and got.pages[0][:4] == b"\x89PNG"


def test_a_scan_has_no_text_but_still_renders():
    """A scan is the case rendering exists for. Empty text is not an error."""
    got = pdf.read(SCAN_PDF)
    assert got.text.strip() == ""
    assert len(got.pages) == 1
    assert got.has_anything


def test_pages_are_png_not_jpeg():
    """
    JPEG ringing lands on exactly the high-contrast glyph edges a model is
    trying to read, and these go over a LAN to a local model, so bytes are not
    the constraint.
    """
    assert pdf.read(SCAN_PDF).pages[0][:8] == b"\x89PNG\r\n\x1a\n"


# ---- bounded ----------------------------------------------------------------

def test_a_long_document_is_capped_and_says_so():
    """
    Silently reading the first four pages of a forty-page term calendar is the
    kind of wrong answer nobody catches. The `Truncated` lesson from
    `llm/ollama.py`, applied one layer earlier.
    """
    got = pdf.read(LONG_PDF)
    assert len(got.pages) == pdf.MAX_PAGES
    assert got.total_pages == 7
    assert got.truncated is True


def test_a_short_document_is_not_marked_truncated():
    assert pdf.read(TEXT_PDF).truncated is False


def test_the_page_cap_is_adjustable():
    got = pdf.read(LONG_PDF, max_pages=2)
    assert len(got.pages) == 2 and got.truncated is True


# ---- garbage in --------------------------------------------------------------

def test_something_that_is_not_a_pdf_is_refused_clearly():
    with pytest.raises(pdf.PDFError):
        pdf.read(b"this is not a PDF at all, it is a sentence")


def test_a_truncated_pdf_is_refused_rather_than_half_read():
    with pytest.raises(pdf.PDFError):
        pdf.read(TEXT_PDF[:120])


# ---- what extraction actually sends -----------------------------------------

def test_a_pdf_sends_pages_as_images_and_text_as_context():
    images, text, notice = _read_document(TEXT_PDF, "application/pdf")
    assert images and len(images) == 1
    assert "Picture Day" in text
    # The model is told what the text is *for*, because it is exact about
    # wording and useless about layout.
    assert "layout" in text
    assert notice is None


def test_a_scan_sends_pages_with_no_text():
    images, text, notice = _read_document(SCAN_PDF, "application/pdf")
    assert len(images) == 1
    assert text == ""


def test_a_capped_pdf_carries_its_notice_into_the_prompt():
    images, text, notice = _read_document(LONG_PDF, "application/pdf")
    assert len(images) == pdf.MAX_PAGES
    assert notice and "4 of 7" in notice
    assert notice in text


def test_an_image_still_goes_straight_through():
    images, text, notice = _read_document(b"\xff\xd8jpegbytes", "image/jpeg")
    assert images == [b"\xff\xd8jpegbytes"] and text == "" and notice is None


def test_plain_text_still_goes_in_as_text():
    images, text, _ = _read_document(b"soccer moved to Thursdays", "text/plain")
    assert images is None and "soccer moved" in text


# ---- end to end through extract() -------------------------------------------

@pytest.fixture
def extraction(monkeypatch):
    seen = {}

    async def fake_run(session, *, household_id, task, prompt, system=None,
                       images=None, schema=None, timeout=None):
        from skylight_local.llm.base import Completion
        seen["prompt"], seen["images"] = prompt, images
        return Completion(text=json.dumps({"items": []}),
                          model="gemma4:12b", provider="local")

    async def fake_resolve(session, *, household_id, task):
        return llm_service.Bound(task=task, provider_name="local",
                                 model="gemma4:12b", provider=object(),
                                 credential=None)

    monkeypatch.setattr(llm_service, "run", fake_run)
    monkeypatch.setattr(llm_service, "resolve", fake_resolve)
    return seen


@pytest.fixture
async def furnished(household):
    async with sessionmaker()() as session:
        session.add(Category(household_id=household.id, label="Sam"))
        session.add(ListModel(household_id=household.id, label="Groceries",
                              default_grocery_list=True))
        await session.commit()
    return household


async def test_extract_sends_a_pdf_as_images_plus_its_text(app, furnished,
                                                           extraction):
    async with sessionmaker()() as session:
        batch = await magic_import.extract(
            session, household_id=furnished.id, blob=TEXT_PDF,
            media_type="application/pdf", filename="newsletter.pdf")
        await session.commit()
    assert batch.status == "proposed"
    assert len(extraction["images"]) == 1
    assert "Picture Day" in extraction["prompt"]


async def test_a_capped_pdf_tells_the_reviewer_on_the_batch(app, furnished,
                                                            extraction):
    """The notice has to reach the person reviewing, not just the log."""
    async with sessionmaker()() as session:
        batch = await magic_import.extract(
            session, household_id=furnished.id, blob=LONG_PDF,
            media_type="application/pdf", filename="term.pdf")
        await session.commit()
    assert batch.status == "proposed"
    assert "4 of 7" in (batch.error or "")


async def test_an_unreadable_pdf_fails_the_batch_with_a_reason(app, furnished,
                                                               extraction):
    async with sessionmaker()() as session:
        batch = await magic_import.extract(
            session, household_id=furnished.id, blob=b"not a pdf",
            media_type="application/pdf", filename="broken.pdf")
        await session.commit()
    assert batch.status == "failed"
    assert "PDF" in (batch.error or "")
