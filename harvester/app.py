"""HTTP service for the local single-user literature workbench."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
from threading import Event, Lock
from typing import Annotated, Literal
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from . import export, library, research, research_model, research_pdf, settings, sources
from .catalog import assemble, identifier, identity
from .engine import REQUEST_BUDGET, run_search, run_years, view
from .planner import merge_queries, plan, planner_status
from .research_state import ResearchState, classified_works, public_view
from .store import Store

Mode = Literal["live"]
Topic = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
Year = Annotated[int, Field(ge=1900, le=datetime.now().year)]
Target = Annotated[int, Field(ge=1, le=REQUEST_BUDGET * sources.PAGE_SIZE)]
PlanID = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
STATIC = Path(__file__).parent / "static"
REVALIDATE = {"Cache-Control": "no-cache"}


class WorkbenchStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers.update(REVALIDATE)
        return response


class PlanInput(BaseModel):
    topic: Topic
    mode: Mode = "live"
    start_year: Year | None = None
    end_year: Year | None = None
    target: Target | None = None


class RunInput(PlanInput):
    start_year: Year
    end_year: Year
    target: Target = 20
    queries: list[Topic] = Field(default_factory=list, max_length=3)
    strategy: Literal["adaptive", "fixed"] = "adaptive"
    plan_id: PlanID | None = None


class ResearchInput(BaseModel):
    request: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=3000)]
    mode: Literal["normal", "plan"] = "normal"
    enabled_sources: settings.SourceSelection | None = None


class RevisionInput(BaseModel):
    revision: Annotated[int, Field(ge=1)]


class EditResearchPlan(RevisionInput):
    plan: research_model.ResearchPlan


class ContinueEvidence(BaseModel):
    source_urls: list[Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)]] = Field(
        default_factory=list, max_length=4
    )


class LibraryChange(BaseModel):
    provider: library.Provider
    status: library.PendingStatus


def library_item_view(run_id: str, work_id: str | None, item: dict) -> dict:
    version_id = item["version_id"]
    return {
        **item,
        "work_id": work_id,
        "download_url": (f"/api/runs/{run_id}/versions/{version_id}/library/pdf"
                         if item["status"] == "imported" else None),
    }


def create_app(directory: Path | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = Store(directory or Path(os.getenv("HARVESTER_DATA_DIR", "data")))
        app.state.store.recover()
        app.state.stopping = Event()
        app.state.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="harvester")
        try:
            yield
        finally:
            app.state.stopping.set()
            app.state.executor.shutdown(wait=True, cancel_futures=True)
            from . import cnki

            cnki.close()

    app = FastAPI(title="Literature Harvester", lifespan=lifespan)
    cnki_pdf_lock = Lock()
    # A shared revision in the path applies to the entry script and its relative imports.
    asset_hash = sha256()
    for asset in sorted(STATIC.iterdir()):
        if asset.suffix in {".js", ".css"}:
            asset_hash.update(asset.name.encode())
            asset_hash.update(asset.read_bytes())
    asset_url = f"/static/{asset_hash.hexdigest()[:16]}"
    app.mount(asset_url, WorkbenchStaticFiles(directory=STATIC), name="workbench-assets")
    app.mount("/static", WorkbenchStaticFiles(directory=STATIC), name="static")

    def workbench_page(name: str):
        html = (STATIC / name).read_text(encoding="utf-8")
        return HTMLResponse(html.replace('"/static/', f'"{asset_url}/'), headers=REVALIDATE)

    def get(run_id: str, *, include_research: bool = False):
        try:
            return app.state.store.inspect(run_id, include_research=include_research)
        except KeyError as exc:
            raise HTTPException(404, "未找到该采集任务") from exc

    def grouped(data: tuple):
        run, _, records, stored_pdfs = data[:4]
        if run.get("workflow") == "research":
            return run, classified_works(ResearchState(*data))
        return run, assemble(records, stored_pdfs, run_years(run))

    def research_state(run_id: str):
        try:
            return ResearchState(*app.state.store.inspect_research(run_id))
        except KeyError as exc:
            raise HTTPException(404, "未找到该研究任务") from exc

    def run_snapshot(run_id: str):
        data = get(run_id, include_research=True)
        if data[0].get("workflow") == "research":
            return public_view(ResearchState(*data))
        return view(*data)

    def schedule(run_id: str, worker):
        app.state.executor.submit(worker, app.state.store, run_id, app.state.stopping)

    def preferences():
        return app.state.store.settings(settings.defaults())

    def config_view(revision: int, values: dict) -> dict:
        planning = planner_status()
        configured = planning["provider"] == "deepseek"
        if configured:
            planning = {**planning, "model": values["deepseek_model"]}
        return {"revision": revision, "settings": values, "sources": settings.SOURCES,
                "model_configured": configured, "planning": planning, **settings.openalex_credential_status()}

    def launch_research(request: str, interaction_mode: str, enabled_sources: list[settings.SourceName] | None):
        _, values = preferences()
        selected = enabled_sources if enabled_sources is not None else values["enabled_sources"]
        request_budget = research.REQUESTS_PER_SOURCE * len(selected)
        config = {"workflow": "research", "request": request, "topic": request,
                  "interaction_mode": interaction_mode, "mode": "live",
                  "enabled_sources": selected, "request_budget_per_source": research.REQUESTS_PER_SOURCE,
                  "verify_bibliography": True,
                  "model": values["deepseek_model"], "request_budget": request_budget,
                  "model_budget": research.model_budget(request_budget), "pdf_budget": None,
                  "publisher_budget": research.PUBLISHER_BUDGET}
        if enabled_sources is not None:
            config["search_all_selected_sources"] = True
        run_id = app.state.store.create(config)
        schedule(run_id, research.run_research)
        return run_snapshot(run_id)

    def version_for(run_id: str, version_id: str):
        run, works = grouped(get(run_id, include_research=True))
        for work in works:
            for version in work["versions"]:
                if version["id"] == version_id:
                    return run, work["id"], version
        raise HTTPException(404, "未找到该论文版本")

    def plan_context(request: PlanInput) -> dict:
        if request.start_year is not None and request.end_year is not None and request.end_year < request.start_year:
            raise HTTPException(422, "结束年份须大于等于起始年份")
        return {
            "topic": request.topic, "mode": request.mode, "start_year": request.start_year,
            "end_year": request.end_year, "target": request.target,
        }

    @app.get("/", include_in_schema=False)
    def index():
        return workbench_page("index.html")

    @app.get("/settings", include_in_schema=False)
    def settings_page():
        return workbench_page("settings.html")

    @app.get("/api/config")
    def config():
        return config_view(*preferences())

    @app.put("/api/config")
    def update_config(update: settings.SettingsChange):
        values = update.model_dump(exclude={"revision"})
        revision = app.state.store.save_settings(update.revision, values)
        if revision is None:
            raise HTTPException(409, "设置已更新，请重新加载后再保存")
        return config_view(revision, values)

    @app.put("/api/config/openalex-key")
    async def update_openalex_key(request: Request):
        try:
            local = request.url.hostname in {"localhost", "127.0.0.1", "::1", "testserver"}
        except ValueError:
            local = False
        if not local:
            raise HTTPException(403, "请在本机工作台配置 OpenAlex 密钥。")
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(415, "请用 JSON 提交 OpenAlex 密钥。")
        try:
            payload = await request.json()
        except ValueError:
            raise HTTPException(422, "请输入 OpenAlex API 密钥。") from None
        if not isinstance(payload, dict) or payload.keys() != {"key"}:
            raise HTTPException(422, "请输入 OpenAlex API 密钥。")
        try:
            await run_in_threadpool(settings.save_openalex_key, payload["key"])
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        except settings.OpenAlexKeychainError as error:
            raise HTTPException(503, str(error)) from None
        return await run_in_threadpool(settings.openalex_credential_status)

    @app.post("/api/plan")
    def build_query(request: PlanInput):
        context = plan_context(request)
        return app.state.store.create_plan(context, plan(**context))

    @app.get("/api/runs")
    def runs():
        fields = ("id", "topic", "status", "mode", "created_at", "workflow", "interaction_mode")
        return {"runs": [{field: run[field] for field in fields if field in run}
                         for run in app.state.store.list_runs() if run["mode"] != "demo"]}

    @app.post("/api/research", status_code=202)
    def start_research(request: ResearchInput):
        return launch_research(request.request, request.mode, request.enabled_sources)

    @app.post("/api/cnki/session")
    def open_cnki_session(request: Request):
        from . import cnki

        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            raise HTTPException(403, "请从本机工作台打开知网会话。")
        try:
            session = cnki.open_session()
        except sources.SourceError as exc:
            raise HTTPException(503, str(exc)) from exc
        messages = {
            "active": "知网检索页已显示中国人民大学。请让专用 Chrome 留在后台，然后返回工作台继续。",
            "cnki_login": "已打开专用 Chrome。请按页面提示完成机构认证。",
            "cnki_unconfirmed": "已打开专用 Chrome。请核对知网检索页是否显示中国人民大学，有登录提示时再认证。",
            "cnki_verification": "已打开专用 Chrome。请按知网页面的提示完成安全验证。",
        }
        return {**session, "message": messages[session["status"]]}

    @app.put("/api/research/{run_id}/plan")
    def edit_research_plan(run_id: str, update: EditResearchPlan):
        state = research_state(run_id)
        try:
            payload = research.identify_plan(update.plan, settings.run_sources(state.run))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not app.state.store.save_research_plan(run_id, update.revision, payload):
            raise HTTPException(409, "计划已更新或任务已开始，请重新读取当前版本")
        return public_view(research_state(run_id))

    @app.post("/api/research/{run_id}/start", status_code=202)
    def confirm_research(run_id: str, update: RevisionInput):
        research_state(run_id)
        if not app.state.store.confirm_research_plan(run_id, update.revision):
            raise HTTPException(409, "计划已更新或任务已开始，请重新读取当前版本")
        schedule(run_id, research.run_research)
        return run_snapshot(run_id)

    @app.post("/api/runs", status_code=202)
    def start(request: RunInput):
        context = plan_context(request)
        if request.plan_id:
            saved = app.state.store.read_plan(request.plan_id)
            if not saved or any(value is not None and value != context[field]
                                for field, value in saved[0].items()):
                raise HTTPException(409, "需求或采集范围已变更，请重新拆解需求")
            brief = saved[1]
        else:
            brief = plan(**context)
        config = request.model_dump(exclude={"plan_id"})
        config["queries"] = merge_queries(request.queries) or brief["queries"]
        config["planning"] = {**brief, "queries": config["queries"]}
        config["request_budget"] = REQUEST_BUDGET
        run_id = app.state.store.create(config)
        app.state.executor.submit(run_search, app.state.store, run_id, app.state.stopping)
        return view(*get(run_id))

    @app.get("/api/runs/{run_id}")
    def snapshot(run_id: str):
        return run_snapshot(run_id)

    @app.post("/api/runs/{run_id}/resume", status_code=202)
    def resume(run_id: str):
        run, *_ = get(run_id)
        if run["status"] != "interrupted" or not app.state.store.transition(run_id, "interrupted", "queued"):
            raise HTTPException(409, "只有中断的采集任务可以恢复")
        schedule(run_id, research.run_research if run.get("workflow") == "research" else run_search)
        return run_snapshot(run_id)

    @app.post("/api/research/{run_id}/continue-evidence", status_code=202)
    def continue_evidence(run_id: str, update: ContinueEvidence | None = None):
        state = research_state(run_id)
        if state.run["status"] != "partial" or not state.rounds:
            raise HTTPException(409, "只有已有部分结果的研究任务可以继续核读")
        references = []
        for url in dict.fromkeys(update.source_urls if update else []):
            try:
                record = research_pdf.opaj_record(url)
            except ValueError as error:
                raise HTTPException(422, str(error)) from error
            except (OSError, httpx.HTTPError, httpx.InvalidURL) as error:
                raise HTTPException(502, "期刊平台暂时无法访问，请稍后重试") from error
            references.append((record, identifier("ver", identity(record))))
        if not app.state.store.continue_evidence(run_id, references, research.PUBLISHER_BUDGET, 16,
                                                 expected_round=state.rounds[-1]["id"]):
            raise HTTPException(409, "任务状态已变化，或需补充新的期刊出处后再核读")
        schedule(run_id, research.run_research)
        return run_snapshot(run_id)

    @app.get("/api/runs/{run_id}/works/{work_id}")
    def work_detail(run_id: str, work_id: str):
        _, works = grouped(get(run_id, include_research=True))
        for work in works:
            if work["id"] == work_id:
                return {
                    "work": {key: value for key, value in work.items() if key != "versions"},
                    "versions": [{**version, "cnki_url": library.cnki_detail_url(version)}
                                 for version in work["versions"]],
                }
        raise HTTPException(404, "未找到该作品")

    @app.get("/api/runs/{run_id}/library")
    def list_library(run_id: str):
        try:
            items = app.state.store.library_items(run_id)
        except KeyError as exc:
            raise HTTPException(404, "未找到该采集任务") from exc
        if not items:
            return {"items": []}
        _, works = grouped(get(run_id, include_research=True))
        work_ids = {version["id"]: work["id"] for work in works for version in work["versions"]}
        return {"items": [library_item_view(run_id, work_ids.get(item["version_id"]), item) for item in items]}

    def save_library_item(run_id: str, work_id: str, version: dict, provider: library.Provider, status: str,
                          attachment: dict | None = None, content: bytes | None = None, *, replace: bool = True):
        details = {
            "version_id": version["id"], "title": version.get("title") or "", "doi": version.get("doi") or "",
            "provider": provider, "status": status, "filename": None, "sha256": None, "page_count": None,
            **(attachment or {}),
        }
        item = app.state.store.save_library_item(run_id, details, content, replace=replace)
        if item is None:
            raise HTTPException(409, "此版本已导入 PDF，请刷新待取清单。")
        return library_item_view(run_id, work_id, item)

    @app.put("/api/runs/{run_id}/versions/{version_id}/library")
    def update_library(run_id: str, version_id: str, update: LibraryChange):
        _, work_id, version = version_for(run_id, version_id)
        return save_library_item(run_id, work_id, version, update.provider, update.status)

    @app.post("/api/runs/{run_id}/versions/{version_id}/library/cnki-pdf")
    def acquire_cnki_pdf(run_id: str, version_id: str, request: Request):
        from . import cnki

        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            raise HTTPException(403, detail={"message": "请从本机工作台发起知网下载。"})
        run, work_id, version = version_for(run_id, version_id)
        record = library.cnki_record(version)
        if run["mode"] != "live" or not record or not record.get("title"):
            raise HTTPException(422, detail={"message": "此版本没有知网题录，无法通过人大知网获取。"})
        if not cnki_pdf_lock.acquire(blocking=False):
            raise HTTPException(409, detail={"message": "正在获取一篇知网 PDF，请等本次操作完成。"})
        try:
            saved = next((item for item in app.state.store.library_items(run_id)
                          if item["version_id"] == version_id and item["status"] == "imported"), None)
            if saved:
                return library_item_view(run_id, work_id, saved)
            try:
                content, filename = cnki.download_pdf(record)
            except sources.SourceError as exc:
                detail = {"message": str(exc)}
                if exc.interaction:
                    detail["interaction"] = exc.interaction
                    status = "needs_login" if exc.interaction in {"cnki_login", "cnki_unconfirmed"} else "pending"
                    app.state.store.save_library_item(run_id, {
                        "version_id": version_id, "title": version["title"], "doi": version.get("doi") or "",
                        "provider": "cnki", "status": status, "filename": None, "sha256": None, "page_count": None,
                    })
                raise HTTPException(409 if exc.interaction else 404, detail=detail) from exc
            if len(content) > library.MAX_PDF_BYTES:
                raise HTTPException(413, detail={"message": "知网 PDF 超过本地附件 25 MiB 上限。"})
            try:
                attachment = library.attachment_info(content, filename)
            except ValueError as exc:
                raise HTTPException(422, detail={"message": str(exc)}) from exc
            return save_library_item(run_id, work_id, version, "cnki", "imported", attachment, content, replace=False)
        finally:
            cnki_pdf_lock.release()

    @app.post("/api/runs/{run_id}/versions/{version_id}/library/pdf")
    async def import_library_pdf(run_id: str, version_id: str, provider: library.Provider, request: Request,
                                 filename: Annotated[str, Query(max_length=512)] = ""):
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/pdf":
            raise HTTPException(415, "请选择 PDF 文件。")
        _, work_id, version = await run_in_threadpool(version_for, run_id, version_id)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > library.MAX_PDF_BYTES:
                raise HTTPException(413, "PDF 文件大小上限为 25 MiB。")
            raw.extend(chunk)
        content = bytes(raw)
        try:
            attachment = await run_in_threadpool(library.attachment_info, content, filename)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return await run_in_threadpool(save_library_item, run_id, work_id, version, provider,
                                       "imported", attachment, content)

    @app.get("/api/runs/{run_id}/versions/{version_id}/library/pdf")
    def library_pdf_file(run_id: str, version_id: str, view: bool = True):
        saved = app.state.store.library_pdf(run_id, version_id)
        if saved is None:
            raise HTTPException(404, "未找到该版本的馆藏 PDF 附件。")
        filename, content = saved
        disposition = "inline" if view else "attachment"
        return Response(content, media_type="application/pdf",
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                                 "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(filename, safe='')}"})

    @app.get("/api/runs/{run_id}/versions/{version_id}/library/excerpts")
    def library_excerpts(run_id: str, version_id: str, response: Response,
                         pages: Annotated[list[int] | None, Query(max_length=4)] = None):
        _, _, version = version_for(run_id, version_id)
        response.headers["Cache-Control"] = "no-store"
        return research_pdf.inspect_library_pdf(app.state.store, run_id, version, pages=pages)

    @app.post("/api/runs/{run_id}/versions/{version_id}/pdf")
    def download(run_id: str, version_id: str, fallback: bool = False):
        run, _, version = version_for(run_id, version_id)
        fetcher = None
        if run.get("workflow") == "research" and run["mode"] == "demo":
            from . import research_demo

            fetcher = research_demo.fetch_pdf
        email = preferences()[1]["contact_email"]
        cached = research_pdf.cache_pdf(app.state.store, run_id, version, mode=run["mode"], fetcher=fetcher,
                                        email=email)
        if not fallback or run["mode"] != "live" or cached.get("download_url") or cached.get("direct_pdf_url"):
            return cached

        link = research_pdf.resolve_pdf_link(app.state.store, run_id, version, mode=run["mode"], email=email)
        return {**cached, "source": version.get("url") or link["source"], "direct_pdf_url": link["direct_pdf_url"],
                "direct_pdf_version": link["version"], "direct_pdf_license": link["license"],
                "lookup_detail": link["detail"]}

    @app.post("/api/runs/{run_id}/versions/{version_id}/pdf-link")
    def source_pdf_link(run_id: str, version_id: str):
        run, _, version = version_for(run_id, version_id)
        return research_pdf.resolve_pdf_link(app.state.store, run_id, version, mode=run["mode"],
                                             email=preferences()[1]["contact_email"])

    @app.get("/api/runs/{run_id}/versions/{version_id}/pdf")
    def pdf_file(run_id: str, version_id: str, view: bool = False):
        _, _, version = version_for(run_id, version_id)
        destination = research_pdf.pdf_path(app.state.store, run_id, version_id)
        if (version.get("pdf") or {}).get("status") != "downloaded" or not destination.is_file():
            raise HTTPException(404, "未找到已缓存的 PDF")
        return FileResponse(destination, media_type="application/pdf", filename=f"{version_id}.pdf",
                            content_disposition_type="inline" if view else "attachment")

    @app.get("/api/runs/{run_id}/export/{format}")
    def export_run(run_id: str, format: Literal["bibtex", "jsonl"], candidates: bool = False):
        data = get(run_id, include_research=True)
        run, works = grouped(data)
        if run.get("workflow") == "research":
            state = ResearchState(*data)
            if (state.plan or {}).get("deliverable") and not candidates:
                final = state.latest.get("final_result")
                if final is None:
                    raise HTTPException(409, "最终榜单尚未生成")
                by_id = {work["id"]: work for work in works}
                works = []
                for item in final["items"]:
                    work = by_id[item["work_id"]]
                    versions = sorted(work["versions"], key=lambda version: version["id"] != item["version_id"])
                    selected = {key: versions[0].get(key) for key in
                                ("title", "authors", "venue", "doi", "abstract", "kind", "year", "citation_date",
                                 "bibliographic_verification", "publication_dates")}
                    works.append({**work, **selected, "preferred_version_id": versions[0]["id"],
                                  "versions": versions, "ranking": item})
            elif not candidates:
                works = [work for work in works if work["screening_status"] == "included"]
                if format == "bibtex":
                    for work in works:
                        work["versions"] = [version for version in work["versions"]
                                            if version["screening_status"] == "included"]
        if format == "bibtex":
            content, extension = export.bibtex(works, demo=run["mode"] == "demo"), "bib"
        else:
            content, extension = export.jsonl(run, works), "jsonl"
        prefix = "demo" if run["mode"] == "demo" else "literature"
        return Response(content, media_type="text/plain",
                        headers={"Content-Disposition": f'attachment; filename="{prefix}-{run_id[:8]}.{extension}"'})

    return app


app = create_app()
