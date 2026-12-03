"""
test_easyjur_client.py — Testes do EasyJurClient.

HTTP interceptado com httpx.MockTransport: nenhuma chamada sai para a API real.
"""
import json
from collections.abc import Callable

import httpx
import pytest

from src.adapters.easyjur_client import EasyJurClient, EasyJurError


BASE = "https://api.easyjur.com/api/v1"


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> tuple[EasyJurClient, list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def _record(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return handler(request)

    return EasyJurClient("tur_fake", transport=httpx.MockTransport(_record), retry_wait=0), calls


def page(data: list, page_no: int, total_pages: int) -> httpx.Response:
    return httpx.Response(200, json={
        "data": data,
        "meta": {"page": page_no, "page_size": 100, "total": 0, "total_pages": total_pages},
    })


def test_envia_token_bearer_e_filtros():
    client, calls = make_client(lambda r: page([{"id": 1}], 1, 1))

    items = client.list_agenda(tipo="AUDIENCIA", mostrar_etapas="2", status=None)

    assert items == [{"id": 1}]
    req = calls[0]
    assert req.headers["Authorization"] == "Bearer tur_fake"
    assert req.url.path == "/api/v1/agenda"
    assert req.url.params["tipo"] == "AUDIENCIA"
    assert req.url.params["mostrar_etapas"] == "2"
    assert "status" not in req.url.params          # filtro None não é enviado
    assert req.url.params["page_size"] == "100"


def test_percorre_todas_as_paginas():
    def handler(r: httpx.Request) -> httpx.Response:
        n = int(r.url.params["page"])
        return page([{"id": n}], n, 3)

    client, calls = make_client(handler)

    assert [i["id"] for i in client.list_agenda()] == [1, 2, 3]
    assert len(calls) == 3


def test_get_pessoa_404_vira_none():
    client, _ = make_client(lambda r: httpx.Response(404, json={"errors": [{"message": "Recurso não encontrado"}]}))
    assert client.get_pessoa(123) is None


def test_erro_de_autenticacao_levanta_easyjur_error():
    client, _ = make_client(lambda r: httpx.Response(401, json={"errors": [{"message": "Token inválido"}]}))
    with pytest.raises(EasyJurError) as exc:
        client.get_processo(1)
    assert exc.value.status_code == 401
    assert "Token inválido" in str(exc.value)


def test_429_tenta_de_novo_uma_vez():
    responses = iter([httpx.Response(429), httpx.Response(200, json={"data": {"id": 7}})])
    client, calls = make_client(lambda r: next(responses))

    assert client.get_processo(7) == {"id": 7}
    assert len(calls) == 2


def test_get_agenda_usa_o_id_no_caminho():
    client, calls = make_client(lambda r: httpx.Response(200, json={"data": {"id": 5, "status": "A"}}))
    assert client.get_agenda(5) == {"id": 5, "status": "A"}
    assert calls[0].url.path == "/api/v1/agenda/5"


def test_falha_de_rede_levanta_easyjur_error():
    def handler(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("sem rede")

    client, _ = make_client(handler)
    with pytest.raises(EasyJurError):
        client.get_pessoa(1)


# ── Escrita (write-back nas etapas) ──────────────────────────────────────────

def test_update_agenda_faz_put_parcial_e_devolve_o_item():
    client, calls = make_client(lambda r: httpx.Response(200, json={"data": {"id": 9, "status": "C"}}))

    result = client.update_agenda(9, status="C", resolucao="<p>ok</p>")

    assert result == {"id": 9, "status": "C"}
    assert calls[0].method == "PUT"
    assert calls[0].url.path == "/api/v1/agenda/9"
    assert json.loads(calls[0].content) == {"status": "C", "resolucao": "<p>ok</p>"}   # só o que foi passado


def test_update_agenda_ignora_campos_none():
    client, calls = make_client(lambda r: httpx.Response(200, json={"data": {"id": 9}}))
    client.update_agenda(9, status=None, resolucao="<p>nota</p>")
    assert json.loads(calls[0].content) == {"resolucao": "<p>nota</p>"}


def test_update_agenda_com_erro_levanta_easyjur_error():
    client, _ = make_client(lambda r: httpx.Response(422, json={"errors": [{"message": "campo inválido"}]}))
    with pytest.raises(EasyJurError, match="PUT /agenda/9 → HTTP 422: campo inválido") as e:
        client.update_agenda(9, status="C")
    assert e.value.status_code == 422


def test_update_agenda_429_tenta_de_novo_uma_vez():
    responses = iter([httpx.Response(429), httpx.Response(200, json={"data": {"id": 9}})])
    client, calls = make_client(lambda r: next(responses))
    client.update_agenda(9, resolucao="x")
    assert [c.method for c in calls] == ["PUT", "PUT"]
