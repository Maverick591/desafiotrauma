from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit


TITLE_PATTERN = re.compile(r"^Desafio Trauma\s*-\s*(\d{2}/\d{2}/\d{4})$")
BACKFILL_START = date(2024, 10, 23)


class UnavailablePresentationResultsError(RuntimeError):
    """Raised when Mentimeter withholds XLSX for a low-participation result."""


class EmptyPresentationResultsError(UnavailablePresentationResultsError):
    """Raised when Mentimeter confirms a presentation has no participants."""


@dataclass(frozen=True, slots=True)
class PresentationRef:
    presentation_id: str
    title: str
    href: str
    complete: bool = False

    @property
    def session_date(self):
        match = TITLE_PATTERN.match(self.title)
        if not match:
            raise ValueError(f"Invalid presentation title: {self.title}")
        return datetime.strptime(match.group(1), "%d/%m/%Y").date()


def matches_title(title: str) -> bool:
    return bool(TITLE_PATTERN.fullmatch(title.strip()))


def title_from_card(*values: str | None) -> str | None:
    """Extract the canonical title when Mentimeter appends card metadata."""
    for value in values:
        for line in (value or "").splitlines():
            title = line.strip()
            if matches_title(title):
                return title
    return None


def extract_slide_deck(payload: Any) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        if isinstance(payload.get("slide_deck"), dict):
            return payload["slide_deck"]
        for value in payload.values():
            deck = extract_slide_deck(value)
            if deck is not None:
                return deck
    elif isinstance(payload, list):
        for value in payload:
            deck = extract_slide_deck(value)
            if deck is not None:
                return deck
    return None


def remember_json_response(candidates: list[Any], response: Any) -> None:
    """Record response handles without reading bodies inside Playwright callbacks."""
    if "json" in (response.headers.get("content-type") or "").lower():
        candidates.append(response)


def extract_latest_slide_deck(candidates: list[Any]) -> dict[str, Any] | None:
    """Read response bodies only after the active Playwright page operation completes."""
    for response in reversed(candidates):
        try:
            deck = extract_slide_deck(response.json())
        except Exception:
            continue
        if deck is not None:
            return deck
    return None


def select_presentations(
    refs: list[PresentationRef], mode: str, known_ids: set[str] | None = None, manual_id: str | None = None
) -> list[PresentationRef]:
    known_ids = known_ids or set()
    ordered = sorted((ref for ref in refs if ref.session_date >= BACKFILL_START), key=lambda ref: ref.session_date)
    if mode == "manual":
        if not manual_id:
            raise ValueError("manual mode requires --presentation-id")
        matches = [ref for ref in ordered if ref.presentation_id == manual_id]
        if not matches:
            raise ValueError(f"presentation not found: {manual_id}")
        return matches
    if mode == "backfill":
        return ordered
    if mode != "incremental":
        raise ValueError(f"unsupported mode: {mode}")
    if manual_id:
        matches = [ref for ref in ordered if ref.presentation_id == manual_id]
        if not matches:
            raise ValueError(f"presentation not found: {manual_id}")
        return matches
    recent = {ref.presentation_id for ref in ordered[-2:]}
    return [ref for ref in ordered if ref.presentation_id not in known_ids or not ref.complete or ref.presentation_id in recent]


class MentimeterClient:
    """Authenticated Playwright scraper. Playwright is imported lazily for tests."""

    base_url = "https://www.mentimeter.com"

    def __init__(self, email: str | None = None, password: str | None = None, headless: bool = True):
        # LOGIN_* is a local backwards-compatible fallback. CI uses MENTIMETER_*.
        self.email = email or os.getenv("MENTIMETER_EMAIL") or os.getenv("LOGIN_EMAIL")
        self.password = password or os.getenv("MENTIMETER_PASSWORD") or os.getenv("LOGIN_PASSWORD")
        self.headless = headless
        self.storage_state_path = Path(
            os.getenv("PIPELINE_WORKDIR", ".pipeline-data")
        ) / "mentimeter-storage-state.json"
        if not self.email or not self.password:
            raise RuntimeError("MENTIMETER_EMAIL and MENTIMETER_PASSWORD are required")

    def _authenticated_page(self, browser):
        has_state = self.storage_state_path.is_file()
        # The results toolbar collapses at Playwright's short default viewport,
        # hiding the Download action behind an icon-only expander.
        options: dict[str, Any] = {
            "accept_downloads": True,
            "viewport": {"width": 1440, "height": 1000},
        }
        if has_state:
            options["storage_state"] = str(self.storage_state_path)
        context = browser.new_context(**options)
        page = context.new_page()
        if not has_state:
            self._login(page)
            self.storage_state_path.parent.mkdir(parents=True, exist_ok=True)
            context.storage_state(path=str(self.storage_state_path))
            self.storage_state_path.chmod(0o600)
        return context, page

    @staticmethod
    def _remove_consent_overlay(page) -> None:
        consent = page.locator("#cookiebanner, #cookiebanner-container, #cookiebanner-backdrop")
        if consent.count():
            # Keep the default consent state; only remove the visual overlay that
            # otherwise intercepts automation clicks in fresh CI contexts.
            consent.evaluate_all("(elements) => elements.forEach((element) => element.remove())")

    def _login(self, page) -> None:
        page.goto(f"{self.base_url}/login", wait_until="domcontentloaded")
        self._remove_consent_overlay(page)
        identifier = page.get_by_test_id("identifier-input")
        password = page.get_by_test_id("password-input")
        form_timeout = 15_000
        identifier.or_(password).first.wait_for(state="visible", timeout=form_timeout)
        if not self._is_login_origin(page.url):
            raise RuntimeError("Mentimeter login left the expected origin")
        identifier_first = identifier.is_visible() and not password.is_visible()
        if identifier_first:
            # Mentimeter also serves an identifier-first form. Submit the email
            # step before waiting for the password, independent of UI language.
            identifier.fill(self.email)
            identifier.press("Enter")
            password = page.locator('input[type="password"]')
            use_password = page.get_by_role(
                "button", name=re.compile(r"^(Use password|Usar (?:a )?senha)$", re.I),
                include_hidden=True,
            )
            password.or_(use_password).first.wait_for(state="visible", timeout=form_timeout)
            if not self._is_login_origin(page.url):
                raise RuntimeError("Mentimeter login left the expected origin")
            if not password.is_visible():
                # This variant offers Google and password as distinct methods.
                # Reject non-essential cookies if the dialog appeared during
                # the transition, then select the site's own password option.
                reject_cookies = page.get_by_role(
                    "button", name=re.compile(r"^(Reject all|Rejeitar tudo|Recusar tudo)$", re.I),
                )
                if reject_cookies.is_visible():
                    reject_cookies.click()
                use_password.click()
            password.wait_for(state="visible", timeout=form_timeout)
        else:
            page.get_by_label(re.compile("email", re.I)).fill(self.email)
        if not self._is_login_origin(page.url):
            raise RuntimeError("Mentimeter login left the expected origin")
        password.fill(self.password)
        # Cookiebot can mount after the initial DOM load and briefly cover the
        # submit button. Force is safe here because the target is already the
        # resolved, enabled login control.
        submit = page.get_by_test_id("login-btn")
        if identifier_first and not submit.is_visible():
            password.press("Enter")
        else:
            submit.click(force=True)
        page.wait_for_url(
            lambda url: self._is_login_origin(url)
            and urlsplit(url).path.split("/", 2)[1:2] in (["app"], ["dashboard"]),
            timeout=45_000,
        )

    def _is_login_origin(self, url: str) -> bool:
        actual = urlsplit(url)
        expected = urlsplit(self.base_url)
        return (actual.scheme, actual.netloc) == (expected.scheme, expected.netloc)

    def _discover_with_page(self, page) -> list[PresentationRef]:
        page.goto(f"{self.base_url}/app/dashboard", wait_until="domcontentloaded")
        folder_selector = 'a[href*="/app/folder/"]'
        page.wait_for_selector(folder_selector, timeout=30_000)
        folders = page.locator(folder_selector)
        folder_href = ""
        for index in range(folders.count()):
            folder = folders.nth(index)
            if (folder.inner_text() or "").strip() == "Desafio Trauma":
                folder_href = folder.get_attribute("href") or ""
                break
        if not folder_href:
            raise RuntimeError('Mentimeter folder "Desafio Trauma" was not found')

        # New editorial presentations may stay in My Mentis instead of the
        # historical folder. Collect both libraries and deduplicate by ID.
        result = self._collect_library_cards(page)
        page.goto(urljoin(self.base_url, folder_href), wait_until="domcontentloaded")
        result.update(self._collect_library_cards(page))
        if not result:
            raise RuntimeError("No Desafio Trauma presentations matched either library")
        return sorted(result.values(), key=lambda ref: ref.session_date)

    def _collect_library_cards(self, page) -> dict[str, PresentationRef]:
        presentation_selector = 'a[href*="/app/presentation/"][href*="/edit"]'

        # The library uses a nested overflow container and loads cards in batches.
        # Require three unchanged, non-loading observations before collecting links.
        scroll_script = """
        () => {
          const elements = Array.from(document.querySelectorAll("*"));
          const container = elements.find((element) => {
            const style = getComputedStyle(element);
            return element.scrollHeight > element.clientHeight + 50
              && (style.overflowY === "auto" || style.overflowY === "scroll");
          });
          const links = document.querySelectorAll(
            'a[href*="/app/presentation/"][href*="/edit"]'
          ).length;
          const loading = document.body.innerText.includes("Loading more...");
          if (container) {
            container.scrollTo(0, container.scrollHeight);
          }
          return {
            links,
            loading,
            scrollHeight: container ? container.scrollHeight : document.body.scrollHeight
          };
        }
        """
        previous_signature: tuple[int, int] | None = None
        stable_observations = 0
        for _ in range(100):
            state = page.evaluate(scroll_script)
            signature = (int(state["links"]), int(state["scrollHeight"]))
            if signature == previous_signature and not state["loading"]:
                stable_observations += 1
            else:
                stable_observations = 0
            if stable_observations >= 3:
                break
            previous_signature = signature
            page.wait_for_timeout(350)
        else:
            raise RuntimeError("Mentimeter presentation list did not finish loading")

        anchors = page.locator(presentation_selector)
        result: dict[str, PresentationRef] = {}
        for index in range(anchors.count()):
            anchor = anchors.nth(index)
            href = anchor.get_attribute("href") or ""
            title = title_from_card(
                anchor.inner_text(),
                anchor.get_attribute("aria-label"),
                anchor.get_attribute("title"),
                # Current cards use an empty overlay link whose accessible name
                # comes from a sibling title referenced by aria-labelledby.
                anchor.evaluate(r"""element =>
                    (element.getAttribute('aria-labelledby') || '').split(/\s+/)
                      .filter(Boolean)
                      .map(id => document.getElementById(id)?.textContent || '')
                      .join('\n')
                """) if anchor.get_attribute("aria-labelledby") else None,
            )
            if not title or not matches_title(title):
                continue
            match = re.search(r"/presentation/([^/?]+)", href)
            if match:
                presentation_id = match.group(1)
                results_href = f"/app/presentation/{presentation_id}/results?source=dashboard"
                result[presentation_id] = PresentationRef(presentation_id, title, results_href)
        return result

    def discover(self) -> list[PresentationRef]:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=self.headless)
            context, page = self._authenticated_page(browser)
            result = self._discover_with_page(page)
            context.storage_state(path=str(self.storage_state_path))
            self.storage_state_path.chmod(0o600)
            browser.close()
            return result

    def _download_with_page(self, page, ref: PresentationRef, destination: Path) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        page.goto(urljoin(self.base_url, ref.href), wait_until="domcontentloaded", timeout=45_000)

        def open_participants_results_tab() -> bool:
            """Open the section where the current Mentimeter UI mounts Export."""
            self._remove_consent_overlay(page)
            try:
                page.wait_for_selector(
                    'button[aria-label^="Participants"], button[aria-label^="Participantes"]',
                    state="visible",
                    timeout=20_000,
                )
                opened = bool(page.evaluate(
                    """
                    () => { // open_participants_results_tab
                      const button = [...document.querySelectorAll('button')].find((element) =>
                        /^(?:Participants|Participantes)/i.test(
                          element.getAttribute('aria-label') || element.textContent || ''
                        )
                      );
                      if (!button) return false;
                      button.click();
                      return true;
                    }
                    """
                ))
                if opened:
                    page.wait_for_timeout(1_000)
                return opened
            except Exception:
                # Older Results pages already expose Download without tabs.
                return False

        # Since September 2026 the Results page opens on Highlight. Export is
        # mounted only after switching to the Participants/Responses section.
        open_participants_results_tab()
        # Mentimeter renamed this control from "Download" to "Export", then
        # "Export results" on the Insights results application.
        # Keep all labels so older presentations and phased UI rollouts work.
        download_button = page.locator(
            "xpath=//button[normalize-space(.)='Export' or normalize-space(.)='Download' or normalize-space(.)='Export results']"
        )

        def expand_results_toolbar() -> bool:
            """Open Mentimeter's responsive footer when Download is collapsed."""
            try:
                return bool(page.evaluate(
                    """
                    () => {
                      const normalized = (value) => String(value || '').trim().toLowerCase();
                      const viewportWidth = window.innerWidth;
                      const viewportHeight = window.innerHeight;
                      const candidates = [...document.querySelectorAll('button')]
                        .map((button) => {
                          const rect = button.getBoundingClientRect();
                          const descriptor = normalized([
                            button.getAttribute('aria-label'),
                            button.getAttribute('title'),
                            button.getAttribute('data-testid'),
                            button.textContent,
                          ].filter(Boolean).join(' '));
                          const describesExpansion = /(expand|open|show|toolbar|controls|more|menu)/.test(descriptor);
                          const collapsed = button.getAttribute('aria-expanded') === 'false';
                          const bottomRight = rect.right > viewportWidth * 0.55 && rect.bottom > viewportHeight * 0.55;
                          const compact = rect.width <= 96 && rect.height <= 96;
                          const visible = rect.width > 0 && rect.height > 0;
                          const untried = button.dataset.resultsExpanderTried !== 'true';
                          return { button, rect, eligible: untried && visible && compact && bottomRight && (describesExpansion || collapsed) };
                        })
                        .filter((item) => item.eligible)
                        .sort((a, b) => (b.rect.right + b.rect.bottom) - (a.rect.right + a.rect.bottom));
                      if (!candidates.length) return false;
                      candidates[0].button.dataset.resultsExpanderTried = 'true';
                      candidates[0].button.click();
                      return true;
                    }
                    """
                ))
            except Exception:
                return False

        def visible_participant_count() -> int | None:
            try:
                value = page.evaluate(
                    r"""
                    () => { // visible_results_participant_count
                      const pattern = /(?:participants?|participantes?)\s*,?\s*(\d+)\b/i;
                      for (const element of document.querySelectorAll('button, [role="button"]')) {
                        const rect = element.getBoundingClientRect();
                        if (rect.width <= 0 || rect.height <= 0) continue;
                        const descriptor = `${element.getAttribute('aria-label') || ''} ${element.textContent || ''}`;
                        const match = descriptor.match(pattern);
                        if (match) return Number(match[1]);
                      }
                      return null;
                    }
                    """
                )
                return int(value) if value is not None else None
            except Exception:
                return None

        try:
            download_button.wait_for(state="visible", timeout=8_000)
        except Exception:
            participant_count = visible_participant_count()
            if participant_count is not None and participant_count < 10:
                exception_type = EmptyPresentationResultsError if participant_count == 0 else UnavailablePresentationResultsError
                raise exception_type(
                    f"Mentimeter presentation {ref.presentation_id} cannot export XLSX "
                    f"with {participant_count} participants"
                )
            expanded = False
            # The footer can contain more than one compact menu control. Try
            # each eligible bottom-right expander until Download is revealed.
            for _ in range(6):
                if not expand_results_toolbar():
                    break
                try:
                    download_button.wait_for(state="visible", timeout=3_000)
                    expanded = True
                    break
                except Exception:
                    continue
            if not expanded:
                # Legacy result pages can remain in an insights-loading state on
                # their first render. One clean reload reliably mounts the toolbar.
                page.reload(wait_until="domcontentloaded", timeout=45_000)
                open_participants_results_tab()
                try:
                    download_button.wait_for(state="visible", timeout=45_000)
                except Exception as exc:
                    diagnostics = page.evaluate(
                        """
                        () => ({
                          url: location.href,
                          title: document.title,
                          buttons: [...document.querySelectorAll('button, [role="button"]')]
                            .filter((element) => {
                              const rect = element.getBoundingClientRect();
                              return rect.width > 0 && rect.height > 0;
                            })
                            .slice(0, 30)
                            .map((element) => ({
                              text: String(element.textContent || '').trim().slice(0, 80),
                              aria: element.getAttribute('aria-label'),
                              title: element.getAttribute('title'),
                              testid: element.getAttribute('data-testid'),
                            })),
                        })
                        """
                    )
                    raise RuntimeError(
                        "Mentimeter results controls unavailable: "
                        + json.dumps(diagnostics, ensure_ascii=True)
                    ) from exc
        if download_button.is_disabled() and page.get_by_text("No responses yet", exact=True).is_visible():
            # Insights shows the selected session only. An empty session cannot
            # establish that earlier sessions of this presentation were empty.
            raise UnavailablePresentationResultsError(
                f"Mentimeter export disabled on empty session for {ref.presentation_id}"
            )

        def trigger_xlsx_download():
            # The consent component is injected asynchronously on application
            # routes. Remove it only after the results controls have mounted.
            self._remove_consent_overlay(page)
            direct_export = (
                (download_button.inner_text() or "").strip().casefold() in {"export", "export results"}
                and download_button.get_attribute("aria-haspopup") != "menu"
            )
            if direct_export:
                # Some Participants versions generate the spreadsheet directly.
                with page.expect_event("download", timeout=60_000) as download_info:
                    download_button.click()
                return download_info.value

            # Download and current Export menus require choosing the XLSX item.
            download_button.click()
            # Insights retains the visible XLSX label but not the legacy ID.
            xlsx_menuitem = page.locator("#excel-download-button").or_(
                page.get_by_text(re.compile(
                    r"^(?:Download old format|(?:Download\s+)?(?:Spreadsheet|Excel)\s*\(\.?XLSX\))$",
                    re.I,
                ))
            ).first
            xlsx_menuitem.wait_for(state="visible", timeout=15_000)
            with page.expect_event("download", timeout=45_000) as download_info:
                xlsx_menuitem.click()
            return download_info.value

        try:
            download = trigger_xlsx_download()
        except Exception:
            # Mentimeter occasionally delays XLSX generation even after the
            # menu is visible. Reload once to obtain a fresh export request.
            page.reload(wait_until="domcontentloaded", timeout=45_000)
            open_participants_results_tab()
            download_button.wait_for(state="visible", timeout=45_000)
            download = trigger_xlsx_download()
        xlsx_path = destination / f"{ref.presentation_id}.xlsx"
        download.save_as(xlsx_path)
        return xlsx_path

    def _capture_slide_deck(self, page, ref: PresentationRef, candidates: list[Any]) -> dict[str, Any] | None:
        deck = extract_latest_slide_deck(candidates)
        if deck is not None:
            return deck
        # The new Insights app serves XLSX but no longer loads slide_deck.
        # Read the same presentation's official editor without modifying it;
        # retain the authoritative JSON/correct markers instead of guessing
        # answers from the spreadsheet or publishing an incomplete accuracy.
        page.goto(
            f"{self.base_url}/app/presentation/{ref.presentation_id}/edit",
            wait_until="domcontentloaded", timeout=45_000,
        )
        for _ in range(20):
            page.wait_for_timeout(500)
            deck = extract_latest_slide_deck(candidates)
            if deck is not None:
                return deck
        return None

    def fetch(self, ref: PresentationRef, destination: Path) -> tuple[Path, dict[str, Any]]:
        """Download XLSX and capture the authoritative slide_deck JSON response."""
        from playwright.sync_api import sync_playwright

        destination.mkdir(parents=True, exist_ok=True)
        response_candidates: list[Any] = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=self.headless)
            context, page = self._authenticated_page(browser)

            def on_response(response) -> None:
                remember_json_response(response_candidates, response)

            page.on("response", on_response)
            xlsx_path = self._download_with_page(page, ref, destination)
            page.wait_for_timeout(750)
            deck = self._capture_slide_deck(page, ref, response_candidates)
            browser.close()
        if deck is None:
            raise RuntimeError(f"No JSON response containing slide_deck for {ref.presentation_id}")
        deck_path = destination / f"{ref.presentation_id}.slide_deck.json"
        deck_path.write_text(json.dumps({"slide_deck": deck}, ensure_ascii=False), encoding="utf-8")
        return xlsx_path, deck
