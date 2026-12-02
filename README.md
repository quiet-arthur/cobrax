# COBRAX 🐍

Sistema de automação para cobrança de condomínio. Realiza o scraping de dados financeiros, processa inadimplentes salva em banco de dados e enviará notificações.

## 🛠 Tech Stack (Fase 2)
- **Gerenciador:** uv
- **Scraping & API:** httpx + beautifulsoup4
- **Validação de Dados:** Pydantic
- **Banco de Dados:** SQLite + SQLAlchemy
- **Notificação:** Whatsapp - Evolution API 

## 🏗 Estrutura do Projeto (Clean Architecture)
O sistema opera segmentando domínios limpos sem atrito de infraestrutura (`src/`):
- `src/domain/`: Regras e Models (Pydantic / SQLAlchemy).
- `src/adapters/`: Interfaces (Almah APIs, Requisições).
- `src/services/`: Orquestradores das regras de negócio.
- `src/repositories/`: Classes de banco de dados e consultas.
- `tests/`: Suíte automatizada sob paradigma `pytest`.
- `scripts/`: Utilitários isolados (ex: `migrate_db.py`).
- `data/`: Persistência local ignorada no repositório (`cobrax.db`).

## 🚀 Como Rodar e Testar

1. **Instalar dependências (Padrão e Dev):**
   Certifique-se de ter o `uv` instalado.
   ```bash
   uv sync
   ```

2. **Executar a Aplicação:**
   Para simular o disparo de notificações de dívidas (sem enviar nada para os números reais), use:
   ```bash
   uv run python -m src.main --dry-run
   ```
   Para enviar as notificações de dívidas (requer confirmação explícita), use:
   ```bash
   uv run python -m src.main --notify
   ```
   Para escolher especificamente qual condomínio você quer atualizar a base interativamente e enviar notificações, use as flags combinadas:
   ```bash
   uv run python -m src.main --interactive --notify
   ```

3. **Executar Testes de Regressão e Cobertura:**
   ```bash
   uv run pytest tests/ --cov=src --cov-report=term-missing
   ```

## 📅 Avisos de audiência: modo teste → envio real

O destino dos avisos é definido **só no `.env` do servidor** (nunca no repositório), e o padrão é não enviar nada:

| `.env` | Resultado |
|---|---|
| `HEARINGS_TEST_RECIPIENT=<celular>` | **Modo teste:** todos os avisos vão para esse número; o síndico real fica anotado no aviso (`[teste] seria: ...`). Tem prioridade sobre a linha abaixo. |
| `HEARINGS_SEND_TO_SINDICOS=sim` | **Modo real:** avisos vão aos síndicos. |
| nenhum dos dois | `--hearings` não enfileira nada e sai com código 1. |

Conferir antes de qualquer envio: `.venv/bin/python -m src.main --hearings --dry-run` (mostra o modo e quem receberia).

### Ligar o envio real (e deixar rastro)

1. No servidor: em `/opt/cobrax/.env`, remover `HEARINGS_TEST_RECIPIENT` e adicionar `HEARINGS_SEND_TO_SINDICOS=sim`.
2. Rodar o `--dry-run` acima e conferir que diz "envio real aos síndicos".
3. Marcar no git o commit em produção (vale como registro de quando e em qual versão o envio real começou):
   ```bash
   git tag -a audiencias-envio-real-AAAA-MM-DD <sha-em-producao> -m "Envio de avisos aos síndicos ligado"
   git push origin audiencias-envio-real-AAAA-MM-DD
   ```

O que ficou registrado e onde consultar depois:
- **Banco:** `hearing_notices.recipient_source` é `teste` nos avisos de teste e `sindico`/`condominio` nos reais. O primeiro aviso real é o momento da troca:
  `SELECT MIN(created_at) FROM hearing_notices WHERE recipient_source != 'teste';`
- **Logs:** cada execução grava `MODO TESTE` ou `MODO REAL` no journal (`journalctl -u cobrax-hearings`).
- Avisos de teste e reais têm controle de duplicidade separado: uma audiência que só foi para o número de teste ainda é avisada ao síndico depois da troca, se a etapa "Comunicar cliente" tiver no máximo 7 dias.