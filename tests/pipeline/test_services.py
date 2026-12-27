from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from openpyxl import load_workbook

from pipeline.ai import AIClassifier, Classification, ClassificationBatch, redact_pii
from pipeline.mentimeter import (
    PresentationRef,
    extract_latest_slide_deck,
    extract_slide_deck,
    matches_title,
    remember_json_response,
    select_presentations,
    title_from_card,
)
from pipeline.models import Presentation, Question, QuestionKind, Response, Session
from pipeline.orchestrator import Pipeline, SnapshotManager, questions_from_deck
from pipeline.persistence import LocalRepository
from pipeline.reports import PRIVATE_SHEETS, PUBLIC_SHEETS, write_report


def test_discovery_title_is_strict_and_selection_reprocesses_two_recent() -> None:
    assert matches_title("Desafio Trauma - 27/05/2026")
    assert matches_title("Desafio Trauma -27/05/2026")
    assert not matches_title("Desafio Trauma - 27/05/2026 copy")
    refs = [
        PresentationRef(str(i), f"Desafio Trauma - {i:02d}/05/2026", f"/{i}", complete=True)
        for i in range(1, 5)
    ]
    refs[0] = PresentationRef("1", refs[0].title, "/1", complete=False)
    selected = select_presentations(refs, mode="incremental", known_ids={r.presentation_id for r in refs})
    assert {r.presentation_id for r in selected} == {"1", "3", "4"}
    older = PresentationRef("legacy", "Desafio Trauma - 22/10/2024", "/legacy")
    assert select_presentations([older, *refs], mode="backfill") == refs


def test_title_from_card_ignores_appended_mentimeter_metadata() -> None:
    assert title_from_card("Desafio Trauma - 23/09/2026\nEdited yesterday") == "Desafio Trauma - 23/09/2026"
    assert title_from_card("Edited yesterday", "Desafio Trauma - 30/09/2026") == "Desafio Trauma - 30/09/2026"
    assert title_from_card("Desafio Trauma - 30/09/2026 copy (1)") is None
    assert title_from_card("Unrelated presentation") is None


def test_noon_sync_publishes_same_day_but_not_empty_or_future_meetings() -> None:
    from pipeline.orchestrator import session_can_publish

    noon = datetime(2026, 10, 7, 15, tzinfo=timezone.utc)
    assert session_can_publish(date(2026, 10, 7), 24, 7, True, noon)
    assert not session_can_publish(date(2026, 10, 8), 24, 7, True, noon)
    assert not session_can_publish(date(2026, 10, 7), 0, 7, False, noon)
    # 02:00 UTC is still the previous day in Sao Paulo.
    midnight_utc = datetime(2026, 10, 7, 2, tzinfo=timezone.utc)
    assert not session_can_publish(date(2026, 10, 7), 24, 7, True, midnight_utc)


def test_mentimeter_credentials_support_local_fallback(monkeypatch) -> None:
    from pipeline.mentimeter import MentimeterClient

    monkeypatch.delenv("MENTIMETER_EMAIL", raising=False)
    monkeypatch.delenv("MENTIMETER_PASSWORD", raising=False)
    monkeypatch.setenv("LOGIN_EMAIL", "local@example.invalid")
    monkeypatch.setenv("LOGIN_PASSWORD", "not-a-real-secret")
    client = MentimeterClient()
    assert client.email.endswith(".invalid")


def test_mentimeter_reuses_ephemeral_authenticated_storage_state(tmp_path: Path, monkeypatch) -> None:
    from pipeline.mentimeter import MentimeterClient

    monkeypatch.setenv("PIPELINE_WORKDIR", str(tmp_path))

    class FakePage:
        pass

    class FakeContext:
        def __init__(self) -> None:
            self.page = FakePage()

        def new_page(self):
            return self.page

        def storage_state(self, *, path: str) -> None:
            Path(path).write_text("{}", encoding="utf-8")

    class FakeBrowser:
        def __init__(self) -> None:
            self.options = []

        def new_context(self, **options):
            self.options.append(options)
            return FakeContext()

    client = MentimeterClient(email="admin@example.invalid", password="secret")
    logins = []
    client._login = lambda page: logins.append(page)
    browser = FakeBrowser()

    client._authenticated_page(browser)
    client._authenticated_page(browser)

    assert len(logins) == 1
    assert browser.options == [
        {"accept_downloads": True, "viewport": {"width": 1440, "height": 1000}},
        {
            "accept_downloads": True,
            "viewport": {"width": 1440, "height": 1000},
            "storage_state": str(tmp_path / "mentimeter-storage-state.json"),
        },
    ]


@pytest.mark.parametrize("variant", ["legacy", "identifier_first", "password_choice", "other_origin"])
def test_mentimeter_login_handles_both_password_forms(variant) -> None:
    from pipeline.mentimeter import MentimeterClient

    identifier_first = variant != "legacy"

    class FakeLocator:
        def __init__(self, visible=lambda: True, on_submit=lambda: None) -> None:
            self.value = None
            self.clicked = False
            self.click_options = {}
            self.removed = False
            self.visible = visible
            self.on_submit = on_submit

        def filter(self, *, has_text):
            assert has_text.fullmatch("Use password")
            return self

        def is_editable(self) -> bool:
            return True

        def input_value(self):
            return self.value

        def fill(self, value: str) -> None:
            assert self.is_visible(), "login input is not visible on this step"
            self.value = value

        def press(self, key: str) -> None:
            assert key == "Enter" and self.value is not None
            self.on_submit()

        def is_visible(self) -> bool:
            return self.visible()

        def or_(self, other):
            return FakeLocator(lambda: self.is_visible() or other.is_visible())

        @property
        def first(self):
            return self

        def wait_for(self, **_options) -> None:
            assert self.is_visible(), "timed out waiting for login form"

        def click(self, **options) -> None:
            self.clicked = True
            self.click_options = options
            self.on_submit()

        def count(self) -> int:
            return 1

        def evaluate_all(self, _script: str) -> None:
            self.removed = True

    class FakePage:
        def __init__(self) -> None:
            self.email = FakeLocator()
            self.url = "https://www.mentimeter.com/auth/login"
            self.after_identifier = False
            self.password_chosen = False
            self.identifier = FakeLocator(
                lambda: identifier_first and not self.after_identifier,
                self.advance_identifier,
            )
            self.password_choice = FakeLocator(
                lambda: variant == "password_choice" and self.after_identifier and not self.password_chosen,
                lambda: setattr(self, "password_chosen", True),
            )
            self.password = FakeLocator(
                lambda: not identifier_first
                or (self.after_identifier and (variant != "password_choice" or self.password_chosen))
            )
            self.submit = FakeLocator(lambda: not identifier_first)
            self.password.on_submit = lambda: self.submit.click()
            self.consent = FakeLocator()

        def goto(self, *_args, **_kwargs) -> None:
            return None

        def advance_identifier(self) -> None:
            assert self.identifier.value == "admin@example.invalid"
            self.after_identifier = True
            if variant == "other_origin":
                self.url = "https://identity.example.invalid/auth"

        def locator(self, selector: str):
            if selector == "button:visible":
                return self.password_choice
            if selector.startswith('input[type="email"]:visible'):
                return self.identifier if identifier_first else self.email
            if selector == 'input[type="password"]:visible':
                return self.password
            assert selector == "#cookiebanner, #cookiebanner-container, #cookiebanner-backdrop"
            return self.consent

        def get_by_role(self, _role, name, **_options):
            if name.search("Use password"):
                return self.password_choice
            if name.search("Reject all"):
                return FakeLocator(lambda: False)
            if name.search("Sign in with Google"):
                raise AssertionError("login role selector also matches social auth buttons")
            return self.submit

        def wait_for_url(self, matches, **_kwargs) -> None:
            self.url = "https://www.mentimeter.com/app/dashboard"
            assert matches(self.url)
            assert not matches("https://identity.example.invalid/app/dashboard")
            assert not matches("https://www.mentimeter.com/auth/login?next=/app/dashboard")

    page = FakePage()
    client = MentimeterClient(email="admin@example.invalid", password="secret")
    if variant == "other_origin":
        with pytest.raises(RuntimeError, match="left the expected origin"):
            client._login(page)
        assert page.password.value is None
        assert not page.submit.clicked
        return
    client._login(page)

    assert (page.identifier if identifier_first else page.email).value == "admin@example.invalid"
    assert page.after_identifier is identifier_first
    assert page.password_chosen is (variant == "password_choice")
    assert page.password.value == "secret"
    assert page.submit.clicked is True
    assert page.submit.click_options == {}


@pytest.mark.parametrize("accessible_labels", [False, True])
def test_mentimeter_discovery_uses_named_folder_and_waits_for_all_cards(accessible_labels) -> None:
    from pipeline.mentimeter import MentimeterClient

    class FakeLocator:
        def __init__(self, items) -> None:
            self.items = items

        def count(self) -> int:
            return len(self.items)

        def nth(self, index: int):
            return self.items[index]

    class FakeLink:
        def __init__(self, text: str, href: str, labelled_title: str | None = None) -> None:
            self.text = text
            self.href = href
            self.labelled_title = labelled_title

        def inner_text(self) -> str:
            return self.text

        def get_attribute(self, name: str):
            if name == "aria-labelledby" and self.labelled_title:
                return "card-title"
            return self.href if name == "href" else None

        def evaluate(self, _script: str):
            return self.labelled_title or ""

    class FakePage:
        def __init__(self) -> None:
            self.urls: list[str] = []
            self.page_index = 0

        def goto(self, url: str, **_kwargs) -> None:
            self.urls.append(url)
            self.page_index = 0

        def wait_for_selector(self, _selector: str, **_kwargs) -> None:
            return None

        def locator(self, selector: str):
            if "folder" in selector:
                return FakeLocator([
                    FakeLink("Other", "/app/folder/1"),
                    FakeLink("Desafio Trauma", "/app/folder/2601315"),
                ])
            assert 'href*="/edit"' in selector
            if self.urls[-1].endswith("/dashboard"):
                return FakeLocator([
                    FakeLink("" if accessible_labels else "Desafio Trauma - 30/09/2026", "/app/presentation/recent/edit",
                             "Desafio Trauma - 30/09/2026" if accessible_labels else None),
                    FakeLink("Desafio Trauma - 06/11/2024", "/app/presentation/p1/edit"),
                    FakeLink("Desafio Trauma - 30/09/2026 copy (1)", "/app/presentation/copy/edit"),
                    FakeLink("Other project", "/app/presentation/unrelated/edit"),
                ])
            return FakeLocator([
                FakeLink("Desafio Trauma - 06/11/2024", "/app/presentation/p1/edit?source=dashboard"),
                FakeLink("Edited November 6, 2024", "/app/presentation/p1/edit?source=dashboard"),
                FakeLink("Desafio Trauma - 06/11/2024", "/app/presentation/p1/edit?source=dashboard"),
                FakeLink("Desafio Trauma - 22/07/2026 copy (1)", "/app/presentation/copy/edit"),
                FakeLink("Desafio Trauma - 22/07/2026\nEdited yesterday", "/app/presentation/p2/edit?source=dashboard"),
                FakeLink("Desafio Trauma - 22/07/2026", "/app/presentation/p2/edit?source=dashboard"),
            ])

        def evaluate(self, _script: str, selector: str):
            links = self.locator(selector).items
            start = 0 if self.page_index == 0 else 1
            end = 1 if self.page_index == 0 else len(links)
            self.page_index += 1
            return {
                "cards": [[link.href, link.text, None, None, link.labelled_title] for link in links[start:end]],
                "atEnd": start > 0, "loading": False,
            }

        def wait_for_timeout(self, _milliseconds: int) -> None:
            return None

    page = FakePage()
    refs = MentimeterClient(email="admin@example.invalid", password="secret")._discover_with_page(page)

    assert page.urls == [
        "https://www.mentimeter.com/app/dashboard",
        "https://www.mentimeter.com/app/folder/2601315",
    ]
    assert [(ref.presentation_id, ref.title) for ref in refs] == [
        ("p1", "Desafio Trauma - 06/11/2024"),
        ("p2", "Desafio Trauma - 22/07/2026"),
        ("recent", "Desafio Trauma - 30/09/2026"),
    ]
    assert [ref.href for ref in refs] == [
        "/app/presentation/p1/results?source=dashboard",
        "/app/presentation/p2/results?source=dashboard",
        "/app/presentation/recent/results?source=dashboard",
    ]


@pytest.mark.parametrize("label,popup,menu_download,menu_id", [
    ("Download", None, True, True), ("Export", "menu", True, True), ("Export", None, False, True),
    ("Export results", "menu", True, True), ("Export results", None, False, True),
    ("Export results", "menu", True, False),
    ("ExportExport results", "menu", True, False),
    ("ExportExport results", None, False, True),
])
def test_mentimeter_download_uses_results_page_and_xlsx_menuitem(tmp_path: Path, label, popup, menu_download, menu_id) -> None:
    from pipeline.mentimeter import MentimeterClient

    class FakeLocator:
        def __init__(self, fail_first_wait: bool = False, text: str = "", has_popup=None, exists=True) -> None:
            self.waited = False
            self.wait_calls = 0
            self.fail_first_wait = fail_first_wait
            self.text = text
            self.click_options = None
            self.removed = False
            self.has_popup = has_popup
            self.exists = exists

        def or_(self, other):
            return self if self.exists else other

        @property
        def first(self):
            return self

        def wait_for(self, **_kwargs) -> None:
            if not self.exists:
                raise TimeoutError("XLSX menu no longer uses the legacy ID")
            self.waited = True
            self.wait_calls += 1
            if self.fail_first_wait and self.wait_calls == 1:
                raise TimeoutError("simulated delayed results controls")

        def click(self, **options) -> None:
            self.click_options = options

        def is_disabled(self) -> bool:
            return False

        def inner_text(self) -> str:
            return self.text

        def get_attribute(self, name):
            if name == "aria-haspopup":
                return self.has_popup
            return "Export results" if name == "aria-label" and self.text == "ExportExport results" else None

        def count(self) -> int:
            return 1

        def evaluate_all(self, _script: str) -> None:
            self.removed = True

    class FakeDownload:
        def save_as(self, destination: Path) -> None:
            destination.write_bytes(b"xlsx")

    class FakeDownloadContext:
        value = FakeDownload()

        def __init__(self, fail: bool = False, trigger=None) -> None:
            self.fail = fail
            self.trigger = trigger

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            if self.fail or self.trigger.click_options is None:
                raise TimeoutError("simulated delayed XLSX generation")
            return None

    class FakePage:
        def __init__(self) -> None:
            self.goto_call = None
            self.download_button = FakeLocator(fail_first_wait=True, text=label, has_popup=popup)
            self.xlsx_menuitem = FakeLocator()
            self.consent = FakeLocator()
            self.roles = []
            self.locators = []
            self.reload_calls = []
            self.expect_calls = 0
            self.expanded = False
            self.opened_participants = False

        def goto(self, *args, **kwargs) -> None:
            self.goto_call = (args, kwargs)

        def get_by_role(self, role: str, **options):
            self.roles.append((role, options))
            assert role == "button"
            return self.download_button

        def get_by_text(self, pattern):
            assert pattern.fullmatch("Spreadsheet (XLSX)")
            assert pattern.fullmatch("Download old format")
            assert not pattern.fullmatch("Download Excel")
            return self.xlsx_menuitem

        def evaluate(self, script: str):
            if "open_participants_results_tab" in script:
                self.opened_participants = True
                return True
            assert "expand_results_toolbar" not in script
            assert "aria-expanded" in script
            self.expanded = True
            return True

        def reload(self, **options) -> None:
            self.reload_calls.append(options)

        def wait_for_selector(self, selector: str, **options) -> None:
            assert selector == 'button[aria-label^="Participants"], button[aria-label^="Participantes"]'
            assert options == {"state": "visible", "timeout": 20_000}

        def wait_for_timeout(self, _milliseconds: int) -> None:
            return None

        def locator(self, selector: str):
            self.locators.append(selector)
            if selector == "#cookiebanner, #cookiebanner-container, #cookiebanner-backdrop":
                return self.consent
            if selector.startswith("xpath=//button[normalize-space(.)="):
                assert ("@aria-label='Export results'" in selector if label == "ExportExport results" else f"'{label}'" in selector), "current export label is not matched"
                return self.download_button
            assert selector == "#excel-download-button"
            return self.xlsx_menuitem if menu_id else FakeLocator(exists=False)

        def expect_event(self, event: str, **_kwargs):
            assert event == "download"
            self.expect_calls += 1
            return FakeDownloadContext(fail=self.expect_calls == 1,
                                       trigger=self.xlsx_menuitem if menu_download else self.download_button)

    page = FakePage()
    ref = PresentationRef("p1", "Desafio Trauma - 27/05/2026", "/app/presentation/p1/results?source=dashboard")
    path = MentimeterClient(email="admin@example.invalid", password="secret")._download_with_page(
        page, ref, tmp_path
    )

    assert page.goto_call == (
        ("https://www.mentimeter.com/app/presentation/p1/results?source=dashboard",),
        {"wait_until": "domcontentloaded", "timeout": 45_000},
    )
    assert any(("@aria-label='Export results'" in selector if label == "ExportExport results" else f"'{label}'" in selector) for selector in page.locators)
    assert page.expanded is True
    assert page.opened_participants is True
    assert page.reload_calls == [
        {"wait_until": "domcontentloaded", "timeout": 45_000},
    ]
    assert page.consent.removed is True
    assert page.download_button.waited is True
    assert page.download_button.click_options == {}
    assert page.xlsx_menuitem.waited is menu_download
    assert page.xlsx_menuitem.click_options == ({} if menu_download else None)
    assert path.read_bytes() == b"xlsx"


def test_capture_accepts_only_json_with_slide_deck() -> None:
    assert extract_slide_deck({"anything": 1}) is None
    deck = {"slide_deck": {"name": "Desafio Trauma - 27/05/2026", "slides": []}}
    assert extract_slide_deck(deck) == deck["slide_deck"]


@pytest.mark.parametrize("results_deck,editor_deck", [(True, False), (False, True), (False, False)])
def test_deck_capture_uses_official_editor_only_when_results_omit_metadata(results_deck, editor_deck) -> None:
    from pipeline.mentimeter import MentimeterClient

    deck = {"name": "Desafio Trauma - 18/11/2026", "slides": []}

    class FakeResponse:
        def json(self):
            return {"slide_deck": deck}

    candidates = [FakeResponse()] if results_deck else []

    class FakePage:
        visits = []

        def goto(self, url, **options):
            self.visits.append((url, options))
            if editor_deck:
                candidates.append(FakeResponse())

        def wait_for_timeout(self, _timeout):
            pass

    page = FakePage()
    ref = PresentationRef("p1", deck["name"], "/app/presentation/p1/results")
    client = MentimeterClient(email="admin@example.invalid", password="secret")
    captured = client._capture_slide_deck(page, ref, candidates)
    assert captured == (deck if results_deck or editor_deck else None)
    assert page.visits == ([] if results_deck else [(
        "https://www.mentimeter.com/app/presentation/p1/edit",
        {"wait_until": "domcontentloaded", "timeout": 45_000},
    )])


def test_response_callback_defers_body_read_until_page_operation_finishes() -> None:
    class FakeResponse:
        headers = {"content-type": "application/json; charset=utf-8"}

        def __init__(self) -> None:
            self.json_calls = 0

        def json(self):
            self.json_calls += 1
            return {"data": {"slide_deck": {"name": "Desafio Trauma - 27/05/2026", "slides": []}}}

    response = FakeResponse()
    candidates = []
    remember_json_response(candidates, response)
    assert response.json_calls == 0

    deck = extract_latest_slide_deck(candidates)
    assert response.json_calls == 1
    assert deck["name"] == "Desafio Trauma - 27/05/2026"


def test_slide_deck_builds_academic_question_from_correct_markers() -> None:
    deck = {"slides": [{"static_content": {"type": "quiz-choice"}, "interactive_contents": [{
        "title": "Conduta?", "correct_answer_mode": "enabled",
        "choices": [{"title": "A", "marked_correct": False}, {"title": "B", "marked_correct": True}],
    }]}]}
    question = questions_from_deck(deck, "p1")[0]
    assert question.kind == QuestionKind.ACADEMIC
    assert question.correct_indices == (1,)


def test_dry_run_only_discovers_and_selects(tmp_path: Path) -> None:
    class FakeClient:
        def discover(self):
            return [PresentationRef("p1", "Desafio Trauma - 27/05/2026", "/p1")]

        def fetch(self, *_):
            raise AssertionError("dry run must not download")

    result = Pipeline(client=FakeClient(), repository=LocalRepository(tmp_path), workdir=tmp_path).sync(
        "incremental", dry_run=True
    )
    assert result["selected"] == 1


def test_local_pipeline_end_to_end_creates_last_good_only_after_publish(
    tmp_path: Path, synthetic_reference_xlsx: Path, synthetic_slide_deck: dict
) -> None:
    class FakeClient:
        def discover(self):
            return [PresentationRef("p1", "Desafio Trauma - 27/05/2026", "/p1")]

        def fetch(self, ref, destination):
            destination.mkdir(parents=True, exist_ok=True)
            return synthetic_reference_xlsx, synthetic_slide_deck

    repository = LocalRepository(tmp_path / "repository")
    result = Pipeline(client=FakeClient(), repository=repository, workdir=tmp_path / "work").sync("backfill")
    assert result["responses"] == 208
    assert len(list((tmp_path / "work/reports").glob("*/public.xlsx"))) == 1
    published = json.loads((tmp_path / "repository/last_good_snapshot.json").read_text())["snapshot"]
    assert set(published) == {"metadata", "filters", "overview", "participation", "learning", "experience", "topics", "metric_dictionary", "public_files"}
    assert published["overview"]["response_rate"] == 84.9  # 208 / (35 * 7)
    assert published["learning"]["accuracy_rate"] == 85.5  # 142 / 166
    assert published["experience"]["evaluations"] == 9      # 9 / 35 evaluated
    assert published["experience"]["evaluation_rate"] == 25.7


def test_backfill_reuses_private_source_before_requesting_a_new_export(
    tmp_path: Path, synthetic_reference_xlsx: Path, synthetic_slide_deck: dict
) -> None:
    class CachedRepository(LocalRepository):
        def restore_source(self, presentation_id, destination):
            assert presentation_id == "p1"
            return synthetic_reference_xlsx, synthetic_slide_deck

    class FakeClient:
        def discover(self):
            return [PresentationRef("p1", "Desafio Trauma - 27/05/2026", "/p1")]

        def fetch(self, *_args):
            raise AssertionError("a cached private source must be reused")

    result = Pipeline(
        client=FakeClient(),
        repository=CachedRepository(tmp_path / "repository"),
        workdir=tmp_path / "work",
    ).sync("backfill")

    assert result["presentations"] == 1
    assert result["responses"] == 208


def test_ai_redacts_pii_uses_structured_parse_and_flags_low_confidence() -> None:
    captured = {}

    class FakeResponses:
        def parse(self, **kwargs):
            captured.update(kwargs)
            return type("Result", (), {"output_parsed": Classification(
                primary_topic="Abdome e pelve", subtopic="Baço", cognitive_task="conduta",
                bloom="aplicar", predicted_difficulty="medium", confidence=0.79,
                rationale="Classificação clínica",
            ), "usage": type("Usage", (), {"input_tokens": 100, "output_tokens": 20})()})()

    client = type("Client", (), {"responses": FakeResponses()})()
    classifier = AIClassifier(client=client, budget_usd=5)
    result = classifier.classify("João Silva joao@example.com CPF 123.456.789-00", ["A", "B"])
    assert result.needs_review is True and result.primary_topic == "Abdome e pelve"
    assert captured["model"] == "gpt-5.6-luna"
    assert captured["store"] is False
    assert captured["reasoning"] == {"effort": "low"}
    prompt = captured["input"]
    assert "joao@example.com" not in prompt and "123.456.789-00" not in prompt
    assert "[EMAIL]" in redact_pii("a@b.com")


def test_ai_budget_warns_and_stops() -> None:
    classifier = AIClassifier(client=object(), budget_usd=5)
    classifier.spent_usd = 3.5
    assert classifier.budget_warning
    classifier.spent_usd = 5
    assert classifier.classify("Q", []) .status == "pending_budget"


def test_ai_timeout_marks_question_for_review_without_blocking_pipeline() -> None:
    class TimeoutResponses:
        def parse(self, **_kwargs):
            raise TimeoutError("simulated API timeout")

    client = type("Client", (), {"responses": TimeoutResponses()})()
    classifier = AIClassifier(client=client, budget_usd=5)

    result = classifier.classify("Questão clínica", ["A", "B"])

    assert result.status == "failed"
    assert result.needs_review is True
    assert result.primary_topic == "Outros"
    assert classifier.usage_summary["estimated_cost_usd"] == 0


def test_ai_batches_questions_in_one_structured_request() -> None:
    captured = {}

    class BatchResponses:
        def parse(self, **kwargs):
            captured.update(kwargs)
            parsed = ClassificationBatch(items=[
                Classification(
                    primary_topic="Tórax", subtopic="Pneumotórax", cognitive_task="conduta",
                    bloom="aplicar", predicted_difficulty="medium", confidence=.95,
                    rationale="Conduta torácica",
                ),
                Classification(
                    primary_topic="Abdome e pelve", subtopic="Baço", cognitive_task="diagnóstico",
                    bloom="analisar", predicted_difficulty="hard", confidence=.91,
                    rationale="Diagnóstico abdominal",
                ),
            ])
            usage = type("Usage", (), {"input_tokens": 200, "output_tokens": 80})()
            return type("Response", (), {"output_parsed": parsed, "usage": usage})()

    classifier = AIClassifier(
        client=type("Client", (), {"responses": BatchResponses()})(),
        budget_usd=5,
        max_output_tokens=500,
    )
    results = classifier.classify_batch([
        ("Questão torácica", ("A", "B")),
        ("Questão abdominal", ("A", "B")),
    ])

    assert [result.primary_topic for result in results] == ["Tórax", "Abdome e pelve"]
    assert captured["max_output_tokens"] == 1000
    assert captured["text_format"] is ClassificationBatch
    assert classifier.usage_summary["input_tokens"] == 200


def test_pipeline_uses_batch_classifier_for_pending_academic_questions(tmp_path: Path) -> None:
    class BatchClassifier:
        def __init__(self):
            self.calls = []

        def classify(self, *_args):
            raise AssertionError("sequential classification must not be used")

        def classify_batch(self, requests):
            self.calls.append(requests)
            return [
                Classification(
                    primary_topic="Tórax", subtopic="Pleura", cognitive_task="conduta",
                    bloom="aplicar", predicted_difficulty="medium", confidence=.9,
                    rationale="Teste",
                )
                for _ in requests
            ]

    classifier = BatchClassifier()
    pipeline = Pipeline(
        client=object(),
        repository=LocalRepository(tmp_path / "repository"),
        classifier=classifier,
        workdir=tmp_path / "work",
    )
    questions = [
        Question("q1", "p1", 1, "Questão 1", QuestionKind.ACADEMIC, ("A", "B")),
        Question("q2", "p1", 2, "Questão 2", QuestionKind.ACADEMIC, ("A", "B")),
    ]

    classified = pipeline._classify_many(questions, False, {})

    assert len(classifier.calls) == 1
    assert len(classifier.calls[0]) == 2
    assert [question.topic for question in classified] == ["Tórax", "Tórax"]


def test_ai_cannot_override_structural_academic_question_role(tmp_path: Path) -> None:
    class Classifier:
        def classify(self, *_args):
            return Classification(
                analysis_role="evaluation",
                primary_topic="Tórax",
                subtopic="Pleura",
                cognitive_task="conduta",
                bloom="aplicar",
                predicted_difficulty="medium",
                confidence=.9,
                rationale="Teste",
            )

    question = Question(
        "q1", "p1", 1, "Questão com gabarito", QuestionKind.ACADEMIC,
        ("A", "B"), (0,),
    )
    pipeline = Pipeline(
        client=object(),
        repository=LocalRepository(tmp_path / "repository"),
        classifier=Classifier(),
        workdir=tmp_path / "work",
    )

    classified = pipeline._classify(question, False, None)

    assert classified.kind == QuestionKind.ACADEMIC
    assert classified.analysis_role == "academic"


def test_answer_key_takes_precedence_over_evaluation_word_in_question_title() -> None:
    deck = {
        "slides": [{
            "static_content": {"type": "quiz-choice"},
            "interactive_contents": [{
                "title": "Qual critério entra na avaliação do prognóstico?",
                "choices": [
                    {"title": "Critério correto", "marked_correct": True},
                    {"title": "Distrator", "marked_correct": False},
                ],
            }],
        }],
    }

    question = questions_from_deck(deck, "presentation")[0]

    assert question.kind == QuestionKind.ACADEMIC
    assert question.correct_indices == (0,)


def _sample_data():
    presentation = Presentation("p1", "Desafio Trauma - 27/05/2026", date(2026, 5, 27), "/p1")
    session = Session("s1", "p1", date(2026, 5, 27), 5, 1, complete=True)
    question = Question("q1", "p1", 1, "Pergunta", QuestionKind.ACADEMIC, ("A", "B"), (0,))
    responses = [Response(f"r{i}", "s1", "q1", f"u{i}", "A", True) for i in range(5)]
    return [presentation], [session], [question], responses


def test_reports_have_exact_sheets_and_public_suppression(tmp_path: Path) -> None:
    data = _sample_data()
    public = tmp_path / "public.xlsx"
    private = tmp_path / "private.xlsx"
    write_report(public, *data, public=True)
    write_report(private, *data, public=False)
    public_wb = load_workbook(public, read_only=True)
    assert public_wb.sheetnames == list(PUBLIC_SHEETS)
    assert load_workbook(private, read_only=True).sheetnames == list(PRIVATE_SHEETS)
    assert public_wb["Questões agregadas"]["F2"].value == 1
    assert "Correlação ponto-bisserial" in [cell.value for cell in public_wb["Questões agregadas"][1]]
    assert public_wb["Encontros"]["F2"].value == 1


def test_snapshot_only_replaces_last_good_after_success(tmp_path: Path) -> None:
    manager = SnapshotManager(tmp_path)
    manager.publish({"version": 1})
    assert json.loads((tmp_path / "last_good.json").read_text())["version"] == 1
    with pytest.raises(RuntimeError):
        manager.publish({"version": 2}, validate=lambda _: (_ for _ in ()).throw(RuntimeError("bad")))
    assert json.loads((tmp_path / "last_good.json").read_text())["version"] == 1
