"""
api_server.py
Ponto de entrada da aplicação Flask.
Configuração, middleware, registro de blueprints e inicialização.
"""

import os
import threading
from datetime import datetime, timedelta
from flask import Flask, render_template, jsonify, request, redirect, url_for
from flask_cors import CORS
from flask_login import LoginManager, login_required, current_user
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

# Carrega variáveis de ambiente do .env (se existir)
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# --- Módulos locais ---
from database import get_db_connection, init_db_users
from models import User, load_user
from logger import get_logger

logger = get_logger(__name__)

# --- Blueprints originais ---
from routes_auth import auth_bp
from routes_admin import admin_bp
from routes_summary import summary_bp
from routes_filters import filters_bp
from routes_behavior import behavior_bp
from routes_comparison import comparison_bp

# --- Blueprints de análise ---
from routes_analysis_finance import finance_bp
from routes_analysis_churn import churn_bp
from routes_analysis_sales import sales_bp
from routes_analysis_tech import tech_bp

# --- Blueprints de detalhes ---
from routes_details_finance import details_finance_bp
from routes_details_tech import details_tech_bp
from routes_details_sales import details_sales_bp
from routes_details_churn import details_churn_bp

# --- Blueprint Fluxo de Caixa ---
from routes_cashflow import cashflow_bp

# --- Blueprint DRE ---
from routes_dre import dre_bp

# --- Blueprint Gestão Financeira (DRE2) ---
from routes_dre2 import dre2_bp

# --- Blueprint Crescimento Analítico ---
from routes_crescimento import crescimento_bp

# --- Blueprint ROI / Valor do Sistema ---
from routes_roi import roi_bp

# --- Blueprint Painel Executivo ---
from routes_painel import painel_bp

# --- Blueprint Sync IXC ---
from routes_ixc_sync import ixc_sync_bp, _tg_send
from routes_unm import unm_bp, user_can_unm

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = Flask(__name__)

app.secret_key = os.environ.get('FLASK_SECRET_KEY', 'sua_chave_secreta_super_segura_troque_isso_em_producao')
app.config['SESSION_COOKIE_NAME'] = 'analise_session'
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SECURE'] = False
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=12)
app.config['GET_DB_CONNECTION'] = get_db_connection

CORS(app)

# --- Rate limiting ---
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["2000 per day", "500 per hour"],
    storage_uri="memory://"
)

# --- Flask-Login ---
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'auth_bp.login'
login_manager.login_message = "Por favor, faça login para acessar."
login_manager.login_message_category = "error"
login_manager.user_loader(load_user)

# ---------------------------------------------------------------------------
# Telegram activity tracking
# ---------------------------------------------------------------------------

# Mapa rota → emoji + nome legível (GET, exceto onde indicado)
_TG_ROUTES = {
    '/':                                       '🏠 Dashboard',
    '/api/crescimento/dados':                  '📈 Crescimento',
    '/api/crescimento/mapa':                   '🗺️ Mapa de Cobertura',
    '/api/behavior/retiradas':                 '📦 Análise de Retiradas',
    '/api/behavior/predictive_churn':          '🔮 Churn Preditivo',
    '/api/behavior/qos_overview':              '📡 QoS / Qualidade de Sinal',
    '/api/behavior/financial_behavior':        '💳 Comportamento Financeiro',
    '/api/behavior/contact_list':              '📋 Lista de Contatos',
    '/api/behavior/churn_pattern':             '📉 Padrão de Cancelamentos',
    '/api/behavior/action_alerts':             '⚠️ Alertas de Ação',
    '/api/behavior/cancellation_seasonality':  '📆 Sazonalidade de Cancelamentos',
    '/api/behavior/lifecycle_risk':            '⚡ Risco de Ciclo de Vida',
    '/api/behavior/plan_risk':                 '🎯 Risco por Plano',
    '/api/behavior/payment_profile':           '💰 Perfil de Pagamento',
    '/api/behavior/signal_causes':             '🔧 Causas de Sinal',
    '/api/behavior/temporal_support':          '🕐 Suporte Temporal',
    '/api/behavior/connection_inactivity':     '🔌 Inatividade de Conexão',
    '/api/dre2/dre':                           '📊 DRE — Resultado',
    '/api/dre2/dfc':                           '💵 DFC — Fluxo de Caixa',
    '/api/dre2/cac':                           '📌 CAC',
    '/api/dre2/dre_anual':                     '📊 DRE Anual',
    '/api/ixc/start':                          '🔄 Sync Manual IXC',  # POST
}

# Deduplicação: (username, rota) → último envio; não repete dentro de 10 min
_tg_dedup: dict = {}
_TG_DEDUP_SECS = 600  # 10 minutos


def _tg_track(username: str, path: str, method: str, status: int):
    label = _TG_ROUTES.get(path)
    if not label:
        return
    if status >= 400:
        return
    # POST /api/ixc/start → só notifica em POST, todos os outros são GET
    if path == '/api/ixc/start' and method != 'POST':
        return
    if path != '/api/ixc/start' and method != 'GET':
        return

    key = (username, path)
    now = datetime.now().timestamp()
    if now - _tg_dedup.get(key, 0) < _TG_DEDUP_SECS:
        return
    _tg_dedup[key] = now

    hora = datetime.now().strftime('%H:%M')
    msg  = f"\U0001f441️ <b>{label}</b>\n\U0001f464 {username}  \U0001f550 {hora}"
    threading.Thread(
        target=_tg_send,
        args=(msg,),
        kwargs={'app': app},
        daemon=True
    ).start()


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------

@app.after_request
def log_request(response):
    if request.path.startswith('/static') or request.path.startswith('/favicon.ico'):
        return response
    if request.path.startswith('/unm/api/') and request.method == 'GET':
        return response  # consulta periódica do Bot UNM (a cada poucos segundos): não vira linha no log de acessos

    username = 'Visitante'
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    if current_user.is_authenticated:
        username = current_user.username
        try:
            conn = get_db_connection()
            conn.execute("UPDATE Users SET last_seen = ? WHERE id = ?", (timestamp, current_user.id))
            conn.commit()
            conn.close()
        except Exception:
            pass

    ip = (request.headers.get('CF-Connecting-IP')
          or (request.headers.getlist("X-Forwarded-For") or [None])[0]
          or request.remote_addr)

    try:
        conn = get_db_connection()
        conn.execute(
            "INSERT INTO AccessLogs (username, path, method, ip_address, timestamp) VALUES (?, ?, ?, ?, ?)",
            (username, request.path, request.method, ip, timestamp)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Erro ao gravar log: {e}", exc_info=True)

    logger.info("%s %s %s -> %s [%s]",
                request.method, request.path, response.status_code, ip, username)

    if current_user.is_authenticated:
        try:
            _tg_track(current_user.username, request.path, request.method, response.status_code)
        except Exception:
            pass

    return response


@app.before_request
def require_login_for_api():
    if request.path.startswith('/api') and not current_user.is_authenticated:
        return jsonify({"error": "Acesso não autorizado"}), 401


# ---------------------------------------------------------------------------
# Rotas principais
# ---------------------------------------------------------------------------

@app.route('/')
@login_required
def index():
    ixc_colab_id   = ''
    ixc_usuario_id = ''
    try:
        conn = get_db_connection()
        try:
            conn.execute("ALTER TABLE Users ADD COLUMN ixc_colaborador_id TEXT")
            conn.commit()
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE Users ADD COLUMN ixc_usuario_id TEXT")
            conn.commit()
        except Exception:
            pass
        row = conn.execute(
            "SELECT ixc_colaborador_id, ixc_usuario_id FROM Users WHERE id = ?", (current_user.id,)
        ).fetchone()
        if row:
            ixc_colab_id   = row['ixc_colaborador_id'] or ''
            ixc_usuario_id = row['ixc_usuario_id'] or ''
        conn.close()
    except Exception:
        pass
    return render_template('index.html',
                           can_unm=user_can_unm(current_user),
                           current_username=current_user.username,
                           current_ixc_colab_id=ixc_colab_id,
                           current_ixc_usuario_id=ixc_usuario_id)


@app.route('/resumo/<token>')
@login_required
def resumo_gerente(token):
    """Relatório HTML gerado pelo assistente-gerente (resumos das 8h/12h/18h).
    Só entrega arquivo da pasta configurada em RELATORIOS_DIR e só se o
    código for o token aleatório (nada de caminho livre)."""
    import re
    from flask import abort, send_from_directory
    pasta = os.environ.get('RELATORIOS_DIR', '')
    if not pasta or not re.fullmatch(r'[A-Za-z0-9_-]{16,64}', token):
        abort(404)
    return send_from_directory(pasta, token + '.html', mimetype='text/html')


@app.route('/resumo/ok', methods=['POST'])
@login_required
def resumo_marcar_ok():
    """Página de correções do assistente-gerente: marca um item como 'certo' (conferido; fica apagado até o fim do mês e volta
    no dia 1 se continuar errado) ou 'corrigido' (fica marcado por 3 dias; se seguir errado depois disso, volta como pendente).
    Toda marcação também vai para correcao_hist (métrica). Só aceita seções conhecidas e contrato numérico."""
    import calendar
    dados = request.get_json(silent=True) or {}
    secao, contrato, tipo = str(dados.get('secao', '')), str(dados.get('contrato', '')), str(dados.get('tipo', 'certo'))
    if secao not in ('pago_ate_incorreto',) or not contrato.isdigit() or tipo not in ('certo', 'corrigido'):
        return jsonify({'erro': 'dados inválidos'}), 400
    hoje = datetime.now()
    if tipo == 'certo':
        ate = hoje.replace(day=calendar.monthrange(hoje.year, hoje.month)[1]).strftime('%Y-%m-%d')
    else:
        ate = (hoje + timedelta(days=3)).strftime('%Y-%m-%d')
    conn = get_db_connection()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS correcao_marca (chave TEXT PRIMARY KEY, tipo TEXT NOT NULL, ate TEXT NOT NULL, "
                     "por TEXT, em DATETIME DEFAULT CURRENT_TIMESTAMP)")
        conn.execute("CREATE TABLE IF NOT EXISTS correcao_hist (id INTEGER PRIMARY KEY AUTOINCREMENT, secao TEXT NOT NULL, "
                     "contrato TEXT NOT NULL, tipo TEXT NOT NULL, por TEXT, em DATETIME DEFAULT CURRENT_TIMESTAMP)")
        conn.execute("INSERT OR REPLACE INTO correcao_marca (chave, tipo, ate, por) VALUES (?, ?, ?, ?)",
                     (f"{secao}:{contrato}", tipo, ate, current_user.username))
        conn.execute("INSERT INTO correcao_hist (secao, contrato, tipo, por) VALUES (?, ?, ?, ?)",
                     (secao, contrato, tipo, current_user.username))
        conn.commit()
    except Exception:
        logger.exception("Erro ao gravar marcação de correção")
        return jsonify({'erro': 'falha ao gravar'}), 500
    finally:
        conn.close()
    return jsonify({'ok': True, 'tipo': tipo, 'ate': ate})


# ---------------------------------------------------------------------------
# Registro de Blueprints
# ---------------------------------------------------------------------------

app.register_blueprint(auth_bp)
limiter.limit("5 per minute")(app.view_functions['auth_bp.login'])
app.register_blueprint(admin_bp)
app.register_blueprint(summary_bp,          url_prefix='/api')
app.register_blueprint(filters_bp,          url_prefix='/api/filters')
app.register_blueprint(behavior_bp,         url_prefix='/api/behavior')
# alias para compatibilidade com JS cacheado
from routes_behavior import api_ixc_file as _ixc_file_fn
app.add_url_rule('/api/ixc-file', 'api_ixc_file_alias', _ixc_file_fn)
app.register_blueprint(comparison_bp,       url_prefix='/api/comparison')

app.register_blueprint(finance_bp,          url_prefix='/api/custom_analysis')
app.register_blueprint(churn_bp,            url_prefix='/api/custom_analysis')
app.register_blueprint(sales_bp,            url_prefix='/api/custom_analysis')
app.register_blueprint(tech_bp,             url_prefix='/api/custom_analysis')

app.register_blueprint(details_finance_bp,  url_prefix='/api/details')
app.register_blueprint(details_tech_bp,     url_prefix='/api/details')
app.register_blueprint(details_sales_bp,    url_prefix='/api/details')
app.register_blueprint(details_churn_bp,    url_prefix='/api/details')
app.register_blueprint(cashflow_bp,         url_prefix='/api/cashflow')
app.register_blueprint(dre_bp,              url_prefix='/api/dre')
app.register_blueprint(dre2_bp)
app.register_blueprint(crescimento_bp,     url_prefix='/api/crescimento')
app.register_blueprint(roi_bp,             url_prefix='/api/roi')
app.register_blueprint(painel_bp,          url_prefix='/api/painel')
app.register_blueprint(ixc_sync_bp,         url_prefix='/api/ixc')
app.register_blueprint(unm_bp)
# o Bot UNM consulta o estado a cada poucos segundos: fora do limite por IP (que valeria para o resto do Analise também)
limiter.exempt(app.view_functions['unm_bp.unm_proxy'])
limiter.exempt(app.view_functions['unm_bp.unm_root'])

# Agendamento semanal
from routes_ixc_sync import start_weekly_scheduler
start_weekly_scheduler(app)

# Heartbeat de licença: bloqueia o app (503) quando a licença vence e passa a
# carência; revalida em background. Dormente sem LICENCA_URL configurada.
import licenca
licenca.proteger_flask(app)
licenca.iniciar_monitor()


# ---------------------------------------------------------------------------
# Inicialização
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    for folder in ['templates', os.path.join('static', 'js'), os.path.join('static', 'css')]:
        os.makedirs(folder, exist_ok=True)

    init_db_users()

    logger.info("Servidor iniciado na porta 5001...")
    app.run(host='0.0.0.0', port=5001, debug=False)
