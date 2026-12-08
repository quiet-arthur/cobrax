"""
Configuração do painel, lida do .env (ver src/config/settings.py → PAINEL_CONFIG).

Falha fechada: faltando qualquer valor, o painel NÃO sobe (validate levanta
ValueError e o systemd registra o erro).
"""
import datetime
from dataclasses import dataclass, field

MIN_SESSION_SECRET_LEN: int = 32


@dataclass(frozen=True)
class PainelConfig:
    google_client_id: str
    google_client_secret: str
    session_secret: str                  # assina o cookie de sessão
    base_url: str                        # ex: https://painel.laeltonrenato.com.br (monta o redirect do Google)
    allowed_domain: str = "laeltonrenato.com.br"
    session_max_age: datetime.timedelta = field(default=datetime.timedelta(hours=8))

    @property
    def redirect_uri(self) -> str:
        return self.base_url.rstrip("/") + "/auth/callback"

    def validate(self) -> "PainelConfig":
        missing = [name for name, value in (
            ("GOOGLE_CLIENT_ID", self.google_client_id),
            ("GOOGLE_CLIENT_SECRET", self.google_client_secret),
            ("PAINEL_SESSION_SECRET", self.session_secret),
            ("PAINEL_BASE_URL", self.base_url),
            ("PAINEL_ALLOWED_DOMAIN", self.allowed_domain),
        ) if not value]
        if missing:
            raise ValueError(f"Painel sem configuração no .env: {', '.join(missing)}")
        if len(self.session_secret) < MIN_SESSION_SECRET_LEN:
            raise ValueError(
                f"PAINEL_SESSION_SECRET curto demais (mínimo {MIN_SESSION_SECRET_LEN} caracteres). "
                "Gere com: python3 -c \"import secrets;print(secrets.token_urlsafe(48))\""
            )
        local = self.base_url.startswith("http://localhost") or self.base_url.startswith("http://127.0.0.1")
        if not (self.base_url.startswith("https://") or local):
            raise ValueError("PAINEL_BASE_URL precisa começar com https:// (exceto localhost).")
        return self
