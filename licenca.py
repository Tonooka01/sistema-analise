# -*- coding: utf-8 -*-
"""Verificação de licença NetVale (heartbeat).

Este arquivo é IGUAL nos projetos Python da NetVale. Para atualizar, edite a
cópia em licenca-netvale/ e copie para os projetos (há um script copiar.py).

Como funciona
-------------
- Existe um arquivo licenca.json no Google Drive, assinado com a chave privada
  da NetVale (Ed25519). Aqui só está embutida a chave PÚBLICA, que não permite
  forjar licenças, só conferir.
- A cada verificação o app baixa esse arquivo, confere a assinatura e olha a
  data de expiração.
- Estados:
    ok        -> válida, com folga.
    aviso     -> válida, mas perto de vencer (faltam <= DIAS_AVISO dias).
    carencia  -> venceu, mas ainda dentro da carência (<= DIAS_CARENCIA dias).
                 Continua funcionando, com aviso forte.
    bloqueado -> venceu e passou a carência. Bloqueia.
    sem_licenca-> nunca conseguiu uma licença válida (1ª vez sem internet, etc).
    desligado -> LICENCA_URL não configurada (ambiente de desenvolvimento).
- Se não conseguir baixar (internet caiu), usa a última licença válida que
  guardou em cache — por isso uma queda de rede não derruba na hora.
- Depois de bloquear, VOLTA a funcionar sozinho assim que você troca a data no
  arquivo do Drive: a próxima verificação pega a data nova.

Configuração (variáveis de ambiente / .env)
-------------------------------------------
    LICENCA_URL            link do Drive do licenca.json (obrigatório p/ ativar)
    LICENCA_CACHE          caminho do cache local (padrão: .licenca_cache.json)
    LICENCA_DIAS_AVISO     padrão 7
    LICENCA_DIAS_CARENCIA  padrão 5
    LICENCA_INTERVALO_HORAS padrão 6 (de quanto em quanto revalida em background)
    LICENCA_DESLIGAR=1     desativa a checagem (só para desenvolvimento local)
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

import requests
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

log = logging.getLogger("licenca")

# ---- Chave PÚBLICA da NetVale (só confere, não assina) ----
CHAVE_PUBLICA_B64 = "Bx0vCYDIfjfKg7kBjki96WfNjodhETMyhgcKC9thW2g="
# Precisa ser IDÊNTICO ao mesmo trecho em assinar_licenca.py e licenca.ts
VERSAO = "netvale-licenca-v1"

DIAS_AVISO = int(os.environ.get("LICENCA_DIAS_AVISO", "7"))
DIAS_CARENCIA = int(os.environ.get("LICENCA_DIAS_CARENCIA", "5"))
INTERVALO_HORAS = float(os.environ.get("LICENCA_INTERVALO_HORAS", "6"))
TIMEOUT = 15

_PUB = Ed25519PublicKey.from_public_bytes(base64.b64decode(CHAVE_PUBLICA_B64))


@dataclass
class Estado:
    status: str            # ok | aviso | carencia | bloqueado | sem_licenca | desligado
    cliente: str = ""
    expira_em: str = ""
    dias_restantes: int = 0  # negativo = dias desde que venceu
    mensagem: str = ""
    fonte: str = ""          # drive | cache | nenhuma

    @property
    def bloqueado(self) -> bool:
        return self.status in ("bloqueado", "sem_licenca")

    @property
    def avisar(self) -> bool:
        return self.status in ("aviso", "carencia")


# ---------------------------------------------------------------- utilidades

def _cache_path() -> str:
    return os.environ.get("LICENCA_CACHE") or os.path.join(os.getcwd(), ".licenca_cache.json")


def _normalizar_url(url: str) -> str:
    """Aceita link de compartilhamento do Drive e converte pra download direto."""
    url = url.strip()
    m = re.search(r"drive\.google\.com/file/d/([^/]+)", url)
    if m:
        return f"https://drive.google.com/uc?export=download&id={m.group(1)}"
    m = re.search(r"[?&]id=([^&]+)", url)
    if "drive.google.com" in url and m and "export=download" not in url:
        return f"https://drive.google.com/uc?export=download&id={m.group(1)}"
    return url


def _obter(url: str) -> dict:
    """Obtém a licença como dict. Aceita http(s)/Drive e também caminho de
    arquivo local ou file:// (útil para testar antes de subir no Drive)."""
    if url.startswith("http://") or url.startswith("https://"):
        resp = requests.get(_normalizar_url(url), timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json()
    caminho = url[7:] if url.startswith("file://") else url
    with open(caminho, "r", encoding="utf-8") as f:
        return json.load(f)


def _mensagem(cliente: str, emitido_em: str, expira_em: str) -> bytes:
    return "\n".join([VERSAO, cliente, emitido_em, expira_em]).encode("utf-8")


def _verificar_assinatura(lic: dict) -> bool:
    try:
        assinatura = base64.b64decode(lic["assinatura"])
        _PUB.verify(assinatura, _mensagem(lic["cliente"], lic["emitido_em"], lic["expira_em"]))
        return True
    except (KeyError, ValueError, InvalidSignature, TypeError):
        return False


def _ler_cache() -> dict | None:
    try:
        with open(_cache_path(), "r", encoding="utf-8") as f:
            dados = json.load(f)
        if _verificar_assinatura(dados.get("licenca", {})):
            return dados
    except (OSError, ValueError):
        pass
    return None


def _gravar_cache(lic: dict, visto_em: str) -> None:
    dados = {"licenca": lic, "verificado_em": datetime.now().isoformat(), "visto_em": visto_em}
    destino = _cache_path()
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(destino) or ".", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dados, f, ensure_ascii=False)
        os.replace(tmp, destino)
    except OSError as e:
        log.warning("Não consegui gravar cache de licença: %s", e)


def _agora_efetivo(cache: dict | None) -> datetime:
    """Protege contra relógio atrasado de propósito: nunca anda pra trás do
    maior instante já visto."""
    agora = datetime.now()
    if cache:
        try:
            visto = datetime.fromisoformat(cache.get("visto_em", ""))
            if visto > agora:
                return visto
        except ValueError:
            pass
    return agora


def _avaliar(lic: dict, agora: datetime, fonte: str) -> Estado:
    cliente = lic.get("cliente", "")
    expira_em = lic.get("expira_em", "")
    try:
        # vale até o fim do dia de expiração
        expira = datetime.strptime(expira_em, "%Y-%m-%d") + timedelta(days=1)
    except ValueError:
        return Estado("sem_licenca", mensagem="Licença com data inválida.", fonte=fonte)

    dias = (expira - agora).days
    base = f"Licença de {cliente}, expira em {expira_em}."
    if agora < expira:
        if dias <= DIAS_AVISO:
            return Estado("aviso", cliente, expira_em, dias, f"{base} Vence em {max(dias,0)} dia(s) — renove.", fonte)
        return Estado("ok", cliente, expira_em, dias, base, fonte)
    # venceu
    dias_desde = (agora - expira).days
    if dias_desde <= DIAS_CARENCIA:
        restam = DIAS_CARENCIA - dias_desde
        return Estado("carencia", cliente, expira_em, -dias_desde,
                      f"{base} VENCIDA. Carência: mais {restam} dia(s) antes de bloquear.", fonte)
    return Estado("bloqueado", cliente, expira_em, -dias_desde,
                  f"{base} VENCIDA há {dias_desde} dias — sistema bloqueado. Renove a licença.", fonte)


# ------------------------------------------------------------- API principal

def verificar_licenca() -> Estado:
    """Faz uma verificação completa (rede + cache) e devolve o Estado."""
    if os.environ.get("LICENCA_DESLIGAR") == "1":
        return Estado("desligado", mensagem="Checagem de licença desligada (LICENCA_DESLIGAR=1).")

    url = os.environ.get("LICENCA_URL", "").strip()
    if not url:
        log.warning("LICENCA_URL não configurada — checagem de licença desativada.")
        return Estado("desligado", mensagem="LICENCA_URL não configurada.")

    cache = _ler_cache()
    agora = _agora_efetivo(cache)

    # 1) tenta obter a licença (Drive/HTTP, ou arquivo local para testes)
    try:
        lic = _obter(url)
        if _verificar_assinatura(lic):
            _gravar_cache(lic, agora.isoformat())
            return _avaliar(lic, agora, "drive")
        log.warning("Licença obtida tem assinatura inválida — ignorando, usando cache.")
    except (requests.RequestException, ValueError, OSError) as e:
        log.info("Não consegui obter a licença (%s) — usando cache.", e)

    # 2) cai no cache (cobre queda de internet)
    if cache:
        return _avaliar(cache["licenca"], agora, "cache")

    return Estado("sem_licenca", fonte="nenhuma",
                  mensagem="Sem licença válida e sem internet para baixá-la. "
                           "Conecte à internet uma vez para ativar.")


# ---- Estado compartilhado para apps que rodam direto (monitor em background)

_ESTADO: Estado = Estado("desligado", mensagem="Ainda não verificado.")
_LOCK = threading.Lock()
_MONITOR_INICIADO = False


def estado_atual() -> Estado:
    with _LOCK:
        return _ESTADO


def _loop_monitor() -> None:
    global _ESTADO
    while True:
        est = verificar_licenca()
        with _LOCK:
            _ESTADO = est
        nivel = logging.WARNING if (est.bloqueado or est.avisar) else logging.INFO
        log.log(nivel, "Licença: %s — %s", est.status, est.mensagem)
        # quando bloqueado, confere mais vezes pra voltar rápido quando você
        # trocar a data no Drive
        horas = 0.5 if est.bloqueado else INTERVALO_HORAS
        time.sleep(max(60.0, horas * 3600))


def iniciar_monitor() -> Estado:
    """Faz a 1ª verificação (síncrona) e sobe um thread que revalida de tempos
    em tempos. Use em apps que ficam rodando (Flask). Devolve o 1º estado."""
    global _ESTADO, _MONITOR_INICIADO
    est = verificar_licenca()
    with _LOCK:
        _ESTADO = est
    if not _MONITOR_INICIADO and est.status != "desligado":
        _MONITOR_INICIADO = True
        t = threading.Thread(target=_loop_monitor, name="licenca-monitor", daemon=True)
        t.start()
    return est


def exigir_ou_sair(saida: int = 3) -> Estado:
    """Para scripts em lote (assistentes): confere uma vez e encerra o processo
    se estiver bloqueado. Devolve o Estado se puder continuar."""
    est = verificar_licenca()
    if est.bloqueado:
        log.error("LICENÇA BLOQUEADA — %s", est.mensagem)
        print(f"\n[LICENÇA] {est.mensagem}\n", flush=True)
        raise SystemExit(saida)
    if est.avisar:
        log.warning("LICENÇA — %s", est.mensagem)
    return est


# ------------------------------------------------------------- integração Flask

_PAGINA_BLOQUEIO = """<!doctype html><html lang="pt-br"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sistema bloqueado</title>
<style>body{{font-family:system-ui,Segoe UI,Arial,sans-serif;background:#0f172a;color:#e2e8f0;
display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
.c{{max-width:460px;padding:40px;text-align:center}}h1{{font-size:1.4rem;margin:0 0 12px}}
p{{color:#94a3b8;line-height:1.5}}</style></head><body><div class="c">
<h1>Sistema temporariamente indisponível</h1>
<p>{msg}</p><p>Entre em contato com o suporte da NetVale para regularizar.</p>
</div></body></html>"""


def proteger_flask(app) -> None:
    """Registra um before_request que bloqueia o app quando a licença vence.
    Chame uma vez em create_app(), e chame iniciar_monitor() na subida."""
    from flask import Response, request

    @app.before_request
    def _checar_licenca():  # noqa: ANN202
        est = estado_atual()
        if est.bloqueado:
            # deixa passar arquivos estáticos pra página não ficar sem estilo
            if request.path.startswith("/static/"):
                return None
            return Response(_PAGINA_BLOQUEIO.format(msg=est.mensagem), status=503,
                            mimetype="text/html")
        return None
