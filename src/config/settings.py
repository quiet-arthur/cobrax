import os
from dotenv import load_dotenv

load_dotenv()

# ====== ALMAH URLS ====== 

ENDPOINTS = {
    "login": "/index.aspx",
    "access": "/novo_acesso.aspx",
    "units_export": "/CND/UnidadeCondominioWS.asmx/Exportar",
    "units_bils_export": "/FIN/ContasAReceberWS.asmx/GerarRelatorioInadimplenciaCondominioXLS",
}

# ======================

# ====== ADMS CONFIG =====

ADMS_CONFIG = {
    "alpha": {
        "url": "https://alphaassessoriams.almahcondos.com.br",
        "ids_ambiente": {
            "id_empresa": 154,
            "id_usuario": 341,
            "id_estabelecimento": 1,
            "id_perfil_de_uso": 1,
        },
        "user_login": "LOGIN_USER",
        "user_password": "ALPHA_PASSWORD"
    },

    "expresso": {
        "url": "https://expressoadmapp.almahcondos.com.br",
        "ids_ambiente": {
            "id_empresa": 143,
            "id_usuario": 6,
            "id_estabelecimento": 1,
            "id_perfil_de_uso": 1,
        },
        "user_login": "LOGIN_USER",
        "user_password": "EXPRESSO_PASSWORD"
    }
}

# ======================

# ====== CREDENTIAL HELPERS ======

def get_adm_credentials(adm: str) -> dict[str, str]:
    """
    Resolve as credenciais de uma administradora a partir das variáveis de ambiente.

    Args:
        adm: Chave da administradora (ex: "alpha", "expresso").

    Returns:
        Dict com chaves 'user' e 'password' resolvidas do .env.

    Raises:
        ValueError: Se a administradora não existir em ADMS_CONFIG.
    """
    if adm not in ADMS_CONFIG:
        raise ValueError(f"Administradora '{adm}' não encontrada nas configurações")

    config = ADMS_CONFIG[adm]
    return {
        "user": os.getenv(config["user_login"], ""),
        "password": os.getenv(config["user_password"], ""),
    }

# ======================

# ====== EVOLUTION API ======

EVOLUTION_CONFIG = {
    "base_url": os.getenv("EVOLUTION_API_URL", "http://localhost:8080"),
    "api_key":  os.getenv("EVOLUTION_API_KEY", ""),
    "instance": os.getenv("EVOLUTION_INSTANCE", "wpp_ps"),
}

# ===========================

# ====== WHATSAPP CLOUD API (Meta oficial) ======
# Token: usuário de sistema do Business Manager (não usar token temporário de 24h).

CLOUD_API_CONFIG = {
    "access_token":    os.getenv("WHATSAPP_ACCESS_TOKEN", ""),
    "phone_number_id": os.getenv("WHATSAPP_PHONE_NUMBER_ID", ""),
    "api_version":     os.getenv("WHATSAPP_API_VERSION", "v23.0"),
    # Webhook: App Secret (Painel do app → Configurações → Básico) assina cada POST
    # da Meta; o verify token é uma senha qualquer, a mesma cadastrada na Meta.
    "app_secret":      os.getenv("WHATSAPP_APP_SECRET", ""),
    "verify_token":    os.getenv("WHATSAPP_VERIFY_TOKEN", ""),
}

# ===========================
# ====== PAINEL DE ATENDIMENTO ======
# Cliente OAuth do Google Cloud (tipo "Aplicativo da Web", consentimento Interno),
# redirect: <PAINEL_BASE_URL>/auth/callback. PAINEL_SESSION_SECRET assina o cookie
# de sessão (gerar com secrets.token_urlsafe(48); trocar derruba todas as sessões).
from src.painel.config import PainelConfig  # noqa: E402

PAINEL_CONFIG = PainelConfig(
    google_client_id=os.getenv("GOOGLE_CLIENT_ID", ""),
    google_client_secret=os.getenv("GOOGLE_CLIENT_SECRET", ""),
    session_secret=os.getenv("PAINEL_SESSION_SECRET", ""),
    base_url=os.getenv("PAINEL_BASE_URL", ""),
    allowed_domain=os.getenv("PAINEL_ALLOWED_DOMAIN", "laeltonrenato.com.br"),
)

# ===========================
# ====== EASYJUR (agenda de audiências) ======
# Token: app.easyjur.com → Minha Assinatura → Integração → Chaves de API.
# Basta acesso de LEITURA aos módulos Agenda, Processos e Pessoas.

EASYJUR_CONFIG = {
    "api_token": os.getenv("EASYJUR_API_TOKEN", ""),
    "base_url":  os.getenv("EASYJUR_API_URL", "https://api.easyjur.com/api/v1"),
}

# Destino dos avisos de audiência (falha fechada):
#   HEARINGS_TEST_RECIPIENT=<celular>  → modo de teste: TODOS os avisos vão para
#                                        esse número (tem prioridade sobre o resto)
#   HEARINGS_SEND_TO_SINDICOS=sim      → modo real: avisos vão aos síndicos
#   nenhum dos dois                    → --hearings recusa enfileirar (exit 1)
HEARINGS_CONFIG = {
    "test_recipient":   os.getenv("HEARINGS_TEST_RECIPIENT", "").strip(),
    "send_to_sindicos": os.getenv("HEARINGS_SEND_TO_SINDICOS", "").strip().lower() == "sim",
    # Write-back no EasyJur (concluir/anotar as etapas "Comunicar cliente").
    # Desligado por padrão; avisos do modo teste nunca são escritos.
    "easyjur_writeback": os.getenv("EASYJUR_WRITEBACK", "").strip().lower() == "sim",
}

# ===========================
