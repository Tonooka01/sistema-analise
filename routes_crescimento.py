"""
routes_crescimento.py
Crescimento Analítico: projeção de crescimento + mapa de calor (heatmap por categoria).
"""

import sqlite3
import io
import json as _json
import zipfile
from datetime import date
from flask import Blueprint, jsonify, request, current_app, send_file
from flask_login import login_required, current_user
from logger import get_logger

crescimento_bp = Blueprint('crescimento_bp', __name__)
logger = get_logger(__name__)


@crescimento_bp.before_request
def _require_crescimento_access():
    if not current_user.is_authenticated:
        return jsonify({"error": "Não autenticado"}), 401
    if current_user.username == 'admin':
        return None
    raw = getattr(current_user, 'permissions', None)
    if raw is None:
        return None
    try:
        perm_list = _json.loads(raw) if isinstance(raw, str) else (raw or [])
    except Exception:
        perm_list = []
    if 'crescimento' not in perm_list:
        return jsonify({"error": "Sem acesso ao módulo Crescimento Analítico"}), 403
    return None

# IDs numéricos de cidade do IXC → "Nome - UF" (tabela relatorio 30)
_CIDADE_NOME = {
    '3823': 'São José dos Campos - SP',
    '3543': 'Jacareí - SP',
    '3362': 'Caçapava - SP',
    '2856': 'Pouso Alegre - MG',
    '2139': 'Presidente Dutra - BA',
    '510':  'Colinas - MA',
    # Nomes texto sem UF → adiciona MA (cidades operacionais)
    'Presidente Dutra':         'Presidente Dutra - MA',
    'Dom Pedro':                'Dom Pedro - MA',
    'Tuntum':                   'Tuntum - MA',
    'São Domingos do Maranhão': 'São Domingos do Maranhão - MA',
}

def _norm_cidade(c):
    """Resolve IDs numéricos do IXC para nome real e adiciona UF."""
    if not c:
        return 'Outros'
    return _CIDADE_NOME.get(str(c).strip(), c)


def get_db():
    return current_app.config['GET_DB_CONNECTION']()


# ── Utilitários ────────────────────────────────────────────────────────────────

def _cagr_monthly(hist_vals):
    """
    Taxa de crescimento mensal composta (CAGR) a partir de uma lista de valores.
    Usa início e fim da série; limita a ±40% ao mês para evitar projeções absurdas.
    Se o valor inicial for 0, usa incremento linear médio como fallback.
    """
    vals = [v for v in hist_vals if v is not None]
    if len(vals) < 2:
        return 0.0
    start, end = vals[0], vals[-1]
    n = len(vals) - 1
    if start <= 0:
        # fallback: incremento linear médio
        inc = (end - start) / n
        return inc / max(1, end) if end > 0 else 0.0
    rate = (end / start) ** (1.0 / n) - 1.0
    return max(-0.40, min(0.40, rate))


def _mavg(hist_vals):
    """Média aritmética de uma lista de valores (ignora None)."""
    vals = [v for v in hist_vals if v is not None]
    return sum(vals) / len(vals) if vals else 0.0


def _month_end(ym):
    """Último dia do mês 'YYYY-MM' como string 'YYYY-MM-DD'."""
    y, m = int(ym[:4]), int(ym[5:7])
    days = [0, 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
    if m == 2 and ((y % 4 == 0 and y % 100 != 0) or y % 400 == 0):
        return f"{y:04d}-{m:02d}-29"
    return f"{y:04d}-{m:02d}-{days[m]:02d}"


def _add_months(ym, n):
    """Adiciona n meses a 'YYYY-MM'."""
    y, m = int(ym[:4]), int(ym[5:7])
    m += n
    while m > 12:
        m -= 12
        y += 1
    return f"{y:04d}-{m:02d}"


def _gen_months(start_ym, end_ym):
    result = []
    y, m = int(start_ym[:4]), int(start_ym[5:7])
    ey, em = int(end_ym[:4]), int(end_ym[5:7])
    while (y, m) <= (ey, em):
        result.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return result


# ── Rotas ──────────────────────────────────────────────────────────────────────

@crescimento_bp.route('/dados')
@login_required
def api_crescimento_dados():
    """Retorna histórico (24 meses) + projeção linear (6 meses) de MRR, clientes, churn, neg."""
    try:
        conn = get_db()
        hoje     = date.today()
        cur_ym   = f"{hoje.year:04d}-{hoje.month:02d}"
        start_ym = f"{hoje.year - 2:04d}-{hoje.month:02d}"
        months   = _gen_months(start_ym, cur_ym)

        # Filtro de data opcional (para periodo_stats nos KPI cards)
        filter_start = request.args.get('start_date', '').strip()
        filter_end   = request.args.get('end_date',   '').strip()

        # Fator de extrapolação para o mês atual (compensar dias faltantes)
        days_in_cur = int(_month_end(cur_ym)[-2:])
        extrap_factor = days_in_cur / hoje.day  # e.g. 30/16 = 1.875

        # ── MRR + Clientes ativos (pagamentos recebidos por mês) ──────────────
        mrr_by_m     = {}
        active_by_m  = {}
        for r in conn.execute("""
            SELECT STRFTIME('%Y-%m', Data_pagamento) AS mes,
                   SUM(Valor_recebido) AS mrr,
                   COUNT(DISTINCT CASE WHEN ID_contrato_principal IS NOT NULL
                         AND ID_contrato_principal > 0
                         THEN ID_contrato_principal END) AS clientes
            FROM Contas_a_Receber
            WHERE Status = 'Recebido'
              AND Data_pagamento IS NOT NULL AND Data_pagamento != ''
            GROUP BY mes
        """):
            if r['mes']:
                mrr_by_m[r['mes']]    = float(r['mrr'] or 0)
                active_by_m[r['mes']] = int(r['clientes'] or 0)

        # ── Novos contratos por mês (data de ativação) ────────────────────────
        new_by_m = {}
        for r in conn.execute("""
            SELECT STRFTIME('%Y-%m', Data_ativa_o) AS mes, COUNT(*) AS n
            FROM Contratos
            WHERE Data_ativa_o IS NOT NULL AND Data_ativa_o != ''
              AND Status_contrato NOT IN ('Pendente')
            GROUP BY mes
        """):
            if r['mes']:
                new_by_m[r['mes']] = r['n']

        # ── Verifica se tabela Contratos_Negativacao existe ──────────────────
        has_neg = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='Contratos_Negativacao'"
        ).fetchone()

        # ── Churn por mês — UNION ambas as tabelas (mesma lógica de routes_dre.py) ──
        _churn_st = "(Status_contrato = 'Inativo' OR Status_contrato = 'Negativado' OR Status_contrato = 'Cancelado' OR Status_contrato = 'Desistente')"
        _churn_base = f"{_churn_st} AND Data_cancelamento IS NOT NULL AND Data_cancelamento != '' AND Data_cancelamento != '0000-00-00'"
        churn_sql = f"""
            SELECT STRFTIME('%Y-%m', Data_cancelamento) AS mes, COUNT(*) AS n
            FROM (
                SELECT Data_cancelamento FROM Contratos WHERE {_churn_base}
                UNION ALL
                SELECT Data_cancelamento FROM Contratos_Negativacao WHERE {_churn_base}
            ) t GROUP BY mes
        """ if has_neg else f"""
            SELECT STRFTIME('%Y-%m', Data_cancelamento) AS mes, COUNT(*) AS n
            FROM Contratos WHERE {_churn_base} GROUP BY mes
        """
        churn_by_m = {}
        for r in conn.execute(churn_sql):
            if r['mes']:
                churn_by_m[r['mes']] = r['n']

        # ── Negativações por mês (Data_negativa_o) — UNION ambas as tabelas ──
        neg_by_m = {}
        neg_sql = """
            SELECT STRFTIME('%Y-%m', Data_negativa_o) AS mes, COUNT(*) AS n
            FROM (
                SELECT Data_negativa_o FROM Contratos
                WHERE Status_contrato = 'Negativado'
                  AND Data_negativa_o IS NOT NULL AND Data_negativa_o != ''
                UNION ALL
                SELECT Data_negativa_o FROM Contratos_Negativacao
                WHERE Data_negativa_o IS NOT NULL AND Data_negativa_o != ''
            ) t GROUP BY mes
        """ if has_neg else """
            SELECT STRFTIME('%Y-%m', Data_negativa_o) AS mes, COUNT(*) AS n
            FROM Contratos
            WHERE Status_contrato = 'Negativado'
              AND Data_negativa_o IS NOT NULL AND Data_negativa_o != ''
            GROUP BY mes
        """
        for r in conn.execute(neg_sql):
            if r['mes']:
                neg_by_m[r['mes']] = r['n']

        # ── Contratos ativos reais (status IXC) ──────────────────────────────
        try:
            cli_ativo_ixc = conn.execute("""
                SELECT COUNT(*) FROM Contratos
                WHERE Status_contrato = 'Ativo'
                  AND Status_acesso = 'Ativo'
            """).fetchone()[0] or 0
        except Exception as _e:
            logger.error("crescimento/dados clientes_ativo_ixc: %s", _e, exc_info=True)
            cli_ativo_ixc = 0

        # ── Faturamento real anual (todas as cidades, breakdown por cidade) ──
        faturamento_anual      = []
        faturamento_anual_venc = []
        cidades_pgto_set       = set()
        cidades_venc_set       = set()
        try:
            # Por data de pagamento — agrupado por ano + cidade (normalizada)
            _pgto_raw = {}
            for r in conn.execute("""
                SELECT STRFTIME('%Y', Data_pagamento) AS ano,
                       Cidade,
                       SUM(Valor_recebido)            AS total
                FROM Contas_a_Receber
                WHERE Status = 'Recebido'
                  AND Data_pagamento IS NOT NULL AND Data_pagamento != ''
                GROUP BY ano, Cidade
                ORDER BY ano, Cidade
            """):
                if not r['ano']: continue
                cidade = _norm_cidade(r['Cidade'])
                prev = _pgto_raw.setdefault(r['ano'], {}).get(cidade, 0)
                _pgto_raw[r['ano']][cidade] = prev + float(r['total'] or 0)
                cidades_pgto_set.add(cidade)
            faturamento_anual = [
                {'ano': ano, 'total': sum(d.values()), 'por_cidade': d}
                for ano, d in sorted(_pgto_raw.items())
            ]
            # Por data de vencimento — exige Data_pagamento preenchida (igual ao IXC)
            _venc_raw = {}
            for r in conn.execute("""
                SELECT STRFTIME('%Y', Vencimento)  AS ano,
                       Cidade,
                       SUM(Valor_recebido)         AS total
                FROM Contas_a_Receber
                WHERE Status = 'Recebido'
                  AND Vencimento IS NOT NULL AND Vencimento != ''
                  AND Data_pagamento IS NOT NULL AND Data_pagamento != ''
                GROUP BY ano, Cidade
                ORDER BY ano, Cidade
            """):
                if not r['ano']: continue
                cidade = _norm_cidade(r['Cidade'])
                prev = _venc_raw.setdefault(r['ano'], {}).get(cidade, 0)
                _venc_raw[r['ano']][cidade] = prev + float(r['total'] or 0)
                cidades_venc_set.add(cidade)
            faturamento_anual_venc = [
                {'ano': ano, 'total': sum(d.values()), 'por_cidade': d}
                for ano, d in sorted(_venc_raw.items())
            ]
        except Exception as _e:
            logger.error("crescimento/dados faturamento_anual: %s", _e, exc_info=True)

        conn.close()

        historico = []
        for ym in months:
            is_cur    = (ym == cur_ym)
            mrr_raw   = mrr_by_m.get(ym, 0)
            cli_raw   = active_by_m.get(ym, 0)
            novos_raw = new_by_m.get(ym, 0)
            churn_raw = churn_by_m.get(ym, 0)
            neg_raw   = neg_by_m.get(ym, 0)

            # Extrapola o mês atual para o valor esperado do mês completo
            if is_cur and hoje.day < days_in_cur:
                historico.append({
                    'periodo':     ym,
                    'mrr':         round(mrr_raw   * extrap_factor, 2),
                    'clientes':    round(cli_raw    * extrap_factor),
                    'novos':       round(novos_raw  * extrap_factor),
                    'churn':       round(churn_raw  * extrap_factor),
                    'neg':         round(neg_raw    * extrap_factor),
                    'extrapolado': True,
                    'dias_reais':  hoje.day,
                    'dias_mes':    days_in_cur,
                })
            else:
                historico.append({
                    'periodo':     ym,
                    'mrr':         mrr_raw,
                    'clientes':    cli_raw,
                    'novos':       novos_raw,
                    'churn':       churn_raw,
                    'neg':         neg_raw,
                    'extrapolado': False,
                })

        # ── Estatísticas do período filtrado (para os KPI cards) ──────────────
        periodo_stats = None
        if filter_start or filter_end:
            fs_ym = filter_start[:7] if filter_start else ''
            fe_ym = filter_end[:7]   if filter_end   else ''
            filt  = [
                ym for ym in months
                if (not fs_ym or ym >= fs_ym) and (not fe_ym or ym <= fe_ym)
            ]
            pm      = max(1, len(filt))
            t_churn = sum(churn_by_m.get(m, 0) for m in filt)
            t_neg   = sum(neg_by_m.get(m, 0)   for m in filt)
            periodo_stats = {
                'meses':       pm,
                'churn_total': t_churn,
                'churn_avg':   round(t_churn / pm, 1),
                'neg_total':   t_neg,
                'neg_avg':     round(t_neg   / pm, 1),
            }

        # ── Projeção: CAGR 6m (MRR/clientes) + média móvel 3m (novos/churn/neg) ──
        # Usa apenas meses completos (exclui o mês atual se ainda extrapolado)
        hist_complete = [h for h in historico if not h.get('extrapolado', False)]
        hist6 = hist_complete[-6:] if len(hist_complete) >= 6 else hist_complete
        hist3 = hist_complete[-3:] if len(hist_complete) >= 3 else hist_complete

        # Ancora: último valor real de cada série
        last_c = hist_complete[-1] if hist_complete else {}
        anchor = {f: last_c.get(f, 0) for f in ('mrr', 'clientes', 'novos', 'churn', 'neg')}

        # Taxas de crescimento mensal (CAGR) para métricas que compõem
        rate_mrr = _cagr_monthly([h['mrr']      for h in hist6])
        rate_cli = _cagr_monthly([h['clientes'] for h in hist6])

        # Médias mensais para métricas de evento (mais voláteis)
        avg_novos = _mavg([h['novos'] for h in hist3])
        avg_churn = _mavg([h['churn'] for h in hist3])
        avg_neg   = _mavg([h['neg']   for h in hist3])

        projecao = []
        for i in range(1, 7):
            ym = _add_months(cur_ym, i)
            projecao.append({
                'periodo':   ym,
                'projetado': True,
                'mrr':       round(max(0, anchor['mrr']      * (1 + rate_mrr) ** i), 2),
                'clientes':  round(max(0, anchor['clientes'] * (1 + rate_cli) ** i)),
                'novos':     round(max(0, avg_novos)),
                'churn':     round(max(0, avg_churn)),
                'neg':       round(max(0, avg_neg)),
            })

        return jsonify({'historico': historico, 'projecao': projecao,
                        'periodo_stats': periodo_stats,
                        'clientes_ativo_ixc': cli_ativo_ixc,
                        'faturamento_anual': faturamento_anual,
                        'faturamento_anual_venc': faturamento_anual_venc,
                        'cidades_pgto': sorted(cidades_pgto_set),
                        'cidades_venc': sorted(cidades_venc_set)})

    except sqlite3.Error as e:
        logger.error("crescimento/dados: %s", e, exc_info=True)
        return jsonify({'error': str(e)}), 500


@crescimento_bp.route('/faturamento_detalhe')
@login_required
def api_faturamento_detalhe():
    """Retorna recebimentos mês a mês para um ano específico (todas as cidades)."""
    ano = request.args.get('ano', '').strip()
    if not ano or not ano.isdigit():
        return jsonify({'error': 'Ano inválido'}), 400

    conn = get_db()
    try:
        rows = conn.execute("""
            SELECT
                STRFTIME('%Y-%m', Data_pagamento)  AS mes,
                Cidade,
                COUNT(*)                           AS qtd,
                SUM(Valor_recebido)                AS total
            FROM Contas_a_Receber
            WHERE Status = 'Recebido'
              AND Data_pagamento IS NOT NULL AND Data_pagamento != ''
              AND STRFTIME('%Y', Data_pagamento) = ?
            GROUP BY mes, Cidade
            ORDER BY mes, Cidade
        """, (ano,)).fetchall()

        total_geral = sum(r['total'] or 0 for r in rows)

        # Agrupa por mês com subtotais por cidade (normalizada)
        meses = {}
        cidades_set = set()
        for r in rows:
            m = r['mes']
            if not m: continue
            cidade = _norm_cidade(r['Cidade'])
            if m not in meses:
                meses[m] = {'mes': m, 'cidades': {}, 'total': 0, 'qtd': 0}
            prev = meses[m]['cidades'].get(cidade, {'total': 0, 'qtd': 0})
            meses[m]['cidades'][cidade] = {
                'total': prev['total'] + float(r['total'] or 0),
                'qtd':   prev['qtd']   + int(r['qtd'] or 0),
            }
            meses[m]['total'] += float(r['total'] or 0)
            meses[m]['qtd']   += int(r['qtd'] or 0)
            cidades_set.add(cidade)

        return jsonify({
            'ano':         ano,
            'cidades':     sorted(cidades_set),
            'meses':       list(meses.values()),
            'total_geral': total_geral,
        })
    except Exception as e:
        logger.error("crescimento/faturamento_detalhe: %s", e, exc_info=True)
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@crescimento_bp.route('/faturamento_venc_detalhe')
@login_required
def api_faturamento_venc_detalhe():
    """Retorna recebimentos mês a mês por vencimento para um ano específico (todas as cidades)."""
    ano = request.args.get('ano', '').strip()
    if not ano or not ano.isdigit():
        return jsonify({'error': 'Ano inválido'}), 400

    conn = get_db()
    try:
        rows = conn.execute("""
            SELECT
                STRFTIME('%Y-%m', Vencimento) AS mes,
                Cidade,
                COUNT(*)                      AS qtd,
                SUM(Valor_recebido)           AS total
            FROM Contas_a_Receber
            WHERE Status = 'Recebido'
              AND Vencimento IS NOT NULL AND Vencimento != ''
              AND Data_pagamento IS NOT NULL AND Data_pagamento != ''
              AND STRFTIME('%Y', Vencimento) = ?
            GROUP BY mes, Cidade
            ORDER BY mes, Cidade
        """, (ano,)).fetchall()

        meses = {}
        cidades_set = set()
        for r in rows:
            m = r['mes']
            if not m: continue
            cidade = _norm_cidade(r['Cidade'])
            if m not in meses:
                meses[m] = {'mes': m, 'cidades': {}, 'total': 0, 'qtd': 0}
            prev = meses[m]['cidades'].get(cidade, {'total': 0, 'qtd': 0})
            meses[m]['cidades'][cidade] = {
                'total': prev['total'] + float(r['total'] or 0),
                'qtd':   prev['qtd']   + int(r['qtd'] or 0),
            }
            meses[m]['total'] += float(r['total'] or 0)
            meses[m]['qtd']   += int(r['qtd'] or 0)
            cidades_set.add(cidade)

        total_geral = sum(m['total'] for m in meses.values())

        return jsonify({
            'ano':         ano,
            'cidades':     sorted(cidades_set),
            'meses':       list(meses.values()),
            'total_geral': total_geral,
        })
    except Exception as e:
        logger.error("crescimento/faturamento_venc_detalhe: %s", e, exc_info=True)
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@crescimento_bp.route('/boletos')
@login_required
def api_boletos_mes():
    """Retorna boletos individuais de um mês/ano (todas as cidades, por pgto ou vencimento)."""
    ano  = request.args.get('ano', '').strip()
    mes  = request.args.get('mes', '').strip()
    tipo = request.args.get('tipo', 'pgto')  # 'pgto' | 'venc'

    if not ano or not ano.isdigit() or not mes:
        return jsonify({'error': 'Parâmetros inválidos'}), 400
    mes = mes.zfill(2)

    cidade_filter = request.args.get('cidade', '').strip()

    conn = get_db()
    try:
        date_col = 'Vencimento' if tipo == 'venc' else 'Data_pagamento'
        extra = "AND Data_pagamento IS NOT NULL AND Data_pagamento != ''" if tipo == 'venc' else ''
        rows = conn.execute(f"""
            SELECT Cliente, Cidade, Valor_recebido, Vencimento, Data_pagamento
            FROM Contas_a_Receber
            WHERE Status = 'Recebido'
              AND {date_col} IS NOT NULL AND {date_col} != ''
              {extra}
              AND STRFTIME('%Y', {date_col}) = ?
              AND STRFTIME('%m', {date_col}) = ?
            ORDER BY Cidade, Cliente
        """, (ano, mes)).fetchall()

        boletos = []
        for r in rows:
            cidade_norm = _norm_cidade(r['Cidade'])
            if cidade_filter and cidade_norm != cidade_filter:
                continue
            row = dict(r)
            row['Cidade'] = cidade_norm
            boletos.append(row)
        return jsonify({'boletos': boletos, 'total': len(boletos)})
    except Exception as e:
        logger.error("crescimento/boletos: %s", e, exc_info=True)
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


_MOTIVO_CANCEL = {
    '1': 'Alteração de contrato', '2': 'Cancelamento renegociação',
    '3': 'A pedido do cliente',   '4': 'Pendência financeira',
    '5': 'Migração de plano',     '8': 'Migração de vencimento',
    '9': 'Cancelamento',          '10': 'Insatisfação',
    '11': 'Mudança de endereço',  '12': 'Dificuldades financeiras',
    '13': 'Viagem',               '14': 'Término de contrato',
    '15': 'Suspensão temporária',
}

def _decode_motivo(val):
    if not val or str(val).strip() in ('0', ''):
        return ''
    return _MOTIVO_CANCEL.get(str(val).strip(), f'Código {val}')

def _tenure(date_ativa, date_out):
    """Retorna string de tempo como cliente (ex: '14m' ou '8d')."""
    try:
        from datetime import datetime
        d1 = datetime.strptime(str(date_ativa)[:10], '%Y-%m-%d')
        d2 = datetime.strptime(str(date_out)[:10],   '%Y-%m-%d')
        days = (d2 - d1).days
        if days < 0: return '—'
        months = days // 30
        return f'{months}m' if months >= 1 else f'{days}d'
    except Exception:
        return '—'


@crescimento_bp.route('/cohort_detalhe')
@login_required
def api_cohort_detalhe():
    """Retorna todos os clientes de uma coorte (mês de ativação) com status atual."""
    mes = request.args.get('mes', '').strip()  # YYYY-MM
    if not mes:
        return jsonify({'error': 'Parâmetro mes obrigatório'}), 400

    conn = get_db()
    try:
        rows = conn.execute("""
            SELECT Cliente, Cidade, Descri_o, Data_ativa_o, Data_primeira_assinatura,
                   Status_contrato, Data_cancelamento, Data_negativa_o,
                   Motivo_cancelamento, Obs_cancelamento, Fidelidade, Filial
            FROM Contratos
            WHERE Status_contrato != 'Pendente'
              AND Data_ativa_o IS NOT NULL AND Data_ativa_o != '' AND Data_ativa_o != '0000-00-00'
              AND STRFTIME('%Y-%m', Data_ativa_o) = ?
            ORDER BY Status_contrato = 'Ativo' DESC, Data_ativa_o, Cliente
        """, (mes,)).fetchall()

        clientes = []
        for r in rows:
            status = r['Status_contrato'] or 'Desconhecido'
            is_ativo = status == 'Ativo'

            # Data de saída: usa Data_cancelamento se válida, senão Data_negativa_o
            data_cancel = r['Data_cancelamento'] or ''
            data_neg    = r['Data_negativa_o']   or ''
            if data_cancel and data_cancel != '0000-00-00':
                data_saida = data_cancel
            elif data_neg and data_neg != '0000-00-00':
                data_saida = data_neg
            else:
                data_saida = None

            clientes.append({
                'cliente':      r['Cliente'],
                'cidade':       _norm_cidade(r['Cidade']),
                'plano':        r['Descri_o'] or '—',
                'data_ativacao': r['Data_ativa_o'],
                'status':       status,
                'fidelidade':   r['Fidelidade'],
                'filial':       r['Filial'],
                'data_saida':   data_saida if not is_ativo else None,
                'tempo':        _tenure(r['Data_ativa_o'], data_saida) if (not is_ativo and data_saida) else None,
                'motivo':       _decode_motivo(r['Motivo_cancelamento']) if not is_ativo else None,
                'obs':          (r['Obs_cancelamento'] or '') if not is_ativo else None,
            })

        return jsonify({'clientes': clientes, 'total': len(clientes)})
    except Exception as e:
        logger.error("crescimento/cohort_detalhe: %s", e, exc_info=True)
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@crescimento_bp.route('/netadds_detalhe')
@login_required
def api_netadds_detalhe():
    """Retorna clientes do Net Adds para um mês e tipo (novos/churn/neg)."""
    mes  = request.args.get('mes', '').strip()   # YYYY-MM
    tipo = request.args.get('tipo', '').strip()  # novos | churn | neg

    if not mes or tipo not in ('novos', 'churn', 'neg'):
        return jsonify({'error': 'Parâmetros inválidos'}), 400

    conn = get_db()
    try:
        clientes = []

        if tipo == 'novos':
            rows = conn.execute("""
                SELECT Cliente, Cidade, Descri_o, Data_ativa_o, Data_primeira_assinatura,
                       Status_contrato, Fidelidade, Filial, Vendedor
                FROM Contratos
                WHERE Status_contrato != 'Pendente'
                  AND Data_ativa_o IS NOT NULL AND Data_ativa_o != '' AND Data_ativa_o != '0000-00-00'
                  AND STRFTIME('%Y-%m', Data_ativa_o) = ?
                ORDER BY Data_ativa_o, Cliente
            """, (mes,)).fetchall()
            for r in rows:
                clientes.append({
                    'cliente':      r['Cliente'],
                    'cidade':       _norm_cidade(r['Cidade']),
                    'plano':        r['Descri_o'] or '—',
                    'data_ativacao': r['Data_ativa_o'],
                    'data_primeira_assinatura': r['Data_primeira_assinatura'],
                    'status':       r['Status_contrato'],
                    'fidelidade':   r['Fidelidade'],
                    'filial':       r['Filial'],
                })

        elif tipo == 'churn':
            rows = conn.execute("""
                SELECT Cliente, Cidade, Descri_o, Data_ativa_o, Data_cancelamento,
                       Motivo_cancelamento, Obs_cancelamento, Status_contrato, Fidelidade, Filial
                FROM Contratos
                WHERE Status_contrato IN ('Inativo','Cancelado','Desistente')
                  AND Data_cancelamento IS NOT NULL AND Data_cancelamento != '' AND Data_cancelamento != '0000-00-00'
                  AND STRFTIME('%Y-%m', Data_cancelamento) = ?
                ORDER BY Data_cancelamento, Cliente
            """, (mes,)).fetchall()
            for r in rows:
                clientes.append({
                    'cliente':      r['Cliente'],
                    'cidade':       _norm_cidade(r['Cidade']),
                    'plano':        r['Descri_o'] or '—',
                    'data_ativacao': r['Data_ativa_o'],
                    'data_saida':   r['Data_cancelamento'],
                    'tempo':        _tenure(r['Data_ativa_o'], r['Data_cancelamento']),
                    'motivo':       _decode_motivo(r['Motivo_cancelamento']),
                    'obs':          r['Obs_cancelamento'] or '',
                    'status':       r['Status_contrato'],
                    'filial':       r['Filial'],
                })

        else:  # neg
            has_neg = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='Contratos_Negativacao'"
            ).fetchone()
            if has_neg:
                rows = conn.execute("""
                    SELECT Cliente, Cidade, Descri_o, Data_ativa_o, Data_negativa_o,
                           Motivo_cancelamento, Obs_cancelamento, Status_contrato, Fidelidade, Filial
                    FROM Contratos_Negativacao
                    WHERE Data_negativa_o IS NOT NULL AND Data_negativa_o != '' AND Data_negativa_o != '0000-00-00'
                      AND STRFTIME('%Y-%m', Data_negativa_o) = ?
                    ORDER BY Data_negativa_o, Cliente
                """, (mes,)).fetchall()
                for r in rows:
                    clientes.append({
                        'cliente':      r['Cliente'],
                        'cidade':       _norm_cidade(r['Cidade']),
                        'plano':        r['Descri_o'] or '—',
                        'data_ativacao': r['Data_ativa_o'],
                        'data_saida':   r['Data_negativa_o'],
                        'tempo':        _tenure(r['Data_ativa_o'], r['Data_negativa_o']),
                        'motivo':       _decode_motivo(r['Motivo_cancelamento']),
                        'obs':          r['Obs_cancelamento'] or '',
                        'filial':       r['Filial'],
                    })

        return jsonify({'clientes': clientes, 'total': len(clientes)})
    except Exception as e:
        logger.error("crescimento/netadds_detalhe: %s", e, exc_info=True)
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@crescimento_bp.route('/mapa')
@login_required
def api_crescimento_mapa():
    """Retorna pontos lat/lon para heatmap. category: cancelamento|instalacao|manutencao|visita"""
    try:
        conn       = get_db()
        categoria  = request.args.get('category', 'cancelamento')
        start_date = request.args.get('start_date', '')
        end_date   = request.args.get('end_date', '')

        points = []
        total_in_period = 0

        def _collect_rows(rows):
            for r in rows:
                try:
                    lat = float(r['Latitude'])
                    lon = float(r['Longitude'])
                    if lat and lon and lat != 0 and lon != 0:
                        points.append({'lat': lat, 'lon': lon})
                except (ValueError, TypeError):
                    pass

        def _contratos_points(date_col, extra_conds=None):
            nonlocal total_in_period
            base_conds = [f"c.{date_col} IS NOT NULL", f"c.{date_col} != ''"]
            if extra_conds:
                base_conds.extend(extra_conds)
            date_params = []
            if start_date:
                base_conds.append(f"Date(c.{date_col}) >= ?"); date_params.append(start_date)
            if end_date:
                base_conds.append(f"Date(c.{date_col}) <= ?"); date_params.append(end_date)

            # Total no período (com ou sem coordenadas)
            total_in_period = conn.execute(
                f"SELECT COUNT(*) FROM Contratos c WHERE {' AND '.join(base_conds)}",
                date_params
            ).fetchone()[0] or 0

            # Pontos com coordenadas
            coord_conds = base_conds + [
                "cl.Latitude IS NOT NULL",  "cl.Latitude != ''",  "cl.Latitude != '0'",
                "cl.Longitude IS NOT NULL", "cl.Longitude != ''", "cl.Longitude != '0'",
            ]
            _collect_rows(conn.execute(f"""
                SELECT cl.Latitude, cl.Longitude
                FROM Contratos c
                JOIN Clientes cl ON c.Cliente = cl.Raz_o_social
                WHERE {' AND '.join(coord_conds)}
            """, date_params).fetchall())

        if categoria == 'cancelamento':
            _contratos_points('Data_cancelamento',
                              ["c.Status_contrato IN ('Inativo','Desistente','Negativado','Cancelado')"])
            # Contratos_Negativacao: alguns têm Data_cancelamento real (não '0000-00-00')
            try:
                cn_st = "Status_contrato IN ('Inativo','Negativado','Desistente','Cancelado')"
                cn_c  = [cn_st, "Data_cancelamento IS NOT NULL", "Data_cancelamento != ''",
                         "Data_cancelamento != '0000-00-00'"]
                cn_p  = []
                if start_date:
                    cn_c.append("Date(Data_cancelamento) >= ?"); cn_p.append(start_date)
                if end_date:
                    cn_c.append("Date(Data_cancelamento) <= ?"); cn_p.append(end_date)
                wn = ' AND '.join(cn_c)
                total_in_period += conn.execute(
                    f"SELECT COUNT(*) FROM Contratos_Negativacao WHERE {wn}", cn_p
                ).fetchone()[0] or 0
                coord_cn = cn_c + [
                    "cl.Latitude IS NOT NULL", "cl.Latitude != ''", "cl.Latitude != '0'",
                    "cl.Longitude IS NOT NULL", "cl.Longitude != ''", "cl.Longitude != '0'",
                ]
                _collect_rows(conn.execute(f"""
                    SELECT cl.Latitude, cl.Longitude
                    FROM Contratos_Negativacao c
                    JOIN Clientes_Negativacao cl ON c.Cliente = cl.Raz_o_social
                    WHERE {' AND '.join(coord_cn)}
                """, cn_p).fetchall())
            except Exception:
                pass

        elif categoria == 'instalacao':
            _contratos_points('Data_ativa_o',
                              ["c.Status_contrato NOT IN ('Pendente')"])

            # Breakdown de status dos instalados no período
            _bd_conds  = ["Data_ativa_o IS NOT NULL", "Data_ativa_o != ''",
                          "Status_contrato NOT IN ('Pendente')"]
            _bd_params = []
            if start_date:
                _bd_conds.append("Date(Data_ativa_o) >= ?"); _bd_params.append(start_date)
            if end_date:
                _bd_conds.append("Date(Data_ativa_o) <= ?"); _bd_params.append(end_date)

            _bd_where = " AND ".join(_bd_conds)
            _bd_rows  = conn.execute(
                f"SELECT Status_contrato AS st, COUNT(*) AS n FROM Contratos WHERE {_bd_where} GROUP BY Status_contrato",
                _bd_params
            ).fetchall()
            _status_map = {r['st']: r['n'] for r in _bd_rows}

            # Inclui registros de Contratos_Negativacao (já saíram de Contratos)
            _cn_conds  = ["Data_ativa_o IS NOT NULL", "Data_ativa_o != ''"]
            _cn_params = []
            if start_date:
                _cn_conds.append("Date(Data_ativa_o) >= ?"); _cn_params.append(start_date)
            if end_date:
                _cn_conds.append("Date(Data_ativa_o) <= ?"); _cn_params.append(end_date)
            try:
                _cn_cnt = conn.execute(
                    f"SELECT COUNT(*) FROM Contratos_Negativacao WHERE {' AND '.join(_cn_conds)}",
                    _cn_params
                ).fetchone()[0] or 0
                _status_map['Negativado'] = (_status_map.get('Negativado', 0) + _cn_cnt)
                total_in_period += _cn_cnt
            except Exception:
                _cn_cnt = 0

            breakdown = {
                'ativo':      _status_map.get('Ativo', 0),
                'cancelado':  _status_map.get('Inativo', 0) + _status_map.get('Desistente', 0),
                'negativado': _status_map.get('Negativado', 0),
            }

        elif categoria == 'negativacao':
            # Contratos (Filial 2): Status=Negativado + join com Clientes
            neg_c_base = ["c.Data_negativa_o IS NOT NULL", "c.Data_negativa_o != ''",
                          "c.Status_contrato = 'Negativado'"]
            neg_n_base = ["c.Data_negativa_o IS NOT NULL", "c.Data_negativa_o != ''"]
            neg_p_c, neg_p_n = [], []
            if start_date:
                neg_c_base.append("Date(c.Data_negativa_o) >= ?"); neg_p_c.append(start_date)
                neg_n_base.append("Date(c.Data_negativa_o) >= ?"); neg_p_n.append(start_date)
            if end_date:
                neg_c_base.append("Date(c.Data_negativa_o) <= ?"); neg_p_c.append(end_date)
                neg_n_base.append("Date(c.Data_negativa_o) <= ?"); neg_p_n.append(end_date)
            wc = ' AND '.join(neg_c_base)
            wn = ' AND '.join(neg_n_base)

            cnt_c = conn.execute(
                f"SELECT COUNT(*) FROM Contratos c WHERE {wc}", neg_p_c
            ).fetchone()[0] or 0
            cnt_n = 0
            try:
                cnt_n = conn.execute(
                    f"SELECT COUNT(*) FROM Contratos_Negativacao c WHERE {wn}", neg_p_n
                ).fetchone()[0] or 0
            except Exception:
                pass
            total_in_period = cnt_c + cnt_n

            # Pontos com coords: Contratos -> Clientes
            coord_c = neg_c_base + [
                "cl.Latitude IS NOT NULL", "cl.Latitude != ''", "cl.Latitude != '0'",
                "cl.Longitude IS NOT NULL", "cl.Longitude != ''", "cl.Longitude != '0'",
            ]
            _collect_rows(conn.execute(f"""
                SELECT cl.Latitude, cl.Longitude
                FROM Contratos c
                JOIN Clientes cl ON c.Cliente = cl.Raz_o_social
                WHERE {' AND '.join(coord_c)}
            """, neg_p_c).fetchall())

            # Pontos com coords: Contratos_Negativacao -> Clientes_Negativacao
            try:
                coord_n = neg_n_base + [
                    "cl.Latitude IS NOT NULL", "cl.Latitude != ''", "cl.Latitude != '0'",
                    "cl.Longitude IS NOT NULL", "cl.Longitude != ''", "cl.Longitude != '0'",
                ]
                _collect_rows(conn.execute(f"""
                    SELECT cl.Latitude, cl.Longitude
                    FROM Contratos_Negativacao c
                    JOIN Clientes_Negativacao cl ON c.Cliente = cl.Raz_o_social
                    WHERE {' AND '.join(coord_n)}
                """, neg_p_n).fetchall())
            except Exception:
                pass

        else:
            assunto_map = {
                'manutencao': ("MANUTENÇÃO DE FIBRA", "MANUTENÇÃO DE REDE",
                               "FALHA NA REDE", "SEM CONEXÃO", "OSCILAÇÃO"),
                'visita':     ("VISITA TECNICA",),
            }
            assuntos = assunto_map.get(categoria)
            if not assuntos:
                conn.close()
                return jsonify({'points': [], 'total': 0, 'total_in_period': 0})

            ph = ','.join(['?'] * len(assuntos))
            os_base = []
            os_params_base = list(assuntos)
            if start_date:
                os_base.append("Date(o.Abertura) >= ?"); os_params_base.append(start_date)
            if end_date:
                os_base.append("Date(o.Abertura) <= ?"); os_params_base.append(end_date)
            ec = (' AND ' + ' AND '.join(os_base)) if os_base else ''

            total_in_period = conn.execute(
                f"SELECT COUNT(*) FROM OS o WHERE o.Assunto IN ({ph}){ec}",
                os_params_base
            ).fetchone()[0] or 0

            # Fonte 1: join com Clientes pelo nome do cliente
            conds  = [f"o.Assunto IN ({ph})",
                      "cl.Latitude IS NOT NULL", "cl.Latitude != ''", "cl.Latitude != '0'"]
            params = list(assuntos)
            if start_date:
                conds.append("Date(o.Abertura) >= ?"); params.append(start_date)
            if end_date:
                conds.append("Date(o.Abertura) <= ?"); params.append(end_date)

            _collect_rows(conn.execute(f"""
                SELECT cl.Latitude, cl.Longitude
                FROM OS o
                JOIN Clientes cl ON o.Cliente = cl.Raz_o_social
                WHERE {' AND '.join(conds)}
            """, params).fetchall())

            # Fonte 2: join com Logins pelo login PPPoE (complementa cobertura)
            conds2  = [f"o.Assunto IN ({ph})",
                       "l.Latitude IS NOT NULL", "l.Latitude != ''", "l.Latitude != '0'",
                       "o.Login IS NOT NULL", "o.Login != ''"]
            params2 = list(assuntos)
            if start_date:
                conds2.append("Date(o.Abertura) >= ?"); params2.append(start_date)
            if end_date:
                conds2.append("Date(o.Abertura) <= ?"); params2.append(end_date)

            _collect_rows(conn.execute(f"""
                SELECT l.Latitude, l.Longitude
                FROM OS o
                JOIN Logins l ON o.Login = l.Login
                WHERE {' AND '.join(conds2)}
            """, params2).fetchall())

        conn.close()
        resp = {'points': points, 'total': len(points), 'total_in_period': total_in_period}
        if categoria == 'instalacao':
            resp['breakdown'] = breakdown
        return jsonify(resp)

    except sqlite3.Error as e:
        logger.error("crescimento/mapa: %s", e, exc_info=True)
        return jsonify({'error': str(e)}), 500


@crescimento_bp.route('/kmz')
@login_required
def api_crescimento_kmz():
    """Gera KMZ (KML + zip) com pontos geo de todas as categorias."""
    try:
        conn       = get_db()
        start_date = request.args.get('start_date', '')
        end_date   = request.args.get('end_date', '')

        def _date_cond(alias, field, params):
            conds = []
            if start_date:
                conds.append(f"Date({alias}.{field}) >= ?"); params.append(start_date)
            if end_date:
                conds.append(f"Date({alias}.{field}) <= ?"); params.append(end_date)
            return conds

        kml = ['<?xml version="1.0" encoding="UTF-8"?>',
               '<kml xmlns="http://www.opengis.net/kml/2.2">',
               '<Document><name>NetVale Analytics</name>']

        STYLE = {
            'Cancelamentos':  ('#FF0000', 'cancel'),
            'Instalações':    ('#00FF00', 'instal'),
            'Negativação':    ('#FF6600', 'negat'),
            'Manutenção':     ('#FF8800', 'manut'),
            'Visita Técnica': ('#8800FF', 'visita'),
        }
        for folder, (color, sid) in STYLE.items():
            aa, bb, cc = color[1:3], color[3:5], color[5:7]
            kml.append(f'<Style id="{sid}"><IconStyle><color>ff{cc}{bb}{aa}</color>'
                       f'<Icon><href>http://maps.google.com/mapfiles/kml/paddle/wht-blank.png</href>'
                       f'</Icon></IconStyle></Style>')

        # --- Cancelamentos ---
        params = []
        extra  = _date_cond('c', 'Data_cancelamento', params)
        ec     = (' AND ' + ' AND '.join(extra)) if extra else ''
        kml.append('<Folder><name>Cancelamentos</name>')
        for r in conn.execute(f"""
            SELECT c.Cliente, cl.Latitude, cl.Longitude, c.Data_cancelamento, c.Cidade
            FROM Contratos c
            JOIN Clientes cl ON c.Cliente = cl.Raz_o_social
            WHERE c.Status_contrato IN ('Inativo','Desistente','Negativado')
              AND cl.Latitude IS NOT NULL AND cl.Latitude != '' AND cl.Latitude != '0'{ec}
        """, params):
            try:
                lat, lon = float(r['Latitude']), float(r['Longitude'])
                nome = (r['Cliente'] or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
                kml.append(f'<Placemark><styleUrl>#cancel</styleUrl>'
                           f'<name>{nome}</name>'
                           f'<description>{r["Data_cancelamento"] or ""} — {r["Cidade"] or ""}</description>'
                           f'<Point><coordinates>{lon},{lat},0</coordinates></Point></Placemark>')
            except (ValueError, TypeError):
                pass
        kml.append('</Folder>')

        # --- Instalações (Contratos por Data_ativa_o) ---
        params = []
        extra  = _date_cond('c', 'Data_ativa_o', params)
        ec     = (' AND ' + ' AND '.join(extra)) if extra else ''
        kml.append('<Folder><name>Instalações</name>')
        for r in conn.execute(f"""
            SELECT c.Cliente, cl.Latitude, cl.Longitude, c.Data_ativa_o, c.Cidade
            FROM Contratos c
            JOIN Clientes cl ON c.Cliente = cl.Raz_o_social
            WHERE c.Data_ativa_o IS NOT NULL AND c.Data_ativa_o != ''
              AND c.Status_contrato NOT IN ('Pendente')
              AND cl.Latitude IS NOT NULL AND cl.Latitude != '' AND cl.Latitude != '0'{ec}
        """, params):
            try:
                lat, lon = float(r['Latitude']), float(r['Longitude'])
                nome = (r['Cliente'] or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
                kml.append(f'<Placemark><styleUrl>#instal</styleUrl>'
                           f'<name>{nome}</name>'
                           f'<description>{r["Data_ativa_o"] or ""} — {r["Cidade"] or ""}</description>'
                           f'<Point><coordinates>{lon},{lat},0</coordinates></Point></Placemark>')
            except (ValueError, TypeError):
                pass
        kml.append('</Folder>')

        # --- Negativação ---
        params = []
        extra  = _date_cond('c', 'Data_negativa_o', params)
        ec     = (' AND ' + ' AND '.join(extra)) if extra else ''
        kml.append('<Folder><name>Negativação</name>')
        for r in conn.execute(f"""
            SELECT c.Cliente, cl.Latitude, cl.Longitude, c.Data_negativa_o, c.Cidade
            FROM Contratos c
            JOIN Clientes cl ON c.Cliente = cl.Raz_o_social
            WHERE c.Data_negativa_o IS NOT NULL AND c.Data_negativa_o != ''
              AND cl.Latitude IS NOT NULL AND cl.Latitude != '' AND cl.Latitude != '0'{ec}
        """, params):
            try:
                lat, lon = float(r['Latitude']), float(r['Longitude'])
                nome = (r['Cliente'] or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
                kml.append(f'<Placemark><styleUrl>#negat</styleUrl>'
                           f'<name>{nome}</name>'
                           f'<description>{r["Data_negativa_o"] or ""} — {r["Cidade"] or ""}</description>'
                           f'<Point><coordinates>{lon},{lat},0</coordinates></Point></Placemark>')
            except (ValueError, TypeError):
                pass
        kml.append('</Folder>')

        # --- OS categories (Manutenção, Visita) ---
        OS_CATS = [
            ('Manutenção',     ('MANUTENÇÃO DE FIBRA', 'MANUTENÇÃO DE REDE', 'FALHA NA REDE', 'OSCILAÇÃO'), 'manut'),
            ('Visita Técnica', ('VISITA TECNICA',), 'visita'),
        ]
        for folder_name, assuntos, sid in OS_CATS:
            ph = ','.join(['?'] * len(assuntos))
            params = list(assuntos)
            extra  = _date_cond('o', 'Abertura', params)
            ec     = (' AND ' + ' AND '.join(extra)) if extra else ''
            kml.append(f'<Folder><name>{folder_name}</name>')
            for r in conn.execute(f"""
                SELECT o.Cliente, cl.Latitude, cl.Longitude, o.Abertura, o.Cidade
                FROM OS o
                JOIN Clientes cl ON o.Cliente = cl.Raz_o_social
                WHERE o.Assunto IN ({ph})
                  AND cl.Latitude IS NOT NULL AND cl.Latitude != '' AND cl.Latitude != '0'{ec}
            """, params):
                try:
                    lat, lon = float(r['Latitude']), float(r['Longitude'])
                    nome = (r['Cliente'] or '').replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
                    kml.append(f'<Placemark><styleUrl>#{sid}</styleUrl>'
                               f'<name>{nome}</name>'
                               f'<description>{r["Abertura"] or ""}</description>'
                               f'<Point><coordinates>{lon},{lat},0</coordinates></Point></Placemark>')
                except (ValueError, TypeError):
                    pass
            kml.append('</Folder>')

        kml.extend(['</Document>', '</kml>'])
        conn.close()

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('netvale_analytics.kml', '\n'.join(kml))
        buf.seek(0)

        return send_file(
            buf,
            mimetype='application/vnd.google-earth.kmz',
            as_attachment=True,
            download_name='netvale_analytics.kmz'
        )

    except sqlite3.Error as e:
        logger.error("crescimento/kmz: %s", e, exc_info=True)
        return jsonify({'error': str(e)}), 500


# ── Análises Avançadas ─────────────────────────────────────────────────────────

import re as _re

def _extract_plano(desc):
    """Extrai velocidade do plano a partir da descrição (ex: 'INTERNET 400M ...' → '400M')."""
    if not desc:
        return 'Outros'
    m = _re.search(r'(\d+)\s*[Gg][Bb]?', desc)
    if m:
        return f"{m.group(1)}G"
    m = _re.search(r'(\d+)\s*[Mm][Bb]?', desc)
    if m:
        mb = int(m.group(1))
        return f"{mb}M"
    return 'Outros'


@crescimento_bp.route('/analises')
@login_required
def api_crescimento_analises():
    conn = get_db()
    try:
        start_date = request.args.get('start_date', '')
        end_date   = request.args.get('end_date',   '')

        # ── 1. Mix de planos (ativos agora) ───────────────────────────────────
        plano_rows = conn.execute("""
            SELECT Descri_o, COUNT(*) AS cnt FROM Contratos
            WHERE Status_contrato = 'Ativo'
              AND Descri_o IS NOT NULL AND Descri_o != ''
            GROUP BY Descri_o ORDER BY cnt DESC
        """).fetchall()
        plano_map = {}
        for r in plano_rows:
            pl = _extract_plano(r['Descri_o'])
            plano_map[pl] = plano_map.get(pl, 0) + r['cnt']
        total_pl = sum(plano_map.values()) or 1
        planos_atual = [
            {'plano': p, 'count': c, 'pct': round(c / total_pl * 100, 1)}
            for p, c in sorted(plano_map.items(), key=lambda x: -x[1])
        ]

        # ── 2. Mix de planos (ativações por mês no período) ───────────────────
        pt_c = ["Data_ativa_o IS NOT NULL", "Data_ativa_o != ''",
                "Descri_o IS NOT NULL", "Descri_o != ''"]
        pt_p = []
        if start_date: pt_c.append("Data_ativa_o >= ?"); pt_p.append(start_date)
        if end_date:   pt_c.append("Data_ativa_o <= ?"); pt_p.append(end_date)
        pt_rows = conn.execute(
            f"SELECT STRFTIME('%Y-%m', Data_ativa_o) AS per, Descri_o, COUNT(*) AS cnt "
            f"FROM Contratos WHERE {' AND '.join(pt_c)} GROUP BY per, Descri_o ORDER BY per",
            pt_p
        ).fetchall()
        pt_dict = {}
        for r in pt_rows:
            if not r['per']: continue
            pl = _extract_plano(r['Descri_o'])
            pt_dict.setdefault(r['per'], {})[pl] = pt_dict.get(r['per'], {}).get(pl, 0) + r['cnt']
        planos_trend = [{'periodo': p, **data} for p, data in sorted(pt_dict.items())]

        # ── 3. Coorte de ativações (últimos 18 meses) ─────────────────────────
        cohort_rows = conn.execute("""
            SELECT STRFTIME('%Y-%m', Data_ativa_o) AS mes,
                   COUNT(*) AS total,
                   SUM(CASE WHEN Status_acesso IN ('Ativo', 'Financeiro em atraso') THEN 1 ELSE 0 END) AS ativos
            FROM Contratos
            WHERE Data_ativa_o IS NOT NULL AND Data_ativa_o != ''
              AND Data_ativa_o >= DATE('now', '-18 months')
            GROUP BY mes ORDER BY mes
        """).fetchall()
        cohort = [
            {
                'mes': r['mes'], 'total': r['total'], 'ativos': r['ativos'],
                'retencao': round(r['ativos'] / r['total'] * 100, 1) if r['total'] else 0,
            }
            for r in cohort_rows if r['mes']
        ]

        # ── 4. Crescimento por cidade (ativações mensais) ─────────────────────
        cc_c = ["Data_ativa_o IS NOT NULL", "Data_ativa_o != ''",
                "Cidade IS NOT NULL", "Cidade != ''",
                "Cidade NOT GLOB '[0-9]*'"]
        cc_p = []
        if start_date: cc_c.append("Data_ativa_o >= ?"); cc_p.append(start_date)
        if end_date:   cc_c.append("Data_ativa_o <= ?"); cc_p.append(end_date)
        cc_rows = conn.execute(
            f"SELECT STRFTIME('%Y-%m', Data_ativa_o) AS per, Cidade, COUNT(*) AS novos "
            f"FROM Contratos WHERE {' AND '.join(cc_c)} GROUP BY per, Cidade ORDER BY per",
            cc_p
        ).fetchall()
        cidades = sorted({r['Cidade'] for r in cc_rows if r['Cidade']})
        city_dict = {}
        for r in cc_rows:
            if not r['per']: continue
            city_dict.setdefault(r['per'], {})[r['Cidade']] = r['novos']
        city_trend = [{'periodo': p, **data} for p, data in sorted(city_dict.items())]

        return jsonify({
            'planos_atual':  planos_atual,
            'planos_trend':  planos_trend,
            'cohort':        cohort,
            'cidades':       cidades,
            'city_trend':    city_trend,
        })

    except Exception as e:
        logger.error("crescimento/analises: %s", e, exc_info=True)
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()
