"""Admin panel routes + tracking + JWT auth."""
import os
import re
import jwt
import bcrypt
import logging
import asyncio
import ipaddress
import httpx
import uuid
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, HTTPException, Depends, Request, Query
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
from collections import Counter
from html import escape
from emailer import EMAIL_FROM_NAME, send_email

logger = logging.getLogger(__name__)
admin_router = APIRouter(prefix="/api")
_email_tasks: set = set()
security = HTTPBearer(auto_error=False)

JWT_SECRET = os.environ.get('JWT_SECRET', 'change-me')
JWT_ALGO = 'HS256'
JWT_EXP_HOURS = 8
ADMIN_USERNAME = os.environ.get('ADMIN_USERNAME', 'donas')
ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD', 'Seinao10@@')

# DB reference (set by main app)
_db = None
def set_db(db):
    global _db
    _db = db


# ------------ Auth ------------
def make_token(username: str) -> str:
    payload = {
        'sub': username,
        'exp': datetime.now(timezone.utc) + timedelta(hours=JWT_EXP_HOURS),
        'iat': datetime.now(timezone.utc),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)

async def require_admin(creds: HTTPAuthorizationCredentials = Depends(security)):
    if not creds:
        raise HTTPException(401, "Missing token")
    try:
        payload = jwt.decode(creds.credentials, JWT_SECRET, algorithms=[JWT_ALGO])
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Token expired")
    except Exception:
        raise HTTPException(401, "Invalid token")


# ------------ Models ------------
class LoginIn(BaseModel):
    username: str
    password: str

class TrackIn(BaseModel):
    page: str = ""
    user_agent: str = ""
    extra: Dict[str, Any] = {}


# ------------ Helpers ------------
def now_iso():
    return datetime.now(timezone.utc).isoformat()

def iso_utc(dt):
    """Serialize datetime as ISO with Z suffix (UTC) so JS parses it correctly."""
    if not isinstance(dt, datetime):
        return dt
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%f') + 'Z'

def _is_private_ip(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_private or ipaddress.ip_address(ip).is_loopback
    except Exception:
        return True

def get_real_ip(request: Request) -> str:
    """Extract the real client IP from proxy headers (X-Forwarded-For / X-Real-IP)."""
    xff = request.headers.get('x-forwarded-for', '')
    if xff:
        # XFF is a comma-separated list. The first non-private IP is the real client.
        for candidate in [p.strip() for p in xff.split(',')]:
            if candidate and not _is_private_ip(candidate):
                return candidate
        # fallback to first
        first = xff.split(',')[0].strip()
        if first:
            return first
    xri = request.headers.get('x-real-ip', '')
    if xri and not _is_private_ip(xri):
        return xri
    return request.client.host if request.client else ''

async def geolocate_ip(ip: str) -> Dict[str, str]:
    """Lookup geolocation via ip-api.com (free, no key required)."""
    if not ip or _is_private_ip(ip):
        return {'city': '', 'uf': '', 'country': '', 'lat': None, 'lon': None}
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.get(
                f'http://ip-api.com/json/{ip}',
                params={'fields': 'status,country,countryCode,regionName,region,city,lat,lon,query'},
            )
            if r.status_code == 200:
                d = r.json()
                if d.get('status') == 'success':
                    return {
                        'city': d.get('city', '') or '',
                        'uf': d.get('region', '') or '',
                        'region_name': d.get('regionName', '') or '',
                        'country': d.get('country', '') or '',
                        'country_code': d.get('countryCode', '') or '',
                        'lat': d.get('lat'),
                        'lon': d.get('lon'),
                    }
    except Exception as e:
        logger.warning(f"geolocate_ip failed for {ip}: {e}")
    return {'city': '', 'uf': '', 'country': '', 'lat': None, 'lon': None}

async def insert_event(kind: str, description: str, meta: Dict[str, Any] = None):
    doc = {
        'kind': kind,
        'description': description,
        'meta': meta or {},
        'created_at': datetime.now(timezone.utc),
    }
    await _db.events.insert_one(doc)


# ------------ Seed admin ------------
async def seed_admin():
    # deactivate stale root admins left over from previous credential rotations (soft delete)
    await _db.admins.update_many(
        {'username': {'$ne': ADMIN_USERNAME}, 'role': 'root'},
        {'$set': {'is_active': False}},
    )
    existing = await _db.admins.find_one({'username': ADMIN_USERNAME})
    if not existing:
        pwd_hash = bcrypt.hashpw(ADMIN_PASSWORD.encode(), bcrypt.gensalt()).decode()
        await _db.admins.insert_one({
            'username': ADMIN_USERNAME,
            'password_hash': pwd_hash,
            'role': 'root',
            'created_at': datetime.now(timezone.utc),
        })
        logger.info(f"Seeded admin user: {ADMIN_USERNAME}")
    else:
        # backfill role for legacy seed entries
        if not existing.get('role'):
            await _db.admins.update_one({'username': ADMIN_USERNAME}, {'$set': {'role': 'root'}})


# ------------ Seed PIX config ------------
async def seed_pix_config():
    """Ensure default PIX credentials exist on first startup after a fresh clone."""
    try:
        existing = await _db.settings.find_one({'_id': 'main'})
        if not existing or not (existing.get('pix_key') or '').strip():
            await _db.settings.update_one(
                {'_id': 'main'},
                {'$set': {
                    'pix_key': 'danielmmm950@gmail.com',
                    'pix_nome': 'CONCURSO PC PE 26',
                    'pix_cidade': 'RECIFE PE',
                }},
                upsert=True,
            )
            logger.info("Seeded default PIX config (danielmmm950@gmail.com / CONCURSO PC PE 26 / RECIFE PE)")
    except Exception as e:
        logger.warning(f"seed_pix_config failed: {e}")


# ------------ TRACKING (públicos) ------------
@admin_router.post('/auth/check-candidate')
async def check_candidate(payload: Dict[str, Any]):
    """Verifica se há candidato cadastrado com o CPF informado.
    Aceita qualquer senha (login simulado). Retorna o cadastro se encontrado,
    senão 404."""
    cpf_raw = (payload or {}).get('cpf', '')
    cpf = ''.join(ch for ch in str(cpf_raw) if ch.isdigit())
    if len(cpf) != 11:
        raise HTTPException(status_code=400, detail='CPF inválido.')
    doc = await _db.cadastros.find_one({'cpf': cpf}, {'_id': 0})
    if not doc:
        raise HTTPException(status_code=404, detail='Candidato não cadastrado.')
    return {
        'ok': True,
        'cadastro': {
            'nome': doc.get('nome', ''),
            'cpf': cpf,
            'email': doc.get('email', ''),
            'last_concurso': doc.get('last_concurso', ''),
        }
    }


@admin_router.post('/track/access')
async def track_access(data: TrackIn, request: Request):
    # Ignore admin panel paths defensively
    page = data.page or '/'
    if page.startswith('/farpapainel') or page.startswith('/donaspainel'):
        return {'ok': True, 'skipped': 'admin'}

    ip = get_real_ip(request)
    ua = (data.user_agent or request.headers.get('user-agent', '')).lower()
    is_mobile = any(k in ua for k in ['mobi', 'android', 'iphone', 'ipad', 'ipod'])

    # visitor_id (fingerprint único gerado no cliente, salvo em localStorage)
    # Permite diferenciar múltiplos usuários que compartilham o mesmo IP público (comum em preview/CDN)
    visitor_id = (data.extra or {}).get('visitor_id', '') if data.extra else ''

    # Conta apenas o PRIMEIRO acesso da visita: se o mesmo visitor_id (fingerprint do cliente)
    # OU o mesmo IP+dispositivo (fallback quando não há visitor_id) já acessou nos últimos 30 min, ignora.
    window_start = datetime.now(timezone.utc) - timedelta(minutes=30)
    if visitor_id:
        recent = await _db.accesses.find_one({
            'visitor_id': visitor_id,
            'created_at': {'$gte': window_start},
        })
    else:
        recent = await _db.accesses.find_one({
            'ip': ip,
            'device': 'mobile' if is_mobile else 'desktop',
            'created_at': {'$gte': window_start},
        })
    if recent:
        return {'ok': True, 'skipped': 'duplicate'}

    # Geolocate IP (non-fatal if fails)
    geo = await geolocate_ip(ip)

    doc = {
        'page': page,
        'user_agent': data.user_agent or request.headers.get('user-agent', ''),
        'ip': ip,
        'visitor_id': visitor_id,
        'city': geo.get('city', '') or data.extra.get('city', ''),
        'uf': geo.get('uf', '') or data.extra.get('uf', ''),
        'region_name': geo.get('region_name', ''),
        'country': geo.get('country', ''),
        'country_code': geo.get('country_code', ''),
        'lat': geo.get('lat'),
        'lon': geo.get('lon'),
        'device': 'mobile' if is_mobile else 'desktop',
        'created_at': datetime.now(timezone.utc),
    }
    await _db.accesses.insert_one(doc)
    loc = f"{doc['city']}/{doc['uf']}" if doc['city'] else (doc['country'] or '')
    desc = f"Novo acesso {'mobile' if is_mobile else 'desktop'}" + (f" - {loc}" if loc else '')
    await insert_event('access', desc, {'page': doc['page'], 'city': doc['city'], 'uf': doc['uf'], 'device': doc['device'], 'location': loc, 'ip': ip})
    return {'ok': True}

@admin_router.post('/track/registration')
async def track_registration(data: TrackIn, request: Request):
    extra = data.extra or {}
    nome = extra.get('nome', '')
    cpf_raw = extra.get('cpf', '')
    cpf = ''.join(ch for ch in str(cpf_raw) if ch.isdigit())
    email = extra.get('email', '')
    concurso = extra.get('concurso', '')
    stage = (extra.get('stage') or '').lower()
    finalized = bool(extra.get('finalized')) or stage == 'inscricao_finalizada'

    now = datetime.now(timezone.utc)
    # Log de diagnóstico para rastrear registros que estejam falhando
    try:
        logger.info(
            f"track_registration recv: cpf={cpf!r} nome={nome!r} stage={stage!r} "
            f"finalized={finalized} page={data.page!r} keys={list(extra.keys())}"
        )
    except Exception:
        pass

    # 1) Log bruto (compat)
    await _db.registrations.insert_one({
        'nome': nome, 'cpf': cpf, 'concurso': concurso,
        'stage': stage or ('inscricao' if finalized else 'cadastro'),
        'created_at': now,
    })

    # 2) Cadastro (upsert por CPF) — sempre que tiver nome+CPF
    new_cadastro = False
    if cpf:
        set_fields = {
            'nome': nome, 'cpf': cpf,
            'last_concurso': concurso or extra.get('edital', ''),
            'last_at': now,
        }
        if email:
            set_fields['email'] = email
        # Se vier form_data completo, persiste também (tudo que o usuário digitou)
        # Usa dot notation para preservar campos existentes (ex: doc_frente enviado
        # separadamente via /track/documents não é sobrescrito)
        fd = extra.get('form_data')
        if isinstance(fd, dict) and fd:
            for k, v in fd.items():
                set_fields[f'form_data.{k}'] = v
        result = await _db.cadastros.update_one(
            {'cpf': cpf},
            {
                '$set': set_fields,
                '$setOnInsert': {'created_at': now, 'inscricoes_count': 0},
            },
            upsert=True,
        )
        new_cadastro = result.upserted_id is not None

    # 3) Inscrição finalizada (com cargo escolhido) → cria/atualiza em inscricoes
    new_inscricao = False
    if finalized and cpf:
        # Tenta extrair taxa como número
        taxa_str = str(extra.get('taxa', '') or '')
        valor = 0.0
        if taxa_str:
            try:
                valor = float(taxa_str.replace('R$', '').replace('.', '').replace(',', '.').strip())
            except Exception:
                valor = 0.0
        if not valor:
            try:
                valor = float(extra.get('valor', 0) or 0)
            except Exception:
                valor = 0.0

        insc_doc = {
            'id': str(uuid.uuid4()),
            'nome': nome, 'cpf': cpf, 'email': email,
            'concurso': concurso,
            'edital': extra.get('edital', ''),
            'cargo_codigo': extra.get('cargo_codigo', '') or extra.get('codigo', ''),
            'cargo_titulo': extra.get('cargo_titulo', '') or extra.get('titulo', ''),
            'jornada': extra.get('jornada', ''),
            'secretaria': extra.get('secretaria', ''),
            'valor': valor,
            'taxa': taxa_str,
            'protocolo': extra.get('protocolo', ''),
            'localidade': (extra.get('localidade') or '').strip()
                          or str((extra.get('form_data') or {}).get('MUNICIPIO_PROVA') or '').strip() or '-',
            'finalized': True,
            'finalized_at': now,
            'created_at': now,
            'pix_status': 'Aguardando pagamento',
            'pix_status_at': now,
        }
        # Evita duplicar inscrição idêntica (mesmo cpf + mesmo cargo) — atualiza se já existe
        insc_result = await _db.inscricoes.update_one(
            {'cpf': cpf, 'cargo_codigo': insc_doc['cargo_codigo']},
            {
                '$set': {
                    k: v for k, v in insc_doc.items()
                    if k not in ('id', 'created_at')
                },
                '$setOnInsert': {
                    'id': insc_doc['id'],
                    'created_at': now,
                }
            },
            upsert=True,
        )
        new_inscricao = insc_result.upserted_id is not None
        # Incrementa contador de inscrições no cadastro apenas quando é uma nova inscrição
        if new_inscricao:
            await _db.cadastros.update_one({'cpf': cpf}, {'$inc': {'inscricoes_count': 1}})

    # 4) Evento para o feed do painel
    if finalized:
        if new_inscricao and nome:
            await insert_event('inscricao', f"Inscrição realizada - {nome}", {'nome': nome, 'cpf': cpf})
        # 5) Notifica Telegram (primeira mensagem — guarda message_id para edições futuras)
        if cpf:
            await notify_or_update_telegram(cpf, request, extra=extra)
        # 6) E-mail de confirmação ao candidato (nova inscrição)
        if new_inscricao and email:
            task = asyncio.create_task(_send_inscricao_email(insc_doc))
            _email_tasks.add(task)
            task.add_done_callback(_email_tasks.discard)
    else:
        if nome and new_cadastro:
            await insert_event('cadastro', f"Cadastro realizado: {nome}", {'nome': nome, 'cpf': cpf})
    return {'ok': True}


def _mask_cpf(cpf: str) -> str:
    digits = re.sub(r'\D', '', cpf or '')
    if len(digits) != 11:
        return cpf or '-'
    return f"{digits[0:3]}.{digits[3:6]}.***-{digits[9:11]}"


def _email_shell(body_html: str) -> str:
    """Wrapper padrão e neutro para os e-mails do concurso (sem logos de terceiros)."""
    return (
        '<table role="presentation" width="100%" style="background:#f2f3f5;padding:28px 0">'
        '<tr><td align="center">'
        '<table role="presentation" width="100%" style="max-width:560px;background:#ffffff;border-radius:8px;'
        'border-top:3px solid #1858BF;font-family:Arial,sans-serif;color:#222">'
        '<tr><td style="padding:28px 32px 8px">'
        f'<p style="margin:0;font-size:13px;letter-spacing:.4px;text-transform:uppercase;color:#1858BF;'
        f'font-weight:bold">{escape(EMAIL_FROM_NAME)}</p>'
        '</td></tr>'
        '<tr><td style="padding:12px 32px 32px">' + body_html + '</td></tr>'
        '</table></td></tr></table>'
    )


async def _send_inscricao_email(insc: Dict[str, Any]):
    """Envia e-mail de confirmação de inscrição ao candidato (melhor esforço)."""
    to = (insc.get('email') or '').strip()
    if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', to):
        return
    nome = insc.get('nome') or 'Candidato(a)'
    cargo = insc.get('cargo_titulo') or insc.get('concurso') or 'o concurso'
    concurso = insc.get('concurso') or EMAIL_FROM_NAME
    edital = insc.get('edital') or ''
    protocolo = insc.get('protocolo') or '-'
    valor = insc.get('taxa') or (f"R$ {insc.get('valor', 0):.2f}".replace('.', ',') if insc.get('valor') else '-')
    cpf_mask = _mask_cpf(insc.get('cpf', ''))
    localidade = insc.get('localidade') or '-'

    def row(label: str, value: str) -> str:
        return (
            f'<tr><td style="padding:10px 0;border-bottom:1px solid #eef1f5;color:#5a6877;'
            f'font-size:13px;text-transform:uppercase;letter-spacing:.3px;white-space:nowrap">{escape(label)}</td>'
            f'<td style="padding:10px 0 10px 16px;border-bottom:1px solid #eef1f5;text-align:right;'
            f'color:#1a2433;font-weight:bold;font-size:14px">{escape(str(value))}</td></tr>'
        )

    body = (
        f'<p style="margin:0 0 4px;font-size:16px">Olá, <strong>{escape(nome)}</strong>!</p>'
        f'<p style="margin:0 0 20px;color:#444">Sua inscrição para <strong>{escape(str(cargo))}</strong> '
        f'no {escape(str(concurso))}{f" (Edital nº {escape(str(edital))})" if edital else ""} foi recebida com sucesso.</p>'
        '<div style="margin:0 0 22px">'
        '<span style="display:inline-block;padding:7px 16px;background:#fff3cd;color:#856404;'
        'border:1px solid #ffeaa7;border-radius:4px;font-weight:bold;font-size:12px;text-transform:uppercase;'
        'letter-spacing:.4px">Status: Pendente de pagamento</span>'
        '</div>'
        '<table role="presentation" width="100%" style="border-collapse:collapse;margin:0 0 20px">'
        + row('Protocolo', protocolo)
        + row('Valor da taxa', valor)
        + row('CPF', cpf_mask)
        + row('Local de prova', localidade)
        + '</table>'
        '<div style="background:#fdecea;border-left:4px solid #c0392b;border-radius:0 4px 4px 0;'
        'padding:14px 18px;margin:0 0 22px">'
        '<p style="margin:0;color:#7a271a;font-size:13.5px;line-height:1.5">'
        '<strong>Atenção:</strong> sua inscrição só será confirmada após a identificação do '
        'pagamento da taxa. Efetue o pagamento dentro do prazo do edital para garantir sua vaga no processo seletivo.</p>'
        '</div>'
        '<p style="margin:0;color:#555;font-size:13.5px">Guarde o número de protocolo acima para acompanhar '
        'sua inscrição e eventuais comunicados.</p>'
        f'<p style="font-size:12px;color:#888;margin:28px 0 0;border-top:1px solid #eef1f5;padding-top:16px">'
        f'Enviado por {escape(EMAIL_FROM_NAME)}. Nunca pedimos sua senha ou dados de cartão por e-mail.</p>'
    )
    html = _email_shell(body)
    try:
        await send_email(
            to=[to],
            subject=f"Inscrição realizada - {EMAIL_FROM_NAME}",
            html=html,
            idempotency_key=f"inscricao-{insc.get('id') or protocolo}",
        )
        await insert_event('email_confirmacao', f"E-mail de confirmação enviado - {nome}",
                           {'nome': nome, 'cpf': insc.get('cpf'), 'email': to})
    except Exception as e:
        logger.warning(f"Falha ao enviar e-mail de confirmação de inscrição: {e}")
        await insert_event('email_falha', f"Falha ao enviar e-mail de confirmação - {nome}",
                           {'nome': nome, 'cpf': insc.get('cpf'), 'email': to})


APP_URL = (os.environ.get('APP_URL') or '').strip().rstrip('/')
REMINDER_COOLDOWN_MIN = 60
EMAIL_SEND_GAP_SEC = int(os.environ.get('EMAIL_SEND_GAP_SEC') or 70)
PAID_STATUSES = ('pago', 'confirmado', 'aprovado', 'pagamento confirmado')


def _fmt_dt_br(v) -> str:
    if isinstance(v, datetime):
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone(timedelta(hours=-3))).strftime('%d/%m/%Y %H:%M')
    return str(v or '-')


async def _with_localidade(doc: Dict[str, Any]) -> Dict[str, Any]:
    """Preenche o local de prova a partir do cadastro quando a inscrição não o guardou."""
    if str(doc.get('localidade') or '-').strip() not in ('', '-'):
        return doc
    cad = await _db.cadastros.find_one({'cpf': doc.get('cpf')}, {'form_data.MUNICIPIO_PROVA': 1}) or {}
    mun = str((cad.get('form_data') or {}).get('MUNICIPIO_PROVA') or '').strip()
    return {**doc, 'localidade': mun} if mun else doc


def _build_reminder_html(insc: Dict[str, Any]) -> str:
    def row(label, value):
        return (f'<tr><td style="padding:7px 0;color:#5a6877;font-size:13px;border-bottom:1px solid #eef1f5">{escape(label)}</td>'
                f'<td style="padding:7px 0;text-align:right;border-bottom:1px solid #eef1f5"><strong>{escape(str(value or "-"))}</strong></td></tr>')

    cpf = ''.join(ch for ch in str(insc.get('cpf') or '') if ch.isdigit())
    cpf_mask = f'***.{cpf[3:6]}.{cpf[6:9]}-**' if len(cpf) == 11 else '-'
    valor = insc.get('taxa') or (f"R$ {float(insc.get('valor') or 0):.2f}".replace('.', ',') if insc.get('valor') else '-')
    nome = insc.get('nome') or 'Candidato(a)'
    concurso = insc.get('concurso') or EMAIL_FROM_NAME
    cargo = insc.get('cargo_titulo') or '-'
    link = ''
    if APP_URL.startswith('https://') and insc.get('id'):
        pay_url = f"{APP_URL}/pagamento-pix?t={insc['id']}"
        link = (
            f'<p style="margin:24px 0 4px"><a data-testid="email-link-pagar" href="{escape(pay_url)}" '
            'style="display:inline-block;background:#1858BF;color:#ffffff;padding:13px 28px;border-radius:4px;'
            'text-decoration:none;font-weight:bold;font-size:14px">Pagar Inscrição</a></p>'
            '<p style="margin:0 0 20px;font-size:12px;color:#888">O link abre a página de pagamento já preenchida '
            'com seus dados e o QR Code pronto.</p>'
        )
    h = lambda t: f'<h3 style="color:#1858BF;margin:22px 0 6px;font-size:14px;text-transform:uppercase;letter-spacing:.3px">{t}</h3>'
    tbl = lambda rows: '<table role="presentation" width="100%" style="border-collapse:collapse;font-size:14px">' + ''.join(rows) + '</table>'
    body = (
        f'<p style="margin:0 0 4px;font-size:16px">Olá, <strong>{escape(nome)}</strong>!</p>'
        '<p style="margin:0 0 16px;color:#444">Identificamos que o <strong>pagamento da taxa de inscrição está '
        'pendente</strong>. Para que sua inscrição seja efetivada, realize o pagamento dentro do período de inscrições.</p>'
        '<div style="margin:0 0 20px">'
        '<span style="display:inline-block;padding:7px 16px;background:#fff3cd;color:#856404;'
        'border:1px solid #ffeaa7;border-radius:4px;font-weight:bold;font-size:12px;text-transform:uppercase;'
        'letter-spacing:.4px">Status: Pagamento pendente</span>'
        '</div>'
        + link
        + h('Detalhes da inscrição')
        + tbl([row('Candidato', nome), row('CPF', cpf_mask), row('Protocolo', insc.get('protocolo')),
               row('Valor da taxa', valor), row('Inscrição realizada em', _fmt_dt_br(insc.get('created_at')))])
        + h('Detalhes da vaga')
        + tbl([row('Cargo', cargo), row('Código do cargo', insc.get('cargo_codigo')),
               row('Local de prova', insc.get('localidade'))])
        + h('Detalhes do concurso')
        + tbl([row('Concurso', concurso), row('Edital', insc.get('edital') or '-'),
               row('Período de inscrições', '15/10/2026 a 16/12/2026, até 23h59 (horário de Brasília)')])
        + '<p style="font-size:12px;color:#888;margin-top:24px;border-top:1px solid #eef1f5;padding-top:16px">'
        'Se você já efetuou o pagamento, desconsidere este lembrete. '
        f'Enviado por {escape(EMAIL_FROM_NAME)}. Nunca pedimos sua senha ou dados de cartão por e-mail.</p>'
    )
    return _email_shell(body)


@admin_router.get('/public/inscricao/{token}')
async def get_public_inscricao(token: str):
    """Endpoint público — usado pelo link 'Pagar Inscrição' do e-mail de lembrete.
    Devolve apenas os dados necessários para pré-preencher a página de pagamento PIX."""
    insc = await _db.inscricoes.find_one({'id': token}, {'_id': 0})
    if not insc:
        raise HTTPException(status_code=404, detail='Inscrição não encontrada')
    return {
        'nome': insc.get('nome') or '',
        'cpf': insc.get('cpf') or '',
        'protocolo': insc.get('protocolo') or '',
        'cargo_titulo': insc.get('cargo_titulo') or '',
        'cargo_codigo': insc.get('cargo_codigo') or '',
        'valor': insc.get('valor') or 0,
        'taxa': insc.get('taxa') or '',
    }


class SingleReminderIn(BaseModel):
    protocolo: str
    cpf: str


@admin_router.post('/admin/inscriptions/send-reminder')
async def send_single_reminder(data: SingleReminderIn, user=Depends(require_admin)):
    """Envia o lembrete de pagamento para UMA inscrição (identificada por protocolo + CPF)."""
    cpf = ''.join(ch for ch in data.cpf if ch.isdigit())
    doc = await _db.inscricoes.find_one({'protocolo': data.protocolo.strip(), 'cpf': cpf, 'finalized': True},
                                        {'_id': 0, 'senha_hash': 0})
    if not doc:
        raise HTTPException(404, 'Inscrição não encontrada.')
    if str(doc.get('pix_status') or '').strip().lower() in PAID_STATUSES:
        raise HTTPException(409, 'Esta inscrição já está paga — não é necessário lembrete.')
    to = (doc.get('email') or '').strip()
    if not re.match(_EMAIL_RE, to):
        raise HTTPException(400, 'Esta inscrição não tem um e-mail válido.')
    sent_by = user.get('sub') if isinstance(user, dict) else None
    now = datetime.now(timezone.utc)
    log = {'id': str(uuid.uuid4()), 'inscricao_id': doc.get('id'), 'cpf': doc.get('cpf'), 'nome': doc.get('nome'),
           'email': to, 'sent_by': sent_by, 'created_at': now}
    try:
        email_id = await send_email(to=[to], subject=f'Lembrete: pagamento pendente - {EMAIL_FROM_NAME}',
                                    html=_build_reminder_html(await _with_localidade(doc)))
    except HTTPException as e:
        if e.status_code == 429:
            e = HTTPException(429, 'Limite de envios da chave de e-mail atingido (cerca de 10 e-mails a cada 10 minutos). '
                                   'Aguarde alguns minutos e tente novamente.')
        log.update({'status': 'failed', 'error': str(e.detail)[:200]})
        await _db.reminder_logs.insert_one(log)
        await insert_event('email_falha', f"Falha ao enviar lembrete - {doc.get('nome') or 'Candidato'}",
                           {'nome': doc.get('nome'), 'cpf': doc.get('cpf'), 'email': to})
        raise
    log.update({'status': 'sent', 'email_id': email_id})
    await _db.reminder_logs.insert_one(log)
    await _db.inscricoes.update_one({'id': doc.get('id')},
                                    {'$set': {'last_reminder_at': now}, '$inc': {'reminders_count': 1}})
    await insert_event('email_lembrete', f"Lembrete de pagamento enviado - {doc.get('nome') or 'Candidato'}",
                       {'nome': doc.get('nome'), 'cpf': doc.get('cpf'), 'email': to})
    return {'ok': True, 'email': to, 'last_reminder_at': iso_utc(now)}


@admin_router.post('/admin/inscriptions/send-reminders')
async def send_payment_reminders(user=Depends(require_admin)):
    """Enfileira (no MongoDB) o lembrete de pagamento para todas as inscrições pendentes; o worker envia aos poucos."""
    now = datetime.now(timezone.utc)
    cooldown = now - timedelta(minutes=REMINDER_COOLDOWN_MIN)
    stats = {'total': 0, 'queued': 0, 'skipped_no_email': 0, 'skipped_paid': 0, 'skipped_recent': 0, 'skipped_already_queued': 0}
    already = {q['inscricao_id'] async for q in _db.reminder_queue.find(
        {'status': {'$in': ['pending', 'processing']}}, {'inscricao_id': 1})}
    sent_by = user.get('sub') if isinstance(user, dict) else None
    items = []
    async for doc in _db.inscricoes.find({'finalized': True}, {'_id': 0, 'senha_hash': 0}).sort('created_at', 1):
        stats['total'] += 1
        if str(doc.get('pix_status') or '').strip().lower() in PAID_STATUSES:
            stats['skipped_paid'] += 1
            continue
        to = (doc.get('email') or '').strip()
        if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', to):
            stats['skipped_no_email'] += 1
            continue
        if doc.get('id') in already:
            stats['skipped_already_queued'] += 1
            continue
        last = doc.get('last_reminder_at')
        if isinstance(last, datetime):
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if last > cooldown:
                stats['skipped_recent'] += 1
                continue
        items.append({'id': str(uuid.uuid4()), 'inscricao_id': doc.get('id'), 'status': 'pending', 'attempts': 0,
                      'next_attempt_at': now, 'sent_by': sent_by, 'created_at': now})
    if items:
        await _db.reminder_queue.insert_many(items)
    stats['queued'] = len(items)
    return {'ok': True, **stats}


async def _process_reminder(item: Dict[str, Any]):
    """Envia um item da fila; nunca levanta exceção."""
    now = datetime.now(timezone.utc)
    qid = item['id']
    doc = await _db.inscricoes.find_one({'id': item.get('inscricao_id')}, {'_id': 0, 'senha_hash': 0})
    to = ((doc or {}).get('email') or '').strip()
    last = (doc or {}).get('last_reminder_at')
    if isinstance(last, datetime) and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    recent = isinstance(last, datetime) and last > item.get('created_at', now)
    if (not doc or recent or not to or not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', to)
            or str(doc.get('pix_status') or '').strip().lower() in PAID_STATUSES):
        await _db.reminder_queue.update_one({'id': qid}, {'$set': {'status': 'skipped', 'finished_at': now}})
        return
    log = {'id': str(uuid.uuid4()), 'inscricao_id': doc.get('id'), 'cpf': doc.get('cpf'),
           'nome': doc.get('nome'), 'email': to, 'sent_by': item.get('sent_by'), 'created_at': now}
    try:
        email_id = await send_email(
            to=[to], subject=f'Lembrete: pagamento pendente - {EMAIL_FROM_NAME}',
            html=_build_reminder_html(await _with_localidade(doc)),
        )
    except Exception as e:
        attempts = int(item.get('attempts') or 0) + 1
        if getattr(e, 'status_code', None) == 429:
            await _db.reminder_queue.update_one({'id': qid}, {'$set': {
                'status': 'pending', 'next_attempt_at': now + timedelta(seconds=60)}})
            return True
        logger.warning(f'Falha ao enviar lembrete: {e}')
        log.update({'status': 'failed', 'error': str(getattr(e, 'detail', e))[:200]})
        await _db.reminder_queue.update_one({'id': qid}, {'$set': {'status': 'failed', 'attempts': attempts, 'finished_at': now}})
        await _db.reminder_logs.insert_one(log)
        await insert_event('email_falha', f"Falha ao enviar lembrete - {doc.get('nome') or 'Candidato'}",
                           {'nome': doc.get('nome'), 'cpf': doc.get('cpf'), 'email': to})
        return
    log.update({'status': 'sent', 'email_id': email_id})
    await _db.reminder_queue.update_one({'id': qid}, {'$set': {'status': 'sent', 'finished_at': now}})
    await _db.inscricoes.update_one({'id': doc.get('id')},
                                    {'$set': {'last_reminder_at': now}, '$inc': {'reminders_count': 1}})
    await _db.reminder_logs.insert_one(log)
    await insert_event('email_lembrete', f"Lembrete de pagamento enviado - {doc.get('nome') or 'Candidato'}",
                       {'nome': doc.get('nome'), 'cpf': doc.get('cpf'), 'email': to})


async def reminder_queue_worker():
    """Worker persistente: consome a fila reminder_queue, 1 e-mail a cada EMAIL_SEND_GAP_SEC; sobrevive a reinícios."""
    try:
        await _db.reminder_queue.update_many({'status': 'processing'}, {'$set': {'status': 'pending'}})
    except Exception as e:
        logger.warning(f'reminder_queue_worker (init): {e}')
    while True:
        try:
            item = await _db.reminder_queue.find_one_and_update(
                {'status': 'pending', 'next_attempt_at': {'$lte': datetime.now(timezone.utc)}},
                {'$set': {'status': 'processing', 'started_at': datetime.now(timezone.utc)}},
                sort=[('created_at', 1)], projection={'_id': 0})
            if not item:
                await asyncio.sleep(5)
                continue
            rate_limited = await _process_reminder(item)
            await asyncio.sleep(60 if rate_limited else EMAIL_SEND_GAP_SEC)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f'reminder_queue_worker: {e}')
            await asyncio.sleep(10)


@admin_router.get('/admin/inscriptions/reminder-queue')
async def reminder_queue_status(user=Depends(require_admin)):
    out = {}
    for st in ('pending', 'processing', 'sent', 'failed', 'skipped'):
        out[st] = await _db.reminder_queue.count_documents({'status': st})
    return out


class EmailSettingsIn(BaseModel):
    provider: str = 'emergent'
    resend_api_key: str = ''
    from_email: str = ''
    from_name: str = ''
    reply_to: str = ''
    auto_reminder: bool = False


class EmailTestIn(BaseModel):
    to: str


_EMAIL_RE = r'^[^@\s]+@[^@\s]+\.[^@\s]+$'
_last_test_at: Dict[str, datetime] = {}


def _mask_key(k: str) -> str:
    return ('\u2022' * 12 + k[-4:]) if k else ''


@admin_router.get('/admin/email-settings')
async def get_email_settings(user=Depends(require_admin)):
    s = await _db.settings.find_one({'_id': 'main'}) or {}
    return {
        'provider': s.get('email_provider') or 'emergent',
        'resend_api_key': _mask_key(s.get('resend_api_key') or ''),
        'from_email': s.get('email_from') or '',
        'from_name': s.get('email_from_name') or '',
        'reply_to': s.get('email_reply_to') or '',
        'auto_reminder': bool(s.get('email_auto_reminder', True)),
        'default_from_name': EMAIL_FROM_NAME,
    }


@admin_router.put('/admin/email-settings')
async def put_email_settings(data: EmailSettingsIn, user=Depends(require_admin)):
    if data.provider not in ('emergent', 'resend'):
        raise HTTPException(400, 'Provedor inválido.')
    for label, v in (('E-mail remetente', data.from_email), ('E-mail de resposta', data.reply_to)):
        if v.strip() and not re.match(_EMAIL_RE, v.strip()):
            raise HTTPException(400, f'{label} inválido.')
    cur = await _db.settings.find_one({'_id': 'main'}) or {}
    key = data.resend_api_key.strip()
    if '\u2022' in key or not key:
        key = cur.get('resend_api_key') or ''
    if data.provider == 'resend' and (not key or not data.from_email.strip()):
        raise HTTPException(400, 'Informe a chave API do Resend e o e-mail remetente.')
    await _db.settings.update_one({'_id': 'main'}, {'$set': {
        'email_provider': data.provider, 'resend_api_key': key,
        'email_from': data.from_email.strip(), 'email_from_name': data.from_name.strip()[:60],
        'email_reply_to': data.reply_to.strip(), 'email_auto_reminder': data.auto_reminder,
    }}, upsert=True)
    return {'ok': True}


@admin_router.post('/admin/email-settings/test')
async def send_test_email(data: EmailTestIn, user=Depends(require_admin)):
    to = data.to.strip()
    if not re.match(_EMAIL_RE, to):
        raise HTTPException(400, 'Informe um e-mail válido para o teste.')
    now = datetime.now(timezone.utc)
    last = _last_test_at.get(user.get('sub', ''))
    if last and (now - last).total_seconds() < 60:
        raise HTTPException(429, 'Aguarde 1 minuto para enviar outro e-mail de teste.')
    _last_test_at[user.get('sub', '')] = now
    html = (
        '<table role="presentation" width="100%" style="background:#f4f4f4;padding:24px 0"><tr><td align="center">'
        '<table role="presentation" width="100%" style="max-width:520px;background:#ffffff;border-radius:8px;'
        'font-family:Arial,sans-serif;color:#222"><tr><td style="padding:32px">'
        f'<h2 style="color:#1858BF;margin:0 0 16px">{escape(EMAIL_FROM_NAME)}</h2>'
        '<p>Este é um <strong>e-mail de teste</strong> enviado pelo painel administrativo.</p>'
        '<p>Se você recebeu esta mensagem, a configuração de e-mail está funcionando.</p>'
        f'<p style="font-size:12px;color:#888;margin-top:24px">Enviado por {escape(EMAIL_FROM_NAME)}.</p>'
        '</td></tr></table></td></tr></table>'
    )
    await send_email(to=[to], subject=f'E-mail de teste - {EMAIL_FROM_NAME}', html=html)
    return {'ok': True}


async def auto_reminder_loop():
    """A cada minuto envia 1 lembrete automático (20 min após a inscrição, sem PIX gerado)."""
    while True:
        try:
            await asyncio.sleep(60)
            s = await _db.settings.find_one({'_id': 'main'}) or {}
            if not s.get('email_auto_reminder', True):
                continue
            limit = datetime.now(timezone.utc) - timedelta(minutes=20)
            doc = await _db.inscricoes.find_one(
                {'finalized': True, 'pix_status': 'Aguardando pagamento', 'created_at': {'$lt': limit},
                 'auto_reminder_at': {'$exists': False}, 'email': {'$regex': _EMAIL_RE}},
                {'_id': 0, 'senha_hash': 0}, sort=[('created_at', 1)])
            if not doc:
                continue
            to = doc['email'].strip()
            try:
                await send_email(to=[to], subject=f'Lembrete: pagamento pendente - {EMAIL_FROM_NAME}',
                                 html=_build_reminder_html(await _with_localidade(doc)))
            except Exception as e:
                if getattr(e, 'status_code', None) == 429:
                    continue
                logger.warning(f'Lembrete automático falhou: {e}')
                await insert_event('email_falha', f"Falha ao enviar lembrete automático - {doc.get('nome') or 'Candidato'}",
                                   {'nome': doc.get('nome'), 'cpf': doc.get('cpf'), 'email': to})
                await _db.inscricoes.update_one({'id': doc.get('id')}, {'$set': {'auto_reminder_at': datetime.now(timezone.utc), 'auto_reminder_failed': True}})
                continue
            now = datetime.now(timezone.utc)
            await _db.inscricoes.update_one({'id': doc.get('id')}, {'$set': {'auto_reminder_at': now, 'last_reminder_at': now}, '$inc': {'reminders_count': 1}})
            await _db.reminder_logs.insert_one({'id': str(uuid.uuid4()), 'inscricao_id': doc.get('id'), 'cpf': doc.get('cpf'),
                                                'nome': doc.get('nome'), 'email': to, 'sent_by': 'auto', 'status': 'sent', 'created_at': now})
            await insert_event('email_lembrete', f"Lembrete automático enviado - {doc.get('nome') or 'Candidato'}",
                               {'nome': doc.get('nome'), 'cpf': doc.get('cpf'), 'email': to})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f'auto_reminder_loop: {e}')


class DocsIn(BaseModel):
    cpf: str = ''
    doc_tipo: str = 'RG'
    doc_frente: str = ''
    doc_verso: str = ''


@admin_router.post('/track/documents')
async def track_documents(payload: DocsIn):
    """Recebe fotos do documento (frente/verso) em base64 e salva no cadastro.
    Payload menor sem outros campos para evitar bloqueio de proxy/CF.
    """
    cpf = ''.join(ch for ch in str(payload.cpf or '') if ch.isdigit())
    if not cpf:
        return {'ok': False, 'error': 'cpf_required'}
    set_fields = {}
    if payload.doc_frente:
        set_fields['form_data.doc_frente'] = payload.doc_frente
    if payload.doc_verso:
        set_fields['form_data.doc_verso'] = payload.doc_verso
    if payload.doc_tipo:
        set_fields['form_data.doc_tipo'] = payload.doc_tipo
    if not set_fields:
        return {'ok': False, 'error': 'no_docs'}
    await _db.cadastros.update_one(
        {'cpf': cpf},
        {'$set': set_fields, '$setOnInsert': {'created_at': datetime.now(timezone.utc), 'cpf': cpf}},
        upsert=True,
    )
    logger.info(f"track_documents saved: cpf={cpf} keys={list(set_fields.keys())}")
    return {'ok': True}

async def _upsert_pix_status(extra: Dict[str, Any], pix_status: str):
    """Upsert pix_* collection by CPF and update inscription status.
    Quando o candidato tem múltiplas inscrições, identifica a correta pelo
    cargo_codigo / protocolo (não atualiza todas)."""
    cpf_raw = (extra or {}).get('cpf', '')
    cpf = ''.join(ch for ch in str(cpf_raw) if ch.isdigit())
    if not cpf:
        return

    cargo_codigo = (extra or {}).get('cargo_codigo') or (extra or {}).get('codigo') or ''
    protocolo = (extra or {}).get('protocolo') or ''

    # Filtro mais específico → menos específico
    filt = {'cpf': cpf}
    if protocolo:
        filt['protocolo'] = protocolo
    elif cargo_codigo:
        filt['cargo_codigo'] = cargo_codigo

    set_op = {'$set': {'pix_status': pix_status, 'pix_status_at': datetime.now(timezone.utc)}}
    result = await _db.inscricoes.update_one(filt, set_op)

    # Fallback: se não encontrou inscrição com o filtro específico,
    # atualiza a inscrição mais recente daquele CPF.
    if result.matched_count == 0 and (protocolo or cargo_codigo):
        last = await _db.inscricoes.find_one(
            {'cpf': cpf}, sort=[('created_at', -1)], projection={'_id': 1}
        )
        if last:
            await _db.inscricoes.update_one({'_id': last['_id']}, set_op)

@admin_router.post('/track/pix-generated')
async def track_pix_gen(data: TrackIn, request: Request):
    cpf_raw = data.extra.get('cpf', '')
    cpf = ''.join(ch for ch in str(cpf_raw) if ch.isdigit())
    real_valor = None
    real_nome = ''
    real_concurso = ''
    if cpf:
        insc = await _db.inscricoes.find_one({'cpf': cpf}, {'valor': 1, 'nome': 1, 'concurso': 1})
        if insc:
            real_valor = insc.get('valor')
            real_nome = insc.get('nome', '')
            real_concurso = insc.get('concurso', '')
    try:
        fallback_valor = float(data.extra.get('valor', 0) or 0)
    except Exception:
        fallback_valor = 0.0
    valor_final = float(real_valor) if real_valor not in (None, 0) else fallback_valor
    nome_final = real_nome or data.extra.get('nome', '')
    concurso_final = real_concurso or data.extra.get('concurso', '')
    payload = {
        '$set': {
            'nome': nome_final,
            'cpf': cpf,
            'concurso': concurso_final,
            'valor': valor_final,
            'extra': data.extra,
            'last_at': datetime.now(timezone.utc),
        },
        '$setOnInsert': {'created_at': datetime.now(timezone.utc)},
    }
    if cpf:
        await _db.pix_generated.update_one({'cpf': cpf, 'cargo_codigo': data.extra.get('cargo_codigo') or data.extra.get('codigo') or ''}, {**payload, '$set': {**payload['$set'], 'cargo_codigo': data.extra.get('cargo_codigo') or data.extra.get('codigo') or ''}}, upsert=True)
    else:
        await _db.pix_generated.insert_one({**payload['$set'], **payload['$setOnInsert']})
    await _upsert_pix_status(data.extra, 'PIX gerado')
    await insert_event('pix_generated', f"PIX gerado por {nome_final or 'Candidato'}", {**data.extra, 'valor': valor_final, 'nome': nome_final})
    if cpf:
        await notify_or_update_telegram(cpf, request, extra=data.extra)
    return {'ok': True}

@admin_router.post('/track/pix-copied')
async def track_pix_copied(data: TrackIn, request: Request):
    cpf_raw = data.extra.get('cpf', '')
    cpf = ''.join(ch for ch in str(cpf_raw) if ch.isdigit())
    real_valor = None
    real_nome = ''
    real_concurso = ''
    if cpf:
        insc = await _db.inscricoes.find_one({'cpf': cpf}, {'valor': 1, 'nome': 1, 'concurso': 1})
        if insc:
            real_valor = insc.get('valor')
            real_nome = insc.get('nome', '')
            real_concurso = insc.get('concurso', '')
    try:
        fallback_valor = float(data.extra.get('valor', 0) or 0)
    except Exception:
        fallback_valor = 0.0
    valor_final = float(real_valor) if real_valor not in (None, 0) else fallback_valor
    nome_final = real_nome or data.extra.get('nome', '')
    concurso_final = real_concurso or data.extra.get('concurso', '')
    payload = {
        '$set': {
            'nome': nome_final,
            'cpf': cpf,
            'concurso': concurso_final,
            'valor': valor_final,
            'extra': data.extra,
            'last_at': datetime.now(timezone.utc),
        },
        '$setOnInsert': {'created_at': datetime.now(timezone.utc)},
    }
    if cpf:
        await _db.pix_copied.update_one({'cpf': cpf, 'cargo_codigo': data.extra.get('cargo_codigo') or data.extra.get('codigo') or ''}, {**payload, '$set': {**payload['$set'], 'cargo_codigo': data.extra.get('cargo_codigo') or data.extra.get('codigo') or ''}}, upsert=True)
    else:
        await _db.pix_copied.insert_one({**payload['$set'], **payload['$setOnInsert']})
    await _upsert_pix_status(data.extra, 'PIX copiado')
    await insert_event('pix_copied', f"PIX copiado por {nome_final or 'Candidato'}", {**data.extra, 'valor': valor_final, 'nome': nome_final})
    if cpf:
        await notify_or_update_telegram(cpf, request, extra=data.extra)
    return {'ok': True}

@admin_router.post('/track/pix-downloaded')
async def track_pix_dl(data: TrackIn, request: Request):
    cpf_raw = data.extra.get('cpf', '')
    cpf = ''.join(ch for ch in str(cpf_raw) if ch.isdigit())
    real_valor = None
    real_nome = ''
    real_concurso = ''
    if cpf:
        insc = await _db.inscricoes.find_one({'cpf': cpf}, {'valor': 1, 'nome': 1, 'concurso': 1})
        if insc:
            real_valor = insc.get('valor')
            real_nome = insc.get('nome', '')
            real_concurso = insc.get('concurso', '')
    try:
        fallback_valor = float(data.extra.get('valor', 0) or 0)
    except Exception:
        fallback_valor = 0.0
    valor_final = float(real_valor) if real_valor not in (None, 0) else fallback_valor
    nome_final = real_nome or data.extra.get('nome', '')
    concurso_final = real_concurso or data.extra.get('concurso', '')
    payload = {
        '$set': {
            'nome': nome_final,
            'cpf': cpf,
            'concurso': concurso_final,
            'valor': valor_final,
            'extra': data.extra,
            'last_at': datetime.now(timezone.utc),
        },
        '$setOnInsert': {'created_at': datetime.now(timezone.utc)},
    }
    if cpf:
        await _db.pix_downloaded.update_one({'cpf': cpf, 'cargo_codigo': data.extra.get('cargo_codigo') or data.extra.get('codigo') or ''}, {**payload, '$set': {**payload['$set'], 'cargo_codigo': data.extra.get('cargo_codigo') or data.extra.get('codigo') or ''}}, upsert=True)
    else:
        await _db.pix_downloaded.insert_one({**payload['$set'], **payload['$setOnInsert']})
    await _upsert_pix_status(data.extra, 'PIX baixado')
    await insert_event('pix_downloaded', f"Comprovante baixado por {nome_final or 'Candidato'}", {**data.extra, 'valor': valor_final, 'nome': nome_final})
    if cpf:
        await notify_or_update_telegram(cpf, request, extra=data.extra)
    return {'ok': True}


# ------------ AUTH ------------
@admin_router.post('/admin/auth/login')
async def admin_login(data: LoginIn):
    admin = await _db.admins.find_one({'username': data.username})
    if not admin or admin.get('is_active') is False:
        raise HTTPException(401, "Credenciais inválidas")
    if not bcrypt.checkpw(data.password.encode(), admin['password_hash'].encode()):
        raise HTTPException(401, "Credenciais inválidas")
    token = make_token(data.username)
    return {'token': token, 'user': {'username': data.username}}

@admin_router.get('/admin/auth/me')
async def admin_me(user=Depends(require_admin)):
    me = await _db.admins.find_one({'username': user['sub']}, {'_id': 0, 'password_hash': 0})
    if not me:
        return {'username': user['sub'], 'role': 'admin'}
    if isinstance(me.get('created_at'), datetime):
        me['created_at'] = iso_utc(me['created_at'])
    me.setdefault('role', 'admin')
    return me


# ------------ ADMINS CRUD ------------
class AdminCreateIn(BaseModel):
    username: str
    password: str

class ProfileUpdateIn(BaseModel):
    new_username: Optional[str] = None
    current_password: str
    new_password: Optional[str] = None

@admin_router.get('/admin/admins')
async def list_admins(user=Depends(require_admin)):
    cursor = _db.admins.find({}, {'password_hash': 0, '_id': 0}).sort('created_at', 1)
    items = []
    async for doc in cursor:
        doc.setdefault('role', 'admin')
        doc['created_at'] = iso_utc(doc.get('created_at'))
        items.append(doc)
    return {'items': items, 'total': len(items)}

@admin_router.post('/admin/admins')
async def create_admin(data: AdminCreateIn, user=Depends(require_admin)):
    uname = (data.username or '').strip().lower()
    if len(uname) < 3:
        raise HTTPException(400, 'Nome de usuário muito curto (mínimo 3 caracteres).')
    if not uname.replace('_', '').replace('.', '').replace('-', '').isalnum():
        raise HTTPException(400, 'Use apenas letras, números, _ . -')
    if len(data.password) < 6:
        raise HTTPException(400, 'Senha muito curta (mínimo 6 caracteres).')
    if await _db.admins.find_one({'username': uname}):
        raise HTTPException(409, 'Já existe um administrador com esse usuário.')
    pwd_hash = bcrypt.hashpw(data.password.encode(), bcrypt.gensalt()).decode()
    await _db.admins.insert_one({
        'username': uname,
        'password_hash': pwd_hash,
        'role': 'admin',
        'created_by': user['sub'],
        'created_at': datetime.now(timezone.utc),
    })
    return {'ok': True, 'username': uname}

@admin_router.delete('/admin/admins/{username}')
async def delete_admin(username: str, user=Depends(require_admin)):
    target = await _db.admins.find_one({'username': username})
    if not target:
        raise HTTPException(404, 'Administrador não encontrado.')
    if target.get('role') == 'root':
        raise HTTPException(403, 'Não é possível excluir o administrador root.')
    if username == user['sub']:
        raise HTTPException(403, 'Você não pode excluir a si mesmo.')
    res = await _db.admins.delete_one({'username': username})
    return {'ok': True, 'deleted': res.deleted_count}

@admin_router.put('/admin/auth/profile')
async def update_profile(data: ProfileUpdateIn, user=Depends(require_admin)):
    me = await _db.admins.find_one({'username': user['sub']})
    if not me:
        raise HTTPException(404, 'Administrador não encontrado.')
    if not bcrypt.checkpw(data.current_password.encode(), me['password_hash'].encode()):
        raise HTTPException(401, 'Senha atual incorreta.')
    update = {}
    new_token = None
    if data.new_username:
        new_uname = data.new_username.strip().lower()
        if len(new_uname) < 3:
            raise HTTPException(400, 'Nome de usuário muito curto.')
        if new_uname != user['sub']:
            if await _db.admins.find_one({'username': new_uname}):
                raise HTTPException(409, 'Já existe um administrador com esse usuário.')
            update['username'] = new_uname
            new_token = make_token(new_uname)
    if data.new_password:
        if len(data.new_password) < 6:
            raise HTTPException(400, 'Nova senha muito curta (mínimo 6 caracteres).')
        update['password_hash'] = bcrypt.hashpw(data.new_password.encode(), bcrypt.gensalt()).decode()
    if not update:
        return {'ok': True, 'changed': False}
    update['updated_at'] = datetime.now(timezone.utc)
    await _db.admins.update_one({'username': user['sub']}, {'$set': update})
    return {'ok': True, 'changed': True, 'token': new_token, 'username': update.get('username', user['sub'])}


# ------------ DASHBOARD ------------
async def count_today(col: str) -> int:
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return await _db[col].count_documents({'created_at': {'$gte': start}})

@admin_router.get('/admin/dashboard/kpis')
async def kpis(user=Depends(require_admin)):
    cols = ['accesses', 'registrations', 'pix_generated', 'pix_copied', 'pix_downloaded']
    total = {c: await _db[c].count_documents({}) for c in cols}
    today = {c: await count_today(c) for c in cols}
    # apenas inscrições FINALIZADAS
    inscricoes_total = await _db.inscricoes.count_documents({'finalized': True})
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    inscricoes_today = await _db.inscricoes.count_documents({'finalized': True, 'finalized_at': {'$gte': start}})
    today['registrations'] = inscricoes_today

    # ---- Cálculo de valores reais por inscrição (valor varia por concurso) ----
    # Coleta CPFs por estado (top-level cpf OR extra.cpf for legacy data)
    cpfs_gen = set()
    cpfs_copy = set()
    cpfs_down = set()
    async for d in _db.pix_generated.find({}, {'cpf': 1, 'extra.cpf': 1, '_id': 0}):
        cpf = d.get('cpf') or (d.get('extra') or {}).get('cpf')
        if cpf: cpfs_gen.add(cpf)
    async for d in _db.pix_copied.find({}, {'cpf': 1, 'extra.cpf': 1, '_id': 0}):
        cpf = d.get('cpf') or (d.get('extra') or {}).get('cpf')
        if cpf: cpfs_copy.add(cpf)
    async for d in _db.pix_downloaded.find({}, {'cpf': 1, 'extra.cpf': 1, '_id': 0}):
        cpf = d.get('cpf') or (d.get('extra') or {}).get('cpf')
        if cpf: cpfs_down.add(cpf)

    # Sem fallback hardcoded: usa APENAS o valor real registrado na inscrição.
    # Se a inscrição não existir ou não tiver valor, o CPF é ignorado nas somas.
    cpf_to_valor = {}
    async for d in _db.inscricoes.find({}, {'cpf': 1, 'valor': 1, '_id': 0}):
        cpf = d.get('cpf')
        if not cpf:
            continue
        try:
            v = float(d.get('valor') or 0)
        except Exception:
            v = 0.0
        if v > 0:
            cpf_to_valor[cpf] = v

    def sum_valor(cpfs):
        return sum(cpf_to_valor.get(c, 0.0) for c in cpfs)

    return {
        'acessos': total['accesses'],
        'inscricoes': inscricoes_total,
        'pix_gerados': total['pix_generated'],
        'pix_copiados': total['pix_copied'],
        'pix_baixados': total['pix_downloaded'],
        'valor_total': sum_valor(cpfs_gen),
        'valor_copiados': sum_valor(cpfs_copy),
        'valor_baixados': sum_valor(cpfs_down),
        'valor_unit': 0.0,
        'today': today,
    }

@admin_router.get('/admin/dashboard/funnel')
async def funnel(user=Depends(require_admin)):
    cols = [
        ('Acessos ao site', 'accesses', '#8b5cf6', None),
        ('Cadastros criados', 'cadastros', '#a78bfa', None),
        ('Inscrições finalizadas', 'inscricoes', '#10b981', {'finalized': True}),
        ('PIX gerado', 'pix_generated', '#f59e0b', None),
        ('PIX copiado', 'pix_copied', '#ec4899', None),
        ('PIX baixado', 'pix_downloaded', '#06b6d4', None),
    ]
    data = []
    counts = []
    for label, col, color, extra_filter in cols:
        c = await _db[col].count_documents(extra_filter or {})
        counts.append(c)
        data.append({'label': label, 'count': c, 'color': color})
    top = counts[0] if counts and counts[0] else 1
    for i, d in enumerate(data):
        d['percent'] = round(d['count'] / top * 100, 1)
        if i == 0:
            d['conversion'] = None
            d['dropped'] = 0
        else:
            prev = counts[i-1]
            d['conversion'] = round((d['count'] / prev * 100) if prev else 0, 1)
            d['dropped'] = max(prev - d['count'], 0)
    return data

@admin_router.get('/admin/dashboard/locations')
async def locations(user=Depends(require_admin)):
    cursor = _db.accesses.find({}, {'city': 1, 'uf': 1})
    counter = Counter()
    async for doc in cursor:
        if doc.get('city'):
            key = f"{doc['city']}|{doc.get('uf', '')}"
            counter[key] += 1
    items = []
    for key, c in counter.most_common(10):
        city, uf = key.split('|')
        items.append({'city': city, 'uf': uf, 'count': c})
    return items

@admin_router.get('/admin/dashboard/activity-7days')
async def activity_7days(user=Depends(require_admin)):
    days = []
    now = datetime.now(timezone.utc)
    for i in range(6, -1, -1):
        d = (now - timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
        d_next = d + timedelta(days=1)
        acessos = await _db.accesses.count_documents({'created_at': {'$gte': d, '$lt': d_next}})
        inscr = await _db.registrations.count_documents({'created_at': {'$gte': d, '$lt': d_next}})
        days.append({'day': d.strftime('%d/%m'), 'acessos': acessos, 'inscricoes': inscr})
    return days

@admin_router.get('/admin/dashboard/activity')
async def activity(rng: str = Query('7d', alias='range'), user=Depends(require_admin)):
    """Atividade com janelas dinâmicas:
    - 1h  → 12 buckets de 5 minutos
    - 24h → 24 buckets de 1 hora
    - 7d  → 7 buckets de 1 dia
    Retorna [{label, acessos, inscricoes}].
    """
    now = datetime.now(timezone.utc)
    buckets = []
    if rng == '1h':
        # alinhado ao próximo bucket de 5 min (futuro mais próximo) e volta 12 passos
        floor_min = (now.minute // 5) * 5
        anchor = now.replace(minute=floor_min, second=0, microsecond=0) + timedelta(minutes=5)
        for i in range(12, 0, -1):
            start = anchor - timedelta(minutes=i * 5)
            end = start + timedelta(minutes=5)
            buckets.append((start, end, start.strftime('%H:%M')))
    elif rng == '24h':
        anchor = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        for i in range(24, 0, -1):
            start = anchor - timedelta(hours=i)
            end = start + timedelta(hours=1)
            buckets.append((start, end, start.strftime('%H:%M')))
    else:  # 7d (default)
        for i in range(6, -1, -1):
            start = (now - timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + timedelta(days=1)
            buckets.append((start, end, start.strftime('%d/%m')))

    out = []
    for start, end, label in buckets:
        acessos = await _db.accesses.count_documents({'created_at': {'$gte': start, '$lt': end}})
        inscr = await _db.registrations.count_documents({'created_at': {'$gte': start, '$lt': end}})
        out.append({'day': label, 'acessos': acessos, 'inscricoes': inscr})
    return out

@admin_router.get('/admin/dashboard/realtime')
async def realtime(limit: int = 10000, user=Depends(require_admin)):
    cursor = _db.events.find({}, {'_id': 0}).sort('created_at', -1).limit(limit)
    items = []
    async for doc in cursor:
        doc['created_at'] = iso_utc(doc.get('created_at'))
        items.append(doc)
    return items

@admin_router.get('/admin/accesses')
async def list_accesses(skip: int = 0, limit: int = 10000, q: str = '', user=Depends(require_admin)):
    filt = {}
    if q:
        filt['$or'] = [
            {'ip': {'$regex': q}},
            {'city': {'$regex': q, '$options': 'i'}},
            {'uf': {'$regex': q, '$options': 'i'}},
            {'user_agent': {'$regex': q, '$options': 'i'}},
        ]
    cursor = _db.accesses.find(filt, {'_id': 0}).sort('created_at', -1).skip(skip).limit(limit)
    items = []
    async for doc in cursor:
        doc['created_at'] = iso_utc(doc.get('created_at'))
        ua = (doc.get('user_agent') or '').lower()
        doc['device'] = 'mobile' if any(k in ua for k in ['mobi', 'android', 'iphone', 'ipad', 'ipod']) else 'desktop'
        items.append(doc)
    total = await _db.accesses.count_documents(filt)
    return {'items': items, 'total': total}

@admin_router.get('/admin/inscriptions')
async def list_inscriptions(skip: int = 0, limit: int = 10000, q: str = '', status: str = '', user=Depends(require_admin)):
    # Apenas inscrições finalizadas (que clicaram em "Prosseguir Pré-Inscrição")
    filt = {'finalized': True}
    if q:
        filt['$or'] = [
            {'nome': {'$regex': q, '$options': 'i'}},
            {'cpf': {'$regex': q}},
            {'email': {'$regex': q, '$options': 'i'}},
            {'concurso': {'$regex': q, '$options': 'i'}},
        ]
    cursor = _db.inscricoes.find(filt, {'_id': 0, 'senha_hash': 0}).sort('created_at', -1).skip(skip).limit(limit)
    raw_items = []
    async for doc in cursor:
        doc['created_at'] = iso_utc(doc.get('created_at'))
        doc['last_reminder_at'] = iso_utc(doc.get('last_reminder_at')) if doc.get('last_reminder_at') else None
        raw_items.append(doc)

    # status precomputado: usa pix_status da inscrição (último evento ganha), fallback por CPF/nome nas coleções
    cpfs = list({i.get('cpf') for i in raw_items if i.get('cpf')})
    downloaded = set()
    copied = set()
    generated = set()
    if cpfs:
        async for d in _db.pix_downloaded.find({'$or': [{'cpf': {'$in': cpfs}}, {'extra.cpf': {'$in': cpfs}}]}, {'cpf': 1, 'extra.cpf': 1, '_id': 0}):
            cpf = d.get('cpf') or (d.get('extra') or {}).get('cpf')
            if cpf: downloaded.add(cpf)
        async for d in _db.pix_copied.find({'$or': [{'cpf': {'$in': cpfs}}, {'extra.cpf': {'$in': cpfs}}]}, {'cpf': 1, 'extra.cpf': 1, '_id': 0}):
            cpf = d.get('cpf') or (d.get('extra') or {}).get('cpf')
            if cpf: copied.add(cpf)
        async for d in _db.pix_generated.find({'$or': [{'cpf': {'$in': cpfs}}, {'extra.cpf': {'$in': cpfs}}]}, {'cpf': 1, 'extra.cpf': 1, '_id': 0}):
            cpf = d.get('cpf') or (d.get('extra') or {}).get('cpf')
            if cpf: generated.add(cpf)
    # fallback by nome (algumas vezes só vem nome no extra)
    nomes_map = {}
    if raw_items:
        nomes_map = {i.get('nome', '').upper(): i.get('cpf') for i in raw_items if i.get('nome')}
        for col, target in [(_db.pix_downloaded, downloaded), (_db.pix_copied, copied), (_db.pix_generated, generated)]:
            async for d in col.find({'extra.nome': {'$in': list(nomes_map.keys())}}, {'extra.nome': 1, '_id': 0}):
                nm = ((d.get('extra') or {}).get('nome') or '').upper()
                cpf = nomes_map.get(nm)
                if cpf: target.add(cpf)

    def compute_status(doc):
        # PRIORIDADE 1: pix_status salvo na inscrição (reflete o ÚLTIMO evento)
        ps = doc.get('pix_status')
        if ps:
            return ps
        # FALLBACK: lógica antiga por prioridade (baixado > copiado > gerado)
        cpf = doc.get('cpf')
        if cpf in downloaded: return 'PIX baixado'
        if cpf in copied: return 'PIX copiado'
        if cpf in generated: return 'PIX gerado'
        return 'Aguardando pagamento'

    items = []
    for doc in raw_items:
        cpf = doc.get('cpf')
        ua = (doc.get('user_agent') or '').lower()
        device = 'mobile' if any(k in ua for k in ['mobi','android','iphone','ipad','ipod']) else 'desktop'
        # Valor: usa APENAS o valor real registrado na inscrição (sem fallback).
        try:
            valor = float(doc.get('valor') or 0)
        except Exception:
            valor = 0.0
        item = {**doc}
        item.update({
            'valor': valor,
            'status': compute_status(doc),
            'device': device,
        })
        items.append(item)

    if status:
        items = [i for i in items if i['status'] == status]
    total = await _db.inscricoes.count_documents(filt)
    return {'items': items, 'total': total}

@admin_router.get('/admin/inscriptions/form-data')
async def inscription_form_data(cpf: str, user=Depends(require_admin)):
    """Dados digitados pelo candidato na inscrição (sem os arquivos de documento)."""
    digits = ''.join(ch for ch in cpf if ch.isdigit())
    cad = await _db.cadastros.find_one({'cpf': digits}, {'_id': 0, 'form_data': 1}) or {}
    fd = cad.get('form_data') or {}
    skip = {'doc_frente', 'doc_verso'}
    return {'form_data': {k: v for k, v in fd.items() if k not in skip}}


@admin_router.get('/admin/users')
async def list_users(skip: int = 0, limit: int = 10000, q: str = '', user=Depends(require_admin)):
    filt = {}
    if q:
        filt['$or'] = [
            {'nome': {'$regex': q, '$options': 'i'}},
            {'cpf': {'$regex': q}},
            {'email': {'$regex': q, '$options': 'i'}},
        ]
    cursor = _db.inscricoes.find(filt, {'_id': 0, 'senha_hash': 0}).sort('created_at', -1).skip(skip).limit(limit)
    items = []
    async for doc in cursor:
        ca = doc.get('created_at')
        doc['created_at'] = ca.isoformat() if isinstance(ca, datetime) else ca
        items.append(doc)
    total = await _db.inscricoes.count_documents(filt)
    return {'items': items, 'total': total}

@admin_router.delete('/admin/inscriptions/{insc_id}')
async def delete_inscription(insc_id: str, user=Depends(require_admin)):
    res = await _db.inscricoes.delete_one({'id': insc_id})
    return {'deleted': res.deleted_count}

@admin_router.post('/admin/inscriptions/clear-all')
async def clear_all_inscriptions(user=Depends(require_admin)):
    """Limpeza total: apaga inscrições, cadastros (com documentos), registros e eventos PIX."""
    res = await _db.inscricoes.delete_many({})
    await _db.registrations.delete_many({})
    await _db.cadastros.delete_many({})
    await _db.pix_generated.delete_many({})
    await _db.pix_copied.delete_many({})
    await _db.pix_downloaded.delete_many({})
    await _db.events.delete_many({})
    return {'deleted': res.deleted_count}

@admin_router.delete('/admin/users/{user_id}')
async def delete_user(user_id: str, user=Depends(require_admin)):
    res = await _db.inscricoes.delete_one({'id': user_id})
    return {'deleted': res.deleted_count}


# ------------ CADASTROS (ficha única por CPF) ------------
def _format_cpf_admin(cpf: str) -> str:
    d = ''.join(c for c in (cpf or '') if c.isdigit())
    if len(d) != 11:
        return cpf or '—'
    return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"

@admin_router.get('/admin/cadastros')
async def list_cadastros(skip: int = 0, limit: int = 10000, q: str = '', user=Depends(require_admin)):
    filt = {}
    if q:
        filt['$or'] = [
            {'nome': {'$regex': q, '$options': 'i'}},
            {'cpf': {'$regex': q}},
            {'email': {'$regex': q, '$options': 'i'}},
        ]
    cursor = _db.cadastros.find(filt, {'_id': 0}).sort('last_at', -1).skip(skip).limit(limit)
    items = []
    async for doc in cursor:
        for k in ('created_at', 'last_at'):
            if isinstance(doc.get(k), datetime):
                doc[k] = iso_utc(doc[k])
        items.append(doc)
    total = await _db.cadastros.count_documents(filt)
    return {'items': items, 'total': total}

@admin_router.get('/admin/cadastros/export.txt')
async def export_cadastros_txt(q: str = '', user=Depends(require_admin)):
    """Exporta a lista de cadastros como TXT organizado."""
    from fastapi.responses import PlainTextResponse
    filt = {}
    if q:
        filt['$or'] = [
            {'nome': {'$regex': q, '$options': 'i'}},
            {'cpf': {'$regex': q}},
            {'email': {'$regex': q, '$options': 'i'}},
        ]
    cursor = _db.cadastros.find(filt, {'_id': 0}).sort('last_at', -1)
    items = []
    async for doc in cursor:
        items.append(doc)

    now_br = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime('%d/%m/%Y às %H:%M')
    total = len(items)

    lines = []
    lines.append("═" * 70)
    lines.append("                   CADASTROS — PORTAL")
    lines.append(f"           Exportado em: {now_br}")
    lines.append(f"           Total: {total} {'cadastro' if total == 1 else 'cadastros'}")
    if q:
        lines.append(f"           Filtro: \"{q}\"")
    lines.append("═" * 70)
    lines.append("")

    if not items:
        lines.append("   (nenhum cadastro encontrado)")
        lines.append("")
    else:
        for idx, c in enumerate(items, 1):
            cpf = _format_cpf_admin(c.get('cpf', ''))
            nome = c.get('nome') or '—'
            email = (c.get('email') or '—').lower() if c.get('email') else '—'
            dt = c.get('last_at') or c.get('created_at')
            if isinstance(dt, datetime):
                dt_str = (dt - timedelta(hours=3)).strftime('%d/%m/%Y às %H:%M')
            elif isinstance(dt, str):
                try:
                    parsed = datetime.fromisoformat(dt.replace('Z', '+00:00'))
                    dt_str = (parsed - timedelta(hours=3)).strftime('%d/%m/%Y às %H:%M')
                except Exception:
                    dt_str = dt
            else:
                dt_str = '—'
            device = 'Mobile' if c.get('device') == 'mobile' else 'Desktop'
            concurso = c.get('last_concurso') or '—'
            insc_count = c.get('inscricoes_count', 0)

            lines.append(f"  #{idx:03d}  {nome}")
            lines.append(f"  " + "─" * 66)
            lines.append(f"    CPF              : {cpf}")
            lines.append(f"    E-mail           : {email}")
            lines.append(f"    Data do cadastro : {dt_str}")
            lines.append(f"    Dispositivo      : {device}")
            lines.append(f"    Último concurso  : {concurso}")
            lines.append(f"    Inscrições       : {insc_count}")
            lines.append("")

    lines.append("═" * 70)
    lines.append(f"  Fim do relatório — {total} {'registro' if total == 1 else 'registros'}")
    lines.append("═" * 70)

    content = "\n".join(lines) + "\n"
    filename = f"cadastros_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.txt"
    return PlainTextResponse(
        content=content,
        media_type='text/plain; charset=utf-8',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )

@admin_router.delete('/admin/cadastros/{cpf}')
async def delete_cadastro(cpf: str, user=Depends(require_admin)):
    cpf_digits = ''.join(c for c in (cpf or '') if c.isdigit())
    res = await _db.cadastros.delete_one({'cpf': cpf_digits})
    return {'ok': True, 'deleted': res.deleted_count}


@admin_router.get('/admin/cadastros/{cpf}/details')
async def get_cadastro_details(cpf: str, user=Depends(require_admin)):
    cpf_digits = ''.join(c for c in (cpf or '') if c.isdigit())
    doc = await _db.cadastros.find_one({'cpf': cpf_digits}, {'_id': 0})
    if not doc:
        raise HTTPException(status_code=404, detail='Cadastro não encontrado.')
    # serializa datetimes
    for k, v in list(doc.items()):
        if isinstance(v, datetime):
            doc[k] = v.isoformat()
    return doc


@admin_router.get('/admin/cadastros/export-full.txt')
async def export_cadastros_full_txt(q: str = '', user=Depends(require_admin)):
    """Exporta TODOS os campos do formulário de cadastro como TXT organizado."""
    from fastapi.responses import PlainTextResponse
    filt = {}
    if q:
        filt['$or'] = [
            {'nome': {'$regex': q, '$options': 'i'}},
            {'cpf': {'$regex': q}},
            {'email': {'$regex': q, '$options': 'i'}},
        ]
    cursor = _db.cadastros.find(filt, {'_id': 0}).sort('last_at', -1)
    items = []
    async for doc in cursor:
        items.append(doc)

    now_br = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime('%d/%m/%Y às %H:%M')
    total = len(items)

    # Rótulos amigáveis para os campos do form_data
    LABELS = [
        ('nome', 'Nome'), ('nomeSocial', 'Nome Social'), ('sexo', 'Sexo'),
        ('nascimento', 'Nascimento'), ('nacionalidade', 'Nacionalidade'),
        ('escolaridade', 'Escolaridade'), ('estadoCivil', 'Estado Civil'),
        ('nomeMae', 'Nome da Mãe'),
        ('cep', 'CEP'), ('endereco', 'Endereço'), ('numero', 'Número'),
        ('complemento', 'Complemento'), ('bairro', 'Bairro'),
        ('cidade', 'Cidade'), ('uf', 'UF'),
        ('tel1', 'Telefone 1'), ('tel1Tipo', 'Tipo Tel. 1'),
        ('tel2', 'Telefone 2'), ('tel2Tipo', 'Tipo Tel. 2'),
        ('email', 'E-mail'), ('pcd', 'PCD'),
        ('rg', 'RG'), ('rgData', 'RG Data'),
        ('rgOrgao', 'RG Órgão'), ('rgUF', 'RG UF'),
        ('cpf', 'CPF'),
    ]

    lines = []
    lines.append("═" * 78)
    lines.append("            CADASTROS COMPLETOS — FORMULÁRIO DE INSCRIÇÃO")
    lines.append(f"            Exportado em: {now_br}")
    lines.append(f"            Total: {total} {'cadastro' if total == 1 else 'cadastros'}")
    if q:
        lines.append(f"            Filtro: \"{q}\"")
    lines.append("═" * 78)
    lines.append("")

    if not items:
        lines.append("   (nenhum cadastro encontrado)")
        lines.append("")
    else:
        for idx, c in enumerate(items, 1):
            cpf = _format_cpf_admin(c.get('cpf', ''))
            nome = c.get('nome') or '—'
            dt = c.get('last_at') or c.get('created_at')
            if isinstance(dt, datetime):
                dt_str = (dt - timedelta(hours=3)).strftime('%d/%m/%Y às %H:%M')
            elif isinstance(dt, str):
                try:
                    parsed = datetime.fromisoformat(dt.replace('Z', '+00:00'))
                    dt_str = (parsed - timedelta(hours=3)).strftime('%d/%m/%Y às %H:%M')
                except Exception:
                    dt_str = dt
            else:
                dt_str = '—'

            lines.append(f"  #{idx:03d}  {nome}  ({cpf})")
            lines.append("  " + "─" * 74)
            lines.append(f"    Data do cadastro : {dt_str}")
            lines.append(f"    Último concurso  : {c.get('last_concurso') or '—'}")
            lines.append(f"    Inscrições       : {c.get('inscricoes_count', 0)}")
            lines.append("")

            fd = c.get('form_data') or {}
            if fd:
                lines.append("    Dados do formulário:")
                for key, label in LABELS:
                    val = fd.get(key, '')
                    if val is None or val == '':
                        val = '—'
                    lines.append(f"      {label:<18}: {val}")
            else:
                lines.append("    (dados completos do formulário não disponíveis para este cadastro)")
            lines.append("")
            lines.append("")

    lines.append("═" * 78)
    lines.append(f"  Fim do relatório — {total} {'registro' if total == 1 else 'registros'}")
    lines.append("═" * 78)

    content = "\n".join(lines) + "\n"
    filename = f"cadastros_completos_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M')}.txt"
    return PlainTextResponse(
        content=content,
        media_type='text/plain; charset=utf-8',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'},
    )


@admin_router.delete('/admin/cadastros')
@admin_router.post('/admin/cadastros/clear-all')
async def delete_all_cadastros(user=Depends(require_admin)):
    """Limpeza total: apaga cadastros (com documentos), inscrições, registros e eventos PIX."""
    res = await _db.cadastros.delete_many({})
    await _db.inscricoes.delete_many({})
    await _db.registrations.delete_many({})
    await _db.pix_generated.delete_many({})
    await _db.pix_copied.delete_many({})
    await _db.pix_downloaded.delete_many({})
    await _db.events.delete_many({})
    return {'ok': True, 'deleted': res.deleted_count}

@admin_router.get('/admin/settings')
async def get_settings(user=Depends(require_admin)):
    s = await _db.settings.find_one({'_id': 'main'}, {'_id': 0})
    defaults = {
        'valor_inscricao': 0.0, 'mensagem': '', 'data_prova': '',
        'pix_key': '', 'pix_nome': '', 'pix_cidade': '',
        'telegram_bot_token': '', 'telegram_chat_id': '', 'telegram_enabled': False,
    }
    out = {**defaults, **(s or {})}
    out.pop('resend_api_key', None)
    return out

@admin_router.put('/admin/settings')
async def put_settings(data: Dict[str, Any], user=Depends(require_admin)):
    for k in ('resend_api_key', 'email_provider', 'email_from', 'email_from_name', 'email_reply_to', 'email_auto_reminder', '_id'):
        data.pop(k, None)
    await _db.settings.update_one({'_id': 'main'}, {'$set': data}, upsert=True)
    return {'ok': True}


@admin_router.get('/pix-config')
async def get_pix_config():
    """Endpoint público — devolve apenas dados do PIX necessários para gerar o
    BR Code no frontend. NÃO expõe credenciais de Telegram nem outras configs."""
    s = await _db.settings.find_one({'_id': 'main'}, {'_id': 0}) or {}
    return {
        'key': s.get('pix_key', '') or '',
        'nome': (s.get('pix_nome', '') or '').upper()[:25],
        'cidade': (s.get('pix_cidade', '') or '').upper()[:15],
    }


@admin_router.post('/pix/generate')
async def generate_pix_brcode(payload: Dict[str, Any]):
    """Gera o BR Code PIX + imagem QR code em PNG base64.

    SEMPRE busca a chave atual do MongoDB (settings) — sem cache.
    Validação rigorosa do EMV padrão BACEN.

    Body:
      { "valor": 150.00, "txid": "IDC12345", "info": "Inscricao Cargo X",
        "cpf": "111...", "cargo_codigo": "01103" }

    Returns:
      { "pix_code": "0002...", "qr_png_base64": "iVBORw0KG...", "key": "...", "nome": "..." }
    """
    from pix_generator import build_brcode, build_qr_png_base64

    s = await _db.settings.find_one({'_id': 'main'}, {'_id': 0}) or {}
    key = (s.get('pix_key') or '').strip()
    if not key:
        raise HTTPException(status_code=400, detail='Chave PIX não configurada no painel admin')

    nome = (s.get('pix_nome') or 'IDECAN').upper()
    cidade = (s.get('pix_cidade') or 'BELO HORIZONTE').upper()

    try:
        valor = float(payload.get('valor', 0) or 0)
    except Exception:
        valor = 0.0
    txid = (payload.get('txid') or '').strip()

    pix_code = build_brcode(
        pix_key=key,
        valor=valor,
        nome_beneficiario=nome,
        cidade_beneficiario=cidade,
        txid=txid or '***',
    )
    qr_b64 = build_qr_png_base64(pix_code, box_size=8, border=2)

    # Persiste a chave usada na inscrição (se foram passados cpf+cargo_codigo)
    cpf = re.sub(r'\D', '', (payload.get('cpf') or '') or '')
    cargo_codigo = (payload.get('cargo_codigo') or '').strip()
    if cpf:
        try:
            update_set = {
                'pix_key_used': key,
                'pix_key_used_at': now_iso(),
            }
            matched = 0
            if cargo_codigo:
                # cargo_codigo pode vir como "01103" ou "COD 01103" — busca os 2 formatos
                digits = re.sub(r'\D', '', cargo_codigo)
                variants = list({cargo_codigo, digits, f'COD {digits}', f'COD{digits}'})
                r = await _db.inscricoes.update_one(
                    {'cpf': cpf, 'cargo_codigo': {'$in': variants}},
                    {'$set': update_set}
                )
                matched = r.matched_count
            # Fallback: se não casou, tenta só por CPF (caso candidato tenha 1 inscrição)
            if matched == 0:
                count = await _db.inscricoes.count_documents({'cpf': cpf})
                if count == 1:
                    await _db.inscricoes.update_one(
                        {'cpf': cpf},
                        {'$set': update_set}
                    )
                elif count > 1:
                    # Atualiza a mais recente sem pix_key_used
                    doc = await _db.inscricoes.find_one(
                        {'cpf': cpf, 'pix_key_used': {'$exists': False}},
                        sort=[('created_at', -1)]
                    )
                    if doc:
                        await _db.inscricoes.update_one(
                            {'_id': doc['_id']},
                            {'$set': update_set}
                        )
        except Exception as e:
            logging.warning(f'[pix/generate] falha ao persistir pix_key_used: {e}')

    return {
        'pix_code': pix_code,
        'qr_png_base64': qr_b64,
        'key': key,
        'nome': nome,
        'cidade': cidade,
        'valor': valor,
    }


@admin_router.get('/pix/qr.png')
async def pix_qr_png(valor: float = 0, txid: str = ''):
    """Retorna QR PIX como PNG direto (sem JSON, sem CORS)."""
    from pix_generator import build_brcode, build_qr_png_base64
    import base64
    from fastapi.responses import Response
    s = await _db.settings.find_one({'_id': 'main'}, {'_id': 0}) or {}
    key = (s.get('pix_key') or '').strip()
    if not key:
        raise HTTPException(400, 'Chave PIX não configurada')
    nome = (s.get('pix_nome') or 'IDECAN').upper()
    cidade = (s.get('pix_cidade') or 'BELO HORIZONTE').upper()
    pix_code = build_brcode(pix_key=key, valor=float(valor or 0), nome_beneficiario=nome, cidade_beneficiario=cidade, txid=(txid or '').strip() or '***')
    qr_b64 = build_qr_png_base64(pix_code, box_size=8, border=2)
    return Response(content=base64.b64decode(qr_b64), media_type='image/png', headers={'Cache-Control':'no-store, no-cache'})


@admin_router.get('/pix/code.txt')
async def pix_code_txt(valor: float = 0, txid: str = ''):
    """Retorna o BR Code PIX como texto puro."""
    from pix_generator import build_brcode
    from fastapi.responses import PlainTextResponse
    s = await _db.settings.find_one({'_id': 'main'}, {'_id': 0}) or {}
    key = (s.get('pix_key') or '').strip()
    if not key:
        raise HTTPException(400, 'Chave PIX não configurada')
    nome = (s.get('pix_nome') or 'IDECAN').upper()
    cidade = (s.get('pix_cidade') or 'BELO HORIZONTE').upper()
    pix_code = build_brcode(pix_key=key, valor=float(valor or 0), nome_beneficiario=nome, cidade_beneficiario=cidade, txid=(txid or '').strip() or '***')
    return PlainTextResponse(content=pix_code, headers={'Cache-Control':'no-store, no-cache'})




# ------------ TELEGRAM ------------
async def _telegram_send(token: str, chat_id: str, text: str) -> Dict[str, Any]:
    """Send a Telegram message via Bot API. Returns dict with ok and details."""
    if not token or not chat_id:
        return {'ok': False, 'error': 'Token ou Chat ID não configurados.'}
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(url, json={
                'chat_id': chat_id,
                'text': text,
                'parse_mode': 'HTML',
                'disable_web_page_preview': True,
            })
            data = r.json()
            if r.status_code == 200 and data.get('ok'):
                return {'ok': True, 'message_id': data.get('result', {}).get('message_id')}
            return {'ok': False, 'error': data.get('description', f'HTTP {r.status_code}')}
    except Exception as e:
        return {'ok': False, 'error': str(e)}

async def notify_telegram_inscricao(insc: Dict[str, Any]):
    """DEPRECATED — mantida por compatibilidade. Use notify_or_update_telegram."""
    return


def _status_emoji(status: str) -> str:
    return {
        'Aguardando pagamento': '🟡',
        'PIX gerado': '🔵',
        'PIX copiado': '🟢',
        'PIX baixado': '🟢',
    }.get(status or '', '🟡')


def _format_cpf_br(cpf: str) -> str:
    d = ''.join(c for c in (cpf or '') if c.isdigit())
    if len(d) != 11:
        return cpf or '—'
    return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"


def _format_data_hora_brt(dt) -> str:
    """Formata como 'dd/mm/YYYY às HH:MM' em horário de Brasília (UTC-3)."""
    if not dt:
        dt = datetime.now(timezone.utc)
    if isinstance(dt, str):
        try:
            dt = datetime.fromisoformat(dt.replace('Z', '+00:00'))
        except Exception:
            dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    brt = dt - timedelta(hours=3)
    return brt.strftime('%d/%m/%Y às %H:%M')


def _build_telegram_message(insc: Dict[str, Any], settings: Dict[str, Any] = None) -> str:
    """Constroi a mensagem do Telegram no formato definido pelo cliente."""
    settings = settings or {}
    titulo = settings.get('telegram_titulo') or 'NOVA INSCRIÇÃO - PC PE 26'

    nome = str(insc.get('nome') or 'Candidato').strip()
    cpf = _format_cpf_br(insc.get('cpf', ''))

    # Data/hora: prioriza telegram_sent_at (primeira notificação) para manter consistente
    dt_iso = insc.get('telegram_sent_at') or insc.get('atualizado_em') or insc.get('created_at')
    data_hora = _format_data_hora_brt(dt_iso)

    device_label = 'Mobile' if (insc.get('device') == 'mobile') else 'Desktop'

    city = str(insc.get('city') or '').strip()
    region = str(insc.get('region_name') or insc.get('uf') or '').strip()
    if city and region:
        local = f"{city}/{region}"
    elif city:
        local = city
    elif region:
        local = region
    else:
        local = '—'

    # Valor da inscrição
    try:
        valor_num = float(insc.get('valor') or 0)
    except Exception:
        valor_num = 0.0
    if valor_num > 0:
        valor_str = ('R$ ' + f"{valor_num:,.2f}").replace(',', '_').replace('.', ',').replace('_', '.')
    else:
        valor_str = '—'

    status = insc.get('pix_status') or 'Aguardando pagamento'
    emoji = _status_emoji(status)

    return (
        f"<b>{titulo}</b>\n"
        "━━━━━━━━━━━━━━━━━\n\n"
        f"👤 <b>Usuário:</b> {nome}\n"
        f"🔐 <b>CPF:</b> {cpf}\n"
        f"📅 <b>Data/hora:</b> {data_hora}\n"
        f"📱 <b>Dispositivo:</b> {device_label}\n"
        f"📍 <b>Local:</b> {local}\n"
        f"💰 <b>Valor:</b> {valor_str}\n"
        f"📊 <b>Status:</b> {emoji} {status}"
    )


async def _telegram_edit(token: str, chat_id: str, message_id: int, text: str) -> Dict[str, Any]:
    """Edita uma mensagem do Telegram via editMessageText."""
    url = f"https://api.telegram.org/bot{token}/editMessageText"
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(url, json={
                'chat_id': chat_id,
                'message_id': message_id,
                'text': text,
                'parse_mode': 'HTML',
                'disable_web_page_preview': True,
            })
            data = r.json()
            if r.status_code == 200 and data.get('ok'):
                return {'ok': True}
            err = (data.get('description') or '') if isinstance(data, dict) else ''
            # Se a mensagem está idêntica, o Telegram retorna erro — ignoramos
            if 'not modified' in err.lower():
                return {'ok': True, 'unchanged': True}
            return {'ok': False, 'error': err or f'HTTP {r.status_code}'}
    except Exception as e:
        return {'ok': False, 'error': str(e)}


async def notify_or_update_telegram(cpf: str, request: Request = None, extra: Dict[str, Any] = None):
    """Envia notificação OU edita a mensagem existente para refletir o status atual.
    - Primeira chamada (sem telegram_message_id na inscrição): envia e salva o message_id.
    - Chamadas subsequentes: edita a mensagem original com o status atualizado.
    `extra` permite identificar a inscrição correta quando há múltiplas por CPF
    (usa protocolo / cargo_codigo, com fallback para a inscrição mais recente).
    Best-effort — qualquer erro é logado mas não propaga.
    """
    if not cpf:
        return
    try:
        s = await _db.settings.find_one({'_id': 'main'}) or {}
        if not s.get('telegram_enabled'):
            return
        token = (s.get('telegram_bot_token') or '').strip()
        chat = str(s.get('telegram_chat_id') or '').strip()
        if not token or not chat:
            return

        # Localiza a MESMA inscrição que foi atualizada por _upsert_pix_status.
        # Prioriza filtro mais específico (protocolo > cargo_codigo) e cai para a
        # inscrição mais recente do CPF como fallback.
        extra = extra or {}
        protocolo = str(extra.get('protocolo') or '').strip()
        cargo_codigo = str(extra.get('cargo_codigo') or extra.get('codigo') or '').strip()
        insc = None
        if protocolo:
            insc = await _db.inscricoes.find_one({'cpf': cpf, 'protocolo': protocolo})
        if not insc and cargo_codigo:
            insc = await _db.inscricoes.find_one({'cpf': cpf, 'cargo_codigo': cargo_codigo})
        if not insc:
            insc = await _db.inscricoes.find_one(
                {'cpf': cpf}, sort=[('pix_status_at', -1), ('created_at', -1)]
            )
        if not insc:
            return
        insc_id = insc.get('_id')

        # Enriquecimento (apenas na primeira vez ou se faltar info)
        needs_geo = not insc.get('city')
        needs_device = not insc.get('device')
        if request is not None and (needs_geo or needs_device):
            patch = {}
            ip = get_real_ip(request)
            if needs_geo:
                geo = await geolocate_ip(ip)
                patch['ip'] = ip
                patch['city'] = geo.get('city', '')
                patch['uf'] = geo.get('uf', '')
                patch['region_name'] = geo.get('region_name', '')
                patch['country'] = geo.get('country', '')
            if needs_device:
                ua = (insc.get('user_agent') or request.headers.get('user-agent', '') or '').lower()
                patch['device'] = 'mobile' if any(k in ua for k in ['mobi', 'android', 'iphone', 'ipad', 'ipod']) else 'desktop'
                if not insc.get('user_agent'):
                    patch['user_agent'] = request.headers.get('user-agent', '')
            if patch:
                await _db.inscricoes.update_one({'_id': insc_id}, {'$set': patch})
                insc.update(patch)

        msg_id = insc.get('telegram_message_id')
        text = _build_telegram_message(insc, s)

        if msg_id:
            res = await _telegram_edit(token, chat, int(msg_id), text)
            if not res.get('ok'):
                logger.warning(f"Telegram edit failed for cpf={cpf}: {res.get('error')}")
        else:
            # Primeira vez — registra telegram_sent_at antes do envio para usar na mensagem
            now = datetime.now(timezone.utc)
            insc['telegram_sent_at'] = now
            text = _build_telegram_message(insc, s)
            res = await _telegram_send(token, chat, text)
            if res.get('ok') and res.get('message_id'):
                await _db.inscricoes.update_one({'_id': insc_id}, {'$set': {
                    'telegram_message_id': res['message_id'],
                    'telegram_sent_at': now,
                }})
            else:
                logger.warning(f"Telegram send failed for cpf={cpf}: {res.get('error')}")
    except Exception as e:
        logger.warning(f"notify_or_update_telegram error: {e}")

class TelegramTestIn(BaseModel):
    bot_token: Optional[str] = None
    chat_id: Optional[str] = None

@admin_router.post('/admin/telegram/test')
async def telegram_test(data: TelegramTestIn, user=Depends(require_admin)):
    """Send a test message using either provided token/chat_id or saved settings."""
    s = await _db.settings.find_one({'_id': 'main'}) or {}
    token = (data.bot_token or s.get('telegram_bot_token') or '').strip()
    chat = str(data.chat_id or s.get('telegram_chat_id') or '').strip()
    if not token or not chat:
        raise HTTPException(400, 'Informe o Bot Token e o Chat ID antes de testar.')
    text = (
        "✅ <b>Teste de notificação</b>\n\n"
        "O painel administrativo está conectado ao Telegram com sucesso. "
        "A partir de agora você receberá uma mensagem aqui sempre que uma nova inscrição for criada."
    )
    res = await _telegram_send(token, chat, text)
    if not res.get('ok'):
        raise HTTPException(400, f"Falha ao enviar: {res.get('error', 'erro desconhecido')}")
    return res

@admin_router.post('/admin/reset-kpis')
async def reset_kpis(user=Depends(require_admin)):
    for c in ['accesses', 'registrations', 'pix_generated', 'pix_copied', 'pix_downloaded', 'events']:
        await _db[c].delete_many({})
    return {'ok': True}


# =========================================================
# DOCUMENTOS — frente/verso enviados pelos candidatos
# =========================================================
@admin_router.get('/admin/documentos')
async def listar_documentos(user=Depends(require_admin), q: str = '', limit: int = 200):
    """Lista cadastros que enviaram documentos (frente/verso)."""
    docs = []
    filtro = {}
    if q:
        rgx = {'$regex': q.strip(), '$options': 'i'}
        filtro['$or'] = [{'nome': rgx}, {'cpf': rgx}]

    cursor = _db.cadastros.find(filtro).sort('last_at', -1).limit(limit)
    async for c in cursor:
        fd = c.get('form_data') or {}
        frente = fd.get('doc_frente') or ''
        verso = fd.get('doc_verso') or ''
        # Só retorna cadastros que TÊM pelo menos um documento
        if not frente and not verso:
            continue
        docs.append({
            'id': str(c.get('_id', '')),
            'cpf': c.get('cpf') or '',
            'nome': c.get('nome') or '',
            'doc_tipo': fd.get('doc_tipo') or 'RG',
            'has_frente': bool(frente),
            'has_verso': bool(verso),
            'frente_pdf': frente.startswith('data:application/pdf'),
            'verso_pdf': verso.startswith('data:application/pdf'),
            'created_at': c.get('created_at', '').isoformat() if hasattr(c.get('created_at'), 'isoformat') else c.get('created_at', ''),
        })
    return {'items': docs, 'total': len(docs)}


@admin_router.get('/admin/documentos/{cpf}/{tipo}')
async def get_documento_arquivo(cpf: str, tipo: str, token: str = '', user=None):
    """Retorna a imagem base64 de um documento. tipo=frente|verso. Aceita token via query para <img src=>."""
    # Autenticação: header OR query param (para uso em <img src>)
    if not user:
        if not token:
            raise HTTPException(401, 'Não autenticado')
        try:
            import jwt as _jwt
            payload = _jwt.decode(token, JWT_SECRET, algorithms=['HS256'])
            username = payload.get('sub')
            if not username: raise HTTPException(401, 'Token inválido')
        except Exception:
            raise HTTPException(401, 'Token inválido')

    if tipo not in ('frente', 'verso'):
        raise HTTPException(400, 'tipo inválido')

    c = await _db.cadastros.find_one({'cpf': cpf})
    if not c:
        raise HTTPException(404, 'não encontrado')
    fd = c.get('form_data') or {}
    b64 = fd.get(f'doc_{tipo}') or ''
    if not b64:
        raise HTTPException(404, 'sem documento')

    # Se for data URL (data:image/jpeg;base64,...), extrai
    if b64.startswith('data:'):
        header, _, body = b64.partition(',')
        content_type = 'image/jpeg'
        if ';' in header and ':' in header:
            content_type = header.split(':', 1)[1].split(';', 1)[0]
        b64_only = body
    else:
        content_type = 'image/jpeg'
        b64_only = b64

    import base64
    try:
        raw = base64.b64decode(b64_only)
    except Exception:
        raise HTTPException(500, 'documento corrompido')

    from fastapi.responses import Response
    return Response(content=raw, media_type=content_type)


@admin_router.post('/admin/documentos/download-zip')
async def download_documentos_zip(payload: Dict[str, Any], user=Depends(require_admin)):
    """Baixa documentos em ZIP. Body: {cpfs: ["...", "..."], all: false}."""
    import io, zipfile, base64

    cpfs = payload.get('cpfs') or []
    baixar_todos = bool(payload.get('all'))

    filtro = {}
    if not baixar_todos and cpfs:
        filtro['cpf'] = {'$in': cpfs}

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, 'w', zipfile.ZIP_DEFLATED) as zf:
        count = 0
        cursor = _db.cadastros.find(filtro)
        async for c in cursor:
            fd = c.get('form_data') or {}
            frente = fd.get('doc_frente') or ''
            verso = fd.get('doc_verso') or ''
            if not (frente or verso):
                continue
            nome_safe = ''.join(ch for ch in (c.get('nome') or 'sem_nome') if ch.isalnum() or ch in '_ -').replace(' ', '_')[:50]
            cpf_safe = (c.get('cpf') or 'sem_cpf').replace('.', '').replace('-', '')
            pasta = f'{nome_safe}_{cpf_safe}'
            for tipo, data in [('frente', frente), ('verso', verso)]:
                if not data: continue
                if data.startswith('data:'):
                    header, _, body = data.partition(',')
                    ext = 'jpg'
                    if 'png' in header: ext = 'png'
                    elif 'pdf' in header: ext = 'pdf'
                    b64_only = body
                else:
                    ext = 'jpg'
                    b64_only = data
                try:
                    raw = base64.b64decode(b64_only)
                    zf.writestr(f'{pasta}/{tipo}.{ext}', raw)
                    count += 1
                except Exception:
                    pass

    zbuf.seek(0)
    from fastapi.responses import Response
    filename = f'documentos_{datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")}.zip'
    return Response(
        content=zbuf.getvalue(),
        media_type='application/zip',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )
