"""
Painel de atendimento (FastAPI + templates Jinja2, sem framework de frontend).

Processo próprio (cobrax-painel.service, 127.0.0.1:8001), separado do webhook
da Meta: um problema aqui não derruba o recebimento de mensagens.

Fluxo das telas: formulário HTML → POST → redirect 303 → GET. O JavaScript
(static/painel.js) só atualiza a lista e a conversa a cada poucos segundos
pelas rotas /partials/*.

Segurança (ver também deploy/Caddyfile):
  - login Google + authorize() (domínio, e-mail verificado, painel_users);
    a usuária é reconferida a CADA requisição (desativar corta na hora);
  - sessão em cookie assinado __Host-, Secure, HttpOnly, SameSite=Lax, 8 h;
    a sessão é zerada no login (sem fixação de sessão);
  - todo POST exige token CSRF (campo "csrf" ou cabeçalho X-CSRF-Token);
  - CSP sem inline, X-Frame-Options, no-store; sem /docs nem /openapi.json;
  - nada de texto de mensagem, telefone ou e-mail de cliente no log.

Execução local (com .env de teste):
    uv run uvicorn src.painel.app:app --port 8001
"""
import datetime
import logging
import secrets
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from pathlib import Path
from urllib.parse import urlencode

from fastapi import BackgroundTasks, Depends, FastAPI, Form, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from src.domain.models import ConversationStatus, OutboxStatus, PainelUser
from src.painel.auth import AccessDenied, GoogleIdentityProvider, IdentityError, IdentityProvider, authorize
from src.painel.config import PainelConfig
from src.repositories import painel_audit, painel_users
from src.repositories.migrations import ensure_schema_current
from src.services import conversations as svc


logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
SESSION_COOKIE = "__Host-cobrax_painel"

TABS: dict[str, str] = {
    ConversationStatus.OPEN: "Em andamento",
    ConversationStatus.ON_HOLD: "Em espera",
    ConversationStatus.CLOSED: "Encerradas",
}

OUT_STATUS_LABELS: dict[str, str] = {
    OutboxStatus.PENDING: "na fila",
    OutboxStatus.SENDING: "enviando",
    OutboxStatus.SENT: "✓ enviada",
    OutboxStatus.DELIVERED: "✓✓ entregue",
    OutboxStatus.READ: "✓✓ lida",
    OutboxStatus.FAILED: "⚠ falhou",
}

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
)

SenderFactory = Callable[[], AbstractContextManager]   # () → context manager que entrega um OutboxSender


class LoginRequired(Exception):
    def __init__(self, partial: bool):
        self.partial = partial


class CsrfFailed(Exception):
    pass


class NotFound(Exception):
    pass


def create_painel_app(
    config: PainelConfig,
    engine: Engine,
    *,
    provider: IdentityProvider | None = None,
    sender_factory: SenderFactory | None = None,
    clock: Callable[[], datetime.datetime] = datetime.datetime.now,
    check_schema: bool = False,
) -> FastAPI:
    """Monta o painel. Tudo que fala com o mundo externo entra por parâmetro (testes)."""
    config.validate()
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    provider = provider or GoogleIdentityProvider(
        config.google_client_id, config.google_client_secret, config.allowed_domain
    )
    sender_factory = sender_factory or _cloud_sender_factory
    templates = _templates(clock)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if check_schema:
            ensure_schema_current(engine)
        yield

    app = FastAPI(title="Cobrax — painel", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    # ── Middlewares ───────────────────────────────────────────────────────────
    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"     # páginas têm dados pessoais
        return response

    # Adicionado depois = roda antes: a sessão já existe quando as rotas rodam
    app.add_middleware(
        SessionMiddleware,
        secret_key=config.session_secret,
        session_cookie=SESSION_COOKIE,
        max_age=int(config.session_max_age.total_seconds()),
        same_site="lax",
        https_only=True,
        path="/",
    )
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")

    # ── Erros ─────────────────────────────────────────────────────────────────
    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        if exc.partial:
            return JSONResponse({"detail": "login"}, status_code=401)
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(CsrfFailed)
    async def _csrf_failed(request: Request, exc: CsrfFailed):
        logger.warning("[Painel] POST recusado: token CSRF ausente ou inválido.")
        return HTMLResponse("Requisição recusada (CSRF). Recarregue a página.", status_code=403)

    @app.exception_handler(NotFound)
    async def _not_found(request: Request, exc: NotFound):
        return HTMLResponse("Conversa não encontrada.", status_code=404)

    # ── Dependências ──────────────────────────────────────────────────────────
    def get_db() -> Iterator[Session]:
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    def _current_user(request: Request, db: Session, *, partial: bool) -> PainelUser:
        email = request.session.get("user")
        user = painel_users.get_active(db, email) if email else None
        if user is None:
            request.session.clear()
            raise LoginRequired(partial)
        return user

    def page_user(request: Request, db: Session = Depends(get_db)) -> PainelUser:
        return _current_user(request, db, partial=False)

    def partial_user(request: Request, db: Session = Depends(get_db)) -> PainelUser:
        return _current_user(request, db, partial=True)

    def check_csrf(request: Request, form_token: str, header_token: str | None) -> None:
        expected = request.session.get("csrf")
        given = form_token or header_token or ""
        if not expected or not secrets.compare_digest(given, expected):
            raise CsrfFailed()

    # ── Rotas públicas ────────────────────────────────────────────────────────
    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        return templates.TemplateResponse(request, "login.html", {"message": request.session.pop("flash", None)})

    @app.get("/auth/google")
    async def auth_google(request: Request):
        return await provider.login_redirect(request, config.redirect_uri)

    @app.get("/auth/callback")
    async def auth_callback(request: Request):
        try:
            identity = await provider.fetch_identity(request)
        except IdentityError as exc:
            logger.warning(f"[Painel] Retorno do login falhou: {exc}")
            return templates.TemplateResponse(
                request, "login.html",
                {"message": "Não foi possível concluir o login. Tente novamente."}, status_code=400,
            )

        def decide() -> tuple[str | None, str | None]:
            with session_factory() as db:
                now = clock()
                try:
                    user = authorize(db, identity, config.allowed_domain)
                except AccessDenied as denied:
                    painel_audit.record(db, user_email=(identity.email or "").lower(),
                                        action=f"login_recusado:{denied.reason}", now=now)
                    db.commit()
                    return None, denied.reason
                painel_audit.record(db, user_email=user.email, action="login", now=now)
                db.commit()
                return user.email, None

        email, reason = await run_in_threadpool(decide)
        if email is None:
            logger.warning(f"[Painel] Login recusado ({reason}).")
            return templates.TemplateResponse(
                request, "login.html",
                {"message": "Acesso não autorizado. Use a conta do escritório cadastrada no painel."},
                status_code=403,
            )

        request.session.clear()                       # sessão nova a cada login
        request.session["user"] = email
        request.session["csrf"] = secrets.token_urlsafe(32)
        logger.info("[Painel] Login aceito.")
        return RedirectResponse("/", status_code=303)

    # ── Rotas autenticadas ────────────────────────────────────────────────────
    @app.post("/logout")
    def logout(request: Request, csrf: str = Form(""), x_csrf_token: str | None = Header(None),
               user: PainelUser = Depends(page_user), db: Session = Depends(get_db)):
        check_csrf(request, csrf, x_csrf_token)
        painel_audit.record(db, user_email=user.email, action="logout", now=clock())
        db.commit()
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/")
    def root(user: PainelUser = Depends(page_user)):
        return RedirectResponse("/conversas", status_code=303)

    @app.get("/conversas", response_class=HTMLResponse)
    def conversas(request: Request, aba: str = ConversationStatus.OPEN, q: str = "", nao_lidas: bool = False,
                  c: int | None = None, user: PainelUser = Depends(page_user), db: Session = Depends(get_db)):
        aba = aba if aba in TABS else ConversationStatus.OPEN
        now = clock()
        # A conversa vem ANTES da lista: abrir marca como lida, e a lista já
        # precisa mostrar isso.
        conversation = _conversation_context(db, c, now) if c is not None else {}
        if c is not None:
            db.commit()
        context = {
            "user": user,
            "csrf": request.session.get("csrf"),
            "flash": request.session.pop("flash", None),
            "tabs": TABS,
            "aba": aba,
            "q": q,
            "nao_lidas": nao_lidas,
            "selected_id": c,
            **_list_context(db, aba, q, nao_lidas, c, now),
            **conversation,
        }
        return templates.TemplateResponse(request, "conversas.html", context)

    @app.get("/partials/lista", response_class=HTMLResponse)
    def partial_lista(request: Request, aba: str = ConversationStatus.OPEN, q: str = "", nao_lidas: bool = False,
                      c: int | None = None, user: PainelUser = Depends(partial_user),
                      db: Session = Depends(get_db)):
        aba = aba if aba in TABS else ConversationStatus.OPEN
        context = {"aba": aba, "q": q, "nao_lidas": nao_lidas, "selected_id": c,
                   **_list_context(db, aba, q, nao_lidas, c, clock())}
        return templates.TemplateResponse(request, "_lista.html", context)

    @app.get("/partials/conversa/{conversation_id}", response_class=HTMLResponse)
    def partial_conversa(request: Request, conversation_id: int, user: PainelUser = Depends(partial_user),
                         db: Session = Depends(get_db)):
        context = _conversation_context(db, conversation_id, clock())
        db.commit()
        return templates.TemplateResponse(request, "_timeline.html", context)

    @app.post("/conversas/{conversation_id}/responder")
    def responder(request: Request, conversation_id: int, background: BackgroundTasks,
                  texto: str = Form(""), csrf: str = Form(""), x_csrf_token: str | None = Header(None),
                  user: PainelUser = Depends(page_user), db: Session = Depends(get_db)):
        check_csrf(request, csrf, x_csrf_token)
        try:
            msg = svc.reply(db, user_email=user.email, conversation_id=conversation_id, text=texto, now=clock())
        except svc.ConversationNotFound:
            raise NotFound()
        except (svc.WindowClosed, svc.InvalidReply) as exc:
            db.rollback()
            request.session["flash"] = str(exc)
            conv = svc.get_conversation(db, conversation_id)
            return RedirectResponse(_conversation_url(conv.status, conversation_id), status_code=303)

        db.commit()                                   # a resposta e a auditoria ficam gravadas ANTES do envio
        conv = svc.get_conversation(db, conversation_id)
        background.add_task(_send_now, session_factory, sender_factory, msg.id, clock)
        return RedirectResponse(_conversation_url(conv.status, conversation_id), status_code=303)

    @app.post("/conversas/{conversation_id}/status")
    def mudar_status(request: Request, conversation_id: int, status: str = Form(""), csrf: str = Form(""),
                     x_csrf_token: str | None = Header(None), user: PainelUser = Depends(page_user),
                     db: Session = Depends(get_db)):
        check_csrf(request, csrf, x_csrf_token)
        try:
            conv = svc.set_status(db, user_email=user.email, conversation_id=conversation_id,
                                  status=status, now=clock())
        except svc.ConversationNotFound:
            raise NotFound()
        except ValueError:
            return HTMLResponse("Status inválido.", status_code=400)
        db.commit()
        return RedirectResponse(_conversation_url(conv.status, conversation_id), status_code=303)

    # ── Montagem dos dados das telas ─────────────────────────────────────────
    def _list_context(db: Session, aba: str, q: str, nao_lidas: bool, selected: int | None,
                      now: datetime.datetime) -> dict:
        items = svc.list_conversations(db, status=aba, unread_only=nao_lidas, q=q, now=now)
        return {"conversations": items, "unread_total": sum(1 for i in items if i.unread)}

    def _conversation_context(db: Session, conversation_id: int, now: datetime.datetime) -> dict:
        try:
            conv = svc.get_conversation(db, conversation_id)
        except svc.ConversationNotFound:
            raise NotFound()
        svc.mark_read(db, conversation_id=conversation_id, now=now)
        names = {u.email: (u.name or u.email) for u in painel_users.list_all(db)}
        return {
            "conv": conv,
            "timeline": svc.timeline(db, conversation_id=conversation_id),
            "window": svc.window_status(db, conv.contact, now=now),
            "reply_margin": svc.REPLY_SAFETY_MARGIN,
            "contact": svc.contact_context(db, conv.contact),
            "user_names": names,
            "out_labels": OUT_STATUS_LABELS,
            "tabs": TABS,
        }

    return app


def _conversation_url(status: str, conversation_id: int) -> str:
    return "/conversas?" + urlencode({"aba": status, "c": conversation_id})


def _send_now(session_factory, sender_factory: SenderFactory, msg_id: int,
              clock: Callable[[], datetime.datetime]) -> None:
    """Envio imediato em segundo plano. Se falhar, o timer do outbox (30 s) tenta de novo."""
    try:
        with session_factory() as db, sender_factory() as sender:
            sender.send_now(db, msg_id, now=clock())
    except Exception:
        logger.exception(f"[Painel] Envio imediato da mensagem {msg_id} falhou; o timer do outbox tenta de novo.")


@contextmanager
def _cloud_sender_factory():
    from src.adapters.cloud_api_client import CloudAPIClient
    from src.config.settings import CLOUD_API_CONFIG
    from src.services.outbox_sender import OutboxSender

    with CloudAPIClient(
        CLOUD_API_CONFIG["access_token"],
        CLOUD_API_CONFIG["phone_number_id"],
        api_version=CLOUD_API_CONFIG["api_version"],
    ) as client:
        yield OutboxSender(client)


# ── Templates e filtros ───────────────────────────────────────────────────────

def _templates(clock: Callable[[], datetime.datetime]) -> Jinja2Templates:
    templates = Jinja2Templates(directory=BASE_DIR / "templates")   # autoescape ligado para .html
    env = templates.env
    env.filters["phone"] = format_phone
    env.filters["when"] = lambda dt: format_when(dt, clock())
    env.filters["remaining"] = lambda dt: format_remaining(dt, clock())
    return templates


def format_phone(e164: str) -> str:
    """5567912345678 → +55 67 91234-5678 (só exibição)."""
    d = "".join(ch for ch in (e164 or "") if ch.isdigit())
    if len(d) == 13 and d.startswith("55"):
        return f"+55 {d[2:4]} {d[4:9]}-{d[9:]}"
    if len(d) == 12 and d.startswith("55"):
        return f"+55 {d[2:4]} {d[4:8]}-{d[8:]}"
    return f"+{d}" if d else ""


def format_when(dt: datetime.datetime | None, now: datetime.datetime) -> str:
    if dt is None:
        return ""
    if dt.date() == now.date():
        return dt.strftime("%H:%M")
    if dt.date() == (now - datetime.timedelta(days=1)).date():
        return dt.strftime("ontem %H:%M")
    return dt.strftime("%d/%m %H:%M")


def format_remaining(until: datetime.datetime | None, now: datetime.datetime) -> str:
    if until is None or until <= now:
        return "0min"
    minutes = int((until - now).total_seconds() // 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}" if hours else f"{minutes}min"


def _build_default_app() -> FastAPI:
    from src.config.settings import PAINEL_CONFIG
    from src.repositories.database import engine

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    return create_painel_app(PAINEL_CONFIG, engine, check_schema=True)


def __getattr__(name: str):
    # `uvicorn src.painel.app:app` → monta a app real só quando pedida, para os
    # testes importarem este módulo sem .env de produção.
    if name == "app":
        return _build_default_app()
    raise AttributeError(name)
