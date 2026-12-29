"""FastAPI application factory and dependency container."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from ..config import SettingsManager
from ..db import Database
from ..llm import AssistantRegistry, LLMGateway, build_default_assistants
from ..orchestration import MCPBridge, MultiAgentRouter, WorkflowEngine
from ..rag import (
    ChromaVectorStore,
    DocumentQAAssistant,
    EmbeddingProvider,
    KnowledgeService,
    ResearchAssistant,
    SentenceTransformerEmbedder,
    TabularAssistant,
)
from ..repositories import DataStore, RetentionPolicy
from ..repositories.jobs_uploads import JobsUploadsRepository
from ..repositories.knowledge import KnowledgeRepository
from ..repositories.llm_repository import LLMRepository
from ..repositories.workflow_memory_repository import WorkflowMemoryRepository
from ..safety import (
    AnomalyMonitor,
    AuditLogService,
    DataPrivacyManager,
    PolicyEngine,
    ReversiblePIIVault,
)
from ..workflows import (
    DurableGraphRunner,
    EmailAssistantWorkflow,
    LongTermMemoryManager,
    MeetingAnalyzerWorkflow,
    PresentationCreatorWorkflow,
    WorkflowRAGClient,
)
from ..services import (
    CalendarService,
    FileService,
    HookService,
    JobService,
    NoteService,
    ProgressHub,
    TTLCache,
    TaskService,
    UploadService,
    WorkspaceSandbox,
)
from .errors import register_exception_handlers
from .handlers import build_router
from .middleware import AssistantMiddleware, SlidingWindowRateLimiter

API_VERSION = "1"


@dataclass
class AppContainer:
    settings_manager: SettingsManager
    db: Database
    store: DataStore
    sandbox: WorkspaceSandbox
    hooks: HookService
    notes: NoteService
    tasks: TaskService
    calendar: CalendarService
    files: FileService
    jobs_repo: JobsUploadsRepository
    progress: ProgressHub
    cache: TTLCache
    jobs: JobService
    uploads: UploadService
    llm_repo: LLMRepository
    gateway: LLMGateway
    assistants: AssistantRegistry
    knowledge_repo: KnowledgeRepository
    vector_store: ChromaVectorStore
    knowledge: KnowledgeService
    doc_qa: DocumentQAAssistant
    research: ResearchAssistant
    tabular: TabularAssistant
    wf_repo: WorkflowMemoryRepository
    runner: DurableGraphRunner
    meeting_analyzer: MeetingAnalyzerWorkflow
    presentation_creator: PresentationCreatorWorkflow
    email_assistant: EmailAssistantWorkflow
    memory: LongTermMemoryManager
    audit_log: AuditLogService
    policy: PolicyEngine
    pii_vault: ReversiblePIIVault
    anomaly: AnomalyMonitor
    privacy: DataPrivacyManager
    router: MultiAgentRouter
    mcp: MCPBridge
    workflow_engine: WorkflowEngine

    @classmethod
    def build(
        cls,
        settings_manager: SettingsManager,
        db: Database,
        *,
        hooks: HookService | None = None,
        max_job_concurrency: int = 2,
        model_factory=None,
        vocabulary: list[dict[str, str]] | None = None,
        embedder: EmbeddingProvider | None = None,
    ) -> "AppContainer":
        settings = settings_manager.get()
        store = DataStore(
            db,
            retention_policy=RetentionPolicy(
                soft_delete_retention_days=settings.soft_delete_retention_days,
                history_retention_days=settings.retention_days,
            ),
        )
        sandbox = WorkspaceSandbox(settings.workspace_roots)
        hook_svc = hooks or HookService(db)
        jobs_repo = JobsUploadsRepository(db)
        progress = ProgressHub()
        cache = TTLCache()
        job_svc = JobService(jobs_repo, progress, max_concurrency=max_job_concurrency)
        upload_svc = UploadService(settings.paths.uploads_dir, jobs_repo, progress)
        task_svc = TaskService(store, hooks=hook_svc)
        calendar_svc = CalendarService(store, hooks=hook_svc)
        llm_repo = LLMRepository(db)
        gateway = LLMGateway(settings_manager, llm_repo, model_factory=model_factory)
        assistants = build_default_assistants(
            gateway,
            store,
            settings_manager,
            calendar_svc,
            task_svc,
            vocabulary=vocabulary,
        )
        knowledge_repo = KnowledgeRepository(db)
        active_embedder = embedder or SentenceTransformerEmbedder()
        vector_store = ChromaVectorStore(settings.paths.vector_store_dir, active_embedder)
        knowledge = KnowledgeService(knowledge_repo, vector_store, sandbox)

        async def _knowledge_index_handler(payload, ctx):
            return await knowledge.index_folder(
                str(payload.get("folder_path", ".")),
                group_name=str(payload.get("group_name", "Work")),
                project_name=payload.get("project_name"),
                sensitivity=str(payload.get("sensitivity", "internal")),
                progress_cb=ctx.report_progress,
                cancel_check=ctx.check_cancelled,
            )

        async def _knowledge_recover_handler(_payload, ctx):
            return await knowledge.recover_index(
                progress_cb=ctx.report_progress,
                cancel_check=ctx.check_cancelled,
            )

        job_svc.register_handler("knowledge_index", _knowledge_index_handler)
        job_svc.register_handler("knowledge_recover", _knowledge_recover_handler)
        doc_qa = DocumentQAAssistant(knowledge, gateway)
        research = ResearchAssistant(knowledge, gateway)
        tabular = TabularAssistant(sandbox)
        wf_repo = WorkflowMemoryRepository(db)
        rag_client = WorkflowRAGClient(knowledge, gateway)
        runner = DurableGraphRunner(wf_repo, progress)
        meeting_analyzer = MeetingAnalyzerWorkflow(wf_repo, task_svc)
        presentation_creator = PresentationCreatorWorkflow()
        email_assistant = EmailAssistantWorkflow(rag_client)
        memory = LongTermMemoryManager(wf_repo)
        audit_log = AuditLogService(db)
        policy = PolicyEngine(db)
        pii_vault = ReversiblePIIVault()
        anomaly = AnomalyMonitor(db)
        privacy = DataPrivacyManager(db, vector_store, pii_vault, settings.paths.backups_dir)
        router = MultiAgentRouter(db)
        plugin_dir = settings.paths.root / "plugins"
        plugin_dir.mkdir(parents=True, exist_ok=True)
        mcp = MCPBridge(WorkspaceSandbox([plugin_dir]), policy, audit_log)
        workflow_engine = WorkflowEngine(db, store)
        return cls(
            settings_manager=settings_manager,
            db=db,
            store=store,
            sandbox=sandbox,
            hooks=hook_svc,
            notes=NoteService(store),
            tasks=task_svc,
            calendar=calendar_svc,
            files=FileService(sandbox),
            jobs_repo=jobs_repo,
            progress=progress,
            cache=cache,
            jobs=job_svc,
            uploads=upload_svc,
            llm_repo=llm_repo,
            gateway=gateway,
            assistants=assistants,
            knowledge_repo=knowledge_repo,
            vector_store=vector_store,
            knowledge=knowledge,
            doc_qa=doc_qa,
            research=research,
            tabular=tabular,
            wf_repo=wf_repo,
            runner=runner,
            meeting_analyzer=meeting_analyzer,
            presentation_creator=presentation_creator,
            email_assistant=email_assistant,
            memory=memory,
            audit_log=audit_log,
            policy=policy,
            pii_vault=pii_vault,
            anomaly=anomaly,
            privacy=privacy,
            router=router,
            mcp=mcp,
            workflow_engine=workflow_engine,
        )


def create_app(container: AppContainer) -> FastAPI:
    app = FastAPI(
        title="Local Desktop Assistant API",
        version="1.0.0",
        description=(
            "Local-first HTTP API (bound to 127.0.0.1) exposing calendar, tasks, notes, "
            "sandboxed files, search, hot-reloadable settings, and local event hooks."
        ),
        docs_url="/docs",
        redoc_url="/redoc",
    )
    app.state.container = container

    # Detect optional production frontend build (Client/dist) for single-command serving
    client_dist = Path(__file__).resolve().parents[4] / "Client" / "dist"
    has_spa = (client_dist / "index.html").is_file()

    register_exception_handlers(app)
    app.add_middleware(
        AssistantMiddleware,
        settings_manager=container.settings_manager,
        api_version=API_VERSION,
        rate_limiter=SlidingWindowRateLimiter(),
        serve_spa=has_spa,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^http://(127\.0\.0\.1|localhost)(:\d+)?$",
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-API-Token",
            "Idempotency-Key",
            "X-Idempotency-Key",
            "X-Run-ID",
        ],
        expose_headers=["X-Run-ID", "X-API-Version", "Retry-After"],
    )
    app.include_router(build_router())

    if has_spa:
        assets_dir = client_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="spa-assets")
        lumi_assets_dir = client_dist / "Lumi_Assets"
        if lumi_assets_dir.is_dir():
            app.mount("/Lumi_Assets", StaticFiles(directory=str(lumi_assets_dir)), name="lumi-assets")

        index_html = client_dist / "index.html"

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str):
            # Let API/health/docs routes keep normal handling
            if full_path.startswith("api/") or full_path in {"health", "docs", "redoc", "openapi.json"}:
                from fastapi import HTTPException
                raise HTTPException(status_code=404, detail="Not found")
            candidate = (client_dist / full_path).resolve()
            if full_path and candidate.is_file() and client_dist.resolve() in candidate.parents:
                return FileResponse(str(candidate))
            return FileResponse(str(index_html))

    def custom_openapi():
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(
            title=app.title,
            version=app.version,
            description=app.description,
            routes=app.routes,
        )
        schema.setdefault("components", {}).setdefault("securitySchemes", {})["BearerAuth"] = {
            "type": "http",
            "scheme": "bearer",
            "description": "Paste your local ASSISTANT_API_TOKEN from Server/.env",
        }
        for path, path_item in schema.get("paths", {}).items():
            if path == "/health":
                continue
            for method_item in path_item.values():
                if isinstance(method_item, dict):
                    method_item.setdefault("security", [{"BearerAuth": []}])
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]
    return app
