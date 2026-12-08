"""
Especificação de acesso ao painel (src/painel/auth.py + app.py).

Regras:
  - Só entra conta Google com e-mail VERIFICADO, do domínio do escritório
    (claim `hd`, não só o final do e-mail) E cadastrada/ativa em painel_users.
  - Sessão em cookie assinado __Host-, Secure, HttpOnly, SameSite=Lax, 8 h.
  - Usuária desativada perde o acesso na próxima requisição.
  - Todo POST exige token CSRF. Logout é POST.
  - Toda tentativa de login (aceita ou recusada) vai para painel_audit.
  - Cabeçalhos de segurança e no-store em toda resposta.
"""
import pytest

from src.domain.models import PainelAudit
from src.painel.auth import AccessDenied, Identity, authorize
from src.painel.config import PainelConfig
from src.repositories import painel_users

from tests.painel.helpers import CONFIG, DOMAIN, NOW, USER, csrf_token, login


# ── Regra de autorização (sem HTTP) ───────────────────────────────────────────

class TestAuthorize:
    def ident(self, **kw) -> Identity:
        base = dict(email=USER, email_verified=True, hosted_domain=DOMAIN, name="Atendente")
        return Identity(**{**base, **kw})

    def test_usuaria_cadastrada_do_dominio_entra(self, db, allowed_user):
        assert authorize(db, self.ident(), DOMAIN).email == USER

    def test_email_com_maiusculas(self, db, allowed_user):
        assert authorize(db, self.ident(email=USER.upper()), DOMAIN).email == USER

    @pytest.mark.parametrize("kw,reason", [
        (dict(email_verified=False), "email_nao_verificado"),
        (dict(hosted_domain=None), "dominio"),                       # conta Gmail comum
        (dict(hosted_domain="outro.com.br"), "dominio"),
        (dict(email="intrusa@outro.com.br", hosted_domain=DOMAIN), "dominio"),
        (dict(email=f"nao.cadastrada@{DOMAIN}"), "nao_cadastrada"),
    ])
    def test_recusas(self, db, allowed_user, kw, reason):
        with pytest.raises(AccessDenied) as exc:
            authorize(db, self.ident(**kw), DOMAIN)
        assert exc.value.reason == reason

    def test_usuaria_desativada(self, db, allowed_user):
        painel_users.deactivate(db, USER)
        db.commit()
        with pytest.raises(AccessDenied) as exc:
            authorize(db, self.ident(), DOMAIN)
        assert exc.value.reason == "nao_cadastrada"


# ── Configuração ──────────────────────────────────────────────────────────────

def test_config_incompleta_nao_sobe():
    with pytest.raises(ValueError, match="GOOGLE_CLIENT_SECRET"):
        PainelConfig(google_client_id="x", google_client_secret="", session_secret="s" * 48,
                     base_url="https://p.exemplo.com.br").validate()


def test_segredo_de_sessao_curto_nao_sobe():
    with pytest.raises(ValueError, match="PAINEL_SESSION_SECRET"):
        PainelConfig(google_client_id="x", google_client_secret="y", session_secret="curto",
                     base_url="https://p.exemplo.com.br").validate()


def test_base_url_precisa_ser_https():
    with pytest.raises(ValueError, match="PAINEL_BASE_URL"):
        PainelConfig(google_client_id="x", google_client_secret="y", session_secret="s" * 48,
                     base_url="http://p.exemplo.com.br").validate()


# ── HTTP ──────────────────────────────────────────────────────────────────────

def test_health_sem_login(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_sem_login_vai_para_a_tela_de_login(client):
    r = client.get("/conversas")
    assert r.status_code == 303
    assert r.headers["location"] == "/login"


def test_parcial_sem_login_responde_401(client):
    assert client.get("/partials/lista").status_code == 401


def test_tela_de_login_tem_botao_google(client):
    r = client.get("/login")
    assert r.status_code == 200
    assert 'href="/auth/google"' in r.text


def test_login_aceito_cria_sessao_e_audita(client, db, allowed_user):
    login(client)
    assert client.get("/conversas").status_code == 200
    audit = db.query(PainelAudit).filter(PainelAudit.action == "login").one()
    assert audit.user_email == USER


def test_cookie_de_sessao_e_protegido(client, allowed_user):
    r = client.get("/auth/google")
    r = client.get(r.headers["location"])
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-cobrax_painel=")
    lowered = cookie.lower()
    assert "secure" in lowered and "httponly" in lowered and "samesite=lax" in lowered
    assert "path=/" in lowered and "domain=" not in lowered


@pytest.mark.parametrize("change,reason", [
    (dict(hosted_domain="outro.com.br"), "dominio"),
    (dict(email_verified=False), "email_nao_verificado"),
])
def test_login_recusado_responde_403_e_audita(client, db, provider, allowed_user, change, reason):
    for k, v in change.items():
        setattr(provider.identity, k, v)
    r = client.get(client.get("/auth/google").headers["location"])
    assert r.status_code == 403
    assert client.get("/conversas").status_code == 303           # sem sessão
    audit = db.query(PainelAudit).one()
    assert audit.action == f"login_recusado:{reason}"


def test_erro_no_retorno_do_google_responde_400(client, provider):
    provider.error = "state inválido"
    r = client.get("/auth/callback?code=x&state=y")
    assert r.status_code == 400
    assert "state inválido" not in r.text                        # detalhe só no log


def test_usuaria_desativada_perde_acesso_na_hora(client, db, allowed_user):
    login(client)
    painel_users.deactivate(db, USER)
    db.commit()
    r = client.get("/conversas")
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_logout_exige_post_com_csrf(client, allowed_user):
    login(client)
    assert client.get("/logout").status_code == 405
    assert client.post("/logout").status_code == 403
    r = client.post("/logout", data={"csrf": csrf_token(client)})
    assert r.status_code == 303
    assert client.get("/conversas").status_code == 303


def test_cabecalhos_de_seguranca(client, allowed_user):
    login(client)
    r = client.get("/conversas")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "no-store" in r.headers["cache-control"]


def test_sem_documentacao_automatica(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
