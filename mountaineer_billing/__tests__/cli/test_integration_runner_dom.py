from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

RUNNER_PROJECT_ROOT = Path(__file__).resolve().parents[3] / "integration-runner"
if str(RUNNER_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(RUNNER_PROJECT_ROOT))

browser_module = importlib.import_module("integration_runner.browser")
dom_module = importlib.import_module("integration_runner.dom")

BrowserActionTimeoutError = browser_module.BrowserActionTimeoutError
_maybe_uncheck_save_information = browser_module._maybe_uncheck_save_information
_select_card_payment_method = browser_module._select_card_payment_method
_type_into_first_visible_locator = browser_module._type_into_first_visible_locator
summarize_html_document = dom_module.summarize_html_document
summarize_page_dom = dom_module.summarize_page_dom


class FakeFrame:
    def __init__(
        self,
        *,
        html_content: str,
        url: str,
        name: str = "",
    ) -> None:
        self._html_content = html_content
        self.url = url
        self.name = name

    async def content(self) -> str:
        return self._html_content


class FakePage:
    def __init__(self, frames: list[FakeFrame]) -> None:
        self.frames = frames
        self.main_frame = frames[0]


def test_summarize_html_document_includes_actionable_xpaths() -> None:
    summary = summarize_html_document(
        html_content="""
        <html>
          <body>
            <h1>Checkout</h1>
            <p>Choose your plan.</p>
            <form>
              <input type="email" name="email" placeholder="Email" />
              <button type="submit">Pay now</button>
              <a href="/terms">Terms</a>
            </form>
          </body>
        </html>
        """,
        frame_id="main",
        url="https://example.com/checkout",
    )

    assert "FRAME main url=https://example.com/checkout" in summary
    assert 'heading level=1 text="Checkout"' in summary
    assert 'input xpath="' in summary
    assert 'name="email"' in summary
    assert 'button xpath="' in summary
    assert 'text="Pay now"' in summary
    assert 'a xpath="' in summary
    assert 'href="/terms"' in summary


@pytest.mark.asyncio
async def test_summarize_page_dom_includes_iframes() -> None:
    summary = await summarize_page_dom(
        FakePage(
            [
                FakeFrame(
                    html_content="<html><body><button>Pay</button></body></html>",
                    url="https://example.com/checkout",
                ),
                FakeFrame(
                    html_content=(
                        "<html><body><input name='cardnumber' "
                        "placeholder='1234 1234 1234 1234'></body></html>"
                    ),
                    url="https://js.stripe.com/frame",
                    name="card-frame",
                ),
            ]
        )
    )

    assert "FRAME main url=https://example.com/checkout" in summary
    assert (
        'FRAME iframe[1] name="card-frame" url=https://js.stripe.com/frame' in summary
    )
    assert 'button xpath="' in summary
    assert 'input xpath="' in summary
    assert 'name="cardnumber"' in summary


@pytest.fixture
def checkout_page(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    # One poll is enough for a static frame. Keep the real selector search.
    monkeypatch.setattr(browser_module, "FIELD_POLL_ATTEMPTS", 1)
    monkeypatch.setattr(browser_module, "FIELD_POLL_INTERVAL_SECONDS", 0)
    missing = SimpleNamespace(count=AsyncMock(return_value=0))

    def scope() -> SimpleNamespace:
        return SimpleNamespace(
            locator=lambda selector: missing,
            get_by_placeholder=lambda pattern: missing,
            get_by_label=lambda pattern: missing,
            get_by_role=lambda role, name: missing,
        )

    page = scope()
    page.frames = [scope()]
    page.wait_for_timeout = AsyncMock()
    return page


@pytest.mark.asyncio
async def test_hidden_input_does_not_receive_card_details(
    checkout_page: SimpleNamespace,
) -> None:
    hidden = SimpleNamespace(
        is_visible=AsyncMock(return_value=False), click=AsyncMock()
    )
    checkout_page.locator = lambda selector: SimpleNamespace(
        count=AsyncMock(return_value=1), first=hidden
    )
    with pytest.raises(BrowserActionTimeoutError, match="card number input"):
        await _type_into_first_visible_locator(
            checkout_page,
            locator_factories=browser_module._card_number_locator_factories(),
            value="4242424242424242",
            description="card number",
        )
    hidden.click.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["button", "radio"])
async def test_card_option_in_a_frame(
    checkout_page: SimpleNamespace, method: str
) -> None:
    frame = checkout_page.frames[0]
    card = SimpleNamespace(is_visible=AsyncMock(return_value=True), click=AsyncMock())
    option = SimpleNamespace(count=AsyncMock(return_value=1), first=card)
    if method == "button":
        frame.get_by_role = lambda role, name: (
            option
            if role == "button" and name.search("Pay with card")
            else pytest.fail("wrong payment button")
        )
    else:
        missing = frame.get_by_label
        frame.get_by_label = lambda name: (
            option if name.search("Card") else missing(name)
        )
    await _select_card_payment_method(checkout_page)
    card.click.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("checked", [True, False])
async def test_uncheck_only_if_information_would_be_saved(
    checkout_page: SimpleNamespace,
    checked: bool,
) -> None:
    box = SimpleNamespace(
        is_visible=AsyncMock(return_value=True),
        is_checked=AsyncMock(return_value=checked),
        uncheck=AsyncMock(),
    )
    checkbox = SimpleNamespace(count=AsyncMock(return_value=1), first=box)
    checkout_page.get_by_role = lambda role, name: (
        checkbox
        if role == "checkbox" and name.search("Save my information")
        else pytest.fail("wrong checkbox")
    )
    await _maybe_uncheck_save_information(checkout_page)
    assert box.uncheck.await_count == int(checked)
