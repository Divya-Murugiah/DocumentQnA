"""Tests for the Azure backend. None of them touch real Azure - everything is faked in memory (see tests/azure_fakes.py)."""
import importlib
import json
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from azure_infra import answer, api, auth, clients as azure_clients, extraction, indexing
from azure_infra import models, search_index, store
from azure_infra.extraction import ExtractedDocument, Figure
from core.common import NOT_FOUND_MESSAGE
from core.config import Settings
from tests.azure_fakes import NotFound, make_clients, png

NAMES = dict(
    azure_storage_account_name="stdocqna", azure_storage_documents_container="documents",
    azure_storage_images_container="document-images", azure_storage_queue_name="indexing-jobs",
    azure_search_service_name="srch-docqna", azure_search_index_name="document-chunks",
    azure_cosmos_account_name="cosmos-docqna", azure_cosmos_database_name="documentqna",
    azure_cosmos_conversations_container="conversations", azure_cosmos_documents_container="documents",
    azure_cosmos_jobs_container="jobs", azure_ai_services_name="ai-docqna",
    azure_document_intelligence_name="ai-docqna", azure_chat_deployment="chat",
    azure_embedding_deployment="embedding",
)


def make_settings(**overrides) -> Settings:
    # Most indexing tests exercise the Layout path; the local extractor has its own tests.
    return Settings(_env_file=None, **{"platform": "azure", "azure_extractor": "document_intelligence",
                                       **NAMES, **overrides})


@pytest.fixture
def config() -> Settings:
    return make_settings()


@pytest.fixture
def fakes():
    return make_clients()


def layout_result(figures=True) -> dict:
    """A two-page Layout result with a title, a page header, a numbered section, a table and a figure."""
    def para(offset, content, page=1, role=None):
        return {"content": content, "role": role, "spans": [{"offset": offset, "length": len(content)}],
                "bounding_regions": [{"page_number": page}]}

    result = {
        "paragraphs": [
            para(0, "Leave Policy", role="title"),
            para(20, "ACME Corp confidential", role="pageHeader"),
            para(50, "1. Annual leave", role="sectionHeading"),
            para(70, "Employees receive 20 working days of annual leave per year."),
            para(140, "Days by tenure", 1),            # sits inside the table, so it's skipped
            para(300, "Approval workflow overview and the next steps for all staff", 2, role="sectionHeading"),
            para(360, "Requests are approved by your manager :selected: in the portal.", 2),
            para(400, "Step 1", 2),                     # text inside the figure, also skipped
        ],
        "tables": [{
            "spans": [{"offset": 130, "length": 100}], "bounding_regions": [{"page_number": 1}],
            "caption": {"content": "Table 1: Leave by tenure"},
            "cells": [
                {"row_index": 0, "column_index": 1, "content": "Days"},
                {"row_index": 0, "column_index": 0, "content": "Tenure"},
                {"row_index": 1, "column_index": 0, "content": "5+ years"},
                {"row_index": 1, "column_index": 1, "content": "25"},
            ],
        }],
        "figures": [],
    }
    if figures:
        result["figures"] = [
            {"id": "2.1", "spans": [{"offset": 390, "length": 30}], "bounding_regions": [{"page_number": 2}],
             "caption": {"content": "Figure 1: Approval flow"}},
            {"id": "2.2", "spans": [{"offset": 450, "length": 5}], "bounding_regions": [{"page_number": 2}]},
        ]
    return result


# --- config & clients ---
class TestConfig:
    def test_missing_settings_are_reported_by_env_name(self):
        config = Settings(_env_file=None, platform="azure", auth_enabled=True)
        missing = config.missing_azure_settings()
        assert "AZURE_STORAGE_ACCOUNT_NAME" in missing and "AUTH_TENANT_ID" in missing

    def test_complete_settings(self, config):
        assert config.missing_azure_settings() == []
        assert config.is_azure and not config.auth_required

    def test_document_intelligence_name_only_needed_for_that_extractor(self):
        assert Settings(_env_file=None).azure_extractor == "local"
        assert make_settings(azure_extractor="local",
                             azure_document_intelligence_name="").missing_azure_settings() == []
        assert make_settings(azure_document_intelligence_name="").missing_azure_settings() == [
            "AZURE_DOCUMENT_INTELLIGENCE_NAME"]

    def test_auth_only_applies_in_azure_mode(self):
        assert not Settings(_env_file=None, platform="local", auth_enabled=True).auth_required
        assert make_settings(auth_enabled=True).auth_required

    def test_scope_and_vision_defaults(self, config):
        assert make_settings(auth_api_client_id="abc").api_scope == "api://abc/access_as_user"
        assert make_settings(auth_api_scope="api://x/custom").api_scope == "api://x/custom"
        assert config.vision_deployment() == "chat"
        assert make_settings(azure_vision_deployment="vision").vision_deployment() == "vision"

    def test_endpoints_are_built_from_resource_names(self, config):
        assert azure_clients.blob_endpoint(config) == "https://stdocqna.blob.core.windows.net"
        assert azure_clients.queue_endpoint(config) == "https://stdocqna.queue.core.windows.net"
        assert azure_clients.search_endpoint(config) == "https://srch-docqna.search.windows.net"
        assert azure_clients.cosmos_endpoint(config) == "https://cosmos-docqna.documents.azure.com:443/"
        assert azure_clients.openai_endpoint(config) == "https://ai-docqna.openai.azure.com/"
        assert (azure_clients.document_intelligence_endpoint(config)
                == "https://ai-docqna.cognitiveservices.azure.com/")


def test_main_picks_the_backend_from_platform(monkeypatch):
    import core.config
    import main

    monkeypatch.setattr(core.config.settings, "platform", "azure")
    assert importlib.reload(main).app is api.app
    monkeypatch.setattr(core.config.settings, "platform", "local")
    import app as local_app
    assert importlib.reload(main).app is local_app.app


# --- extraction ---
class TestExtraction:
    def test_layout_becomes_page_text_with_tables_and_figure_markers(self):
        extracted = extraction.layout_to_text(layout_result())
        assert extracted.content.splitlines() == [
            "[PAGE 1]",
            "Leave Policy",
            "1. Annual leave",
            "Employees receive 20 working days of annual leave per year.",
            "Table 1: Leave by tenure:",
            "| Tenure | Days |",
            "| 5+ years | 25 |",
            "",
            "[PAGE 2]",
            "## Approval workflow overview and the next steps for all staff",
            "Requests are approved by your manager in the portal.",
            "[FIGURE 2.1]",
            "[FIGURE 2.2]",
        ]
        assert extracted.figures["2.1"].caption == "Figure 1: Approval flow"
        assert extracted.figures["2.1"].page == 2

    def test_items_without_regions_default_to_page_one(self):
        result = {"paragraphs": [{"content": "Hello", "spans": []}, {"content": "  ", "spans": []}],
                  "figures": [{"spans": []}]}
        extracted = extraction.layout_to_text(result)
        assert extracted.content == "[PAGE 1]\nHello\n[FIGURE figure-1]"

    def test_text_files_skip_document_intelligence(self):
        service = make_clients().document_intelligence
        assert extraction.extract_document(service, "a.md", "﻿# Hi".encode()).content == "# Hi"
        assert service.calls == []

    def test_unsupported_extension(self):
        with pytest.raises(ValueError):
            extraction.extract_document(None, "a.exe", b"x")

    def test_pdf_fetches_figure_images(self):
        from tests.azure_fakes import FakeDocumentIntelligence

        service = FakeDocumentIntelligence(layout_result(), {"2.1": png(), "2.2": RuntimeError("no crop")})
        extracted = extraction.extract_document(service, "policy.pdf", b"%PDF")
        assert service.calls[0]["model_id"] == "prebuilt-layout"
        assert service.calls[0]["output"] == ["figures"]
        assert extracted.figures["2.1"].image == png()
        assert extracted.figures["2.2"].image is None

    def test_images_can_be_turned_off(self):
        from tests.azure_fakes import FakeDocumentIntelligence

        service = FakeDocumentIntelligence(layout_result())
        extracted = extraction.extract_document(service, "policy.docx", b"PK", with_images=False)
        assert service.calls[0]["output"] is None
        assert all(figure.image is None for figure in extracted.figures.values())


# --- models ---
class TestModels:
    def test_embeddings_are_batched_and_ordered(self, fakes, config):
        vectors = models.embed_texts(fakes.openai, config, [f"t{i}" for i in range(20)])
        assert [len(call) for call in fakes.openai.embedding_calls] == [16, 4]
        assert vectors[1] == [1.0, 0.5] and vectors[16] == [0.0, 0.5]

    def test_describe_image(self, fakes, config):
        fakes.openai.replies = ["A flowchart: submit, manager approves."]
        text = models.describe_image(fakes.openai, config, png(), "p.pdf", 2, "Approval flow")
        assert text == "A flowchart: submit, manager approves."
        call = fakes.openai.chat_calls[0]
        assert call["model"] == "chat" and call["temperature"] == 0.0
        content = call["messages"][0]["content"]
        assert "Approval flow" in content[0]["text"]
        assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")

    def test_decorative_small_or_unconfigured_images_are_skipped(self, fakes, config):
        fakes.openai.replies = ["DECORATIVE."]
        assert models.describe_image(fakes.openai, config, png(), "p.pdf", 1) is None
        assert models.describe_image(fakes.openai, config, png(20, 20), "p.pdf", 1) is None
        no_model = make_settings(azure_chat_deployment="", azure_vision_deployment="")
        assert models.describe_image(fakes.openai, no_model, png(), "p.pdf", 1) is None
        # If we can't read the image we can't tell its size, so we let the model decide.
        fakes.openai.replies = ["Some text"]
        assert models.describe_image(fakes.openai, config, b"not an image", "p.pdf", 1) == "Some text"

    def test_chat_json_handles_bad_output(self, fakes, config):
        fakes.openai.replies = ["not json", "[1, 2]", '{"found": true}']
        assert models.chat_json(fakes.openai, config, "s", "u") == {}
        assert models.chat_json(fakes.openai, config, "s", "u") == {}
        assert models.chat_json(fakes.openai, config, "s", "u") == {"found": True}
        assert fakes.openai.chat_calls[0]["response_format"] == {"type": "json_object"}

    def test_temperature_can_be_omitted(self, fakes):
        fakes.openai.replies = ["ok"]
        models.chat_text(fakes.openai, make_settings(azure_chat_temperature=""), "s", "u")
        assert "temperature" not in fakes.openai.chat_calls[0]


# --- search index ---
class TestSearchIndex:
    def test_index_definition(self, fakes, config):
        search_index.ensure_index(fakes.search_indexes, config)
        definition = fakes.search_indexes.indexes[0]
        assert definition["name"] == "document-chunks"
        vector = next(field for field in definition["fields"] if field["name"] == "content_vector")
        assert vector["dimensions"] == 1536 and vector["retrievable"] is False
        assert definition["semantic"]["defaultConfiguration"] == "default"

    def test_upload_failure_is_raised(self, fakes):
        fakes.search.reject = {"a"}
        with pytest.raises(RuntimeError, match="rejected 1"):
            search_index.upload_chunks(fakes.search, [{"id": "a", "document_id": "d"}])

    def test_delete_keeps_current_chunks_and_escapes_ids(self, fakes):
        search_index.upload_chunks(fakes.search, [
            {"id": "1", "document_id": "o'neil"}, {"id": "2", "document_id": "o'neil"},
            {"id": "3", "document_id": "other"},
        ])
        assert search_index.delete_document_chunks(fakes.search, "o'neil", keep_ids=frozenset({"1"})) == 1
        assert sorted(fakes.search.documents) == ["1", "3"]
        assert fakes.search.last_query["filter"] == "document_id eq 'o''neil'"

    def test_hybrid_search_sorts_by_reranker_score(self, fakes, config):
        fakes.search.hits = [
            {"id": "a", "@search.reranker_score": 1.0, "@search.score": 0.1},
            {"id": "b", "@search.reranker_score": None},
            {"id": "c", "@search.reranker_score": 3.2},
        ]
        hits = search_index.hybrid_search(fakes.search, config, "q", [0.1])
        assert [hit["id"] for hit in hits] == ["c", "a", "b"]
        query = fakes.search.last_query
        assert query["query_type"] == "semantic" and query["top"] == 20
        vector_query = query["vector_queries"][0]
        assert (vector_query["fields"] if isinstance(vector_query, dict) else vector_query.fields) == "content_vector"


# --- store ---
class TestStore:
    def test_conversations_are_per_user_and_drop_ui_flags(self, fakes):
        container = fakes.cosmos_conversations
        store.save_conversation(container, "u1", {"id": "c1", "updatedAt": 1,
                                                  "messages": [{"id": 1, "text": "hi", "animate": True}]})
        store.save_conversation(container, "u1", {"id": "c2", "updatedAt": 2, "messages": []})
        store.save_conversation(container, "u2", {"id": "c3", "updatedAt": 3, "messages": []})
        listed = store.list_conversations(container, "u1")
        assert [item["id"] for item in listed] == ["c2", "c1"]
        assert listed[1]["messages"] == [{"id": 1, "text": "hi"}] and "userId" not in listed[1]
        assert store.get_conversation(container, "u2", "c1") is None
        assert store.delete(container, "c1", "u1") and not store.delete(container, "c1", "u1")

    def test_other_errors_are_raised(self):
        class Broken:
            def read_item(self, **_):
                raise RuntimeError("boom")

            def delete_item(self, **_):
                raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            store.read(Broken(), "a", "a")
        with pytest.raises(RuntimeError):
            store.delete(Broken(), "a", "a")

    def test_update_missing_job_is_ignored(self, fakes):
        store.update_job(fakes.cosmos_jobs, "nope", "error", 0, "x")
        assert fakes.cosmos_jobs.items == {}

    def test_public_and_not_found(self):
        assert store.public(None) is None
        assert store.is_not_found(NotFound()) and not store.is_not_found(RuntimeError())

    def test_read_only_url(self, fakes, monkeypatch):
        captured = {}

        def fake_sas(account, container, blob, key, start, expiry, filename):
            captured.update(account=account, key=key, minutes=(expiry - start).total_seconds() / 60)
            return "sig=abc"

        monkeypatch.setattr(store, "generate_sas", fake_sas)
        url = store.read_only_url(fakes.blob_service, "documents", "d1/abc-My File.pdf", "My File.pdf")
        assert url == "https://teststorage.blob.core.windows.net/documents/d1/abc-My%20File.pdf?sig=abc"
        assert captured == {"account": "teststorage", "key": "delegation-key", "minutes": 15}


# --- indexing ---
def upload(clients, filename="policy.pdf", data=b"%PDF-1", job_id="job-1"):
    return indexing.start_upload(clients, job_id, filename, data, "application/pdf")


def indexing_clients(figure_replies=("A flowchart: submit, then manager approves.", "DECORATIVE")):
    from tests.azure_fakes import FakeDocumentIntelligence

    clients = make_clients(document_intelligence=FakeDocumentIntelligence(
        layout_result(), {"2.1": png(), "2.2": png()}))
    clients.openai.replies = list(figure_replies)
    return clients


class TestIndexing:
    def test_upload_then_index_pdf_with_images(self, config):
        clients = indexing_clients()
        outcome = upload(clients)
        assert outcome["status_code"] == 202
        assert len(clients.queue.messages) == 1

        indexing.handle_message(clients, config, clients.queue.messages[0])
        assert clients.queue.messages == []

        job = store.read(clients.cosmos_jobs, "job-1", "job-1")
        document_id = indexing.document_id_for("policy.pdf")
        assert job["status"] == "complete" and job["document_id"] == document_id

        chunks = sorted(clients.search.documents.values(), key=lambda chunk: chunk["chunk_index"])
        assert [chunk["content_type"] for chunk in chunks] == ["text", "text", "image"]
        annual = chunks[0]
        assert annual["section_number"] == "1" and annual["section_title"] == "Annual leave"
        assert "| 5+ years | 25 |" in annual["content"] and annual["page_number"] == 1
        image = chunks[2]
        assert image["page_number"] == 2 and image["content"].startswith("Figure 1: Approval flow\n")
        assert image["image_blob"] in clients.images_container.blobs
        assert "Image on page 2: A flowchart" in image["section_content"]
        assert all(chunk["content_vector"] for chunk in chunks)
        # Only the useful image should be stored - the decorative one gets dropped.
        assert len(clients.images_container.blobs) == 1

        document = store.read(clients.cosmos_documents, document_id, document_id)
        assert document["chunk_count"] == 3 and document["image_count"] == 1
        assert document["index_version"] == indexing.AZURE_INDEX_VERSION
        assert document["metadata"]["title"] == "Leave Policy"

    def test_same_file_again_is_not_reindexed(self, config):
        clients = indexing_clients()
        upload(clients)
        indexing.handle_message(clients, config, clients.queue.messages[0])
        outcome = upload(clients, job_id="job-2")
        assert outcome["status_code"] == 200 and outcome["body"]["document_id"]
        assert clients.queue.messages == []
        assert store.read(clients.cosmos_jobs, "job-2", "job-2")["status"] == "complete"

    def test_new_version_replaces_old_chunks_and_files(self, config):
        clients = indexing_clients()
        upload(clients)
        indexing.handle_message(clients, config, clients.queue.messages[0])
        first = store.read(clients.cosmos_documents, indexing.document_id_for("policy.pdf"),
                           indexing.document_id_for("policy.pdf"))

        clients.document_intelligence.result = {"paragraphs": [
            {"content": "Leave Policy", "spans": [{"offset": 0, "length": 5}]},
            {"content": "Short new policy.", "spans": [{"offset": 9, "length": 5}]}]}
        upload(clients, data=b"%PDF-2", job_id="job-2")
        indexing.handle_message(clients, config, clients.queue.messages[0])

        assert len(clients.search.documents) == 1
        assert len(clients.documents_container.blobs) == 1
        assert clients.images_container.blobs == {}
        second = store.read(clients.cosmos_documents, first["id"], first["id"])
        assert second["content_hash"] != first["content_hash"]

    def test_unreadable_and_empty_documents(self, config):
        clients = make_clients()
        indexing.start_upload(clients, "j1", "bad.txt", b"\xff\xfe\xfa", "text/plain")
        indexing.process_job(clients, config, "j1")
        assert "Could not read 'bad.txt'" in store.read(clients.cosmos_jobs, "j1", "j1")["message"]

        indexing.start_upload(clients, "j2", "empty.txt", b"   ", "text/plain")
        indexing.process_job(clients, config, "j2")
        assert store.read(clients.cosmos_jobs, "j2", "j2")["error"] == "No readable text found"

        indexing.start_upload(clients, "j3", "markers.pdf", b"%PDF", "application/pdf")
        clients.document_intelligence.result = {"figures": [{"id": "1.1"}]}
        indexing.process_job(clients, make_settings(azure_describe_images=False), "j3")
        assert store.read(clients.cosmos_jobs, "j3", "j3")["error"] == "No chunks produced"

        indexing.process_job(clients, config, "missing")  # no such job, so nothing should happen

    def test_local_extractor_skips_document_intelligence(self, monkeypatch):
        clients = indexing_clients()
        monkeypatch.setattr(extraction, "extract_text",
                            lambda name, data: "[PAGE 3]\n1. Annual leave\nEmployees receive 20 days.")
        upload(clients)
        indexing.handle_message(clients, make_settings(azure_extractor="local"), clients.queue.messages[0])

        assert clients.document_intelligence.calls == []
        assert store.read(clients.cosmos_jobs, "job-1", "job-1")["status"] == "complete"
        chunks = list(clients.search.documents.values())
        assert [chunk["content_type"] for chunk in chunks] == ["text"]
        assert chunks[0]["section_title"] == "Annual leave" and chunks[0]["page_number"] == 3
        assert clients.images_container.blobs == {}

    def test_local_extractor_reports_corrupt_pdf(self):
        clients = make_clients()
        indexing.start_upload(clients, "j1", "broken.pdf", b"%PDF-not-really", "application/pdf")
        indexing.process_job(clients, make_settings(azure_extractor="local"), "j1")
        job = store.read(clients.cosmos_jobs, "j1", "j1")
        assert job["status"] == "error" and "Could not read 'broken.pdf'" in job["message"]

    def test_image_description_failure_keeps_indexing(self, config):
        clients = indexing_clients(figure_replies=(RuntimeError("rate limited"), "DECORATIVE"))
        upload(clients)
        indexing.handle_message(clients, config, clients.queue.messages[0])
        assert store.read(clients.cosmos_jobs, "job-1", "job-1")["status"] == "complete"
        assert clients.images_container.blobs == {}

    def test_failures_are_retried_then_reported(self, config, monkeypatch):
        clients = make_clients()
        indexing.start_upload(clients, "j1", "a.txt", b"Hello there.", "text/plain")
        monkeypatch.setattr(indexing, "process_job", lambda *a: (_ for _ in ()).throw(RuntimeError("down")))

        message = next(clients.queue.receive_messages())
        indexing.handle_message(clients, config, message)
        assert clients.queue.messages and store.read(clients.cosmos_jobs, "j1", "j1")["status"] == "queued"

        message.dequeue_count = indexing.MAX_ATTEMPTS
        indexing.handle_message(clients, config, message)
        job = store.read(clients.cosmos_jobs, "j1", "j1")
        assert clients.queue.messages == [] and job["status"] == "error" and job["error"] == "down"

    def test_malformed_message_is_dropped(self, config):
        clients = make_clients()
        clients.queue.send_message("not json")
        indexing.handle_message(clients, config, clients.queue.messages[0])
        assert clients.queue.messages == []

    def test_worker_loop(self, config, monkeypatch):
        clients = make_clients()
        stop = threading.Event()
        handled = []
        monkeypatch.setattr(indexing, "handle_message", lambda c, s, message: handled.append(message))
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                stop.set()

        monkeypatch.setattr(stop, "wait", wait)
        clients.queue.send_message(json.dumps({"job_id": "j"}))
        receive = clients.queue.receive_messages
        calls = iter([lambda **k: receive(**k), lambda **k: (_ for _ in ()).throw(RuntimeError("net")),
                      lambda **k: iter([])])
        monkeypatch.setattr(clients.queue, "receive_messages", lambda **k: next(calls)(**k))
        indexing.run_worker(clients, config, stop)
        assert len(handled) == 1 and waits == [indexing.IDLE_WAIT_SECONDS * 5, indexing.IDLE_WAIT_SECONDS]

    def test_outdated_documents_are_queued(self, fakes):
        fakes.cosmos_documents.upsert_item({"id": "d1", "filename": "a.pdf", "blob_name": "d1/a.pdf",
                                            "content_hash": "h", "index_version": 0})
        fakes.cosmos_documents.upsert_item({"id": "d2", "filename": "b.pdf", "blob_name": "d2/b.pdf",
                                            "content_hash": "h", "index_version": indexing.AZURE_INDEX_VERSION})
        assert indexing.queue_outdated_documents(fakes, lambda: "new-job") == 1
        assert json.loads(fakes.queue.messages[0].content) == {"job_id": "new-job"}

    def test_delete_document(self, config):
        clients = indexing_clients()
        upload(clients)
        indexing.handle_message(clients, config, clients.queue.messages[0])
        document_id = indexing.document_id_for("policy.pdf")
        assert indexing.delete_document(clients, document_id)["filename"] == "policy.pdf"
        assert clients.search.documents == {} and clients.documents_container.blobs == {}
        assert clients.images_container.blobs == {}
        assert indexing.delete_document(clients, document_id) is None

    def test_build_chunks_skips_undescribed_figures(self):
        extracted = ExtractedDocument("1. Scope\nApplies to all.\n[FIGURE x]\n[FIGURE y]",
                                      {"x": Figure(id="x", page=1, description="Chart of totals")})
        chunks = indexing.build_chunks("d", "a.pdf", extracted, 1000, 100)
        assert [chunk["content_type"] for chunk in chunks] == ["text", "image"]
        assert chunks[1]["content"] == "Chart of totals" and chunks[1]["image_blob"] is None
        assert indexing.embedding_text(chunks[0]) == "Scope\nApplies to all."


# --- answers ---
def hit(section_index, score=3.0, **extra):
    return {
        "id": f"d1-{section_index}", "document_id": "d1", "filename": "leave.pdf",
        "chunk_index": section_index, "content_type": "text", "content": f"chunk {section_index}",
        "section_index": section_index, "section_number": str(section_index + 1),
        "section_title": f"Title {section_index}", "part_title": None, "page_number": 2,
        "section_content": f"Section {section_index} text", "image_blob": None,
        "@search.reranker_score": score, **extra,
    }


class TestAnswers:
    def test_not_found_without_relevant_sections(self, fakes, config):
        fakes.search.hits = [hit(0, score=0.4)]
        assert answer.answer_question(fakes, config, "parking?") == {
            "results": [], "message": NOT_FOUND_MESSAGE}
        assert fakes.openai.chat_calls == []

    def test_model_says_not_found(self, fakes, config):
        fakes.search.hits = [hit(0)]
        fakes.openai.replies = [{"found": False, "answers": []}]
        assert answer.answer_question(fakes, config, "q")["results"] == []

    def test_answer_maps_to_cited_sections(self, fakes, config):
        fakes.search.hits = [hit(0), hit(0, score=2.5), hit(1, score=2.0, part_title="HR",
                                                          content_type="image", content="Chart: 25 days")]
        fakes.openai.replies = [{"found": True, "answers": [
            {"source": "[S2]", "answer": "You get up to 25 days § per year.", "highlight": "up to 25 days"},
            {"source": "S2", "answer": "duplicate"},
            {"source": "S9", "answer": "out of range"},
            {"source": "S1", "answer": "Approval needed.", "highlight": "not in answer"},
            "junk",
        ]}]
        response = answer.answer_question(fakes, config, "How many days?")
        assert [result["section_title"] for result in response["results"]] == ["Title 1", "Title 0"]
        first = response["results"][0]
        assert first["excerpt"] == "You get up to 25 days  per year."
        assert first["highlight"] == "up to 25 days" and first["page_number"] == 2
        assert first["chunk_id"] == "d1-1" and first["content_type"] == "image"
        assert response["results"][1]["highlight"] is None
        prompt = fakes.openai.chat_calls[0]["messages"][1]["content"]
        assert "[S2] leave.pdf — HR › 2. Title 1 (page 2)" in prompt and "Chart: 25 days" in prompt

    def test_answers_are_capped(self, fakes):
        fakes.search.hits = [hit(0), hit(1)]
        fakes.openai.replies = [{"found": True, "answers": [
            {"source": "S1", "answer": "a"}, {"source": "S2", "answer": "b"}]}]
        response = answer.answer_question(fakes, make_settings(azure_answer_max_sections=1), "q")
        assert len(response["results"]) == 1

    def test_unusable_answers_mean_not_found(self, fakes, config):
        fakes.search.hits = [hit(0)]
        fakes.openai.replies = [{"found": True, "answers": [{"source": "S1", "answer": ""}]}]
        assert answer.answer_question(fakes, config, "q")["results"] == []
        fakes.openai.replies = [{"found": True, "answers": "S1"}]
        assert answer.answer_question(fakes, config, "q")["results"] == []

    def test_follow_up_is_rewritten_with_history(self, fakes, config):
        fakes.search.hits = [hit(0)]
        fakes.openai.replies = ["How many days of sick leave do part-time staff get?",
                                {"found": True, "answers": [{"source": "S1", "answer": "Five."}]}]
        conversation = {"messages": [
            {"role": "user", "text": "How many sick days?"},
            {"role": "assistant", "text": "Five days."},
            {"role": "notice", "text": "file uploaded"},
            {"role": "user", "text": "and part-time?"},
        ]}
        response = answer.answer_question(fakes, config, "and part-time?", conversation)
        assert response["standalone_question"].startswith("How many days of sick leave")
        rewrite_input = fakes.openai.chat_calls[0]["messages"][1]["content"]
        assert "assistant: Five days." in rewrite_input and "notice" not in rewrite_input
        assert rewrite_input.count("and part-time?") == 1

    def test_history_disabled(self, fakes):
        assert answer.standalone_question(fakes, make_settings(azure_history_turns=0), "q",
                                          {"messages": [{"role": "user", "text": "x"}]}) == "q"


# --- API ---
@pytest.fixture
def client(monkeypatch):
    clients = indexing_clients()
    monkeypatch.setitem(api._state, "clients", clients)
    monkeypatch.setattr(api.settings, "azure_chat_deployment", "chat")
    monkeypatch.setattr(api.settings, "azure_extractor", "document_intelligence")
    test_client = TestClient(api.app)
    test_client.fakes = clients
    return test_client


class TestApi:
    def test_config_and_health(self, client, monkeypatch):
        assert client.get("/api/config").json() == {"platform": "azure", "auth": {"enabled": False}}
        assert client.get("/healthz").json() == {"status": "ok"}
        for name, value in dict(platform="azure", auth_enabled=True, auth_tenant_id="t",
                                auth_api_client_id="api", auth_spa_client_id="spa").items():
            monkeypatch.setattr(api.settings, name, value)
        assert client.get("/api/config").json()["auth"] == {
            "enabled": True, "tenantId": "t", "clientId": "spa", "scope": "api://api/access_as_user"}

    def test_starting_backend_returns_503(self, client, monkeypatch):
        monkeypatch.setitem(api._state, "clients", None)
        response = client.get("/api/documents")
        assert response.status_code == 503 and "starting" in response.json()["error"]

    def test_upload_validation(self, client, monkeypatch):
        assert client.post("/api/documents/upload", files={"file": ("a.exe", b"x")}).status_code == 415
        assert client.post("/api/documents/upload", files={"file": ("a.txt", b"")}).status_code == 400
        monkeypatch.setattr(api.settings, "max_file_size", 2)
        assert client.post("/api/documents/upload", files={"file": ("a.txt", b"abc")}).status_code == 413

    def test_upload_index_list_search_open_delete(self, client, monkeypatch):
        response = client.post("/api/documents/upload",
                               files={"file": ("policy.pdf", b"%PDF", "application/pdf")})
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        fakes = client.fakes
        indexing.handle_message(fakes, api.settings, fakes.queue.messages[0])

        status = client.get(f"/api/documents/status/{job_id}").json()
        assert status["status"] == "complete" and "_etag" not in status
        assert client.get("/api/documents/status/bad id!").status_code == 404

        documents = client.get("/api/documents").json()["documents"]
        assert documents[0]["filename"] == "policy.pdf" and documents[0]["chunk_count"] == 3
        document_id = documents[0]["id"]

        fakes.search.hits = [hit(0, document_id=document_id, filename="policy.pdf")]
        fakes.openai.reply = lambda messages: {"found": True, "answers": [{"source": "S1", "answer": "20 days."}]}
        result = client.get("/api/documents/search", params={"q": "annual leave?"}).json()
        assert result["results"][0]["excerpt"] == "20 days."
        assert client.get("/api/documents/search", params={"q": " "}).status_code == 400

        monkeypatch.setattr(store, "generate_sas", lambda *args: "sig=1")
        monkeypatch.setattr(api.settings, "azure_storage_documents_container", "documents")
        opened = client.post(f"/api/documents/{document_id}/open").json()
        assert opened["url"].endswith("?sig=1") and "/documents/" in opened["url"]
        by_name = client.post("/api/documents/old-id/open", params={"filename": "policy.pdf"})
        assert by_name.status_code == 200
        missing = client.post("/api/documents/old-id/open", params={"filename": "gone.pdf"})
        assert missing.status_code == 404 and "gone.pdf no longer exists" in missing.json()["error"]

        assert client.delete(f"/api/documents/{document_id}").json()["message"] == "policy.pdf deleted successfully."
        assert client.delete(f"/api/documents/{document_id}").status_code == 404

    def test_search_uses_conversation_and_reports_failures(self, client):
        fakes = client.fakes
        store.save_conversation(fakes.cosmos_conversations, "anonymous", {
            "id": "c1", "messages": [{"role": "user", "text": "sick leave?"},
                                     {"role": "assistant", "text": "Five days."}]})
        fakes.search.hits = [hit(0)]
        fakes.openai.replies = ["Part-time sick leave?", {"found": True, "answers": [{"source": "S1", "answer": "Pro rata."}]}]
        result = client.get("/api/documents/search", params={"q": "part-time?", "conversation_id": "c1"}).json()
        assert result["standalone_question"] == "Part-time sick leave?"

        fakes.openai.replies = [RuntimeError("model down")]
        response = client.get("/api/documents/search", params={"q": "x"})
        assert response.status_code == 502

    def test_conversations_crud(self, client):
        body = {"title": "Leave", "createdAt": 1, "updatedAt": 2,
                "messages": [{"id": 1, "role": "user", "text": "hi", "animate": True}]}
        assert client.put("/api/conversations/c1", json=body).json() == {"id": "c1"}
        assert client.put("/api/conversations/bad%23id", json=body).status_code == 400
        assert client.put("/api/conversations/c2", json={"title": "x"}).status_code == 400
        conversations = client.get("/api/conversations").json()["conversations"]
        assert conversations == [{"id": "c1", "title": "Leave", "createdAt": 1, "updatedAt": 2,
                                  "messages": [{"id": 1, "role": "user", "text": "hi"}]}]
        assert client.delete("/api/conversations/c1").json() == {"id": "c1"}
        assert client.delete("/api/conversations/bad%23id").status_code == 400
        assert client.get("/api/conversations").json()["conversations"] == []

    def test_sign_in_required(self, client, monkeypatch):
        monkeypatch.setattr(api.settings, "auth_enabled", True)
        monkeypatch.setattr(api.settings, "platform", "azure")
        response = client.get("/api/documents")
        assert response.status_code == 401 and response.json() == {
            "error": "Please sign in to use Document QnA."}

    def test_startup_and_shutdown(self, monkeypatch):
        fakes = make_clients()
        fakes.cosmos_documents.upsert_item({"id": "d", "filename": "a.pdf", "blob_name": "d/a.pdf",
                                            "content_hash": "h", "index_version": 0})
        monkeypatch.setitem(api._state, "clients", None)
        monkeypatch.setattr(api, "build_clients", lambda config: fakes)
        real_start_worker = api.start_worker
        started = []
        monkeypatch.setattr(api, "start_worker", started.append)
        api.startup()
        assert api._state["clients"] is fakes and started == [fakes]
        assert fakes.search_indexes.indexes and len(fakes.queue.messages) == 1

        fakes.cosmos_documents.query_items = lambda **_: (_ for _ in ()).throw(RuntimeError("cosmos"))
        api.startup()  # the re-index check failing shouldn't stop the app from starting

        monkeypatch.setattr(indexing, "run_worker", lambda clients, config, stop: stop.wait(5))
        real_start_worker(fakes)
        api.shutdown()
        api._state["worker"].join(timeout=2)
        assert not api._state["worker"].is_alive()


# --- auth ---
class TestAuth:
    @pytest.fixture
    def keys(self):
        pytest.importorskip("jwt")
        from cryptography.hazmat.primitives.asymmetric import rsa

        return rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def token(self, key, **claims):
        import jwt

        payload = {"aud": "api://api-id", "iss": "https://login.microsoftonline.com/tenant/v2.0",
                   "scp": "access_as_user", "oid": "user-1", "exp": 4102444800, **claims}
        return jwt.encode(payload, key, algorithm="RS256")

    def validator(self, key, monkeypatch):
        validator = auth.TokenValidator(make_settings(auth_tenant_id="tenant", auth_api_client_id="api-id"))
        monkeypatch.setattr(validator, "signing_key", lambda token: key.public_key())
        return validator

    def test_valid_token(self, keys, monkeypatch):
        assert self.validator(keys, monkeypatch).user_id(self.token(keys)) == "user-1"

    @pytest.mark.parametrize("claims, status", [
        ({"aud": "someone-else"}, 401),
        ({"iss": "https://evil.example/"}, 401),
        ({"exp": 1}, 401),
        ({"scp": "other"}, 403),
        ({"oid": None, "sub": None}, 401),
    ])
    def test_invalid_tokens(self, keys, monkeypatch, claims, status):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as error:
            self.validator(keys, monkeypatch).user_id(self.token(keys, **claims))
        assert error.value.status_code == status

    def test_current_user(self, keys, monkeypatch):
        request = SimpleNamespace(headers={})
        assert auth.current_user(request) == "anonymous"
        monkeypatch.setattr(auth.settings, "platform", "azure")
        monkeypatch.setattr(auth.settings, "auth_enabled", True)
        validator = self.validator(keys, monkeypatch)
        monkeypatch.setattr(auth, "validator", lambda: validator)
        request = SimpleNamespace(headers={"authorization": f"Bearer {self.token(keys)}"})
        assert auth.current_user(request) == "user-1"
        assert auth.bearer_token(SimpleNamespace(headers={"authorization": "Basic x"})) is None
