"""
Especificação das telas e ações do painel (src/painel/app.py).

Fluxo: formulários HTML comuns com POST → redirect (303) → GET. O JavaScript
só atualiza as partes da tela (parciais) a cada poucos segundos.

  - Aba = status da conversa (open / on_hold / closed); busca; só não lidas.
  - Abrir uma conversa marca como lida.
  - Responder: dentro da janela → outbox com sent_by e envio imediato em
    segundo plano; fora da janela → aviso na tela e nada no outbox.
  - Todo texto vindo do contato é escapado (nada de HTML/JS do cliente).
"""
import datetime

from src.domain.models import Conversation, ConversationStatus, OutboxMessage, PainelAudit

from tests.painel.helpers import CONTACT, NOW, USER, csrf_token, incoming, login


# ── Lista e conversa ──────────────────────────────────────────────────────────

def test_lista_mostra_conversas_em_andamento(client, db, allowed_user):
    incoming(db, name="Fulano de Tal", text="Preciso de ajuda")
    login(client)
    html = client.get("/conversas").text
    assert "Fulano de Tal" in html
    assert "Preciso de ajuda" in html


def test_raiz_leva_para_conversas(client, allowed_user):
    login(client)
    r = client.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/conversas"


def test_aba_em_espera(client, db, allowed_user):
    conv_id = incoming(db, name="Fulano de Tal")
    db.get(Conversation, conv_id).status = ConversationStatus.ON_HOLD
    db.commit()
    login(client)
    assert "Fulano de Tal" not in client.get("/conversas").text
    assert "Fulano de Tal" in client.get("/conversas?aba=on_hold").text


def test_aba_invalida_cai_em_andamento(client, db, allowed_user):
    incoming(db, name="Fulano de Tal")
    login(client)
    assert "Fulano de Tal" in client.get("/conversas?aba=apagadas").text


def test_busca(client, db, allowed_user):
    incoming(db, sender=CONTACT, name="Fulano de Tal")
    incoming(db, sender="5567900000002", name="Beltrano")
    login(client)
    html = client.get("/conversas?q=beltrano").text
    assert "Beltrano" in html and "Fulano de Tal" not in html


def test_abrir_conversa_marca_como_lida_e_mostra_historico(client, db, allowed_user):
    conv_id = incoming(db, text="Primeira mensagem")
    login(client)
    html = client.get(f"/conversas?c={conv_id}").text
    assert "Primeira mensagem" in html
    db.expire_all()
    assert db.get(Conversation, conv_id).read_up_to_at is not None


def test_conversa_inexistente_404(client, allowed_user):
    login(client)
    assert client.get("/conversas?c=999").status_code == 404
    assert client.get("/partials/conversa/999").status_code == 404


def test_texto_do_contato_e_escapado(client, db, allowed_user):
    conv_id = incoming(db, name="<b>Nome</b>", text="<script>alert(1)</script>")
    login(client)
    html = client.get(f"/conversas?c={conv_id}").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<b>Nome</b>" not in html


def test_parciais_para_atualizacao_automatica(client, db, allowed_user):
    conv_id = incoming(db, text="Olá")
    login(client)
    lista = client.get("/partials/lista?aba=open")
    assert lista.status_code == 200 and "Fulano de Tal" in lista.text
    assert "<html" not in lista.text
    conversa = client.get(f"/partials/conversa/{conv_id}")
    assert conversa.status_code == 200 and "Olá" in conversa.text


def test_janela_aberta_e_fechada_aparecem_na_tela(client, db, clock, allowed_user):
    conv_id = incoming(db)
    login(client)
    assert "Janela aberta" in client.get(f"/conversas?c={conv_id}").text
    clock.now = NOW + datetime.timedelta(hours=30)
    html = client.get(f"/conversas?c={conv_id}").text
    assert "Janela fechada" in html
    assert "<textarea" not in html                     # sem campo de texto livre


def test_contexto_do_contato(client, db, allowed_user):
    from src.domain.models import HearingNotice
    conv_id = incoming(db)
    db.add(HearingNotice(condo_id=1, condo_name="CONDOMINIO EXEMPLO", hearing_date=datetime.date(2026, 12, 10),
                         send_on=datetime.date(2026, 12, 3), status="queued", recipient=CONTACT,
                         recipient_name="FULANO DE TAL", recipient_source="sindico", hearings=[],
                         created_at=NOW, updated_at=NOW))
    db.commit()
    login(client)
    assert "CONDOMINIO EXEMPLO" in client.get(f"/conversas?c={conv_id}").text


# ── Responder ─────────────────────────────────────────────────────────────────

def test_responder_enfileira_e_envia_na_hora(client, db, sender, allowed_user):
    conv_id = incoming(db)
    login(client)
    r = client.post(f"/conversas/{conv_id}/responder",
                    data={"texto": "Bom dia! Vamos verificar.", "csrf": csrf_token(client)})
    assert r.status_code == 303
    assert r.headers["location"] == f"/conversas?aba=open&c={conv_id}"
    msg = db.query(OutboxMessage).one()
    assert msg.text == "Bom dia! Vamos verificar."
    assert msg.sent_by == USER
    assert sender.sent == [msg.id]                     # envio imediato em segundo plano


def test_responder_fora_da_janela_avisa_e_nao_enfileira(client, db, clock, sender, allowed_user):
    conv_id = incoming(db)
    login(client)
    token = csrf_token(client)
    clock.now = NOW + datetime.timedelta(hours=25)
    r = client.post(f"/conversas/{conv_id}/responder", data={"texto": "Oi", "csrf": token})
    assert r.status_code == 303
    assert db.query(OutboxMessage).count() == 0
    assert sender.sent == []
    assert "Janela de 24 h fechada" in client.get(r.headers["location"]).text   # aviso (uma vez)


def test_responder_texto_vazio_avisa(client, db, allowed_user):
    conv_id = incoming(db)
    login(client)
    r = client.post(f"/conversas/{conv_id}/responder", data={"texto": "   ", "csrf": csrf_token(client)})
    assert db.query(OutboxMessage).count() == 0
    assert "Mensagem vazia" in client.get(r.headers["location"]).text


def test_responder_sem_csrf_ou_com_csrf_errado(client, db, allowed_user):
    conv_id = incoming(db)
    login(client)
    assert client.post(f"/conversas/{conv_id}/responder", data={"texto": "Oi"}).status_code == 403
    assert client.post(f"/conversas/{conv_id}/responder",
                       data={"texto": "Oi", "csrf": "forjado"}).status_code == 403
    assert db.query(OutboxMessage).count() == 0


def test_csrf_pelo_cabecalho_tambem_vale(client, db, allowed_user):
    conv_id = incoming(db)
    login(client)
    r = client.post(f"/conversas/{conv_id}/responder", data={"texto": "Oi"},
                    headers={"X-CSRF-Token": csrf_token(client)})
    assert r.status_code == 303
    assert db.query(OutboxMessage).count() == 1


def test_responder_sem_login(client, db):
    conv_id = incoming(db)
    r = client.post(f"/conversas/{conv_id}/responder", data={"texto": "Oi", "csrf": "x"})
    assert r.status_code in (303, 401, 403)
    assert db.query(OutboxMessage).count() == 0


def test_resposta_aparece_no_historico_com_autor(client, db, allowed_user):
    conv_id = incoming(db)
    login(client)
    client.post(f"/conversas/{conv_id}/responder", data={"texto": "Retorno do escritório",
                                                          "csrf": csrf_token(client)})
    html = client.get(f"/partials/conversa/{conv_id}").text
    assert "Retorno do escritório" in html
    assert "Atendente" in html or USER in html


# ── Status ────────────────────────────────────────────────────────────────────

def test_encerrar_e_reabrir(client, db, allowed_user):
    conv_id = incoming(db)
    login(client)
    token = csrf_token(client)
    r = client.post(f"/conversas/{conv_id}/status", data={"status": "closed", "csrf": token})
    assert r.status_code == 303
    db.expire_all()
    assert db.get(Conversation, conv_id).status == ConversationStatus.CLOSED
    client.post(f"/conversas/{conv_id}/status", data={"status": "open", "csrf": token})
    db.expire_all()
    assert db.get(Conversation, conv_id).status == ConversationStatus.OPEN
    actions = [a.action for a in db.query(PainelAudit).order_by(PainelAudit.id)]
    assert "status:closed" in actions and "status:open" in actions


def test_status_invalido_400(client, db, allowed_user):
    conv_id = incoming(db)
    login(client)
    r = client.post(f"/conversas/{conv_id}/status", data={"status": "apagada", "csrf": csrf_token(client)})
    assert r.status_code == 400


# ── Assets ────────────────────────────────────────────────────────────────────

def test_css_e_js_servidos_localmente(client):
    assert client.get("/static/painel.css").status_code == 200
    js = client.get("/static/painel.js")
    assert js.status_code == 200
    assert "eval(" not in js.text and "new Function" not in js.text


# ── Achados do teste manual no navegador ──────────────────────────────────────

def test_abrir_conversa_ja_mostra_como_lida_na_lista(client, db, allowed_user):
    """A lista era montada antes de marcar como lida: o ponto azul continuava."""
    conv_id = incoming(db)
    login(client)
    html = client.get(f"/conversas?c={conv_id}").text
    assert 'class="selected unread"' not in html
    assert 'class="selected "' in html


def test_parcial_informa_o_estado_da_janela(client, db, clock, allowed_user):
    """O JS recarrega a página quando a janela muda (ex: contato escreveu e reabriu)."""
    conv_id = incoming(db)
    login(client)
    assert 'data-window-open="1"' in client.get(f"/partials/conversa/{conv_id}").text
    clock.now = NOW + datetime.timedelta(hours=30)
    assert 'data-window-open="0"' in client.get(f"/partials/conversa/{conv_id}").text
