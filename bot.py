"""Cédula Simples — bot Telegram com HITL (arquivo único)."""
import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import threading
from datetime import date, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

# ============================== CONFIG ==============================

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_CHAT_ID = int(os.environ.get("ADMIN_CHAT_ID", "0") or "0")
ALLOWLIST = {int(x) for x in os.environ.get("ALLOWLIST_CHAT_IDS", "").replace(" ", "").split(",") if x}
CREDOR_NOME = os.environ.get("CREDOR_NOME", "Credor Informal").strip()
PIX_CHAVE = os.environ.get("PIX_CHAVE", "chave-pix-aqui").strip()
TAXA_PADRAO = float(os.environ.get("TAXA_PADRAO", "0.20"))
PRAZO_PADRAO_DIAS = int(os.environ.get("PRAZO_PADRAO_DIAS", "30"))

DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "cedula.db")

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
log = logging.getLogger("cedula.bot")

# ============================== DB ==============================

_lock = threading.RLock()
_conn = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY,
  chat_id INTEGER UNIQUE,
  nome TEXT, cpf TEXT, idade INTEGER, telefone TEXT,
  criado TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')));
CREATE TABLE IF NOT EXISTS applications(
  id INTEGER PRIMARY KEY,
  user_id INTEGER,
  modalidade TEXT,
  valor_solicitado REAL, taxa REAL, prazo_dias INTEGER,
  juros_antecipados REAL, valor_liquido REAL, valor_vencimento REAL, cet REAL,
  garantia_descricao TEXT, garantia_valor REAL, garantia_doc_file_id TEXT,
  status TEXT, motivo TEXT,
  contrato_corpo TEXT, contrato_sha TEXT,
  vencimento TEXT, pago_em TEXT,
  criado TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')));
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY,
  ts TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
  tipo TEXT, app_id INTEGER, payload TEXT);
"""

def conn():
    global _conn
    if _conn is None:
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.executescript(SCHEMA)
        _conn.commit()
    return _conn

def q(sql, *a):
    with _lock:
        return [dict(r) for r in conn().execute(sql, a).fetchall()]

def one(sql, *a):
    r = q(sql, *a)
    return r[0] if r else None

def ex(sql, *a):
    with _lock:
        cur = conn().execute(sql, a)
        conn().commit()
        return cur.lastrowid

def event(tipo, app_id=None, payload=None):
    ex("INSERT INTO events(tipo,app_id,payload) VALUES(?,?,?)",
       tipo, app_id, json.dumps(payload or {}, ensure_ascii=False, default=str))

def ja_event(tipo, app_id):
    return bool(one("SELECT 1 FROM events WHERE tipo=? AND app_id=?", tipo, app_id))

# ============================== UTIL ==============================

def _dv(digits):
    r = sum(x * w for x, w in zip(digits, range(len(digits) + 1, 1, -1))) % 11
    return 0 if r < 2 else 11 - r

def cpf_valido(txt):
    if not isinstance(txt, str):
        return False
    d = [int(c) for c in txt if c.isdigit()]
    if len(d) != 11 or len(set(d)) == 1:
        return False
    return d[9] == _dv(d[:9]) and d[10] == _dv(d[:10])

def cpf_fmt(txt):
    s = "".join(c for c in txt if c.isdigit())
    return f"{s[:3]}.{s[3:6]}.{s[6:9]}-{s[9:]}" if len(s) == 11 else txt

def brl(v):
    s = f"{abs(float(v)):,.2f}".replace(",", "@").replace(".", ",").replace("@", ".")
    return ("R$ -" if v < 0 else "R$ ") + s

def pct(v, casas=2):
    return f"{float(v)*100:.{casas}f}%".replace(".", ",")

def hoje():
    return date.today()

def iso(d):
    return d.isoformat()

def de_iso(s):
    return date.fromisoformat(s)

def sha256(txt):
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()

# ============================== SCORE (advisory) ==============================

def score_avaliar(user, valor, dividas=0.0, renda=None):
    p = 0
    detalhe = []
    idade = int(user.get("idade") or 0)
    if 21 <= idade <= 60:
        p += 150; detalhe.append("idade 21-60 (+150)")
    elif 18 <= idade <= 20 or 61 <= idade <= 70:
        p += 80; detalhe.append("idade limítrofe (+80)")
    else:
        detalhe.append(f"idade {idade} fora da faixa (+0)")
    if cpf_valido(user.get("cpf", "")):
        p += 50; detalhe.append("CPF válido (+50)")
    if renda and renda > 0:
        if renda >= 3000:
            p += 200; detalhe.append("renda >= R$ 3.000 (+200)")
        elif renda >= 1500:
            p += 100; detalhe.append("renda >= R$ 1.500 (+100)")
        dsr = dividas / renda
        if dsr < 0.30:
            p += 200; detalhe.append(f"DSR {dsr:.0%} <30% (+200)")
        elif dsr < 0.50:
            p += 100; detalhe.append(f"DSR {dsr:.0%} 30-50% (+100)")
    if valor <= 1000:
        p += 100; detalhe.append("valor <= R$ 1.000 (+100)")
    elif valor <= 5000:
        p += 50; detalhe.append("valor <= R$ 5.000 (+50)")
    if user.get("telefone"):
        p += 100; detalhe.append("telefone informado (+100)")
    if p >= 600:
        sugestao = "parece bom — aprovar"
    elif p >= 400:
        sugestao = "atenção — revisar manualmente"
    else:
        sugestao = "risco alto — considerar reprovar"
    return dict(pontos=p, detalhe=detalhe, sugestao=sugestao)

# ============================== COBRANÇA ==============================

def modalidade_a(valor, taxa, prazo_dias):
    valor = round(float(valor), 2)
    juros = round(valor * taxa, 2)
    liquido = round(valor - juros, 2)
    if liquido <= 0:
        raise ValueError("taxa >= 100%: valor líquido não positivo")
    cet = round(valor / liquido - 1, 6)
    return dict(
        modalidade="A", valor_solicitado=valor, taxa=taxa,
        prazo_dias=prazo_dias, juros_antecipados=juros,
        valor_liquido=liquido, valor_vencimento=valor, cet=cet)

def modalidade_b(valor, taxa, prazo_dias, garantia_descricao, garantia_valor):
    valor = round(float(valor), 2)
    venc = round(valor * (1 + taxa), 2)
    return dict(
        modalidade="B", valor_solicitado=valor, taxa=taxa,
        prazo_dias=prazo_dias, juros_antecipados=0.0,
        valor_liquido=valor, valor_vencimento=venc,
        cet=round(taxa, 6),
        garantia_descricao=garantia_descricao,
        garantia_valor=round(float(garantia_valor), 2))

# ============================== CONTRATOS ==============================

def gerar_contrato(app_id, user, calc, venc_iso):
    modalidade_txt = ("Juros antecipados" if calc["modalidade"] == "A"
                      else "Garantia por bem empenhado")
    linhas = [
        f"CONTRATO Nº {app_id:06d}",
        f"Data: {date.today().strftime('%d/%m/%Y')}",
        "",
        f"CREDOR: {CREDOR_NOME}",
        f"DEVEDOR: {user['nome']} · CPF {cpf_fmt(user['cpf'])}",
        "",
        f"Modalidade: {modalidade_txt}",
        f"Prazo: {calc['prazo_dias']} dias",
        f"Vencimento: {venc_iso}",
        "",
        "CONDIÇÕES FINANCEIRAS",
        f"  Valor solicitado:          {brl(calc['valor_solicitado'])}",
        f"  Taxa do período:           {pct(calc['taxa'])}",
    ]
    if calc["modalidade"] == "A":
        linhas += [
            f"  Juros antecipados:         {brl(calc['juros_antecipados'])}",
            f"  Valor líquido entregue:    {brl(calc['valor_liquido'])}",
            f"  Valor a pagar no venc.:    {brl(calc['valor_vencimento'])}",
        ]
    else:
        linhas += [
            f"  Juros no vencimento:       {brl(calc['valor_vencimento'] - calc['valor_solicitado'])}",
            f"  Valor a pagar no venc.:    {brl(calc['valor_vencimento'])}",
            f"  Garantia: {calc.get('garantia_descricao') or '—'}",
            f"  Valor da garantia:         {brl(calc.get('garantia_valor') or 0)}",
        ]
    linhas += [
        f"  CET (Custo Efetivo Total): {pct(calc['cet'])} no período",
        "",
        "PAGAMENTO",
        f"  Pix: {PIX_CHAVE}",
        "  O devedor declara ter recebido o valor e se compromete a pagar na data.",
        "",
        "NATUREZA DA OPERAÇÃO",
        "  Acordo informal entre as partes, sem garantia de execução judicial. "
        "O bem eventualmente empenhado é sinal de comprometimento entre as partes, "
        "não constitui garantia real registrada.",
        "",
    ]
    corpo = "\n".join(linhas)
    sha = sha256(corpo)
    return corpo + f"\nSHA-256: {sha}\n", sha

# ============================== WORKFLOW ==============================

def criar_solicitacao(uid, calc):
    ap_id = ex(
        "INSERT INTO applications(user_id,modalidade,valor_solicitado,taxa,prazo_dias,"
        "juros_antecipados,valor_liquido,valor_vencimento,cet,"
        "garantia_descricao,garantia_valor,status) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        uid, calc["modalidade"], calc["valor_solicitado"], calc["taxa"], calc["prazo_dias"],
        calc["juros_antecipados"], calc["valor_liquido"], calc["valor_vencimento"],
        calc["cet"], calc.get("garantia_descricao"), calc.get("garantia_valor"),
        "aguardando_analise")
    event("solicitacao_criada", ap_id, calc)
    return ap_id

def anexar_doc_garantia(ap_id, file_id):
    ex("UPDATE applications SET garantia_doc_file_id=? WHERE id=?", file_id, ap_id)
    event("doc_garantia_anexado", ap_id, {"file_id": file_id})

def pedir_docs(ap_id, motivo):
    ex("UPDATE applications SET status='pendente_docs', motivo=? WHERE id=?", motivo, ap_id)
    event("pedido_docs", ap_id, {"motivo": motivo})

def aprovar(ap_id, admin_id):
    ap = one("SELECT * FROM applications WHERE id=?", ap_id)
    if not ap or ap["status"] not in ("aguardando_analise", "pendente_docs"):
        return False, "estado inválido"
    user = one("SELECT * FROM users WHERE id=?", ap["user_id"])
    venc_iso = iso(hoje() + timedelta(days=ap["prazo_dias"]))
    calc = dict(
        modalidade=ap["modalidade"], valor_solicitado=ap["valor_solicitado"],
        taxa=ap["taxa"], prazo_dias=ap["prazo_dias"],
        juros_antecipados=ap["juros_antecipados"],
        valor_liquido=ap["valor_liquido"],
        valor_vencimento=ap["valor_vencimento"], cet=ap["cet"],
        garantia_descricao=ap.get("garantia_descricao"),
        garantia_valor=ap.get("garantia_valor"))
    corpo, sha = gerar_contrato(ap_id, user, calc, venc_iso)
    ex("UPDATE applications SET status='aprovado', contrato_corpo=?, contrato_sha=?, "
       "vencimento=? WHERE id=?", corpo, sha, venc_iso, ap_id)
    event("aprovacao", ap_id, {"admin_id": admin_id, "sha": sha})
    return True, dict(user=user, contrato=corpo, sha=sha, venc=venc_iso)

def reprovar(ap_id, motivo, admin_id):
    ex("UPDATE applications SET status='reprovado', motivo=? WHERE id=?", motivo, ap_id)
    event("reprovacao", ap_id, {"admin_id": admin_id, "motivo": motivo})

def confirmar_recebimento(ap_id):
    ap = one("SELECT * FROM applications WHERE id=?", ap_id)
    if not ap or ap["status"] != "aprovado":
        return False
    venc = iso(hoje() + timedelta(days=ap["prazo_dias"]))
    ex("UPDATE applications SET status='ativo', vencimento=? WHERE id=?", venc, ap_id)
    event("recebimento_confirmado", ap_id, {"vencimento": venc})
    return True

def marcar_pago(ap_id, admin_id=None):
    ap = one("SELECT * FROM applications WHERE id=?", ap_id)
    if not ap or ap["status"] not in ("ativo", "inadimplente"):
        return False
    ex("UPDATE applications SET status='pago', pago_em=? WHERE id=?", iso(hoje()), ap_id)
    event("pagamento_confirmado", ap_id, {"admin_id": admin_id})
    return True

def marcar_inadimplente(ap_id):
    ap = one("SELECT * FROM applications WHERE id=?", ap_id)
    if not ap or ap["status"] != "ativo":
        return False
    ex("UPDATE applications SET status='inadimplente' WHERE id=?", ap_id)
    event("inadimplencia", ap_id)
    return True

def pendentes():
    return q("SELECT a.*, u.nome, u.cpf FROM applications a "
             "JOIN users u ON u.id=a.user_id "
             "WHERE a.status IN ('aguardando_analise','pendente_docs') ORDER BY a.id")

# ============================== BOT — helpers ==============================

PASSOS_CADASTRO = [
    ("nome", "1/4 · Qual seu nome completo?"),
    ("cpf", "2/4 · CPF? (formato livre)"),
    ("idade", "3/4 · Idade?"),
    ("telefone", "4/4 · Telefone para contato?"),
]

def _is_admin(u: Update) -> bool:
    return bool(u.effective_chat) and u.effective_chat.id == ADMIN_CHAT_ID

def _permitido(u: Update) -> bool:
    if _is_admin(u):
        return True
    if not ALLOWLIST:
        return True
    return u.effective_chat and u.effective_chat.id in ALLOWLIST

def _uid(chat_id):
    r = one("SELECT id FROM users WHERE chat_id=?", chat_id)
    return r["id"] if r else None

def _num(txt, minimo, maximo):
    try:
        v = float(txt.replace(".", "").replace(",", "."))
    except (ValueError, TypeError, AttributeError):
        return None
    return v if minimo <= v <= maximo else None

def _kb(*pares, per_row=2):
    rows, row = [], []
    for txt, data in pares:
        row.append(InlineKeyboardButton(txt, callback_data=data))
        if len(row) == per_row:
            rows.append(row); row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)

async def _reply(u, txt, **kw):
    if u.callback_query:
        try:
            await u.callback_query.answer()
        except Exception:
            pass
        return await u.callback_query.message.reply_text(txt, **kw)
    return await u.message.reply_text(txt, **kw)

def _fmt_solicitacao(ap_id, user, calc, sc=None):
    mtxt = ("Juros antecipados" if calc["modalidade"] == "A" else "Garantia por bem")
    linhas = [
        f"📥 Solicitação #{ap_id}",
        f"Nome: {user.get('nome')}",
        f"CPF: {user.get('cpf')}",
        f"Idade: {user.get('idade')}",
        f"Telefone: {user.get('telefone') or '—'}",
        "",
        f"Modalidade: {mtxt}",
        f"Solicitado: {brl(calc['valor_solicitado'])}",
        f"Prazo: {calc['prazo_dias']} dias",
        f"Taxa do período: {pct(calc['taxa'])}",
    ]
    if calc["modalidade"] == "A":
        linhas += [
            f"Juros antecipados: {brl(calc['juros_antecipados'])}",
            f"Cliente recebe: {brl(calc['valor_liquido'])}",
            f"Cliente paga: {brl(calc['valor_vencimento'])}",
        ]
    else:
        linhas += [
            f"Cliente recebe: {brl(calc['valor_liquido'])}",
            f"Cliente paga: {brl(calc['valor_vencimento'])}",
            f"Garantia: {calc.get('garantia_descricao') or '—'}",
            f"Valor declarado: {brl(calc.get('garantia_valor') or 0)}",
        ]
    linhas += [f"CET: {pct(calc['cet'])} no período", ""]
    if sc:
        linhas += [
            f"🧠 Score advisory: {sc['pontos']}/1000 — {sc['sugestao']}",
            "  " + " · ".join(sc["detalhe"][:4]),
            "",
        ]
    return "\n".join(linhas)

def _botoes_admin(ap_id):
    return _kb(
        ("✓ Aprovar", f"ap:{ap_id}:ok"),
        ("✗ Reprovar", f"ap:{ap_id}:no"),
        ("📄 Pedir docs", f"ap:{ap_id}:docs"),
        ("👁 Ver detalhes", f"ap:{ap_id}:ver"),
        per_row=2)

# ============================== BOT — cadastro ==============================

async def cmd_inicio(u, ctx):
    ctx.user_data.clear()
    ctx.user_data["cadastro"] = dict(step=0, dados={})
    await u.message.reply_text(PASSOS_CADASTRO[0][1] + "\n(/cancelar para sair)")

async def cmd_cancelar(u, ctx):
    ctx.user_data.clear()
    await u.message.reply_text("Cancelado.")

async def _processar_cadastro(u, ctx):
    cad = ctx.user_data.get("cadastro")
    if not cad:
        return False
    campo, _ = PASSOS_CADASTRO[cad["step"]]
    txt = (u.message.text or "").strip()
    val = None
    if campo == "nome":
        if len(txt) >= 5 and txt.isprintable():
            val = txt
    elif campo == "cpf":
        if cpf_valido(txt):
            val = txt
    elif campo == "idade":
        v = _num(txt, 18, 110)
        if v is not None:
            val = int(v)
    elif campo == "telefone":
        digits = "".join(c for c in txt if c.isdigit())
        if 8 <= len(digits) <= 15:
            val = txt
    if val is None:
        await u.message.reply_text("Valor inválido, tente de novo:\n" + PASSOS_CADASTRO[cad["step"]][1])
        return True
    cad["dados"][campo] = val
    cad["step"] += 1
    if cad["step"] < len(PASSOS_CADASTRO):
        await u.message.reply_text(PASSOS_CADASTRO[cad["step"]][1])
        return True
    d = cad["dados"]
    chat_id = u.effective_chat.id
    try:
        uid = ex("INSERT INTO users(chat_id,nome,cpf,idade,telefone) VALUES(?,?,?,?,?)",
                 chat_id, d["nome"], d["cpf"], d["idade"], d["telefone"])
    except Exception:
        r = one("SELECT id FROM users WHERE chat_id=?", chat_id)
        uid = r["id"]
        ex("UPDATE users SET nome=?, cpf=?, idade=?, telefone=? WHERE id=?",
           d["nome"], d["cpf"], d["idade"], d["telefone"], uid)
    event("cadastro", None, {"uid": uid, "origem": "telegram"})
    ctx.user_data.pop("cadastro", None)
    await u.message.reply_text(
        f"✅ Cadastro concluído: {d['nome']}.\n\n"
        "Solicite um empréstimo com /emprestimo <valor>\n"
        "Ex.: /emprestimo 500\n\n"
        "/meus para acompanhar, /ajuda para ver tudo.")
    return True

# ============================== BOT — empréstimo ==============================

async def cmd_emprestimo(u, ctx):
    uid = _uid(u.effective_chat.id)
    if not uid:
        await u.message.reply_text("Primeiro faça /inicio.")
        return
    args = ctx.args or []
    if not args:
        await u.message.reply_text("Uso: /emprestimo <valor>\nEx.: /emprestimo 500")
        return
    valor = _num(args[0], 50, 100_000)
    if valor is None:
        await u.message.reply_text("Valor inválido (entre R$ 50 e R$ 100.000).")
        return
    cent = int(round(valor * 100))
    ctx.user_data["valor_cent"] = cent
    await u.message.reply_text(
        f"Valor pretendido: {brl(valor)}\n"
        f"Taxa padrão: {pct(TAXA_PADRAO)} no período · "
        f"Prazo: {PRAZO_PADRAO_DIAS} dias\n\n"
        "Escolha a modalidade:",
        reply_markup=_kb(
            ("A — Juros antecipados", f"mod:A:{cent}"),
            ("B — Garantia por bem", f"mod:B:{cent}"),
            per_row=1))

async def _iniciar_modalidade_a(u, ctx, valor_cent):
    valor = valor_cent / 100
    calc = modalidade_a(valor, TAXA_PADRAO, PRAZO_PADRAO_DIAS)
    ctx.user_data["calc"] = calc
    await _reply(u,
        f"📋 Modalidade A — Juros antecipados\n\n"
        f"Você solicita: {brl(calc['valor_solicitado'])}\n"
        f"Juros antecipados ({pct(calc['taxa'])}): {brl(calc['juros_antecipados'])}\n"
        f"Você recebe: {brl(calc['valor_liquido'])}\n"
        f"Você paga no vencimento: {brl(calc['valor_vencimento'])}\n"
        f"CET (Custo Efetivo Total): {pct(calc['cet'])}\n\n"
        "Confirma?",
        reply_markup=_kb(("✓ Confirmar", "conf:ok"),
                         ("✗ Cancelar", "conf:no"), per_row=2))

async def _iniciar_modalidade_b(u, ctx, valor_cent):
    valor = valor_cent / 100
    ctx.user_data["valor_b"] = valor
    ctx.user_data["etapa_b"] = "descricao"
    await _reply(u,
        f"📋 Modalidade B — Garantia por bem\n\n"
        f"Valor: {brl(valor)} · prazo: {PRAZO_PADRAO_DIAS} dias\n\n"
        "Descreva o bem oferecido como garantia (ex.: \"iPhone 12, 128GB\"):")

async def _processar_b(u, ctx):
    etapa = ctx.user_data.get("etapa_b")
    if not etapa:
        return False
    txt = (u.message.text or "").strip()
    if etapa == "descricao":
        if len(txt) < 3:
            await u.message.reply_text("Descreva melhor o bem (mínimo 3 caracteres).")
            return True
        ctx.user_data["garantia_desc"] = txt
        ctx.user_data["etapa_b"] = "valor"
        await u.message.reply_text("Valor de avaliação estimado do bem (R$)?")
        return True
    if etapa == "valor":
        v = _num(txt, 1, 1_000_000)
        if v is None:
            await u.message.reply_text("Valor inválido.")
            return True
        ctx.user_data["garantia_valor"] = v
        ctx.user_data["etapa_b"] = "foto"
        await u.message.reply_text(
            "Envie uma FOTO do bem (documento, nota fiscal, ou o próprio bem).")
        return True
    return True

async def _processar_foto_b(u, ctx):
    if ctx.user_data.get("etapa_b") != "foto":
        return False
    if not u.message.photo:
        await u.message.reply_text("Preciso de uma foto. Tente de novo.")
        return True
    file_id = u.message.photo[-1].file_id
    valor = ctx.user_data["valor_b"]
    calc = modalidade_b(valor, TAXA_PADRAO, PRAZO_PADRAO_DIAS,
                        ctx.user_data["garantia_desc"], ctx.user_data["garantia_valor"])
    calc["_file_id"] = file_id
    ctx.user_data["calc"] = calc
    ctx.user_data["etapa_b"] = None
    await u.message.reply_text(
        f"📋 Modalidade B — confirmar\n\n"
        f"Você solicita: {brl(calc['valor_solicitado'])}\n"
        f"Você recebe: {brl(calc['valor_liquido'])}\n"
        f"Você paga: {brl(calc['valor_vencimento'])} em {calc['prazo_dias']} dias\n"
        f"CET: {pct(calc['cet'])} no período\n\n"
        f"Garantia: {calc['garantia_descricao']}\n"
        f"Valor avaliado: {brl(calc['garantia_valor'])}\n\n"
        "Confirma?",
        reply_markup=_kb(("✓ Confirmar", "conf:ok"),
                         ("✗ Cancelar", "conf:no"), per_row=2))
    return True

async def _finalizar_solicitacao(u, ctx):
    calc = ctx.user_data.get("calc")
    uid = _uid(u.effective_chat.id)
    if not calc or not uid:
        await _reply(u, "Sessão expirada. Recomece com /emprestimo.")
        return
    ap_id = criar_solicitacao(uid, calc)
    if calc.get("_file_id"):
        anexar_doc_garantia(ap_id, calc["_file_id"])
    user = one("SELECT * FROM users WHERE id=?", uid)
    sc = score_avaliar(user, calc["valor_solicitado"])
    await _reply(u,
        f"✅ Solicitação #{ap_id} registrada.\n"
        "Você receberá aqui a resposta do credor.\n\n"
        "/meus para acompanhar.")
    try:
        await ctx.bot.send_message(
            ADMIN_CHAT_ID, _fmt_solicitacao(ap_id, user, calc, sc),
            reply_markup=_botoes_admin(ap_id))
        if calc.get("_file_id"):
            await ctx.bot.send_photo(ADMIN_CHAT_ID, calc["_file_id"],
                                     caption=f"📎 Garantia da solicitação #{ap_id}")
    except Exception:
        log.exception("falha ao notificar admin da solicitação %s", ap_id)
    ctx.user_data.clear()

# ============================== BOT — callback ==============================

async def on_callback(u, ctx):
    qq = u.callback_query
    data = qq.data or ""
    if not _permitido(u):
        await qq.answer("Acesso restrito.", show_alert=True)
        return

    if data.startswith("mod:"):
        _, mod, cent = data.split(":")
        cent = int(cent)
        if mod == "A":
            await _iniciar_modalidade_a(u, ctx, cent)
        else:
            await _iniciar_modalidade_b(u, ctx, cent)
        return

    if data.startswith("conf:"):
        if data == "conf:ok":
            await _finalizar_solicitacao(u, ctx)
        else:
            ctx.user_data.clear()
            await _reply(u, "Cancelado.")
        return

    if data.startswith("ap:") and _is_admin(u):
        _, ap_id_s, acao = data.split(":")
        ap_id = int(ap_id_s)
        ap = one("SELECT * FROM applications WHERE id=?", ap_id)
        if not ap:
            await qq.answer("Solicitação inexistente.")
            return
        user = one("SELECT * FROM users WHERE id=?", ap["user_id"])

        if acao == "ver":
            await qq.answer()
            await qq.message.reply_text(_fmt_solicitacao(ap_id, user, ap))
            return

        if acao == "docs":
            ctx.bot_data.setdefault("admin_state", {})[ADMIN_CHAT_ID] = {"ap_id": ap_id}
            await qq.answer()
            await qq.message.reply_text(
                f"Digite o motivo do pedido de docs para a solicitação #{ap_id}:")
            return

        if acao == "ok":
            ok, info = aprovar(ap_id, u.effective_user.id)
            if not ok:
                await qq.answer(info, show_alert=True)
                return
            await qq.answer("Aprovado")
            await qq.message.reply_text(f"✓ Solicitação #{ap_id} aprovada.")
            try:
                await ctx.bot.send_message(
                    user["chat_id"],
                    f"✅ Sua solicitação #{ap_id} foi APROVADA.\n\n"
                    f"{info['contrato']}\n"
                    "Para confirmar que recebeu o valor, clique aqui 👇",
                    reply_markup=_kb(("✓ Confirmar recebimento", f"rec:{ap_id}"), per_row=1))
            except Exception:
                log.exception("falha ao enviar aprovação ao cliente %s", user["chat_id"])
            event("notificado_cliente_aprovacao", ap_id)
            return

        if acao == "no":
            ctx.bot_data.setdefault("admin_state", {})[ADMIN_CHAT_ID] = {
                "ap_id": ap_id, "acao": "reprovar"}
            await qq.answer()
            await qq.message.reply_text(
                f"Digite o motivo da reprovação da solicitação #{ap_id}:")
            return

    if data.startswith("rec:"):
        ap_id = int(data.split(":")[1])
        if not confirmar_recebimento(ap_id):
            await qq.answer("Solicitação não está em estado de confirmação.")
            return
        await qq.answer("Recebimento confirmado")
        ap = one("SELECT * FROM applications WHERE id=?", ap_id)
        await qq.message.reply_text(
            f"📅 Empréstimo #{ap_id} ATIVO.\n"
            f"Vencimento: {ap['vencimento']}\n"
            f"Valor a pagar: {brl(ap['valor_vencimento'])}\n"
            f"Pix: {PIX_CHAVE}\n\n"
            "Quando pagar, envie /paguei. Você receberá lembretes automáticos.")
        try:
            await ctx.bot.send_message(
                ADMIN_CHAT_ID,
                f"📅 Cliente confirmou recebimento da #{ap_id}.\n"
                f"Vencimento: {ap['vencimento']} · valor: {brl(ap['valor_vencimento'])}")
        except Exception:
            pass
        return

    if data.startswith("pg:") and _is_admin(u):
        _, ap_id_s, acao = data.split(":")
        ap_id = int(ap_id_s)
        if acao == "ok":
            if not marcar_pago(ap_id, u.effective_user.id):
                await qq.answer("Estado inválido.")
                return
            await qq.answer("Pagamento confirmado")
            await qq.message.reply_text(f"✓ Pagamento da #{ap_id} confirmado.")
            ap = one("SELECT * FROM applications WHERE id=?", ap_id)
            user = one("SELECT * FROM users WHERE id=?", ap["user_id"])
            try:
                await ctx.bot.send_message(
                    user["chat_id"],
                    f"✅ Pagamento da solicitação #{ap_id} confirmado.\n"
                    "Obrigado! Contrato encerrado.")
            except Exception:
                pass
            return
        if acao == "no":
            await qq.answer("Rejeitado")
            await qq.message.reply_text(
                f"✗ Pagamento da #{ap_id} não confirmado. Cliente notificado.")
            ap = one("SELECT * FROM applications WHERE id=?", ap_id)
            user = one("SELECT * FROM users WHERE id=?", ap["user_id"])
            try:
                await ctx.bot.send_message(
                    user["chat_id"],
                    f"⚠️ O credor não confirmou o pagamento da #{ap_id}. "
                    "Se já pagou, envie /paguei de novo.")
            except Exception:
                pass
            return

    await qq.answer("Ação desconhecida.")

# ============================== BOT — comandos cliente ==============================

async def cmd_meus(u, ctx):
    uid = _uid(u.effective_chat.id)
    if not uid:
        await u.message.reply_text("Faça /inicio primeiro.")
        return
    apps = q("SELECT * FROM applications WHERE user_id=? ORDER BY id DESC LIMIT 10", uid)
    if not apps:
        await u.message.reply_text("Você não tem solicitações.\n/emprestimo <valor>")
        return
    linhas = ["📂 Suas solicitações:"]
    for a in apps:
        mod = "A" if a["modalidade"] == "A" else "B"
        linhas.append(
            f"#{a['id']} · mod {mod} · {brl(a['valor_solicitado'])} · "
            f"status {a['status']}"
            + (f" · venc. {a['vencimento']}" if a["vencimento"] else ""))
    await u.message.reply_text("\n".join(linhas))

async def cmd_paguei(u, ctx):
    uid = _uid(u.effective_chat.id)
    if not uid:
        await u.message.reply_text("Faça /inicio primeiro.")
        return
    apps = q("SELECT * FROM applications WHERE user_id=? AND status IN "
             "('ativo','inadimplente') ORDER BY id DESC", uid)
    if not apps:
        await u.message.reply_text("Nenhum empréstimo ativo.")
        return
    if len(apps) == 1:
        await _notificar_pagamento(ctx, apps[0], u)
        return
    botoes = [(f"#{a['id']} · {brl(a['valor_vencimento'])}", f"pagar:{a['id']}")
              for a in apps]
    await u.message.reply_text("Qual empréstimo você pagou?",
                               reply_markup=_kb(*botoes, per_row=1))

async def _notificar_pagamento(ctx, ap, u):
    try:
        await ctx.bot.send_message(
            ADMIN_CHAT_ID,
            f"💰 Cliente declarou pagamento da #{ap['id']}.\n"
            f"Valor: {brl(ap['valor_vencimento'])}\n"
            f"Vencimento: {ap['vencimento']}\n"
            "Confirma o recebimento?",
            reply_markup=_kb(("✓ Confirmar", f"pg:{ap['id']}:ok"),
                             ("✗ Rejeitar", f"pg:{ap['id']}:no"), per_row=2))
        await u.message.reply_text("📨 Aviso enviado ao credor. Aguarde a confirmação.")
    except Exception:
        log.exception("falha ao notificar pagamento")
        await u.message.reply_text("Não consegui avisar o credor agora. Tente de novo.")

async def cmd_ajuda(u, ctx):
    await u.message.reply_text(
        "🤖 Cédula Simples — como funciona\n\n"
        "Cliente:\n"
        "/inicio — cadastro\n"
        "/emprestimo <valor> — solicitar empréstimo\n"
        "/meus — suas solicitações\n"
        "/paguei — avisar o credor que pagou\n"
        "/cancelar — sair de um fluxo\n\n"
        "Credor (admin):\n"
        "/fila — solicitações aguardando decisão\n"
        "/apps — últimas 20 solicitações\n"
        "/ver <id> — detalhes de uma\n"
        "/marcar_pago <id> — forçar pagamento confirmado\n"
        "/vencendo — o que vence em breve\n\n"
        "As decisões de crédito são sempre humanas. "
        "O score exibido é apenas sugestão.")

# ============================== BOT — comandos admin ==============================

async def cmd_fila(u, ctx):
    if not _is_admin(u):
        await u.message.reply_text("Comando do credor.")
        return
    ps = pendentes()
    if not ps:
        await u.message.reply_text("Nenhuma solicitação pendente. 🟢")
        return
    await u.message.reply_text(f"{len(ps)} solicitação(ões) pendente(s).")
    for p in ps[:10]:
        calc = dict(
            modalidade=p["modalidade"], valor_solicitado=p["valor_solicitado"],
            taxa=p["taxa"], prazo_dias=p["prazo_dias"],
            juros_antecipados=p["juros_antecipados"],
            valor_liquido=p["valor_liquido"],
            valor_vencimento=p["valor_vencimento"], cet=p["cet"],
            garantia_descricao=p["garantia_descricao"],
            garantia_valor=p["garantia_valor"])
        urow = one("SELECT * FROM users WHERE id=?", p["user_id"]) or {}
        await u.message.reply_text(
            _fmt_solicitacao(p["id"], urow, calc),
            reply_markup=_botoes_admin(p["id"]))

async def cmd_apps(u, ctx):
    if not _is_admin(u):
        await u.message.reply_text("Comando do credor.")
        return
    apps = q("SELECT a.*, u.nome FROM applications a JOIN users u ON u.id=a.user_id "
             "ORDER BY a.id DESC LIMIT 20")
    if not apps:
        await u.message.reply_text("Nenhuma solicitação ainda.")
        return
    linhas = ["📋 Últimas solicitações:"]
    for a in apps:
        linhas.append(f"#{a['id']} · {a['nome']} · {brl(a['valor_solicitado'])} · "
                      f"{a['status']}")
    await u.message.reply_text("\n".join(linhas))

async def cmd_ver(u, ctx):
    if not _is_admin(u):
        return
    if not ctx.args:
        await u.message.reply_text("Uso: /ver <id>")
        return
    try:
        ap_id = int(ctx.args[0])
    except ValueError:
        await u.message.reply_text("ID inválido.")
        return
    ap = one("SELECT * FROM applications WHERE id=?", ap_id)
    if not ap:
        await u.message.reply_text("Não encontrada.")
        return
    user = one("SELECT * FROM users WHERE id=?", ap["user_id"])
    kb = _botoes_admin(ap_id) if ap["status"] in ("aguardando_analise", "pendente_docs") else None
    await u.message.reply_text(_fmt_solicitacao(ap_id, user, ap), reply_markup=kb)

async def cmd_marcar_pago(u, ctx):
    if not _is_admin(u):
        return
    if not ctx.args:
        await u.message.reply_text("Uso: /marcar_pago <id>")
        return
    try:
        ap_id = int(ctx.args[0])
    except ValueError:
        await u.message.reply_text("ID inválido.")
        return
    ok = marcar_pago(ap_id, u.effective_user.id)
    await u.message.reply_text("✓ Pago." if ok else "Estado inválido.")

async def cmd_vencendo(u, ctx):
    if not _is_admin(u):
        return
    apps = q("SELECT a.*, u.nome FROM applications a JOIN users u ON u.id=a.user_id "
             "WHERE a.status='ativo' AND a.vencimento IS NOT NULL "
             "ORDER BY a.vencimento")
    linhas = ["⏰ Empréstimos ativos:"]
    for a in apps:
        try:
            d = de_iso(a["vencimento"])
            delta = (d - hoje()).days
            tag = "HOJE" if delta == 0 else (f"{delta}d" if delta > 0 else f"{-delta}d atraso")
        except Exception:
            tag = "?"
        linhas.append(f"#{a['id']} · {a['nome']} · venc {a['vencimento']} ({tag}) · "
                      f"{brl(a['valor_vencimento'])}")
    if len(linhas) == 1:
        linhas.append("Nenhum.")
    await u.message.reply_text("\n".join(linhas))

# ============================== BOT — mensagem livre ==============================

async def on_message(u, ctx):
    if not _permitido(u):
        await u.message.reply_text(
            f"🔒 Acesso restrito. Seu chat_id: {u.effective_chat.id}")
        return
    if await _processar_cadastro(u, ctx):
        return
    if await _processar_b(u, ctx):
        return
    if await _processar_foto_b(u, ctx):
        return

    if _is_admin(u):
        st = ctx.bot_data.get("admin_state", {}).get(ADMIN_CHAT_ID)
        if st and st.get("ap_id"):
            ap_id = st["ap_id"]
            motivo = (u.message.text or "").strip()[:500]
            if st.get("acao") == "reprovar":
                reprovar(ap_id, motivo, u.effective_user.id)
                await u.message.reply_text(f"✓ #{ap_id} reprovada.")
                ap = one("SELECT * FROM applications WHERE id=?", ap_id)
                user = one("SELECT * FROM users WHERE id=?", ap["user_id"])
                try:
                    await ctx.bot.send_message(
                        user["chat_id"],
                        f"❌ Sua solicitação #{ap_id} foi reprovada.\nMotivo: {motivo}")
                except Exception:
                    pass
            else:
                pedir_docs(ap_id, motivo)
                await u.message.reply_text(f"✓ Docs pedidos para #{ap_id}.")
                ap = one("SELECT * FROM applications WHERE id=?", ap_id)
                user = one("SELECT * FROM users WHERE id=?", ap["user_id"])
                try:
                    await ctx.bot.send_message(
                        user["chat_id"],
                        f"📄 Para a solicitação #{ap_id}, o credor pediu:\n{motivo}\n\n"
                        "Envie o que foi pedido em uma mensagem.")
                except Exception:
                    pass
            ctx.bot_data["admin_state"].pop(ADMIN_CHAT_ID, None)
            return

    await u.message.reply_text(
        "Não entendi. /ajuda para ver os comandos disponíveis.")

# ============================== BOT — loop de lembretes ==============================

async def _loop_lembretes(app):
    while True:
        try:
            await _verificar_vencimentos(app.bot)
        except Exception:
            log.exception("loop de vencimentos")
        await asyncio.sleep(3600)

async def _verificar_vencimentos(bot):
    apps = q("SELECT a.*, u.chat_id FROM applications a "
             "JOIN users u ON u.id=a.user_id "
             "WHERE a.status='ativo' AND a.vencimento IS NOT NULL")
    for a in apps:
        try:
            venc = de_iso(a["vencimento"])
            delta = (venc - date.today()).days
        except Exception:
            continue

        if delta == 3 and not ja_event("notif_d3", a["id"]):
            try:
                await bot.send_message(
                    a["chat_id"],
                    f"⏰ Faltam 3 dias para o vencimento do empréstimo #{a['id']}.\n"
                    f"Valor: {brl(a['valor_vencimento'])} · vencimento {a['vencimento']}\n"
                    f"Pix: {PIX_CHAVE}")
                event("notif_d3", a["id"])
            except Exception:
                log.exception("notif D-3 #%s", a["id"])

        if delta == 0 and not ja_event("notif_d0", a["id"]):
            try:
                await bot.send_message(
                    a["chat_id"],
                    f"📅 Hoje vence o empréstimo #{a['id']}.\n"
                    f"Valor: {brl(a['valor_vencimento'])}\n"
                    f"Pix: {PIX_CHAVE}\n"
                    "Quando pagar, envie /paguei.")
                event("notif_d0", a["id"])
            except Exception:
                log.exception("notif D0 #%s", a["id"])

        if delta == -5 and not ja_event("notif_dmais5", a["id"]):
            try:
                await bot.send_message(
                    a["chat_id"],
                    f"⚠️ Empréstimo #{a['id']} em atraso há 5 dias.\n"
                    f"Valor: {brl(a['valor_vencimento'])}\n"
                    "Se já pagou, envie /paguei.")
                event("notif_dmais5", a["id"])
            except Exception:
                log.exception("notif D+5 #%s", a["id"])

        if delta == -30:
            if marcar_inadimplente(a["id"]):
                try:
                    await bot.send_message(
                        a["chat_id"],
                        f"🚨 Empréstimo #{a['id']} marcado como inadimplente (30 dias).")
                except Exception:
                    pass
                try:
                    await bot.send_message(
                        ADMIN_CHAT_ID,
                        f"🚨 #{a['id']} marcada como INADIMPLENTE (30 dias).")
                except Exception:
                    pass

# ============================== BOOTSTRAP ==============================

async def _post_init(app):
    asyncio.create_task(_loop_lembretes(app))
    await _verificar_vencimentos(app.bot)

def main():
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN ausente — configure no Railway.")
        raise SystemExit(1)
    if not ADMIN_CHAT_ID:
        print("ADMIN_CHAT_ID ausente — configure no Railway.")
        raise SystemExit(1)

    conn()
    app = Application.builder().token(TOKEN).post_init(_post_init).build()

    app.add_handler(CommandHandler("start", cmd_inicio))
    app.add_handler(CommandHandler("inicio", cmd_inicio))
    app.add_handler(CommandHandler("emprestimo", cmd_emprestimo))
    app.add_handler(CommandHandler("meus", cmd_meus))
    app.add_handler(CommandHandler("paguei", cmd_paguei))
    app.add_handler(CommandHandler("cancelar", cmd_cancelar))
    app.add_handler(CommandHandler("ajuda", cmd_ajuda))
    app.add_handler(CommandHandler("fila", cmd_fila))
    app.add_handler(CommandHandler("apps", cmd_apps))
    app.add_handler(CommandHandler("ver", cmd_ver))
    app.add_handler(CommandHandler("marcar_pago", cmd_marcar_pago))
    app.add_handler(CommandHandler("vencendo", cmd_vencendo))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, on_message))

    print(f"[bot] Cédula Simples online · admin={ADMIN_CHAT_ID} · "
          f"allowlist={sorted(ALLOWLIST) if ALLOWLIST else 'vazia'}")
    app.run_polling(allowed_updates=["message", "callback_query"],
                    drop_pending_updates=True)

if __name__ == "__main__":
    main()
