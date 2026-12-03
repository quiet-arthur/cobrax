"""
EasyJurClient
-------------
Wrapper HTTP da API REST do EasyJur OS. Lê agenda/processos/pessoas e, para
o write-back, ESCREVE apenas em itens de agenda (status e resolução das etapas).

Documentação: https://api.easyjur.com (OpenAPI em /openapi.json)
  Base URL:     https://api.easyjur.com/api/v1
  Autenticação: header `Authorization: Bearer <token>`. O token é criado em
                app.easyjur.com → Minha Assinatura → Integração → Chaves de API
                e já identifica o escritório.

Endpoints utilizados:
  GET /agenda               → itens de agenda (etapas "Comunicar cliente"), paginado
  GET /agenda/{id}          → um item de agenda (a audiência principal)
  GET /processos/{id}       → capa do processo (número CNJ, vara, detalhes da pasta)
  GET /pessoas/{id}         → cadastro completo de uma pessoa (condomínio, síndico)
  GET /pessoas?nome=...     → busca parcial por nome (localizar o síndico)
  PUT /agenda/{id}          → edição PARCIAL de um item (só os campos enviados);
                              usado para concluir/anotar etapas "Comunicar cliente"

Limites: cota mensal de requisições + 500 req/min (acima disso → 429).
Respostas: {"data": ..., "meta": {"page", "page_size", "total", "total_pages"}}.

Este adaptador não conhece regras de negócio (o que é condomínio, quando
avisar): só traduz HTTP ↔ dicts. As regras ficam em src/services/hearings.py.
"""
import logging
import time

import httpx


logger = logging.getLogger(__name__)

DEFAULT_BASE_URL: str = "https://api.easyjur.com/api/v1"
MAX_PAGE_SIZE: int = 100
MAX_PAGES: int = 50              # trava de segurança contra paginação infinita
RETRY_429_WAIT_SECONDS: float = 5.0


class EasyJurError(Exception):
    """Falha ao consultar a API do EasyJur (rede, autenticação, 4xx/5xx)."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class EasyJurClient:
    """
    Usage:
        with EasyJurClient(token) as ej:
            audiencias = ej.list_agenda(tipo="AUDIENCIA", mostrar_etapas="2", status="A")
            processo = ej.get_processo(audiencias[0]["processo"])
    """

    def __init__(
        self,
        api_token: str,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 20.0,
        transport: httpx.BaseTransport | None = None,  # injetável nos testes (httpx.MockTransport)
        retry_wait: float = RETRY_429_WAIT_SECONDS,
    ):
        self.base_url = base_url.rstrip("/")
        self.retry_wait = retry_wait
        self._client = httpx.Client(
            timeout=timeout,
            transport=transport,
            headers={"Authorization": f"Bearer {api_token}", "Accept": "application/json"},
        )

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def close(self) -> None:
        self._client.close()

    # ── Public methods ────────────────────────────────────────────────────────

    def list_agenda(self, **filters: str | int | None) -> list[dict]:
        """Todos os itens de agenda que atendem aos filtros (percorre as páginas)."""
        return self._get_all_pages("/agenda", filters)

    def get_agenda(self, agenda_id: int) -> dict | None:
        return self._get_one(f"/agenda/{agenda_id}")

    def get_processo(self, processo_id: int) -> dict | None:
        return self._get_one(f"/processos/{processo_id}")

    def get_pessoa(self, pessoa_id: int) -> dict | None:
        return self._get_one(f"/pessoas/{pessoa_id}")

    def search_pessoas(self, nome: str) -> list[dict]:
        """Busca parcial (LIKE) por nome. Quem chama decide o que é um match exato."""
        return self._get_all_pages("/pessoas", {"nome": nome})

    def update_agenda(self, agenda_id: int, **fields: str | int | None) -> dict:
        """
        Edição parcial de um item de agenda (principal ou etapa): só os campos
        não-None são enviados. Atenção: `resolucao` é SOBRESCRITA — quem chama
        precisa concatenar ao texto atual se quiser preservá-lo.
        """
        body = {k: v for k, v in fields.items() if v is not None}
        return self._request(f"/agenda/{agenda_id}", method="PUT", json_body=body).get("data") or {}

    # ── Internals ─────────────────────────────────────────────────────────────

    def _get_one(self, path: str) -> dict | None:
        try:
            return self._request(path).get("data")
        except EasyJurError as e:
            if e.status_code == 404:
                return None
            raise

    def _get_all_pages(self, path: str, filters: dict) -> list[dict]:
        params = {k: v for k, v in filters.items() if v is not None}
        params["page_size"] = MAX_PAGE_SIZE
        items: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            params["page"] = page
            body = self._request(path, params)
            items.extend(body.get("data") or [])
            total_pages = (body.get("meta") or {}).get("total_pages") or 1
            if page >= total_pages:
                return items
        logger.warning(f"[EasyJur] {path}: limite de {MAX_PAGES} páginas atingido; resultado truncado.")
        return items

    def _request(
        self, path: str, params: dict | None = None, *, method: str = "GET", json_body: dict | None = None
    ) -> dict:
        url = f"{self.base_url}{path}"
        for attempt in (1, 2):
            try:
                resp = self._client.request(method, url, params=params, json=json_body)
            except httpx.HTTPError as e:
                raise EasyJurError(f"Falha de rede em {method} {path}: {e}") from e

            if resp.status_code == 429 and attempt == 1:
                logger.warning(f"[EasyJur] 429 em {method} {path}; aguardando {self.retry_wait}s.")
                time.sleep(self.retry_wait)
                continue
            if resp.status_code >= 400:
                raise EasyJurError(
                    f"{method} {path} → HTTP {resp.status_code}: {_error_message(resp)}",
                    status_code=resp.status_code,
                )
            try:
                return resp.json()
            except ValueError as e:
                raise EasyJurError(f"{method} {path}: resposta não é JSON") from e
        raise EasyJurError(f"{method} {path}: limite de requisições (429)", status_code=429)


def _error_message(resp: httpx.Response) -> str:
    try:
        errors = resp.json().get("errors") or []
        return "; ".join(e.get("message", "") for e in errors) or resp.text[:200]
    except ValueError:
        return resp.text[:200]
